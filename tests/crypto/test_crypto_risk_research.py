from decimal import Decimal as D

from astral_stock_agent.crypto.backtest import CostModel, run_backtest
from astral_stock_agent.crypto.risk_research import bootstrap, curve_stats

from test_crypto_research_wf import daily, rules, zigzag

DAY = 86_400_000


def test_exposure_scales_position_and_keeps_cash():
    bars = {"BTCUSDT": daily(zigzag(400))}
    spec = {"id": "bh", "version": 1, "rule": "buy_hold", "params": {}}
    r = {"BTCUSDT": rules("BTCUSDT")}
    full, *_ = run_backtest(spec, bars, r, "1d", costs=CostModel(D(0), D(0)))
    half, *_ = run_backtest(spec, bars, r, "1d", costs=CostModel(D(0), D(0)), exposure=D("0.5"))
    assert half["max_drawdown"] < full["max_drawdown"]
    assert 0.4 < half["avg_exposure"] < 0.6


def test_curve_stats_underwater_and_loss_days():
    curve = [(i * DAY, D(v)) for i, v in enumerate([100, 110, 99, 95, 104, 111, 50])]
    stats, rets = curve_stats(curve)
    assert stats["longest_underwater_days"] == 3  # 110 at day 1, recovered at day 5
    assert stats["max_drawdown"] == round(1 - 50 / 111, 4)
    assert stats["days_loss_over_5pct"] == 2 and stats["worst_day"] == round(50 / 111 - 1, 4)


def test_bootstrap_is_deterministic_and_scales_risk():
    rets = [0.02, -0.03, 0.01, 0.04, -0.05, 0.0] * 50
    a = bootstrap(rets, paths=200)
    assert a == bootstrap(rets, paths=200)
    half = bootstrap(rets, exposure_scale=0.5, paths=200)
    assert half["mdd_p95"] < a["mdd_p95"]
    assert a["return_p05"] <= a["return_p50"] <= a["return_p95"]
