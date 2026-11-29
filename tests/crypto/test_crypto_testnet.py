from decimal import Decimal as D
import hashlib
import hmac
import io
import json
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl

import pytest

from astral_stock_agent.crypto.binance_signed import OrderAPIError, SignedClient
from astral_stock_agent.crypto.testnet_orders import (
    NOT_PLACED_AFTER_MS, Blocked, LedgerError, OrderLedger, TestnetExecutor, balances)
from astral_stock_agent.crypto import testnet_cli

KEY, SECRET = "k" * 64, "s" * 64
HOST = "https://testnet.binance.vision"


class _Resp(io.BytesIO):
    headers = {}


class Opener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return _Resp(json.dumps(item).encode())


def http_error(status, code):
    return HTTPError("https://x", status, "m", {}, io.BytesIO(json.dumps({"code": code}).encode()))


def test_signed_request_is_hmac_of_payload_with_key_header():
    opener = Opener([{"ok": 1}])
    c = SignedClient(HOST, KEY, SECRET, opener=opener, clock_ms=lambda: 1000)
    c.new_market_order("BTCUSDT", "BUY", "0.001", "cid-1", sent_ms=1234)
    req = opener.requests[0]
    assert req.get_method() == "POST" and req.full_url == HOST + "/api/v3/order"
    assert req.get_header("X-mbx-apikey") == KEY
    payload, signature = req.data.decode().rsplit("&signature=", 1)
    assert hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest() == signature
    params = dict(parse_qsl(payload))
    assert params["timestamp"] == "1234" and params["recvWindow"] == "5000"
    assert params["newClientOrderId"] == "cid-1" and params["type"] == "MARKET"


def test_only_testnet_host_and_sane_keys_allowed():
    for host in ("https://api.binance.com", "https://data-api.binance.vision",
                 "http://testnet.binance.vision"):
        with pytest.raises(ValueError):
            SignedClient(host, KEY, SECRET)
    with pytest.raises(ValueError):
        SignedClient(HOST, "", SECRET)


@pytest.mark.parametrize("error,kind", [
    (http_error(400, -1013), "rejected"), (http_error(400, -2010), "rejected"),
    (http_error(400, -2013), "not_found"), (http_error(401, -2015), "auth"),
    (http_error(400, -1022), "auth"), (http_error(429, -1003), "rate_limited"),
    (http_error(418, -1003), "rate_limited"), (http_error(503, None), "unknown"),
    (http_error(408, -1007), "unknown"), (URLError("t"), "unknown"), (TimeoutError(), "unknown")])
def test_error_classification_never_leaks(error, kind):
    c = SignedClient(HOST, KEY, SECRET, opener=Opener([error]))
    with pytest.raises(OrderAPIError) as e:
        c.get_order("BTCUSDT", "x")
    assert e.value.kind == kind and KEY not in str(e.value) and SECRET not in str(e.value)


class FakeExchange:
    def __init__(self):
        self.orders = {}
        self.next_new = None   # exception to raise on next new order
        self.place_anyway = False
        self.query_error = None
        self.trades_calls = 0

    def new_market_order(self, symbol, side, qty, client_id, *, sent_ms):
        if self.next_new is not None:
            error, self.next_new = self.next_new, None
            if self.place_anyway:
                self.orders[client_id] = self._order(symbol, side, qty, client_id)
            raise error
        order = self._order(symbol, side, qty, client_id)
        self.orders[client_id] = order
        return {**order, "fills": [{"price": "100", "qty": qty, "commission": "0.0001",
                                    "commissionAsset": "BTC"}]}

    def _order(self, symbol, side, qty, cid):
        return {"symbol": symbol, "orderId": len(self.orders) + 1, "clientOrderId": cid,
                "status": "FILLED", "executedQty": qty,
                "cummulativeQuoteQty": str(D(qty) * 100)}

    def get_order(self, symbol, cid):
        if self.query_error:
            raise self.query_error
        if cid not in self.orders:
            raise OrderAPIError("not_found", -2013, 400)
        return self.orders[cid]

    def my_trades(self, symbol, order_id):
        self.trades_calls += 1
        return [{"price": "100", "qty": "0.1", "commission": "0.0001", "commissionAsset": "BTC"}]


@pytest.fixture
def setup(tmp_path):
    d = tmp_path / "t"
    d.mkdir(mode=0o700)
    clock = {"t": 10_000_000}
    ledger = OrderLedger(d / "o.sqlite", create=True)
    ex = FakeExchange()
    return TestnetExecutor(ex, ledger, clock_ms=lambda: clock["t"]), ex, clock, d


