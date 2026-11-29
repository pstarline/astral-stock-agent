from decimal import Decimal as D
import io
import json
from urllib.error import HTTPError, URLError

import pytest

from astral_stock_agent.crypto.binance_data import (
    Bar, BinanceDataError, PublicClient, SymbolRules, fetch_bars, parse_symbol_rules,
    validate_bars)
from astral_stock_agent.crypto.spot_paper import OrderIntent, Position, SpotPortfolio, plan_rebalance
from astral_stock_agent.crypto.strategies import decide, default_candidates, validate_spec
from astral_stock_agent.crypto.risk import RESEARCH_LIMITS, MarketCheck, RiskLimits, gate
from astral_stock_agent.crypto.backtest import CostModel, run_backtest

DAY = 86_400_000
T0 = 1_700_000_000_000 // DAY * DAY

RULES = SymbolRules("BTCUSDT", "BTC", "USDT", "TRADING", True, D("0.01"), D("0.00001"),
                    D("0.00001"), D("9000"), D("5"))


def bar(i, o, c, start=T0):
    t = start + i * DAY
    return Bar(t, t + DAY - 1, D(str(o)), D(str(max(o, c))), D(str(min(o, c))), D(str(c)),
               D(1), D(1), 1)


def series(closes):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(bar(i, prev, c))
        prev = c
    return out


# --- market data -----------------------------------------------------------

def test_validate_bars_detects_gap_truncation_and_bad_ohlc():
    good = series([100, 101, 102])
    assert validate_bars(good, "1d") == good
    with pytest.raises(BinanceDataError) as e:
        validate_bars([good[0], good[2]], "1d")
    assert e.value.code == "gap"
    truncated = Bar(T0, T0 + 1000, D(1), D(1), D(1), D(1), D(1), D(1), 1)
    with pytest.raises(BinanceDataError) as e:
        validate_bars([truncated], "1d")
    assert e.value.code == "validation"
    with pytest.raises(BinanceDataError):
        validate_bars([Bar(T0, T0 + DAY - 1, D(10), D(9), D(8), D(10), D(1), D(1), 1)], "1d")


def test_kline_parsing_rejects_bad_shapes():
    row = [T0, "1", "2", "0.5", "1.5", "10", T0 + DAY - 1, "15", 3, "0", "0", "0"]
    assert Bar.from_kline(row).close == D("1.5")
    for broken in ([T0], [str(T0)] + row[1:], row[:4] + ["nan?"] + row[5:]):
        with pytest.raises(BinanceDataError):
            Bar.from_kline(broken)


def test_fetch_bars_paginates_and_drops_open_bar(monkeypatch):
    import astral_stock_agent.crypto.binance_data as bd
    monkeypatch.setattr(bd, "KLINE_LIMIT", 2)
    bars = series([1, 2, 3, 4, 5])

    class Client:
        calls = 0

        def klines(self, symbol, interval, *, start_ms=None):
            Client.calls += 1
            return [b for b in bars if b.open_time >= start_ms][:2]

    server = bars[-1].open_time + 10  # last bar still open
    got = fetch_bars(Client(), "BTCUSDT", "1d", start_ms=T0, server_time_ms=server)
    assert [b.close for b in got] == [D(1), D(2), D(3), D(4)] and Client.calls == 3


