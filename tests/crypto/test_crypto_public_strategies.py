from decimal import Decimal as D

import pytest

from astral_stock_agent.crypto.public_strategies import CANDIDATES, DEFERRED, evaluate
from astral_stock_agent.crypto.strategies import decide, validate_spec

from test_crypto_research_wf import daily, rules, zigzag


def test_registry_is_valid_and_sourced():
    ids = set()
    for item in CANDIDATES:
        spec = validate_spec(item["spec"])
        assert spec["id"].startswith("pub_") and spec["id"] not in ids
        ids.add(spec["id"])
        assert item["source"] and item["states"] and item["adaptation"]
    assert DEFERRED and "survivorship" in DEFERRED[0]["reason"]


def test_new_rules_never_use_future_bars():
    full = daily(zigzag(700))
    for item in CANDIDATES:
        whole = decide(item["spec"], full, "1d")
        for cut in (120, 260, 420, 699):
            assert decide(item["spec"], full[:cut], "1d") == whole[:cut], item["spec"]["id"]


def test_ma_cross_and_ensemble_values():
    up = daily([float(i) for i in range(1, 121)])
    cross = {"id": "c", "version": 1, "rule": "ma_cross", "params": {"fast": 2, "slow": 4}}
    out = decide(cross, up, "1d")
    assert out[:3] == [None, None, None] and set(out[3:]) == {D(1)}
    ens = {"id": "e", "version": 1, "rule": "ma_ensemble", "params": {"base": 2}}
    vals = decide(ens, up, "1d")
    assert vals[38] is None and vals[39] == D(1)  # windows 2..40, rising: above all MAs
    assert decide(ens, daily([float(200 - i) for i in range(120)]), "1d")[-1] == D(0)
    with pytest.raises(ValueError):
        decide({"id": "x", "version": 1, "rule": "ma_cross", "params": {"fast": 5, "slow": 5}},
               up, "1d")


def test_evaluate_runs_all_candidates_on_same_data():
    bars = {"BTCUSDT": daily(zigzag(900))}
    out = evaluate(bars, {"BTCUSDT": rules("BTCUSDT")}, last_year=2021)
    ids = [r["id"] for r in out["rows"]]
    assert ids[:3] == ["sma50", "tsmom30", "buy_hold"] and len(ids) == 3 + len(CANDIDATES)
    assert all("full" in r and "yearly" in r for r in out["rows"])
