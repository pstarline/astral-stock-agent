"""Daily consistent backup of operational stores (read-only sources).

    python -m astral_stock_agent.crypto.backup --dest DIR --target paper=/var/lib/astral-crypto ... [--init]
    python -m astral_stock_agent.crypto.backup --dest DIR --verify latest

* SQLite files (detected by header) are copied with SQLite's online backup
  API, so a copy is consistent even while a worker writes; other regular files
  are copied byte for byte. Symlinks, sockets and *.tmp files are skipped.
* A day's backup is built in a hidden temp directory and published by one
  rename, with ``manifest.json`` (sha256 + size per file). Crypto ledgers in
  the copy are re-verified (hash chain) before publishing.
* The newest ``KEEP_DAYS`` published days are kept; older ones are removed.
* Failures queue one Telegram alert per day. Nothing is ever restored
  automatically: restore is a documented, manual operator step.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import time

from ..delivery import DeliveryError, Outbox, Telegram
from .report import kst
from .store import PaperStore

KEEP_DAYS = 14
SQLITE_HEADER = b"SQLite format 3\x00"
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_sqlite(path):
    with open(path, "rb") as f:
        return f.read(16) == SQLITE_HEADER


def _copy_sqlite(src, dst):
    source = sqlite3.connect(Path(src).as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            target.close()
    finally:
        source.close()


def _copy_tree(name, root, out_dir):
    entries = []
    root = Path(root)
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            (out_dir / name / rel).mkdir(mode=0o700, parents=True, exist_ok=True)
            continue
        if not stat.S_ISREG(info.st_mode) or path.name.endswith((".tmp", "-journal", "-wal", "-shm")):
            continue
        dst = out_dir / name / rel
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _is_sqlite(path):
            _copy_sqlite(path, dst)
            kind = "sqlite"
        else:
            shutil.copyfile(path, dst)
            os.chmod(dst, 0o600)
            kind = "file"
        entries.append({"path": f"{name}/{rel}", "kind": kind, "bytes": dst.stat().st_size,
                        "sha256": _sha256(dst)})
    return entries


def _verify_ledgers(day_dir):
    """Re-verify every crypto ledger copy; returns {path: last_step_ms or None}."""
    out = {}
    for path in sorted(day_dir.rglob("crypto_paper.sqlite")):
        head = PaperStore(path).verify_chain()
        out[str(path.relative_to(day_dir))] = head["step_ms"] if head else None
    return out


def make_backup(targets, dest, *, now_ms):
    dest = Path(dest)
    day = datetime.fromtimestamp(now_ms / 1000, timezone.utc).date().isoformat()
    final = dest / day
    if final.exists():
        return {"status": "exists", "day": day}
    tmp = dest / f".tmp-{day}-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(mode=0o700)
    try:
        files = []
        for name, root in targets:
            files += _copy_tree(name, root, tmp)
        ledgers = _verify_ledgers(tmp)
        manifest = {"schema": "backup-v1", "created_ms": now_ms, "day": day,
                    "targets": [n for n, _ in targets], "files": files, "ledgers": ledgers}
        mpath = tmp / "manifest.json"
        mpath.write_text(json.dumps(manifest, indent=1, sort_keys=True))
        os.chmod(mpath, 0o600)
        os.rename(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    removed = prune(dest)
    return {"status": "ok", "day": day, "files": len(files), "ledgers": len(ledgers),
            "removed": removed}


def prune(dest, keep=KEEP_DAYS):
    days = published_days(dest)
    removed = days[:-keep] if len(days) > keep else []
    for name in removed:
        shutil.rmtree(Path(dest) / name)
    return removed


def published_days(dest):
    return sorted(p.name for p in Path(dest).iterdir()
                  if p.is_dir() and not p.name.startswith(".") and len(p.name) == 10)


def verify(dest, day):
    """Re-check one published day ('latest' = newest). Folder names are UTC dates."""
    days = published_days(dest)
    if day == "latest":
        if not days:
            return {"day": day, "ok": False, "problems": ["no published backup"], "available": []}
        day = days[-1]
    day_dir = Path(dest) / day
    if not (day_dir / "manifest.json").is_file():
        return {"day": day, "ok": False, "problems": ["no published backup for this UTC date"],
                "available": days[-KEEP_DAYS:]}
    manifest = json.loads((day_dir / "manifest.json").read_text())
    problems = []
    for entry in manifest["files"]:
        path = day_dir / entry["path"]
        if not path.is_file():
            problems.append(f"missing {entry['path']}")
        elif _sha256(path) != entry["sha256"]:
            problems.append(f"hash mismatch {entry['path']}")
    try:
        ledgers = _verify_ledgers(day_dir)
    except Exception as error:  # report, never repair
        problems.append(f"ledger verification failed: {type(error).__name__}")
        ledgers = {}
    return {"day": day, "files": len(manifest["files"]), "ledgers": ledgers,
            "ok": not problems, "problems": problems}


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(prog="crypto-backup")
    p.add_argument("--dest", required=True)
    p.add_argument("--target", action="append", default=[], help="name=/abs/path")
    p.add_argument("--init", action="store_true")
    p.add_argument("--verify", metavar="YYYY-MM-DD|latest", help="UTC date folder or 'latest'")
    a = p.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    if a.init:
        Outbox(Path(a.dest) / "backup.sqlite", create=True)
        print(json.dumps({"initialized": True}))
        return 0
    if a.verify:
        result = verify(a.dest, a.verify)
        print(json.dumps(result, indent=1))
        return 0 if result["ok"] else 1
    targets = []
    for item in a.target:
        name, _, path = item.partition("=")
        if not name or set(name) - NAME_CHARS or not path.startswith("/"):
            print("target must be name=/abs/path (name: a-z0-9_)", file=sys.stderr)
            return 2
        targets.append((name, path))
    now = int(time.time() * 1000)
    try:
        result = make_backup(targets, a.dest, now_ms=now)
    except Exception as error:
        result = {"status": "failed", "error": type(error).__name__}
        if environ.get("CRYPTO_REPORTING_ENABLED") == "true":
            day = datetime.fromtimestamp(now / 1000, timezone.utc).date().isoformat()
            body = (f"[백업 경고] {kst(now)}\n일일 원장 백업이 실패했습니다 ({type(error).__name__}).\n"
                    "운영 원장은 수정하지 않았습니다. 서버 디스크·권한 확인이 필요합니다.")
            try:
                outbox = Outbox(Path(a.dest) / "backup.sqlite")
                if outbox.enqueue(f"backup:failed:{day}", body):
                    outbox.deliver(f"backup:failed:{day}",
                                   Telegram(environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID")))
            except DeliveryError:
                pass
        print(json.dumps(result))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