class _Resp(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers


class Opener:
    def __init__(self, error=None, body=b"{}", headers=None):
        self.error, self.body, self.headers = error, body, headers or {}

    def open(self, request, timeout):
        assert request.full_url.startswith("https://")
        if self.error:
            raise self.error
        return _Resp(self.body, self.headers)


@pytest.mark.parametrize("status,code", [(429, "rate_limited"), (418, "ip_banned"),
                                         (451, "restricted_location"), (500, "http_status")])
def test_client_maps_http_errors_without_leaking_url(status, code):
    err = HTTPError("https://x/secret", status, "m", {}, io.BytesIO(b""))
    client = PublicClient(opener=Opener(error=err), sleep=lambda s: None)
    with pytest.raises(BinanceDataError) as e:
        client.server_time()
    assert e.value.code == code and "secret" not in str(e.value)


def test_client_network_and_format_errors():
    c = PublicClient(opener=Opener(error=URLError("down")), sleep=lambda s: None)
    with pytest.raises(BinanceDataError) as e:
        c.server_time()
    assert e.value.code == "network"
    c = PublicClient(opener=Opener(body=b"not json"), sleep=lambda s: None)
    with pytest.raises(BinanceDataError) as e:
        c.server_time()
    assert e.value.code == "format"
    c = PublicClient(opener=Opener(body=b'{"serverTime": 5}',
                                   headers={"x-mbx-used-weight-1m": "10"}), sleep=lambda s: None)
    assert c.server_time() == 5 and c.last_used_weight == 10
    with pytest.raises(BinanceDataError):
        PublicClient("http://insecure")


def test_symbol_rules_parse_and_filters():
    info = {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING",
            "isSpotTradingAllowed": True, "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                {"filterType": "LOT_SIZE", "minQty": "0.00001", "maxQty": "9000",
                 "stepSize": "0.00001"},
                {"filterType": "NOTIONAL", "minNotional": "5"}]}
    r = parse_symbol_rules(info)
    assert r == RULES
    assert r.floor_qty(D("0.123456789")) == D("0.12345")
    assert r.check_order(D("0.00001"), D("60000")) == "below NOTIONAL minNotional"
    assert r.check_order(D("0.001"), D("60000")) is None
    assert r.check_order(D("0.0010001"), D("60000")) == "qty not multiple of stepSize"
    halted = parse_symbol_rules({**info, "status": "BREAK"})
    assert halted.check_order(D("0.001"), D("60000")) == "symbol not trading"
    with pytest.raises(BinanceDataError):
        parse_symbol_rules({"symbol": "X"})


# --- accounting -------------------------------------------------------------

def test_buy_fee_in_base_and_sell_realized_pnl():
    pf = SpotPortfolio("USDT", D(1000))
    f = pf.apply(OrderIntent("BTCUSDT", "BUY", D("0.01"), "entry"), open_price=D(50000),
                 base_asset="BTC", fee_rate=D("0.001"), slippage_bps=D(10))
    assert f.price == D("50050") and f.notional == D("500.5")
    assert pf.cash == D("499.5")
    assert pf.position("BTCUSDT").qty == D("0.00999")  # fee taken in BTC
    assert pf.position("BTCUSDT").cost == D("500.5")
    sell = pf.apply(OrderIntent("BTCUSDT", "SELL", D("0.00999"), "exit"), open_price=D(60000),
                    base_asset="BTC", fee_rate=D("0.001"), slippage_bps=D(0))
    assert sell.fee_quote == D("0.5994")
    assert sell.realized_pnl == D("599.4") - D("0.5994") - D("500.5")
    assert pf.cash == D("499.5") + D("599.4") - D("0.5994")
    assert pf.position("BTCUSDT").qty == 0 and pf.realized_pnl == sell.realized_pnl
    assert pf.fees_quote == f.fee_quote + sell.fee_quote
    with pytest.raises(ValueError):
        pf.apply(OrderIntent("BTCUSDT", "SELL", D(1), "x"), open_price=D(1), base_asset="BTC",
                 fee_rate=0, slippage_bps=0)
    with pytest.raises(ValueError):
        pf.apply(OrderIntent("BTCUSDT", "BUY", D(1), "x"), open_price=D(10**9),
                 base_asset="BTC", fee_rate=0, slippage_bps=0)


def test_portfolio_roundtrip_serialization():
    pf = SpotPortfolio("USDT", D(1000))
    pf.apply(OrderIntent("BTCUSDT", "BUY", D("0.01"), "e"), open_price=D(50000),
             base_asset="BTC", fee_rate=D("0.001"), slippage_bps=0)
    again = SpotPortfolio.from_dict(json.loads(json.dumps(pf.to_dict())))
    assert again.to_dict() == pf.to_dict()


