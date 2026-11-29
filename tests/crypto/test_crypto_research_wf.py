from datetime import datetime, timezone
from decimal import Decimal as D
import math

from astral_stock_agent.crypto.backtest import CostModel, run_backtest
from astral_stock_agent.crypto.binance_data import Bar, SymbolRules
from astral_stock_agent.crypto.research_wf import regime_breakdown, regimes, walk_forward
from astral_stock_agent.crypto.strategies import default_candidates

DAY = 86_400_000
START = int(datetime(2019, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def rules(sym):
    return SymbolRules(sym, sym[:-4], "USDT", "TRADING", True, D("0.01"), D("0.00001"),
                       D("0.00001"), D(10**6), D(1))


def daily(prices, start=START):
    out, prev = [], prices[0]
    for i, p in enumerate(prices):
        t = start + i * DAY
        out.append(Bar(t, t + DAY - 1, D(str(prev)), D(str(max(prev, p))), D(str(min(prev, p))),
                       D(str(p)), D(1), D(1), 1))
        prev = p
    return out


def zigzag(n):
    return [round(100 * math.exp(0.6 * math.sin(i / 90) + i / 2000), 4) for i in range(n)]


def test_candidate_windows_scale_with_interval():
    d = {s["id"]: s for s in default_candidates("1d")}
    h = {s["id"]: s for s in default_candidates("4h")}
    assert d.keys() == h.keys()
    assert h["sma50"]["params"]["window"] == 6 * d["sma50"]["params"]["window"]
    assert h["sma100_vt60"]["params"]["vol_window"] == 180


def test_walk_forward_selects_only_from_past_and_chains_years():
    bars = {"BTCUSDT": daily(zigzag(5 * 365 + 30))}
    r = {"BTCUSDT": rules("BTCUSDT")}
    wf = walk_forward(bars, r, "1d", costs=CostModel(), train_years=2)
    years = [y["year"] for y in wf["years"]]
    assert years[0] == 2021 and years == list(range(2021, 2021 + len(years)))
    chained = 1.0
    for y in wf["years"]:
        chained *= 1 + y["oos_return"]
    assert abs(wf["total_return"] - (chained - 1)) < 0.01
    # the 2021 choice must not depend on data from 2021 onwards
    cut = int(datetime(2021, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    altered = [b if b.open_time < cut else
               Bar(b.open_time, b.close_time, b.open * 3, b.high * 3, b.low * 3, b.close * 3,
                   b.volume, b.quote_volume, b.trades) for b in bars["BTCUSDT"]]
    wf2 = walk_forward({"BTCUSDT": altered}, r, "1d", costs=CostModel())
    assert wf2["years"][0]["chosen"] == wf["years"][0]["chosen"]


def test_regimes_use_previous_close_and_breakdown_shares():
    up = daily([100 + i for i in range(260)])
    labels = regimes(up)
    assert set(labels.values()) == {"bull"}
    assert set(regimes(daily([400 - i for i in range(260)])).values()) == {"bear"}
    spec = {"id": "bh", "version": 1, "rule": "buy_hold", "params": {}}
    m, curve, *_ = run_backtest(spec, {"BTCUSDT": up}, {"BTCUSDT": rules("BTCUSDT")}, "1d",
                                costs=CostModel(D(0), D(0)))
    out = regime_breakdown(curve, labels)
    assert out["bull"]["days_share"] == 1.0 and out["bull"]["annualised_return"] > 0


def test_later_listing_joins_with_equal_weight():
    a = daily([100] * 40)
    b = daily([50] * 20, start=START + 20 * DAY)
    spec = {"id": "bh", "version": 1, "rule": "buy_hold", "params": {}}
    m, curve, fills, pf = run_backtest(spec, {"AUSDT": a, "BUSDT": b},
                                       {"AUSDT": rules("AUSDT"), "BUSDT": rules("BUSDT")}, "1d",
                                       costs=CostModel(D(0), D(0)))
    w = pf.weights({"AUSDT": D(100), "BUSDT": D(50)})
    assert abs(w["AUSDT"] - D("0.5")) < D("0.06") and abs(w["BUSDT"] - D("0.5")) < D("0.06")


def test_clean_bars_drops_maintenance_bars_research_only():
    import pytest
    from astral_stock_agent.crypto.binance_data import BinanceDataError, clean_bars, validate_bars
    bars = daily([1, 2, 3, 4])
    broken = Bar(bars[1].open_time, bars[1].open_time + 1000, D(2), D(2), D(2), D(2), D(1), D(1), 1)
    data = [bars[0], broken, bars[2], bars[3]]
    with pytest.raises(BinanceDataError):
        validate_bars(data, "1d")  # operations stay strict
    kept, stats = clean_bars(data, "1d")
    assert [b.close for b in kept] == [D(1), D(3), D(4)] and stats == {"dropped": 1, "gaps": 1}
