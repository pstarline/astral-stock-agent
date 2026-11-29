from decimal import Decimal as D
import json
import os
import sqlite3

import pytest

from astral_stock_agent.crypto.binance_data import Bar, BinanceDataError, SymbolRules
from astral_stock_agent.crypto.store import PaperStore, StoreError
from astral_stock_agent.crypto.worker import (ConfigError, PaperWorker, initialize, main, status,
                                              validate_config)
from astral_stock_agent.delivery import Outbox

DAY = 86_400_000
T0 = 1_790_000_000_000 // DAY * DAY

CONFIG = {
    "mode": "paper", "account_id": "paper-binance-spot-test", "symbols": ["BTCUSDT", "ETHUSDT"],
    "interval": "1d", "initial_cash": "10000",
    "strategy": {"id": "sma3", "version": 1, "rule": "sma_trend", "params": {"window": 3}},
    "risk": {"label": "paper", "max_asset_weight": "0.5", "max_gross_exposure": "1",
             "max_positions": 4, "daily_loss_limit": "0.05", "max_drawdown": "0.35",
             "max_data_age_ms": 60000, "max_spread_bps": 20, "max_bar_move": "0.3"},
    "costs": {"fee_rate": "0.001", "slippage_bps": "5"}, "rebalance_band": "0.05",
    "max_fill_delay_ms": 30 * 60_000, "settle_ms": 60_000, "history_bars": 30,
}


def rules(sym):
    return SymbolRules(sym, sym[:-4], "USDT", "TRADING", True, D("0.01"), D("0.00001"),
                       D("0.00001"), D(9000), D(5))


class FakeClient:
    """Deterministic market: price rises 1%/day, so SMA trend says 'hold'."""

    def __init__(self, clock):
        self.clock = clock
        self.fail = None
        self.calls = 0
        self.drop = 1.0

    def price(self, sym, i):
        base = 50_000 if sym == "BTCUSDT" else 3_000
        return D(str(round(base * 1.01 ** i, 2))) * D(str(self.drop))

    def server_time(self):
        if self.fail:
            raise BinanceDataError(self.fail, "x")
        return self.clock()

    def symbol_rules(self, sym):
        return rules(sym)

    def klines(self, sym, interval, *, start_ms, limit):
        self.calls += 1
        now = self.clock()
        out = []
        t = start_ms
        while t <= now and len(out) < limit:
            i = (t - T0) // DAY
            o, c = self.price(sym, i - 1), self.price(sym, i)
            out.append(Bar(t, t + DAY - 1, o, max(o, c), min(o, c), c, D(1), D(1), 1))
            t += DAY
        return out

    def book_ticker(self, sym):
        i = (self.clock() // DAY * DAY - T0) // DAY
        p = self.price(sym, i - 1)
        return p - D("0.5"), p + D("0.5")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "crypto"
    r.mkdir(mode=0o700)
    initialize(r, CONFIG)
    return r


class Sender:
    def __init__(self):
        self.sent = []

    def send(self, body):
        self.sent.append(body)
        return str(len(self.sent))


def make(root, now):
    clock = {"t": now}
    c = FakeClient(lambda: clock["t"])
    sender = Sender()
    w = PaperWorker(root, CONFIG, client=c, clock_ms=lambda: clock["t"], sender=sender)
    return w, c, sender, clock


def test_config_validation_refuses_live_and_unknown_fields():
    validate_config(CONFIG)
    for bad in ({**CONFIG, "mode": "live"}, {**CONFIG, "mode": "testnet"},
                {**CONFIG, "account_id": "live-1"}, {**CONFIG, "extra": 1},
                {**CONFIG, "symbols": ["btcusdt"]},
                {**CONFIG, "risk": {**CONFIG["risk"], "label": "live"}}):
        with pytest.raises((ConfigError, ValueError)):
            validate_config(bad)


def test_init_is_explicit_and_never_repeats(tmp_path, root):
    with pytest.raises(StoreError):
        initialize(root, CONFIG)
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o755)
    with pytest.raises(StoreError):
        initialize(loose, CONFIG)
    with pytest.raises(StoreError):
        PaperStore(root / "crypto_paper.sqlite", config={**CONFIG, "initial_cash": "5"})


