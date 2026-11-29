"""Private SQLite ledger for the Binance spot Paper account.

One database per account scope; one transaction per bar step, so a step's
snapshot, fills and risk state are committed together or not at all. Steps are
keyed by the bar open time, which makes a repeated tick idempotent. Snapshots
are hash-chained so silent edits or truncation are detected on load.

Creation is an explicit operator action (``create=True``); a worker never
creates or resets storage. Separate from the US-stock /var/lib/astral stores.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE steps (
  step_ms INTEGER PRIMARY KEY, status TEXT NOT NULL CHECK(status IN
    ('traded','no_trade','skipped_late','risk_halt','order_unresolved')),
  recorded_ms INTEGER NOT NULL, record TEXT NOT NULL,
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL UNIQUE);
CREATE TABLE fills (step_ms INTEGER NOT NULL, seq INTEGER NOT NULL, fill TEXT NOT NULL,
  PRIMARY KEY (step_ms, seq));
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
  level TEXT NOT NULL, code TEXT NOT NULL, detail TEXT NOT NULL);
"""
GENESIS = "0" * 64


class StoreError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def config_hash(config):
    return hashlib.sha256(canonical(config).encode()).hexdigest()


def _check_private_dir(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise StoreError("private 0700 storage directory required")


class PaperStore:
    def __init__(self, path, *, config=None, create=False):
        self.path = Path(path).absolute()
        try:
            _check_private_dir(self.path.parent)
        except OSError:
            raise StoreError("storage directory missing") from None
        if create:
            if config is None:
                raise StoreError("config required to create a store")
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                raise StoreError("store already exists; never re-initialize") from None
            os.close(fd)
            with self._connect() as db:
                db.executescript(SCHEMA)
                db.executemany("INSERT INTO meta VALUES (?, ?)", [
                    ("config_hash", config_hash(config)), ("config", canonical(config)),
                    ("drawdown_latched", "false")])
        else:
            if not self.path.exists():
                raise StoreError("store missing; run explicit init first")
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1):
            raise StoreError("private 0600 store file required")
        if config is not None and self.meta("config_hash") != config_hash(config):
            raise StoreError("config differs from the store's pinned config; use a new account scope")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10,
                             isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    def meta(self, key):
        with self._connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def config(self):
        return json.loads(self.meta("config"))

    def verify_chain(self):
        """Recompute the whole chain; returns the head record (or None)."""
        prev, last = GENESIS, None
        with self._connect() as db:
            for step, status, record, prev_hash, digest in db.execute(
                    "SELECT step_ms, status, record, prev_hash, hash FROM steps ORDER BY step_ms"):
                expected = hashlib.sha256((prev + record).encode()).hexdigest()
                if prev_hash != prev or digest != expected:
                    raise StoreError("ledger hash chain broken; operator reconciliation required")
                data = json.loads(record)
                if data["step_ms"] != step or data["status"] != status:
                    raise StoreError("ledger record mismatch")
                n = db.execute("SELECT COUNT(*) FROM fills WHERE step_ms=?", (step,)).fetchone()[0]
                if n != len(data["fills"]):
                    raise StoreError("fills table does not match step record")
                prev, last = digest, data
        return last

    def has_step(self, step_ms):
        with self._connect() as db:
            return db.execute("SELECT 1 FROM steps WHERE step_ms=?", (step_ms,)).fetchone() is not None

    def steps_since(self, start_ms):
        with self._connect() as db:
            rows = db.execute("SELECT record FROM steps WHERE step_ms>=? ORDER BY step_ms",
                              (start_ms,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def commit_step(self, record, *, now_ms, meta_updates=()):
        """Atomically append a step. Returns False if it already exists unchanged."""
        body = canonical(record)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute("SELECT record FROM steps WHERE step_ms=?",
                                      (record["step_ms"],)).fetchone()
                if existing:
                    db.execute("ROLLBACK")
                    if existing[0] != body:
                        raise StoreError("step already recorded with different content")
                    return False
                head = db.execute("SELECT step_ms, hash FROM steps ORDER BY step_ms DESC LIMIT 1"
                                  ).fetchone()
                if head and head[0] >= record["step_ms"]:
                    raise StoreError("steps must be appended in time order")
                prev = head[1] if head else GENESIS
                digest = hashlib.sha256((prev + body).encode()).hexdigest()
                db.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)",
                           (record["step_ms"], record["status"], now_ms, body, prev, digest))
                db.executemany("INSERT INTO fills VALUES (?, ?, ?)",
                               [(record["step_ms"], i, canonical(f))
                                for i, f in enumerate(record["fills"])])
                for key, value in meta_updates:
                    db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                               "value=excluded.value", (key, value))
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        return True

    def set_meta(self, key, value):
        with self._connect() as db:
            db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                       "value=excluded.value", (key, value))

    def log_event(self, ts_ms, level, code, detail=""):
        with self._connect() as db:
            db.execute("INSERT INTO events (ts_ms, level, code, detail) VALUES (?, ?, ?, ?)",
                       (ts_ms, level, code, detail[:500]))
