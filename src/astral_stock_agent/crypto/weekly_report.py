"""Weekly side-by-side performance report of the crypto accounts (read-only).

Reads each account's step records (SQLite, read-only) and compares, over the
last 7 days and since the first step: equity return, max drawdown, fills,
fees, realised P&L, skipped steps, and an equal-weight buy-and-hold benchmark
computed from the prices recorded in the same steps (no costs). Sends one
Korean Telegram message per ISO week. No orders, no strategy changes.

    python -m astral_stock_agent.crypto.weekly_report --state DIR \\
        --account paper=/src/paper --account paper_tsmom30=/src/tsmom30 [--init]
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from ..delivery import DeliveryError, Outbox, Telegram
from .report import kst

DAY = 86_400_000
MIN_WEEKS_FOR_CONCLUSION = 12
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_")


def load_steps(root):
    path = Path(root) / "crypto_paper.sqlite"
    if not path.is_file():
        raise FileNotFoundError("ledger missing")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("SELECT record FROM steps ORDER BY step_ms").fetchall()
    finally:
        db.close()
    return [json.loads(r[0]) for r in rows]


def _max_drawdown(values):
    peak, mdd = None, Decimal(0)
    for v in values:
        peak = v if peak is None or v > peak else peak
        if peak > 0:
            mdd = max(mdd, 1 - v / peak)
    return mdd


def _benchmark(first, last):
    """Equal-weight buy-and-hold over symbols priced in both steps (no costs)."""
    syms = sorted(set(first.get("market", {})) & set(last.get("market", {})))
    if not syms:
        return None
    rets = [Decimal(last["market"][s]["mid"]) / Decimal(first["market"][s]["mid"]) - 1 for s in syms]
    return sum(rets) / len(rets)


def window_stats(steps, since_ms):
    win = [s for s in steps if s["step_ms"] >= since_ms]
    if not win:
        return None
    # the window starts from the last equity known at/before its first step
    before = [s for s in steps if s["step_ms"] < since_ms]
    base = before[-1] if before else win[0]
    equities = [Decimal(base["equity"])] + [Decimal(s["equity"]) for s in win]
    fills = [f for s in win for f in s["fills"]]
    return {
        "steps": len(win),
        "return": equities[-1] / equities[0] - 1,
        "max_drawdown": _max_drawdown(equities),
        "fills": len(fills),
        "fees": sum((Decimal(f.get("fee_quote", "0")) for f in fills), Decimal(0)),
        "realized": sum((Decimal(f.get("realized_pnl", "0")) for f in fills), Decimal(0)),
        "skipped": sum(1 for s in win if s["status"] in ("skipped_late", "order_unresolved", "risk_halt")),
        "benchmark": _benchmark(base, win[-1]),
    }


def account_summary(name, root, now_ms):
    steps = load_steps(root)
    if not steps:
        return {"name": name, "empty": True}
    head = steps[-1]
    pf = head["portfolio"]
    held = [s for s, p in pf["positions"].items() if Decimal(p["qty"]) > 0]
    return {"name": name, "empty": False, "strategy": head["strategy"]["id"], "mode": head["mode"],
            "first_ms": steps[0]["step_ms"], "last_ms": head["step_ms"], "equity": Decimal(head["equity"]),
            "cash": Decimal(pf["cash"]), "held": held,
            "week": window_stats(steps, now_ms - 7 * DAY), "total": window_stats(steps, 0)}


def _p(x):
    return "n/a" if x is None else f"{x * 100:+.2f}%"


def render(summaries, now_ms):
    lines = [f"[주간 성과 비교 · Binance 현물] {kst(now_ms)}", ""]
    weeks = 0
    for a in summaries:
        if a.get("error"):
            lines += [f"■ {a['name']}: 원장을 읽을 수 없음 ({a['error']})", ""]
            continue
        if a["empty"]:
            lines += [f"■ {a['name']}: 기록 없음", ""]
            continue
        weeks = max(weeks, (a["last_ms"] - a["first_ms"]) // (7 * DAY))
        w, t = a["week"], a["total"]
        label = "TESTNET" if a["mode"] == "testnet" else "PAPER"
        lines.append(f"■ {a['name']} ({label} · {a['strategy']}) — 평가액 {a['equity']:,.2f} USDT, "
                     f"보유 {', '.join(s[:-4] for s in a['held']) or '없음(현금)'}")
        for title, s in (("최근 7일", w), ("시작 이후", t)):
            if s is None:
                lines.append(f"  {title}: 구간 없음")
                continue
            lines.append(f"  {title}: 수익 {_p(s['return'])} (단순보유 {_p(s['benchmark'])}) · "
                         f"최대낙폭 {s['max_drawdown'] * 100:.2f}% · 체결 {s['fills']} · "
                         f"수수료 {s['fees']:,.2f} · 실현 {s['realized']:+,.2f} · 생략 {s['skipped']}")
        lines.append("")
    lines.append(f"표본: 약 {weeks}주. 사전 기준상 최소 {MIN_WEEKS_FOR_CONCLUSION}주 전에는 전략 우열을 "
                 "결론내지 않습니다.")
    lines.append("※ PAPER/TESTNET 결과이며 실제 자금 수익이 아닙니다. 전략 변경은 사용자 승인 대상입니다.")
    return "\n".join(lines)


def run(accounts, state_dir, *, now_ms, sender):
    summaries = []
    for name, root in accounts:
        try:
            summaries.append(account_summary(name, root, now_ms))
        except (OSError, sqlite3.Error, ValueError, KeyError) as error:
            summaries.append({"name": name, "error": type(error).__name__})
    body = render(summaries, now_ms)
    year, week, _ = datetime.fromtimestamp(now_ms / 1000, timezone.utc).isocalendar()
    key = f"weekly:{year}-W{week:02d}"
    outbox = Outbox(Path(state_dir) / "weekly.sqlite")
    try:
        if outbox.enqueue(key, body) and sender is not None:
            outbox.deliver(key, sender)
    except DeliveryError:
        return {"status": "delivery_unconfirmed", "week": key}
    return {"status": "ok", "week": key, "accounts": len(summaries)}


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(prog="crypto-weekly-report")
    p.add_argument("--state", required=True)
    p.add_argument("--account", action="append", default=[], help="name=/abs/path")
    p.add_argument("--init", action="store_true")
    a = p.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    if a.init:
        Outbox(Path(a.state) / "weekly.sqlite", create=True)
        print(json.dumps({"initialized": True}))
        return 0
    accounts = []
    for item in a.account:
        name, _, path = item.partition("=")
        if not name or set(name) - NAME_CHARS or not path.startswith("/"):
            print("account must be name=/abs/path (name: a-z0-9_)", file=sys.stderr)
            return 2
        accounts.append((name, path))
    sender = None
    if environ.get("CRYPTO_REPORTING_ENABLED") == "true":
        sender = Telegram(environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID"))
    print(json.dumps(run(accounts, a.state, now_ms=int(time.time() * 1000), sender=sender)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