def test_first_step_buys_reports_and_is_idempotent(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, c, sender, clock = make(root, now)
    result = w.tick()
    assert result["status"] == "traded" and result["fills"] == 2
    assert len(sender.sent) == 1 and "PAPER" in sender.sent[0] and "가상" in sender.sent[0]
    assert "매수 BTCUSDT" in sender.sent[0]
    # repeated ticks in the same bar: no new fills, no new report
    calls = c.calls
    assert w.tick()["status"] == "idle" and c.calls == calls and len(sender.sent) == 1
    # a restarted worker process sees the same committed step
    w2, *_ = make(root, now + 60_000)
    assert w2.tick()["status"] == "idle"
    s = status(root)
    assert s["last_status"] == "traded" and s["outbox"]["sent"] == 1


def test_next_day_holds_without_churn_and_reports_daily(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, c, sender, clock = make(root, now)
    w.tick()
    clock["t"] = now + DAY
    r = w.tick()
    assert r["status"] == "no_trade"
    assert len(sender.sent) == 2 and "이번 가상 체결: 없음" in sender.sent[1]


def test_waits_for_settle_then_retries_data_and_alerts_once(root):
    w, c, sender, clock = make(root, T0 + 40 * DAY + 10_000)
    assert w.tick()["status"] == "waiting"
    clock["t"] += 60_000
    c.fail = "network"
    for i in range(5):
        r = w.tick()
        assert r["status"] == "data_retry"
        clock["t"] += 60_000
    alerts = [m for m in sender.sent if m.startswith("[경고")]
    assert len(alerts) == 1 and "network" in alerts[0]
    c.fail = None
    assert w.tick()["status"] == "traded"


def test_late_step_is_recorded_without_trades(root):
    w, c, sender, clock = make(root, T0 + 40 * DAY + 2 * 60 * 60_000)  # 2h late
    r = w.tick()
    assert r["status"] == "skipped_late"
    store = PaperStore(root / "crypto_paper.sqlite")
    head = store.verify_chain()
    assert head["fills"] == [] and head["portfolio"]["cash"] == "10000"
    assert "지연" in sender.sent[-1]
    # data down AND late: still recorded honestly, no fills
    clock["t"] += DAY
    c.fail = "rate_limited"
    assert w.tick()["status"] == "skipped_late"


def test_kill_switch_blocks_all_simulated_orders(root):
    (root / "KILL").write_text("")
    w, c, sender, clock = make(root, T0 + 40 * DAY + 2 * 60_000)
    r = w.tick()
    assert r["status"] == "risk_halt" and r["fills"] == 0
    assert any("긴급 정지" in m for m in sender.sent)


def test_drawdown_flattens_and_latches(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, c, sender, clock = make(root, now)
    w.tick()
    c.drop = 0.4  # crash: equity falls far below the 35% drawdown limit
    clock["t"] = now + DAY
    r = w.tick()
    assert r["status"] == "traded"
    head = PaperStore(root / "crypto_paper.sqlite").verify_chain()
    assert head["risk"]["flatten"] and all(f["side"] == "SELL" for f in head["fills"])
    assert PaperStore(root / "crypto_paper.sqlite").meta("drawdown_latched") == "true"
    c.drop = 1.0
    clock["t"] += DAY
    w.tick()
    head = PaperStore(root / "crypto_paper.sqlite").verify_chain()
    assert not any(f["side"] == "BUY" for f in head["fills"])  # no re-entry until operator


def test_tampered_ledger_halts_and_alerts(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, c, sender, clock = make(root, now)
    w.tick()
    db = sqlite3.connect(root / "crypto_paper.sqlite")
    db.execute("UPDATE steps SET record=replace(record, '\"traded\"', '\"no_trade\"')")
    db.commit()
    db.close()
    clock["t"] += DAY
    assert w.tick()["status"] == "halted"
    assert w.tick()["status"] == "halted"
    assert sum(m.startswith("[경고") for m in sender.sent) == 1


def test_report_failure_never_blocks_trading(root):
    now = T0 + 40 * DAY + 2 * 60_000
    w, c, sender, clock = make(root, now)

    class Broken:
        def send(self, body):
            raise RuntimeError("telegram down")

    w.sender = Broken()
    assert w.tick()["status"] == "traded"
    counts = Outbox(root / "outbox" / "reports.sqlite").status_counts()
    assert counts["unknown"] == 1  # never auto-resent
    clock["t"] += DAY
    assert w.tick()["status"] == "no_trade"


def test_main_disabled_by_default_and_refused_in_ci(root):
    env = {"CRYPTO_STORAGE_ROOT": str(root), "CRYPTO_CONFIG_JSON": json.dumps(CONFIG)}
    assert main(["once"], env) == 0  # disabled: no network
    assert main(["once"], {**env, "GITHUB_ACTIONS": "true"}) == 2


def test_shipped_example_config_and_unit_are_paper_only():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    config = json.loads((repo / "examples" / "crypto-paper-config.json").read_text())
    assert validate_config(config)["mode"] == "paper"
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-paper.service").read_text()
    assert "astral_stock_agent.crypto.worker run" in unit and "/var/lib/astral," not in unit
    assert "/var/lib/astral-crypto" in unit and "--memory=256m" in unit
    unit_section = unit.split("[Service]")[0]
    assert "StartLimitIntervalSec=3600" in unit_section and "StartLimitBurst=5" in unit_section
    env = (repo / "deploy" / "ncloud" / "crypto" / "crypto.env.example").read_text()
    assert "CRYPTO_PAPER_ENABLED=false" in env and "CRYPTO_REPORTING_ENABLED=false" in env
    assert "API_KEY" not in env and "SECRET" not in env


def test_second_paper_account_uses_explicit_root_and_config(tmp_path):
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    cfg_path = repo / "examples" / "crypto-paper-tsmom30-config.json"
    cfg = json.loads(cfg_path.read_text())
    assert validate_config(cfg)["strategy"]["rule"] == "tsmom"
    assert cfg["account_id"] != json.loads(
        (repo / "examples" / "crypto-paper-config.json").read_text())["account_id"]
    root = tmp_path / "b"
    root.mkdir(mode=0o700)
    env = {"CRYPTO_STORAGE_ROOT": "/nonexistent", "CRYPTO_CONFIG_FILE": "/nonexistent.json"}
    assert main(["init", "--storage-root", str(root), "--config-file", str(cfg_path)], env) == 0
    assert status(root)["steps_verified"] is True
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-paper-tsmom30.service").read_text()
    assert "--storage-root /var/lib/astral-crypto-tsmom30" in unit
    assert "dst=/var/lib/astral-crypto-tsmom30" in unit and "dst=/var/lib/astral-crypto," not in unit
    assert "--name astral-crypto-paper-tsmom30" in unit
