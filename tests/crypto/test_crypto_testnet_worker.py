from decimal import Decimal as D
import json

import pytest

from astral_stock_agent.crypto.binance_signed import OrderAPIError
from astral_stock_agent.crypto.store import PaperStore
from astral_stock_agent.crypto.testnet_worker import TestnetWorker, derive_portfolio
from astral_stock_agent.crypto.worker import ConfigError, PaperWorker, initialize

from test_crypto_worker import CONFIG, DAY, T0, FakeClient, Sender

TN_CONFIG = {**CONFIG, "mode": "testnet", "account_id": "testnet-binance-spot-test",
             "initial_cash": "1000"}


class FakeSigned:
    """Testnet exchange: fills market orders at the fake book; 0.1% fee in base on buys."""

    def __init__(self, market):
        self.market = market
        self.orders = {}
        self.bal = {"USDT": D(10000), "BTC": D(1), "ETH": D(1)}
        self.fail_next = None
        self.place_anyway = False
        self.sent = 0

    def account(self):
        return {"balances": [{"asset": a, "free": str(v), "locked": "0"} for a, v in self.bal.items()]}

    def new_market_order(self, symbol, side, qty, client_id, *, sent_ms):
        self.sent += 1
        bid, ask = self.market.book_ticker(symbol)
        price = ask if side == "BUY" else bid
        q = D(qty)
        base = symbol[:-4]
        if side == "BUY":
            fee = (q * D("0.001")).quantize(D("0.00000001"))
            self.bal["USDT"] -= q * price
            self.bal[base] = self.bal.get(base, D(0)) + q - fee
            fills = [{"price": str(price), "qty": qty, "commission": str(fee), "commissionAsset": base}]
        else:
            fee = (q * price * D("0.001")).quantize(D("0.00000001"))
            self.bal[base] -= q
            self.bal["USDT"] += q * price - fee
            fills = [{"price": str(price), "qty": qty, "commission": str(fee), "commissionAsset": "USDT"}]
        order = {"symbol": symbol, "orderId": len(self.orders) + 1, "clientOrderId": client_id,
                 "status": "FILLED", "executedQty": qty, "cummulativeQuoteQty": str(q * price)}
        if self.fail_next:
            error, self.fail_next = self.fail_next, None
            if self.place_anyway:
                self.orders[client_id] = (order, fills)
            raise error
        self.orders[client_id] = (order, fills)
        return {**order, "fills": fills}

    def get_order(self, symbol, client_id):
        if client_id not in self.orders:
            raise OrderAPIError("not_found", -2013, 400)
        return self.orders[client_id][0]

    def my_trades(self, symbol, order_id):
        for order, fills in self.orders.values():
            if order["orderId"] == order_id:
                return [{"price": f["price"], "qty": f["qty"], "commission": f["commission"],
                         "commissionAsset": f["commissionAsset"]} for f in fills]
        return []


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "tn"
    r.mkdir(mode=0o700)
    initialize(r, TN_CONFIG, "testnet")
    return r


def make(root, now):
    clock = {"t": now}
    market = FakeClient(lambda: clock["t"])
    signed = FakeSigned(market)
    sender = Sender()
    w = TestnetWorker(root, TN_CONFIG, signed_client=signed, exec_market=market,
                      environment="testnet", client=market, clock_ms=lambda: clock["t"],
                      sender=sender)
    return w, signed, sender, clock


def test_modes_cannot_be_crossed(root, tmp_path):
    with pytest.raises(ConfigError):
        PaperWorker(root, TN_CONFIG)
    p = tmp_path / "p"
    p.mkdir(mode=0o700)
    initialize(p, CONFIG)
    with pytest.raises(ConfigError):
        TestnetWorker(p, CONFIG, signed_client=None, exec_market=None, environment="testnet")


def test_first_step_sends_real_testnet_orders_and_derives_portfolio(root):
    w, ex, sender, clock = make(root, T0 + 40 * DAY + 2 * 60_000)
    r = w.tick()
    assert r["status"] == "traded" and r["fills"] == 2 and ex.sent == 2
    head = PaperStore(root / "crypto_paper.sqlite").verify_chain()
    assert head["mode"] == "testnet" and head["unresolved_orders"] == 0
    assert all(f["client_id"].startswith("tn") and f["exchange_status"] == "FILLED"
               for f in head["fills"])
    pos = {s: D(p["qty"]) for s, p in head["portfolio"]["positions"].items()}
    bought = {f["symbol"]: D(f["qty"]) for f in head["fills"]}
    assert pos == {s: q - (q * D("0.001")).quantize(D("0.00000001")) for s, q in bought.items()}
    assert "TESTNET" in sender.sent[0] and "Testnet 가상 자금" in sender.sent[0]
    assert w.tick()["status"] == "idle" and ex.sent == 2  # same bar: nothing re-sent


