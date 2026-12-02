from decimal import Decimal as D
import json

from astral_stock_agent.crypto.binance_data import Bar
from astral_stock_agent.crypto.market_scan import main, overview, render, run, screen

DAY = 86_400_000
NOW = 1_795_934_000_000


def bars(start, n, drift):
    out, price = [], 100.0
    for i in range(n):
        t = start + i * DAY
        o, price = price, price * (1 + drift)
        out.append(Bar(t, t + DAY - 1, D(str(round(o, 6))), D(str(round(max(o, price), 6))),
                       D(str(round(min(o, price), 6))), D(str(round(price, 6))), D(1), D(1), 1))
    return out


def ticker(sym, qv, last="2", high="2.2", low="1.8", chg="3"):
    return {"symbol": sym, "quoteVolume": qv, "lastPrice": last, "highPrice": high,
            "lowPrice": low, "priceChangePercent": chg}


class FakeMarket:
    def __init__(self):
        self.tickers = [
            ticker("BTCUSDT", "500000000", "60000", "61000", "59000", "-1.0"),
            ticker("USDCUSDT", "600000000", "1.0001", "1.0003", "0.9998", "0"),
            ticker("NEWUSDT", "90000000", "5", "6", "4", "12"),
            ticker("WIDEUSDT", "20000000"),
            ticker("TINYUSDT", "1000"),
            ticker("HALTUSDT", "50000000"),
            ticker("ETHBTC", "9999", "0.03", "0.03", "0.03", "0"),
            ticker("币安人生USDT", "50000000"),  # real-world non-ASCII pair: must be skipped
        ]
        self.info_calls = []

    def ticker_24h_all(self):
        return self.tickers

    def book_ticker_all(self):
        return [{"symbol": "BTCUSDT", "bidPrice": "59999.99", "askPrice": "60000"},
                {"symbol": "NEWUSDT", "bidPrice": "4.999", "askPrice": "5.000"},
                {"symbol": "WIDEUSDT", "bidPrice": "1.95", "askPrice": "2.05"},
                {"symbol": "HALTUSDT", "bidPrice": "1.999", "askPrice": "2.000"},
                {"symbol": "USDCUSDT", "bidPrice": "1.0000", "askPrice": "1.0001"}]

    def exchange_info_many(self, symbols):
        self.info_calls.append(sorted(symbols))
        meta = {s: {"symbol": s, "status": "TRADING", "isSpotTradingAllowed": True,
                    "quoteAsset": "USDT", "baseAsset": s[:-4]} for s in symbols}
        if "HALTUSDT" in meta:
            meta["HALTUSDT"]["status"] = "BREAK"
        return list(meta.values())

    def klines(self, symbol, interval, *, start_ms, limit):
        if start_ms == 0:  # listing date probe
            return bars(NOW - (30 if symbol == "NEWUSDT" else 2000) * DAY, 1, 0)
        return bars(NOW - 229 * DAY - DAY // 2, limit, -0.002 if symbol == "BTCUSDT" else 0.003)


def test_overview_regime_and_returns():
    m = FakeMarket()
    btc = overview(m, "BTCUSDT", NOW)
    eth = overview(m, "ETHUSDT", NOW)
    assert btc["regime"] == "bear" and btc["vs_sma200"] < 0 and btc["ret_30d"] < 0
    assert eth["regime"] == "bull" and eth["vol_30d_ann"] >= 0


def test_screen_filters_and_only_queries_liquid_symbols():
    m = FakeMarket()
    out = screen(m, NOW)
    assert [c["symbol"] for c in out["candidates"]] == ["BTCUSDT"]
    ex = out["excluded"]
    assert ex["stablecoin"] == 1 and ex["too_new"] == 1 and ex["wide_spread"] == 1
    assert ex["low_volume"] == 1 and ex["not_usdt_or_not_trading"] == 3  # ETHBTC, non-ASCII, halted
    assert all(sym.isascii() for call in m.info_calls for sym in call)
    assert "TINYUSDT" not in m.info_calls[0]  # exchangeInfo only for pre-filtered pairs


def test_run_writes_one_snapshot_per_day_and_dedupes_report(tmp_path):
    state = tmp_path / "m"
    state.mkdir(mode=0o700)
    assert main(["--state", str(state), "--init"], {}) == 0

    class Sender:
        sent = []

        def send(self, body):
            self.sent.append(body)
            return "1"

    s = Sender()
    out = run(state, FakeMarket(), now_ms=NOW, sender=s)
    again = run(state, FakeMarket(), now_ms=NOW + 3_600_000, sender=s)
    assert out["status"] == again["status"] == "ok" and len(s.sent) == 1
    snaps = list(state.glob("scan-*.json"))
    assert len(snaps) == 1 and json.loads(snaps[0].read_text())["schema"] == "market-scan-v1"
    body = s.sent[0]
    assert "시장 분석" in body and "국면 하락" in body and "자동 편입·주문 대상이 아니며" in body


def test_render_handles_empty_candidates_and_ci_guard(tmp_path):
    snap = {"generated_ms": NOW, "overview": [], "screen": {
        "candidates": [], "params": {"min_quote_volume": 1e7, "max_spread_bps": 10, "min_age_days": 365},
        "excluded": {"low_volume": 0, "wide_spread": 0, "too_new": 0, "stablecoin": 0,
                     "leveraged_token": 0}}}
    assert "조건을 만족하는 거래쌍 없음" in render(snap)
    assert main(["--state", str(tmp_path)], {"GITHUB_ACTIONS": "true"}) == 2


def test_shipped_market_units():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    unit = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-market.service").read_text()
    assert "crypto.market_scan --state /var/lib/astral-crypto-market" in unit
    assert "/var/lib/astral-crypto," not in unit and "testnet.env" not in unit  # no keys, no worker data
    timer = (repo / "deploy" / "ncloud" / "crypto" / "astral-crypto-market.timer").read_text()
    assert "OnCalendar=*-*-* 00:10:00 UTC" in timer and "Persistent=true" in timer


def test_gold_pegged_tokens_are_excluded():
    from astral_stock_agent.crypto.market_scan import STABLES
    assert {"PAXG", "XAUT", "USDC"} <= STABLES