def test_plan_rebalance_respects_filters_band_and_cash():
    rules = {"BTCUSDT": RULES}
    pf = SpotPortfolio("USDT", D(1000))
    intents, skipped = plan_rebalance(pf, {"BTCUSDT": D("0.5")}, {"BTCUSDT": D(50000)}, rules,
                                      slippage_bps=5, fee_rate=D("0.001"))
    (buy,) = intents
    assert buy.side == "BUY" and buy.qty == D("0.00999") and not skipped
    pf.apply(buy, open_price=D(50000), base_asset="BTC", fee_rate=D("0.001"), slippage_bps=5)
    assert plan_rebalance(pf, {"BTCUSDT": D("0.52")}, {"BTCUSDT": D(50000)}, rules)[0] == []
    intents, _ = plan_rebalance(pf, {"BTCUSDT": D(0)}, {"BTCUSDT": D(50000)}, rules)
    assert intents[0].side == "SELL"
    assert intents[0].qty == RULES.floor_qty(pf.position("BTCUSDT").qty)
    full = SpotPortfolio("USDT", D(1000))
    (allin,), _ = plan_rebalance(full, {"BTCUSDT": D(1)}, {"BTCUSDT": D(50000)}, rules,
                                 slippage_bps=5)
    assert allin.qty * D(50000) * (1 + D("0.0005")) <= D(1000)
    tiny = SpotPortfolio("USDT", D(3))
    intents, skipped = plan_rebalance(tiny, {"BTCUSDT": D(1)}, {"BTCUSDT": D(50000)}, rules)
    assert intents == [] and skipped and skipped[0][0] == "BTCUSDT"


# --- strategies -------------------------------------------------------------

def test_decisions_never_use_future_bars():
    import random
    rnd = random.Random(7)
    closes = [100.0]
    for _ in range(400):
        closes.append(round(closes[-1] * (1 + rnd.uniform(-0.05, 0.05)), 4))
    full = series(closes)
    for spec in default_candidates():
        whole = decide(spec, full, "1d")
        for cut in (60, 150, 260, 399):
            assert decide(spec, full[:cut], "1d") == whole[:cut], spec["id"]


def test_sma_rule_values_and_spec_validation():
    bars = series([1, 2, 3, 2, 1])
    spec = {"id": "s", "version": 1, "rule": "sma_trend", "params": {"window": 2}}
    assert decide(spec, bars, "1d") == [None, D(1), D(1), D(0), D(0)]
    for bad in ({"id": "s", "version": 1, "rule": "nope", "params": {}},
                {"id": "s", "version": 1, "rule": "sma_trend", "params": {}},
                {"id": "s", "version": 1, "rule": "sma_trend", "params": {"window": 1}},
                {"id": "s", "version": 0, "rule": "buy_hold", "params": {}},
                {"id": "s", "version": 1, "rule": "buy_hold", "params": {"vol_target": 1}}):
        with pytest.raises(ValueError):
            validate_spec(bad)


# --- risk ----------------------------------------------------------------------

OK = MarketCheck(0, D(1), D("0.01"))


def test_kill_switch_holds_everything():
    d = gate({"A": D(1)}, current={"B": D("0.3")}, limits=RESEARCH_LIMITS, equity=D(100),
             day_start_equity=D(100), peak_equity=D(100), checks={"A": OK, "B": OK},
             kill_switch=True)
    assert d.halted and d.targets == {"B": D("0.3")}


def test_daily_loss_blocks_increases_but_allows_reductions():
    d = gate({"A": D("0.5"), "B": D(0)}, current={"A": D("0.1"), "B": D("0.4")},
             limits=RESEARCH_LIMITS, equity=D(94), day_start_equity=D(100),
             peak_equity=D(100), checks={"A": OK, "B": OK})
    assert d.entries_blocked and d.targets == {"A": D("0.1"), "B": D(0)}