def test_filled_market_order_records_fills(setup):
    executor, ex, clock, _ = setup
    assert executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1") == "filled"
    row = executor.ledger.get("c-1")
    assert row["state"] == "filled" and row["executed_qty"] == "0.1"
    assert json.loads(row["fills"])[0]["commission_asset"] == "BTC"
    with pytest.raises(LedgerError):  # same client id never sent twice
        executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1")
    assert list(ex.orders) == ["c-1"]


def test_unknown_outcome_blocks_until_query_confirms(setup):
    executor, ex, clock, _ = setup
    ex.next_new, ex.place_anyway = OrderAPIError("unknown"), True  # timeout but executed
    assert executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1") == "unknown"
    ex.query_error = OrderAPIError("unknown")
    with pytest.raises(Blocked):
        executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-2")
    assert "c-2" not in ex.orders
    ex.query_error = None
    assert executor.reconcile() == []
    row = executor.ledger.get("c-1")
    assert row["state"] == "filled" and ex.trades_calls == 1 and json.loads(row["fills"])
    assert executor.submit_market("BTCUSDT", "SELL", D("0.1"), "c-2") == "filled"


def test_not_found_becomes_not_placed_only_after_window(setup):
    executor, ex, clock, _ = setup
    ex.next_new = OrderAPIError("unknown")  # never reached the exchange
    executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1")
    clock["t"] += 10_000
    assert len(executor.reconcile()) == 1  # still too early to conclude
    clock["t"] += NOT_PLACED_AFTER_MS
    assert executor.reconcile() == []
    assert executor.ledger.get("c-1")["state"] == "not_placed"


def test_rate_limit_after_send_is_treated_as_unknown(setup):
    executor, ex, clock, _ = setup
    ex.next_new = OrderAPIError("rate_limited", -1003, 429)
    assert executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1") == "unknown"


def test_definite_rejection_does_not_block(setup):
    executor, ex, clock, _ = setup
    ex.next_new = OrderAPIError("rejected", -2010, 400)
    assert executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1") == "rejected"
    assert executor.ledger.unresolved() == []
    assert executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-2") == "filled"


def test_terminal_state_immutable_and_restart_sees_unresolved(setup):
    executor, ex, clock, d = setup
    executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-1")
    with pytest.raises(LedgerError):
        executor.ledger.update("c-1", 1, state="unknown")
    ex.next_new = OrderAPIError("unknown")
    executor.submit_market("BTCUSDT", "BUY", D("0.1"), "c-2")
    reopened = OrderLedger(d / "o.sqlite")  # new process
    assert [r["client_id"] for r in reopened.unresolved()] == ["c-2"]
    with pytest.raises(LedgerError):
        OrderLedger(d / "o.sqlite", create=True)
    with pytest.raises(LedgerError):
        executor.ledger.record_intent("bad id!", "BTCUSDT", "BUY", 1, 1)


def test_balances_and_cli_guards(tmp_path):
    assert balances({"balances": [{"asset": "BTC", "free": "1", "locked": "0.5"}]}) == {"BTC": D("1.5")}
    assert testnet_cli.main(["smoke"], {"GITHUB_ACTIONS": "true"}) == 2
    d = tmp_path / "r"
    d.mkdir(mode=0o700)
    env = {"CRYPTO_TESTNET_ROOT": str(d)}
    assert testnet_cli.main(["smoke"], env) == 2  # needs --confirm-testnet
    with pytest.raises(ValueError):
        testnet_cli.smoke(env, "BTCUSDT", "1000")


def test_demo_host_allowed_and_ledger_bound_to_one_environment(tmp_path):
    SignedClient("https://demo-api.binance.com", KEY, SECRET)
    d = tmp_path / "b"
    d.mkdir(mode=0o700)
    OrderLedger(d / "o.sqlite", create=True).bind_environment("demo")
    assert OrderLedger(d / "o.sqlite").bind_environment("demo")
    with pytest.raises(LedgerError):
        OrderLedger(d / "o.sqlite").bind_environment("testnet")
    env = {"CRYPTO_TESTNET_ROOT": str(d), "BINANCE_TEST_ENV": "live"}
    with pytest.raises(ValueError):
        testnet_cli._client(env)
    assert testnet_cli._client({**env, "BINANCE_TEST_ENV": "demo", "BINANCE_TESTNET_API_KEY": KEY,
                                "BINANCE_TESTNET_API_SECRET": SECRET}).base_url == \
        "https://demo-api.binance.com"


