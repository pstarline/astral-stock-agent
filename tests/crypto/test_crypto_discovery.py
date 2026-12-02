from decimal import Decimal as D
import math

from astral_stock_agent.crypto.binance_data import Bar, SymbolRules
from astral_stock_agent.crypto.discovery import classify, discover, main, profile, render, run

DAY = 86_400_000
NOW = 1_796_000_000_000 // DAY * DAY + 3_600_000
START = NOW - 1500 * DAY


def series(symbol, start, n):
    seed = sum(map(ord, symbol))
    out, price = [], 100.0
    for i in range(n):
        t = start + i * DAY
        o = price
        price = price * math.exp(0.002 + 0.03 * math.sin(i / (25 + seed % 13)))
        out.append(Bar(t, t + DAY - 1, D(str(round(o, 6))), D(str(round(max(o, price), 6))),
                       D(str(round(min(o, price), 6))), D(str(round(price, 6))), D(1), D(1), 1))
    return out


class FakeClient:
    """Enough of PublicClient for screen() + fetch_bars()."""

    def __init__(self):
        self.listing = {"BTCUSDT": START, "ETHUSDT": START, "AAAUSDT": START,
                        "NEWUSDT": NOW - 400 * DAY}
        self.data = {s: series(s, t, (NOW - t) // DAY) for s, t in self.listing.items()}

    def server_time(self):
        return NOW

    def ticker_24h_all(self):
        return [{"symbol": s, "quoteVolume": "50000000", "lastPrice": "10", "highPrice": "11",
                 "lowPrice": "9", "priceChangePercent": "1"} for s in self.listing]

    def book_ticker_all(self):
        return [{"symbol": s, "bidPrice": "9.999", "askPrice": "10.000"} for s in self.listing]

    def exchange_info_many(self, symbols):
        return [{"symbol": s, "status": "TRADING", "isSpotTradingAllowed": True,
                 "quoteAsset": "USDT", "baseAsset": s[:-4]} for s in symbols]

    def symbol_rules(self, s):
        return SymbolRules(s, s[:-4], "USDT", "TRADING", True, D("0.000001"), D("0.000001"),
                           D("0.000001"), D(10**9), D(1))

    def klines(self, symbol, interval, *, start_ms=None, end_ms=None, limit=1000):
        return [b for b in self.data[symbol] if b.open_time >= (start_ms or 0)][:limit]


def test_profile_metrics_are_sane():
    c = FakeClient()
    p = profile(c.data["AAAUSDT"], c.data["BTCUSDT"])
    assert p["history_days"] == 1500 and -1 <= p["corr_btc_1y"] <= 1
    assert 0 <= p["mdd_1y"] < 1 and p["vol_30d_ann"] >= 0 and "rel_strength_90d" in p


def test_classify_lists_every_failed_threshold():
    prof = {"history_days": 300, "corr_btc_1y": 0.95}
    fit = {"sharpe": 0.4, "recent_2y_sharpe": 0.1, "hold_sharpe": 0.6}
    delta = {"base_sharpe": 1.0, "with_sharpe": 0.9}
    status, reasons = classify(prof, fit, delta)
    assert status == "excluded" and len(reasons) == 6
    ok = classify({"history_days": 1000, "corr_btc_1y": 0.5},
                  {"sharpe": 1.2, "recent_2y_sharpe": 0.8, "hold_sharpe": 0.9},
                  {"base_sharpe": 1.0, "with_sharpe": 1.1})
    assert ok == ("review", [])


def test_discover_excludes_base_and_evaluates_candidates():
    snap = discover(FakeClient(), NOW)
    syms = [r["symbol"] for r in snap["results"]]
    assert "BTCUSDT" not in syms and "ETHUSDT" not in syms and "AAAUSDT" in syms
    new = next(r for r in snap["results"] if r["symbol"] == "NEWUSDT")  # 400 days: passes the
    assert new["status"] == "excluded" and "이력 400일" in new["reasons"][0]  # screen, fails 730d
    for r in snap["results"]:
        assert r["status"] in ("review", "excluded")
        if "fit" in r:
            assert {"sharpe", "recent_2y_sharpe", "hold_sharpe"} <= set(r["fit"])
            assert {"base_sharpe", "with_sharpe"} <= set(r["portfolio"])
    body = render(snap)
    assert "종목 발굴" in body and "생존 편향" in body and "자동 편입하지 않으며" in body


def test_run_once_per_week_and_guards(tmp_path):
    state = tmp_path / "d"
    state.mkdir(mode=0o700)
    assert main(["--state", str(state), "--init"], {}) == 0

    class Sender:
        sent = []

        def send(self, body):
            self.sent.append(body)
            return "1"

    s, client = Sender(), FakeClient()
    assert run(state, client, now_ms=NOW, sender=s)["status"] == "ok"
    assert run(state, client, now_ms=NOW + 3_600_000, sender=s)["status"] == "ok"
    assert len(s.sent) == 1 and len(list(state.glob("discovery-*.json"))) == 1
    assert main(["--state", str(state)], {"GITHUB_ACTIONS": "true"}) == 2


def test_shipped_discovery_units():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-discovery.service").read_text()
    assert "crypto.discovery --state /var/lib/astral-crypto-discovery" in unit
    assert "--cpus=0.5" in unit and "testnet.env" not in unit and "/var/lib/astral-crypto," not in unit
    timer = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-discovery.timer").read_text()
    assert "OnCalendar=Sun *-*-* 01:30:00 UTC" in timer


def test_small_cap_track_is_separate_and_observation_only():
    from astral_stock_agent.crypto.universe import dynamic_universe

    class SmallClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.listing["SMLUSDT"] = NOW - 500 * DAY
            self.data["SMLUSDT"] = series("SMLUSDT", self.listing["SMLUSDT"], 500)

        def ticker_24h_all(self):
            rows = super().ticker_24h_all()
            for r in rows:
                if r["symbol"] == "SMLUSDT":
                    r["quoteVolume"] = "5000000"  # 5M USDT: small-cap range
            return rows

        def book_ticker_all(self):
            rows = super().book_ticker_all()
            for r in rows:
                if r["symbol"] == "SMLUSDT":
                    r.update(bidPrice="9.98", askPrice="10.00")  # ~20 bp: too wide for main, ok for small
            return rows

    snap = discover(SmallClient(), NOW)
    assert "SMLUSDT" not in [r["symbol"] for r in snap["results"]]
    small = snap["small_track"]
    assert small["observation_only"] is True and small["slippage_bps"] == "30"
    assert small["thresholds"]["min_history_days"] == 365
    assert [r["symbol"] for r in small["results"]] == ["SMLUSDT"]
    # the dynamic universe never sees the small track, even if it passes
    small["results"][0]["status"] = "review"
    snaps = [snap, {**snap, "generated_ms": NOW + 7 * DAY}]
    assert "SMLUSDT" not in dynamic_universe(snaps, core=["BTCUSDT", "ETHUSDT"], max_alts=3,
                                             as_of_ms=NOW + 7 * DAY)
    body = render(snap)
    assert "소형 종목 트랙 (관찰 전용·거래 안 함" in body and "SMLUSDT" in body
    assert "슬리피지 0.3%" in body