def test_drawdown_flattens_and_bad_data_holds():
    stale = MarketCheck(10**9, None, D(0))
    d = gate({"A": D("0.5")}, current={"A": D("0.5"), "B": D("0.2")}, limits=RESEARCH_LIMITS,
             equity=D(60), day_start_equity=D(60), peak_equity=D(100),
             checks={"A": OK, "B": stale})
    assert d.flatten and d.targets == {"A": D(0), "B": D("0.2")}
    d = gate({"A": D("0.9")}, current={}, limits=RESEARCH_LIMITS, equity=D(100),
             day_start_equity=D(100), peak_equity=D(100),
             checks={"A": MarketCheck(0, D(50), D(0))})
    assert d.targets == {"A": D(0)} and "spread" in d.reasons[0]


def _limits(**over):
    base = {"label": "research", "max_asset_weight": "0.5", "max_gross_exposure": "1",
            "max_positions": 4, "daily_loss_limit": "0.05", "max_drawdown": "0.35",
            "max_data_age_ms": 900000, "max_spread_bps": 20, "max_bar_move": "0.3"}
    return RiskLimits.from_dict({**base, **over})


def test_caps_positions_and_gross():
    limits = _limits(max_asset_weight="0.4", max_gross_exposure="0.6", max_positions=2)
    d = gate({"A": D(1), "B": D("0.3"), "C": D("0.3")}, current={}, limits=limits,
             equity=D(100), day_start_equity=D(100), peak_equity=D(100),
             checks={s: OK for s in "ABC"})
    held = {s: w for s, w in d.targets.items() if w > 0}
    assert len(held) == 2 and sum(held.values()) <= D("0.6") and max(held.values()) <= D("0.4")


def test_live_label_and_leverage_rejected():
    assert _limits() == RESEARCH_LIMITS
    for bad in ({"label": "live"}, {"max_gross_exposure": "2"}, {"max_drawdown": "1"},
                {"extra": 1}):
        with pytest.raises(ValueError):
            _limits(**bad)


# --- backtest ---------------------------------------------------------------

def test_buy_hold_backtest_matches_price_path_minus_costs():
    bars = series([100, 110, 121, 133.1])
    rules = {"BTCUSDT": SymbolRules("BTCUSDT", "BTC", "USDT", "TRADING", True, D("0.01"),
                                    D("0.0001"), D("0.0001"), D(10**6), D(1))}
    spec = {"id": "bh", "version": 1, "rule": "buy_hold", "params": {}}
    m, curve, fills, pf = run_backtest(spec, {"BTCUSDT": bars}, rules, "1d",
                                       costs=CostModel(D(0), D(0)))
    # decision at bar0 close -> filled at bar1 open (=100), held to 133.1
    assert len(fills) == 1 and fills[0][1].price == D(100)
    # 0.1% of cash is kept as a buffer for fees/slippage when buying
    assert abs(m["final_equity"] - (10 + 9_990 * 133.1 / 100)) < 0.01
    m2, *_ = run_backtest(spec, {"BTCUSDT": bars}, rules, "1d")
    assert m2["final_equity"] < m["final_equity"] and m2["fees_quote"] > 0


def test_exit_ignores_unsellable_dust_silently():
    pf = SpotPortfolio("USDT", D(0), {"BTCUSDT": Position(D("0.000009"), D("0.5"))})
    intents, skipped = plan_rebalance(pf, {"BTCUSDT": D(0)}, {"BTCUSDT": D(50000)}, {"BTCUSDT": RULES})
    assert intents == [] and skipped == []


def test_plain_never_uses_scientific_notation():
    from astral_stock_agent.crypto.binance_data import plain
    assert plain(RULES.floor_price(D("54000.009"))) == "54000"
    assert plain(D("5.4E+4")) == "54000" and plain(D("1E+1")) == "10"
    assert plain(D("0.00033000")) == "0.00033" and plain(D("0E-8")) == "0"
    assert plain(D("1.10")) == "1.1"