class LimitExchange(FakeExchange):
    def __init__(self):
        super().__init__()
        self.cancel_error = None
        self.fill_before_cancel = False
        self.usdt = {"free": D(10000), "locked": D(0)}

    def new_limit_order(self, symbol, side, qty, price, client_id, tif, *, sent_ms):
        order = {"symbol": symbol, "orderId": len(self.orders) + 1, "clientOrderId": client_id,
                 "status": "NEW", "executedQty": "0", "cummulativeQuoteQty": "0", "fills": []}
        self.orders[client_id] = order
        self.usdt["free"] -= D(qty) * D(price)
        self.usdt["locked"] += D(qty) * D(price)
        return order

    def open_orders(self, symbol):
        return [o for o in self.orders.values() if o["status"] == "NEW"]

    def account(self):
        return {"balances": [{"asset": "USDT", "free": str(self.usdt["free"]),
                              "locked": str(self.usdt["locked"])}]}

    def cancel_order(self, symbol, client_id):
        order = self.orders[client_id]
        if self.fill_before_cancel:
            order.update(status="FILLED", executedQty="0.1", cummulativeQuoteQty="10")
            raise OrderAPIError("rejected", -2011, 400)
        if self.cancel_error:
            raise self.cancel_error
        order["status"] = "CANCELED"
        self.usdt["free"] += self.usdt["locked"]
        self.usdt["locked"] = D(0)
        return {**order, "clientOrderId": "cancel-req-id", "origClientOrderId": client_id}


@pytest.fixture
def limit_setup(tmp_path):
    d = tmp_path / "l"
    d.mkdir(mode=0o700)
    clock = {"t": 10_000_000}
    ex = LimitExchange()
    return TestnetExecutor(ex, OrderLedger(d / "o.sqlite", create=True),
                           clock_ms=lambda: clock["t"]), ex, d


def test_resting_limit_blocks_until_cancelled(limit_setup):
    executor, ex, _ = limit_setup
    assert executor.submit_limit("BTCUSDT", "BUY", D("0.001"), D("50000"), "l-1") == "open"
    with pytest.raises(Blocked):
        executor.submit_market("BTCUSDT", "BUY", D("0.1"), "m-1")
    # cancel response carries the cancel's own id in clientOrderId
    assert executor.cancel("BTCUSDT", "l-1") == "canceled"
    assert executor.ledger.get("l-1")["executed_qty"] == "0"
    assert executor.submit_market("BTCUSDT", "BUY", D("0.1"), "m-1") == "filled"
    with pytest.raises(ValueError):
        executor.submit_limit("BTCUSDT", "BUY", D("0.001"), D("1"), "l-2", "DAY")


def test_cancel_refused_because_already_filled_is_resolved_by_query(limit_setup):
    executor, ex, _ = limit_setup
    executor.submit_limit("BTCUSDT", "BUY", D("0.1"), D("100"), "l-1")
    ex.fill_before_cancel = True
    assert executor.cancel("BTCUSDT", "l-1") == "filled"
    assert ex.trades_calls == 1  # fees fetched for the late fill


def test_ambiguous_cancel_keeps_order_unresolved(limit_setup):
    executor, ex, _ = limit_setup
    executor.submit_limit("BTCUSDT", "BUY", D("0.001"), D("50000"), "l-1")
    ex.cancel_error = OrderAPIError("unknown")
    assert executor.cancel("BTCUSDT", "l-1") == "open"  # still NEW on the exchange
    assert [r["client_id"] for r in executor.ledger.unresolved()] == ["l-1"]


def test_limit_smoke_reports_lock_and_release(tmp_path):
    from astral_stock_agent.crypto.binance_data import SymbolRules
    d = tmp_path / "s"
    d.mkdir(mode=0o700)
    env = {"CRYPTO_TESTNET_ROOT": str(d)}
    OrderLedger(d / "testnet_orders.sqlite", create=True)

    class Public:
        def symbol_rules(self, s):
            return SymbolRules(s, "BTC", "USDT", "TRADING", True, D("0.01"), D("0.00001"),
                               D("0.00001"), D(9000), D(5))

        def book_ticker(self, s):
            return D("60000"), D("60000.01")

    out = testnet_cli.limit_smoke(env, "BTCUSDT", "20", client=LimitExchange(), public=Public(),
                                  clock=lambda: 10_000_000)
    assert out["limit_price"] == "54000" and out["placed"]["state"] == "open"
    assert out["listed_in_open_orders"] is True and D(out["usdt_locked_while_open"]) > 0
    assert out["after_cancel"]["state"] == "canceled"
    assert D(out["usdt_total_change"]) == 0 and D(out["usdt_locked_change"]) == 0
    assert out["unresolved_orders"] == 0
