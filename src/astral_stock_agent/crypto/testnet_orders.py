"""Durable order ledger + executor for the Binance spot TESTNET.

Write-ahead rule: an order's intent (client id, symbol, side, qty and the exact
request timestamp) is committed BEFORE the request is sent. Any ambiguous
outcome becomes ``unknown`` and blocks every new order until reconciled by
querying the exchange. Binance does not reject a reused newClientOrderId once
the earlier order is filled, so duplicate prevention lives here (PRIMARY KEY).

An order that the exchange reports as not existing is only concluded
``not_placed`` after ``NOT_PLACED_AFTER_MS`` has passed since its request
timestamp — far beyond the 5 s recvWindow after which Binance refuses it.
"""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from .binance_data import plain
from .binance_signed import OrderAPIError

NOT_PLACED_AFTER_MS = 120_000
OPEN, TERMINAL = ("intent", "open", "unknown"), ("filled", "canceled", "rejected", "expired",
                                                 "not_placed")
STATUS_MAP = {"NEW": "open", "PENDING_NEW": "open", "PARTIALLY_FILLED": "open",
              "PENDING_CANCEL": "open", "FILLED": "filled", "CANCELED": "canceled",
              "REJECTED": "rejected", "EXPIRED": "expired", "EXPIRED_IN_MATCH": "expired"}
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,36}")
SCHEMA = """
CREATE TABLE orders (client_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL
  CHECK(side IN ('BUY','SELL')), qty TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
  ('intent','open','unknown','filled','canceled','rejected','expired','not_placed')),
  sent_ms INTEGER NOT NULL, exchange_order_id INTEGER, exchange_status TEXT,
  executed_qty TEXT NOT NULL DEFAULT '0', cum_quote TEXT NOT NULL DEFAULT '0',
  fills TEXT NOT NULL DEFAULT '[]', error TEXT, updated_ms INTEGER NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,
  ts_ms INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
"""


class Blocked(RuntimeError):
    """New orders refused until unresolved orders are reconciled."""


class LedgerError(RuntimeError):
    pass


