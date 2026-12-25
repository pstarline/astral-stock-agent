from datetime import datetime, timezone
from decimal import Decimal as D
import json

import pytest

from astral_stock_agent.crypto.binance_data import BinanceDataError
from astral_stock_agent.crypto.store import PaperStore
from astral_stock_agent.crypto.universe import momentum_selection, small_track_pool
from astral_stock_agent.crypto.worker import ConfigError, PaperWorker, initialize, validate_config

from test_crypto_worker import CONFIG, DAY, T0, FakeClient, Sender


def test_momentum_picks_top_k_positive_and_above_trend():
    up_fast = [100 * 1.02 ** i for i in range(40)]
    up_slow = [100 * 1.005 ** i for i in range(40)]
    down = [100 * 0.99 ** i for i in range(40)]
    closes = {"FASTUSDT": up_fast, "SLOWUSDT": up_slow, "DOWNUSDT": down, "NEWUSDT": up_fast[:10]}
    pick = momentum_selection(closes, previous=[], rebalance=True, top_k=2, lookback=21, trend=20)
    assert pick == ["FASTUSDT", "SLOWUSDT"]  # down excluded (negative), new excluded (short)
    assert momentum_selection(closes, previous=[], rebalance=True, top_k=1, lookback=21,
                              trend=20) == ["FASTUSDT"]
    # between rebalances: keep picks still above trend, drop broken ones, never add
    broken = {**closes, "SLOWUSDT": up_slow[:-1] + [50.0]}
    assert momentum_selection(broken, previous=["FASTUSDT", "SLOWUSDT"], rebalance=False,
                              top_k=2, lookback=21, trend=20) == ["FASTUSDT"]


def test_small_track_pool_is_point_in_time():
    snaps = [{"generated_ms": 10, "results": [], "small_track": {"results": [{"symbol": "AUSDT"}]}},
             {"generated_ms": 20, "results": []},  # no small track: keep the last known pool
             {"generated_ms": 30, "results": [], "small_track": {"results": [{"symbol": "BUSDT"}]}}]
    assert small_track_pool(snaps, as_of_ms=5) == []
    assert small_track_pool(snaps, as_of_ms=25) == ["AUSDT"]
    assert small_track_pool(snaps, as_of_ms=30) == ["BUSDT"]


def small_config(src):
    return {**CONFIG, "account_id": "paper-binance-spot-smallcap-test", "symbols": [],
            "initial_cash": "1000", "history_bars": 60,
            "strategy": {"id": "small_mom21", "version": 1, "rule": "tsmom", "params": {"lookback": 21}},
            "risk": {**CONFIG["risk"], "max_asset_weight": "0.34", "max_positions": 3,
                     "daily_loss_limit": "0.15", "max_drawdown": "0.6", "max_spread_bps": 50,
                     "max_bar_move": "0.5"},
            "universe": {"mode": "small_momentum", "source_dir": str(src), "top_k": 2,
                         "lookback_days": 21, "trend_days": 20}}


def test_config_rules():
    validate_config(small_config("/x"))
    with pytest.raises(ConfigError):
        validate_config({**small_config("/x"), "history_bars": 20})
    cfg = small_config("/x")
    cfg["universe"] = {**cfg["universe"], "top_k": 9}
    with pytest.raises(ConfigError):
        validate_config(cfg)
    with pytest.raises(ConfigError):  # empty symbols only for small_momentum
        validate_config({**CONFIG, "symbols": []})


class MomentumClient(FakeClient):
    drift = {"FASTUSDT": 1.03, "SLOWUSDT": 1.01, "MIDUSDT": 1.02, "DOWNUSDT": 0.98}

    def __init__(self, clock):
        super().__init__(clock)
        self.broken = set()

    def price(self, sym, i):
        return D(str(round(100 * self.drift.get(sym, 1.01) ** (i % 400), 6))) * D(str(self.drop))

    def klines(self, sym, interval, *, start_ms, limit):
        if sym in self.broken:
            raise BinanceDataError("gap", "maintenance")
        return super().klines(sym, interval, start_ms=start_ms, limit=limit)


def test_worker_rotates_weekly_and_skips_bad_candidates(tmp_path):
    src = tmp_path / "discovery"
    src.mkdir()
    root = tmp_path / "small"
    root.mkdir(mode=0o700)
    cfg = small_config(src)
    initialize(root, cfg)
    now = T0 + 60 * DAY + 2 * 60_000
    pool = ["FASTUSDT", "SLOWUSDT", "MIDUSDT", "DOWNUSDT", "BADUSDT"]
    (src / "discovery-2026-W49.json").write_text(json.dumps({
        "schema": "discovery-v1", "generated_ms": now - DAY, "results": [],
        "small_track": {"results": [{"symbol": s, "status": "excluded"} for s in pool]}}))
    clock = {"t": now}
    client = MomentumClient(lambda: clock["t"])
    client.broken = {"BADUSDT"}
    sender = Sender()
    w = PaperWorker(root, cfg, client=client, clock_ms=lambda: clock["t"], sender=sender)
    assert w.tick()["status"] == "traded"
    head = PaperStore(root / "crypto_paper.sqlite").verify_chain()
    assert head["selection"] == ["FASTUSDT", "MIDUSDT"]  # top-2 momentum, DOWN/BAD excluded
    assert {f["symbol"] for f in head["fills"]} == {"FASTUSDT", "MIDUSDT"}
    assert all(D(w_) <= D("0.5") for w_ in head["targets"].values())
    assert "BAD" in sender.sent[-1] and "모멘텀 선정: FAST, MID" in sender.sent[-1]
    # next days: no re-selection until Monday (UTC); picks kept while above trend
    for day in range(1, 8):
        clock["t"] = now + day * DAY
        w.tick()
        h = PaperStore(root / "crypto_paper.sqlite").verify_chain()
        weekday = datetime.fromtimestamp(h["step_ms"] / 1000, timezone.utc).weekday()
        assert h["selection"] == ["FASTUSDT", "MIDUSDT"] or weekday == 0