def test_unknown_order_blocks_then_late_fill_is_counted_once(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, ex, sender, clock = make(root, now)
    ex.fail_next, ex.place_anyway = OrderAPIError("unknown"), True
    r = w.tick()
    assert r["status"] == "order_unresolved" and ex.sent == 1  # stopped after the ambiguous one
    assert any("불명확" in m for m in sender.sent)
    clock["t"] = now + DAY
    w.tick()  # reconcile finds the order filled; trading resumes
    head = PaperStore(root / "crypto_paper.sqlite").verify_chain()
    assert head["unresolved_orders"] == 0
    held = [s for s, p in head["portfolio"]["positions"].items() if D(p["qty"]) > 0]
    assert len(held) == 2 and ex.sent == 2  # the late-filled order is not bought twice


def test_unresolved_order_not_found_blocks_until_window_passes(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, ex, sender, clock = make(root, now)
    ex.fail_next = OrderAPIError("unknown")  # never placed
    assert w.tick()["status"] == "order_unresolved"
    clock["t"] = now + DAY
    assert w.tick()["status"] in ("traded", "no_trade")
    assert w.ledger.all_orders()[0]["state"] == "not_placed"


def test_balance_mismatch_halts_and_alerts(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, ex, sender, clock = make(root, now)
    w.tick()
    ex.bal = {"USDT": D(10000)}  # monthly testnet reset wiped coins
    clock["t"] = now + DAY
    assert w.tick()["status"] == "halted"
    assert any(m.startswith("[경고") and "TESTNET" in m for m in sender.sent)


def test_kill_switch_sends_no_orders(root):
    (root / "KILL").write_text("")
    w, ex, sender, clock = make(root, T0 + 40 * DAY + 2 * 60_000)
    assert w.tick()["status"] == "risk_halt" and ex.sent == 0


def test_derive_portfolio_fee_math():
    rows = [
        {"client_id": "a", "symbol": "BTCUSDT", "side": "BUY", "state": "filled",
         "executed_qty": "0.01", "cum_quote": "500",
         "fills": json.dumps([{"commission": "0.00001", "commission_asset": "BTC"}])},
        {"client_id": "b", "symbol": "BTCUSDT", "side": "SELL", "state": "filled",
         "executed_qty": "0.00999", "cum_quote": "599.4",
         "fills": json.dumps([{"commission": "0.5994", "commission_asset": "USDT"}])},
        {"client_id": "c", "symbol": "BTCUSDT", "side": "BUY", "state": "unknown",
         "executed_qty": "0", "cum_quote": "0", "fills": "[]"},
    ]
    pf, realized = derive_portfolio(rows, "1000")
    assert pf.position("BTCUSDT").qty == 0
    assert realized["b"] == D("599.4") - D("0.5994") - D(500)
    assert pf.cash == D(1000) - D(500) + D("599.4") - D("0.5994")
    with pytest.raises(ValueError):
        derive_portfolio([{**rows[1], "client_id": "x"}], "1000")


def test_main_requires_matching_testnet_flag(root, tmp_path):
    from astral_stock_agent.crypto.worker import main
    env = {"CRYPTO_TESTNET_STORAGE_ROOT": str(root), "CRYPTO_TESTNET_CONFIG_JSON": json.dumps(TN_CONFIG),
           "CRYPTO_STORAGE_ROOT": str(root), "CRYPTO_CONFIG_JSON": json.dumps(TN_CONFIG)}
    assert main(["once"], env) == 2                     # testnet config without --testnet
    assert main(["once", "--testnet"], env) == 0        # disabled flag: no network
    paper = {**env, "CRYPTO_TESTNET_CONFIG_JSON": json.dumps(CONFIG)}
    assert main(["once", "--testnet"], paper) == 2      # paper config with --testnet


def test_shipped_testnet_unit_and_config():
    from pathlib import Path
    from astral_stock_agent.crypto.worker import validate_config
    repo = Path(__file__).resolve().parents[2]
    cfg = json.loads((repo / "examples" / "crypto-testnet-config.json").read_text())
    assert validate_config(cfg)["mode"] == "testnet" and cfg["account_id"].startswith("testnet-")
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-testnet.service").read_text()
    assert "worker run --testnet" in unit and "/var/lib/astral-crypto-tn" in unit
    assert "/var/lib/astral-crypto," not in unit and "--memory=256m" in unit
    assert "StartLimitIntervalSec" in unit.split("[Service]")[0]
