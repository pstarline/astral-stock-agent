"""Independent watchdog for the crypto workers (run by a systemd timer).

Reads each worker's storage READ-ONLY and alerts via its own Outbox when:
* the heartbeat (health.json) is older than ``STALE_MS`` — loop/container dead;
* the worker reports ``halted``;
* the current bar has no recorded step after its processing deadline;
* reports are stuck in ``unknown``/``sending`` (delivery unconfirmed);
* the emergency stop file is present; or the storage cannot be read.

Each (target, check, UTC day) alerts at most once. It never writes to worker
storage, never restarts anything and has no order authority.

    python -m astral_stock_agent.crypto.watchdog --state DIR --target paper=/var/lib/astral-crypto \\
        --target testnet=/var/lib/astral-crypto-tn [--init]
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from ..delivery import DeliveryError, Outbox, Telegram
from .binance_data import INTERVAL_MS
from .report import kst

STALE_MS = 10 * 60_000
DISK_LIMIT = 0.85
STEP_GRACE_MS = 10 * 60_000
NAMES = {"host": "서버", "paper": "모의매매(PAPER) sma50", "paper_tsmom30": "모의매매(PAPER) tsmom30",
         "paper_dynamic": "모의매매(PAPER) 동적 종목",
         "paper_smallcap": "모의매매(PAPER) 소형 모멘텀",
         "testnet": "Testnet 실주문(TESTNET)"}


def _ro(path):
    if not Path(path).is_file():
        raise sqlite3.OperationalError("missing")
    db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=5)
    db.execute("PRAGMA query_only=ON")
    return db


def check_target(name, root, now_ms):
    """Return a list of (check_id, message) problems for one worker root."""
    root = Path(root)
    problems = []
    if (root / "KILL").exists():
        problems.append(("kill", "긴급 정지 파일이 있어 신규 주문이 중단된 상태입니다."))
    try:
        health = json.loads((root / "health.json").read_text())
        age = now_ms - int(health["ts_ms"])
        if age > STALE_MS:
            problems.append(("stale", f"Worker 동작 신호가 {age // 60_000}분째 갱신되지 않았습니다 "
                                      "(컨테이너/서비스 정지 의심)."))
        elif health.get("status") == "halted":
            problems.append(("halted", "Worker가 안전 정지(halted) 상태입니다. 운영자 확인이 필요합니다."))
    except FileNotFoundError:
        problems.append(("stale", "Worker 동작 신호 파일이 없습니다(서비스 미실행 의심)."))
    except (ValueError, KeyError, TypeError, OSError):
        problems.append(("health_unreadable", "Worker 동작 신호를 읽을 수 없습니다."))
    try:
        db = _ro(root / "crypto_paper.sqlite")
        try:
            config = json.loads(db.execute("SELECT value FROM meta WHERE key='config'").fetchone()[0])
            row = db.execute("SELECT step_ms, status FROM steps ORDER BY step_ms DESC LIMIT 1").fetchone()
        finally:
            db.close()
        step_len = INTERVAL_MS[config["interval"]]
        current = now_ms // step_len * step_len
        deadline = current + config["max_fill_delay_ms"] + STEP_GRACE_MS
        if now_ms > deadline and (row is None or row[0] < current):
            problems.append(("missed_step", f"{kst(current)} 구간 기록이 처리 시한이 지나도 없습니다."))
        if row is not None and row[1] == "order_unresolved":
            problems.append(("order_unresolved", "불명확 주문이 남아 신규 주문이 차단된 상태입니다."))
    except (sqlite3.Error, TypeError, ValueError, KeyError, OSError):
        problems.append(("ledger_unreadable", "Worker 원장을 읽을 수 없습니다."))
    try:
        db = _ro(root / "outbox" / "reports.sqlite")
        try:
            stuck = db.execute("SELECT COUNT(*) FROM reports WHERE state IN ('unknown','sending')"
                               ).fetchone()[0]
        finally:
            db.close()
        if stuck:
            problems.append(("delivery", f"전송 확인이 안 된 보고가 {stuck}건 있습니다 "
                                         "(자동 재전송 안 함, 수신 여부 확인 필요)."))
    except (sqlite3.Error, OSError):
        problems.append(("outbox_unreadable", "보고 대기열을 읽을 수 없습니다."))
    return problems


def disk_problem(path, limit=DISK_LIMIT, statvfs=os.statvfs):
    """The bind-mounted state directory lives on the host's root filesystem, so
    its usage is the server disk usage. A full disk stops ledger writes."""
    try:
        st = statvfs(path)
    except OSError:
        return "서버 디스크 사용량을 확인할 수 없습니다."
    total = st.f_blocks * st.f_frsize
    if not total:
        return None
    used = 1 - (st.f_bavail * st.f_frsize) / total
    if used >= limit:
        return (f"서버 디스크 사용률 {used * 100:.0f}% (경고 기준 {limit * 100:.0f}%). 가득 차면 원장 기록·"
                "백업이 실패합니다. `sudo docker builder prune -af`로 빌드 캐시를 정리하세요.")
    return None


def run(targets, state_dir, *, now_ms, sender, statvfs=os.statvfs):
    outbox = Outbox(Path(state_dir) / "watchdog.sqlite")
    day = datetime.fromtimestamp(now_ms / 1000, timezone.utc).date().isoformat()
    sent = []
    disk = disk_problem(state_dir, statvfs=statvfs)
    checks = [("host", [("disk", disk)] if disk else [])]
    checks += [(name, check_target(name, root, now_ms)) for name, root in targets]
    for name, problems in checks:
        for check, message in problems:
            key = f"watchdog:{name}:{check}:{day}"
            body = (f"[감시 경고 · {NAMES.get(name, name)}] {kst(now_ms)}\n{message}\n"
                    "※ 감시기는 읽기만 하며 재시작·주문·복구를 하지 않습니다.")
            try:
                if outbox.enqueue(key, body) and sender is not None:
                    outbox.deliver(key, sender)
                    sent.append(key)
            except DeliveryError:
                pass  # left as unknown in the watchdog outbox; never retried
    return sent


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(prog="crypto-watchdog")
    p.add_argument("--state", required=True)
    p.add_argument("--target", action="append", default=[], help="name=/path")
    p.add_argument("--init", action="store_true")
    a = p.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    if a.init:
        Outbox(Path(a.state) / "watchdog.sqlite", create=True)
        print(json.dumps({"initialized": True}))
        return 0
    targets = []
    for item in a.target:
        name, _, path = item.partition("=")
        if name not in NAMES or not path.startswith("/"):
            print("target must be <" + "|".join(NAMES) + ">=/abs/path", file=sys.stderr)
            return 2
        targets.append((name, path))
    sender = None
    if environ.get("CRYPTO_REPORTING_ENABLED") == "true":
        sender = Telegram(environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID"))
    sent = run(targets, a.state, now_ms=int(time.time() * 1000), sender=sender)
    print(json.dumps({"alerts_sent": len(sent)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