def test_shipped_smallcap_config_and_wiring():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    cfg = json.loads((repo / "examples" / "crypto-paper-smallcap-config.json").read_text())
    assert validate_config(cfg)["universe"]["mode"] == "small_momentum"
    assert cfg["initial_cash"] == "1000" and cfg["symbols"] == [] and cfg["costs"]["slippage_bps"] == "30"
    d = repo / "deploy" / "ncloud" / "crypto"
    unit = (d / "astral-crypto-paper-smallcap.service").read_text()
    assert "--storage-root /var/lib/astral-crypto-smallcap" in unit
    assert "dst=/src/discovery,readonly" in unit and "testnet.env" not in unit
    for name in ("astral-crypto-watchdog.service", "astral-crypto-weekly.service",
                 "astral-crypto-backup.service"):
        assert "src=/var/lib/astral-crypto-smallcap" in (d / name).read_text()
    assert "astral-crypto-paper-smallcap" in (d / "update-image.sh").read_text()


def test_all_in_buys_with_wide_spread_never_exceed_cash():
    """Regression for the 2026-12-25 halt ('insufficient simulated cash')."""
    from astral_stock_agent.crypto.binance_data import SymbolRules
    from astral_stock_agent.crypto.spot_paper import SpotPortfolio, plan_rebalance
    r = {s: SymbolRules(s, s[:-4], "USDT", "TRADING", True, D("0.0001"), D("0.1"), D("0.1"),
                        D(10**9), D(5)) for s in ("AUSDT", "BUSDT", "CUSDT")}
    mids = {s: D(1) for s in r}
    books = {s: (D("0.996"), D("1.004")) for s in r}  # 80 bp spread
    targets = {s: D(1) / 3 for s in r}
    old, _ = plan_rebalance(SpotPortfolio("USDT", D(1000)), targets, mids, r, slippage_bps=30,
                            fee_rate=D("0.001"))
    pf = SpotPortfolio("USDT", D(1000))
    with pytest.raises(ValueError):  # sizing at mid overspends at the ask: the old bug
        for i in old:
            pf.apply(i, open_price=books[i.symbol][1], base_asset=i.symbol[:-4],
                     fee_rate=D("0.001"), slippage_bps=30)
    new, _ = plan_rebalance(SpotPortfolio("USDT", D(1000)), targets, mids, r, slippage_bps=30,
                            fee_rate=D("0.001"), exec_prices=books)
    pf = SpotPortfolio("USDT", D(1000))
    for i in new:
        pf.apply(i, open_price=books[i.symbol][1], base_asset=i.symbol[:-4], fee_rate=D("0.001"),
                 slippage_bps=30)
    assert pf.cash >= 0 and len(new) == 3


def test_worker_does_not_halt_on_wide_spread_all_in(tmp_path):
    src = tmp_path / "discovery"
    src.mkdir()
    root = tmp_path / "small"
    root.mkdir(mode=0o700)
    cfg = small_config(src)
    cfg["universe"] = {**cfg["universe"], "top_k": 3}
    initialize(root, cfg)
    now = T0 + 60 * DAY + 2 * 60_000
    (src / "discovery-2026-W49.json").write_text(json.dumps({
        "schema": "discovery-v1", "generated_ms": now - DAY, "results": [],
        "small_track": {"results": [{"symbol": s, "status": "excluded"}
                                    for s in ("FASTUSDT", "MIDUSDT", "SLOWUSDT")]}}))
    clock = {"t": now}

    class WideBook(MomentumClient):
        def book_ticker(self, sym):
            bid, ask = super().book_ticker(sym)
            mid = (bid + ask) / 2
            return mid * D("0.9976"), mid * D("1.0024")  # ~48 bp spread, inside the 50 bp limit

    w = PaperWorker(root, cfg, client=WideBook(lambda: clock["t"]), clock_ms=lambda: clock["t"],
                    sender=Sender())
    result = w.tick()
    assert result["status"] == "traded" and not w.halted
    head = PaperStore(root / "crypto_paper.sqlite").verify_chain()
    assert D(head["portfolio"]["cash"]) >= 0 and len(head["fills"]) == 3