class OrderLedger:
    def __init__(self, path, *, create=False):
        self.path = Path(path).absolute()
        info = self.path.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise LedgerError("private 0700 directory required")
        if create:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                raise LedgerError("order ledger exists; never re-initialize") from None
            os.close(fd)
            with self._db() as db:
                db.executescript(SCHEMA)
        elif not self.path.exists():
            raise LedgerError("order ledger missing; run explicit init")
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise LedgerError("private 0600 ledger file required")

    def bind_environment(self, environment):
        """Pin this ledger to one exchange environment. Querying orders of one
        environment on another would wrongly conclude 'not placed'."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO meta VALUES ('environment', ?)", (environment,))
            bound = db.execute("SELECT value FROM meta WHERE key='environment'").fetchone()[0]
            db.execute("COMMIT")
        if bound != environment:
            raise LedgerError(f"ledger is bound to {bound}; use a separate ledger for {environment}")
        return self

    def _db(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10,
                             isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        return _Closing(db)

    def _event(self, db, client_id, ts, kind, detail=""):
        db.execute("INSERT INTO events (client_id, ts_ms, kind, detail) VALUES (?,?,?,?)",
                   (client_id, ts, kind, str(detail)[:400]))

    def unresolved(self):
        with self._db() as db:
            rows = db.execute("SELECT client_id, symbol, state, sent_ms FROM orders WHERE state IN "
                              "('intent','open','unknown') ORDER BY sent_ms").fetchall()
        return [dict(client_id=r[0], symbol=r[1], state=r[2], sent_ms=r[3]) for r in rows]

    def all_orders(self):
        with self._db() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM orders ORDER BY sent_ms, client_id").fetchall()
        return [dict(r) for r in rows]

    def count_prefix(self, prefix):
        with self._db() as db:
            return db.execute("SELECT COUNT(*) FROM orders WHERE substr(client_id, 1, ?) = ?",
                              (len(prefix), prefix)).fetchone()[0]

    def get(self, client_id):
        with self._db() as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
        return dict(row) if row else None

    def record_intent(self, client_id, symbol, side, qty, sent_ms):
        if not CLIENT_ID.fullmatch(client_id):
            raise LedgerError("invalid client order id")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("SELECT 1 FROM orders WHERE state IN ('intent','open','unknown')"
                              ).fetchone():
                    raise Blocked("unresolved order exists")
                db.execute("INSERT INTO orders (client_id, symbol, side, qty, state, sent_ms, "
                           "updated_ms) VALUES (?,?,?,?,?,?,?)",
                           (client_id, symbol, side, plain(qty), "intent", sent_ms, sent_ms))
                self._event(db, client_id, sent_ms, "intent", f"{side} {qty}")
                db.execute("COMMIT")
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK")
                raise LedgerError("client order id already used; duplicate refused") from None
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def update(self, client_id, now, *, state, order=None, fills=None, error=None):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM orders WHERE client_id=?", (client_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LedgerError("unknown client order id")
            if row[0] in TERMINAL and state != row[0]:
                db.execute("ROLLBACK")
                raise LedgerError("terminal order state cannot change")
            fields = {"state": state, "updated_ms": now}
            if order is not None:
                fields.update(exchange_order_id=order.get("orderId"),
                              exchange_status=order.get("status"),
                              executed_qty=str(order.get("executedQty", "0")),
                              cum_quote=str(order.get("cummulativeQuoteQty", "0")))
            if fills is not None:
                fields["fills"] = json.dumps(fills, sort_keys=True)
            if error is not None:
                fields["error"] = str(error)[:200]
            db.execute("UPDATE orders SET " + ", ".join(f"{k}=?" for k in fields)
                       + " WHERE client_id=?", (*fields.values(), client_id))
            self._event(db, client_id, now, state, error or (order or {}).get("status", ""))
            db.execute("COMMIT")


class _Closing:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *exc):
        self.db.close()


def _fills_from(order):
    return [{"price": f["price"], "qty": f["qty"], "commission": f["commission"],
             "commission_asset": f["commissionAsset"]} for f in order.get("fills", [])]


class TestnetExecutor:
    __test__ = False  # not a pytest class
    def __init__(self, client, ledger, *, clock_ms):
        self.client, self.ledger, self.clock_ms = client, ledger, clock_ms

    def _apply(self, client_id, order, id_field="clientOrderId"):
        # A cancel response carries the cancel request's id in clientOrderId and
        # the original order's id in origClientOrderId (official docs).
        if order.get(id_field) not in (None, client_id):
            raise LedgerError("exchange returned a different client order id")
        state = STATUS_MAP.get(order.get("status"))
        if state is None:
            raise LedgerError("unrecognized exchange order status")
        fills = _fills_from(order) or None
        if state in ("filled", "canceled", "expired") and fills is None \
                and Decimal(str(order.get("executedQty", "0"))) > 0:
            trades = self.client.my_trades(order["symbol"], order["orderId"])
            fills = [{"price": t["price"], "qty": t["qty"], "commission": t["commission"],
                      "commission_asset": t["commissionAsset"]} for t in trades]
        self.ledger.update(client_id, self.clock_ms(), state=state, order=order, fills=fills)
        return state

    def reconcile(self):
        """Query every unresolved order. Returns the ones still unresolved."""
        for row in self.ledger.unresolved():
            try:
                order = self.client.get_order(row["symbol"], row["client_id"])
            except OrderAPIError as error:
                if error.kind == "not_found":
                    if self.clock_ms() - row["sent_ms"] > NOT_PLACED_AFTER_MS:
                        self.ledger.update(row["client_id"], self.clock_ms(), state="not_placed",
                                           error="exchange reports no such order after recvWindow")
                    continue
                continue  # unknown/rate limit/auth: stay unresolved, never guess
            self._apply(row["client_id"], order)
        return self.ledger.unresolved()

    def submit_market(self, symbol, side, qty, client_id):
        """One MARKET order with write-ahead intent. Returns the final state
        ('filled', 'expired', 'rejected', 'open' or 'unknown')."""
        return self._submit(symbol, side, qty, client_id, lambda sent_ms: self.client.new_market_order(
            symbol, side, plain(qty), client_id, sent_ms=sent_ms))

    def submit_limit(self, symbol, side, qty, price, client_id, time_in_force="GTC"):
        """One LIMIT order (GTC/IOC/FOK) with write-ahead intent. A resting
        order stays 'open' and — like any unresolved order — blocks new ones."""
        if time_in_force not in ("GTC", "IOC", "FOK"):
            raise ValueError("timeInForce must be GTC, IOC or FOK")
        return self._submit(symbol, side, qty, client_id, lambda sent_ms: self.client.new_limit_order(
            symbol, side, plain(qty), plain(price), client_id, time_in_force, sent_ms=sent_ms))

    def cancel(self, symbol, client_id):
        """Cancel an open order. Never assumes the outcome: a refused or
        ambiguous cancel is followed by a status query (the order may have
        filled meanwhile). Returns the ledger state afterwards."""
        row = self.ledger.get(client_id)
        if row is None or row["symbol"] != symbol:
            raise LedgerError("unknown client order id")
        if row["state"] != "open":
            return row["state"]
        try:
            order = self.client.cancel_order(symbol, client_id)
            self._apply(client_id, order, id_field="origClientOrderId")
        except (OrderAPIError, LedgerError, KeyError):
            self.reconcile()
        return self.ledger.get(client_id)["state"]

    def _submit(self, symbol, side, qty, client_id, send):
        if self.reconcile():
            raise Blocked("unresolved orders; new orders blocked until reconciled")
        sent_ms = self.clock_ms()
        self.ledger.record_intent(client_id, symbol, side, qty, sent_ms)
        try:
            order = send(sent_ms)
        except OrderAPIError as error:
            if error.kind in ("rejected", "auth"):
                self.ledger.update(client_id, self.clock_ms(), state="rejected",
                                   error=f"{error.kind} code {error.code}")
                return "rejected"
            # rate_limited after send, unknown, anything else: status unknown
            self.ledger.update(client_id, self.clock_ms(), state="unknown", error=error.kind)
            return "unknown"
        try:
            return self._apply(client_id, order)
        except (LedgerError, KeyError, OrderAPIError, ArithmeticError):
            self.ledger.update(client_id, self.clock_ms(), state="unknown",
                               error="response could not be applied")
            return "unknown"


def balance_detail(account, asset):
    for row in account.get("balances", []):
        if row["asset"] == asset:
            return Decimal(row["free"]), Decimal(row["locked"])
    return Decimal(0), Decimal(0)


def balances(account):
    out = {}
    for row in account.get("balances", []):
        out[row["asset"]] = Decimal(row["free"]) + Decimal(row["locked"])
    return out
