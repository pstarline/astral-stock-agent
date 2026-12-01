from decimal import Decimal as D
import json

import pytest

from astral_stock_agent.crypto.store import PaperStore
from astral_stock_agent.crypto.universe import base_weights, dynamic_universe, load_snapshots
from astral_stock_agent.crypto.worker import ConfigError, PaperWorker, initialize, validate_config

from test_crypto_worker import CONFIG, DAY, T0, FakeClient, Sender

CORE = ["BTCUSDT", "ETHUSDT"]
WEEK = 7 * DAY


def snap(t, review):
    return {"schema": "discovery-v1", "generated_ms": t,
            "results": [{"symbol": s, "status": "review"} for s in review]
            + [{"symbol": "XUSDT", "status": "excluded"}]}


def test_join_after_two_weeks_leave_after_two_absences_and_cap():
    s = [snap(1 * WEEK, ["AUSDT", "BUSDT"]), snap(2 * WEEK, ["AUSDT", "BUSDT", "CUSDT"]),
         snap(3 * WEEK, ["BUSDT", "CUSDT", "DUSDT"]), snap(4 * WEEK, ["CUSDT", "DUSDT"]),
         snap(5 * WEEK, ["CUSDT", "DUSDT"])]

    def u(t, k=2):
        return dynamic_universe(s, core=CORE, max_alts=k, as_of_ms=t)

    assert u(1 * WEEK) == CORE                       # one week is not enough
    assert u(2 * WEEK) == CORE + ["AUSDT", "BUSDT"]  # two consecutive weeks
    assert u(3 * WEEK) == CORE + ["AUSDT", "BUSDT"]  # A absent once: stays; C waits (cap 2)
    assert u(4 * WEEK) == CORE + ["BUSDT", "CUSDT"]  # A absent twice: out; B absent once: stays
    assert u(5 * WEEK) == CORE + ["CUSDT", "DUSDT"]  # B absent twice: out; D two weeks: in
    assert u(2 * WEEK - 1) == CORE                   # a future snapshot is never used
    assert dynamic_universe(s, core=CORE, max_alts=0, as_of_ms=5 * WEEK) == CORE


def test_base_weights_keep_core_majority_and_caps():
    w0 = base_weights(CORE, CORE, alt_each_cap="0.25", alt_total_cap="0.4")
    assert w0 == {"BTCUSDT": D("0.5"), "ETHUSDT": D("0.5")}
    w1 = base_weights(CORE + ["AUSDT"], CORE, alt_each_cap="0.25", alt_total_cap="0.4")
    assert w1["AUSDT"] == D("0.25") and w1["BTCUSDT"] == D("0.375")
    w3 = base_weights(CORE + ["A1USDT", "A2USDT", "A3USDT"], CORE, alt_each_cap="0.25",
                      alt_total_cap="0.4")
    alts = sum(v for k, v in w3.items() if k not in CORE)
    assert alts <= D("0.4") and abs(sum(w3.values()) - 1) < D("1e-20") and w3["BTCUSDT"] >= D("0.3")


def test_load_snapshots_rejects_foreign_files(tmp_path):
    (tmp_path / "discovery-2026-W49.json").write_text(json.dumps(snap(5, ["AUSDT"])))
    assert len(load_snapshots(tmp_path)) == 1
    (tmp_path / "discovery-2026-W50.json").write_text(json.dumps({"schema": "other"}))
    with pytest.raises(ValueError):
        load_snapshots(tmp_path)


def dyn_config(src):
    return {**CONFIG, "account_id": "paper-binance-spot-dynamic-test",
            "risk": {**CONFIG["risk"], "max_positions": 5},
            "universe": {"mode": "dynamic", "source_dir": str(src), "max_alts": 3,
                         "alt_each_cap": "0.25", "alt_total_cap": "0.4"}}


def test_config_validation():
    validate_config(dyn_config("/x"))
    for bad in ({"source_dir": "relative"}, {"max_alts": 9}, {"alt_each_cap": "0.5"},
                {"mode": "static"}, {"extra": 1}):
        cfg = dyn_config("/x")
        cfg["universe"] = {**cfg["universe"], **bad}
        with pytest.raises(ConfigError):
            validate_config(cfg)
    with pytest.raises(ConfigError):
        validate_config({**dyn_config("/x"), "mode": "testnet", "account_id": "testnet-x"})


def test_worker_trades_dynamic_universe_and_sells_removed_alt(tmp_path):
    src = tmp_path / "discovery"
    src.mkdir()
    root = tmp_path / "dyn"
    root.mkdir(mode=0o700)
    cfg = dyn_config(src)
    initialize(root, cfg)
    now = T0 + 40 * DAY + 2 * 60_000
    clock = {"t": now}
    client = FakeClient(lambda: clock["t"])
    w = PaperWorker(root, cfg, client=client, clock_ms=lambda: clock["t"], sender=Sender())

    def write(week_no, t, review):
        (src / f"discovery-2026-W{week_no:02d}.json").write_text(json.dumps(snap(t, review)))

    def head():
        return PaperStore(root / "crypto_paper.sqlite").verify_chain()

    write(1, now - 9 * DAY, ["SOLUSDT"])
    assert w.tick()["status"] == "traded"
    assert head()["universe"] == CORE  # one snapshot only
    write(2, now + 12 * 3_600_000, ["SOLUSDT"])
    clock["t"] = now + DAY
    w.tick()
    h = head()
    assert h["universe"] == CORE + ["SOLUSDT"]
    assert any(f["symbol"] == "SOLUSDT" and f["side"] == "BUY" for f in h["fills"])
    assert D(h["targets"]["SOLUSDT"]) <= D("0.25")
    write(3, now + DAY + 12 * 3_600_000, [])
    write(4, now + 2 * DAY + 12 * 3_600_000, [])
    clock["t"] = now + 3 * DAY
    w.tick()
    h = head()
    assert h["universe"] == CORE
    assert any(f["symbol"] == "SOLUSDT" and f["side"] == "SELL" for f in h["fills"])
    # unreadable discovery data: the previous universe is kept
    (src / "discovery-2026-W05.json").write_text("{broken")
    clock["t"] = now + 4 * DAY
    w.tick()
    assert head()["universe"] == CORE


def test_shipped_dynamic_config_and_units():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    cfg = json.loads((repo / "examples" / "crypto-paper-dynamic-config.json").read_text())
    assert validate_config(cfg)["universe"]["source_dir"] == "/src/discovery"
    assert cfg["account_id"] == "paper-binance-spot-dynamic-v1" and cfg["strategy"]["id"] == "sma50"
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-paper-dynamic.service").read_text()
    assert "src=/var/lib/astral-crypto-discovery,dst=/src/discovery,readonly" in unit
    assert "--storage-root /var/lib/astral-crypto-dynamic" in unit
    for name in ("astral-crypto-watchdog.service", "astral-crypto-weekly.service"):
        text = (repo / "deploy" / "ncloud" / "crypto" / name).read_text()
        assert "src=/var/lib/astral-crypto-dynamic" in text and "paper_dynamic=" in text
