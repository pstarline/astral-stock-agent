"""Role ④: daily market overview and tradable-candidate screen (public data only).

No orders, no strategy changes, no paid APIs or AI calls. Output is a private
write-once JSON snapshot per UTC day plus one Korean Telegram summary. The
candidate list is a screen for research, never an automatic universe change
(see the survivorship-bias finding in docs/STATUS.md).

    python -m astral_stock_agent.crypto.market_scan --state DIR [--init]
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

from ..delivery import DeliveryError, Outbox, Telegram
from .binance_data import BinanceDataError, PublicClient
from .report import kst

DAY = 86_400_000
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "EUR", "AEUR", "EURI", "USDE",
           "PYUSD", "USD1", "RLUSD", "XUSD", "BFUSD", "USDS", "RWUSD", "U", "GBP", "TRY", "BRL",
           "PAXG", "XAUT"}  # gold-pegged tokens are excluded with the stablecoins
LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR")
SCREEN = {"min_quote_volume": 10_000_000, "max_spread_bps": 10, "min_age_days": 365,
          "max_candidates": 15, "age_checks": 40}


def _f(x):
    return float(Decimal(str(x)))


def overview(client, symbol, now_ms):
    bars = client.klines(symbol, "1d", start_ms=now_ms - 230 * DAY, limit=230)
    closes = [_f(b.close) for b in bars if b.close_time < now_ms]
    if len(closes) < 201:
        raise BinanceDataError("stale", f"{symbol} history too short for overview")
    last = closes[-1]
    sma200 = sum(closes[-200:]) / 200
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 30, len(closes))]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(365)
    up30 = last > closes[-31]
    regime = "bull" if last > sma200 and up30 else "bear" if last < sma200 and not up30 else "sideways"
    return {"symbol": symbol, "close": round(last, 2),
            "ret_1d": round(last / closes[-2] - 1, 4), "ret_7d": round(last / closes[-8] - 1, 4),
            "ret_30d": round(last / closes[-31] - 1, 4),
            "vs_sma200": round(last / sma200 - 1, 4), "vol_30d_ann": round(vol, 3),
            "regime": regime}


def _stable_like(row):
    try:
        last, high, low = _f(row["lastPrice"]), _f(row["highPrice"]), _f(row["lowPrice"])
    except (KeyError, ValueError, ArithmeticError):
        return False
    return 0.97 <= last <= 1.03 and low > 0 and high / low < 1.02


def screen(client, now_ms, params=SCREEN):
    excluded = {"not_usdt_or_not_trading": 0, "stablecoin": 0, "leveraged_token": 0,
                "low_volume": 0, "wide_spread": 0, "too_new": 0}
    liquid = []
    for row in client.ticker_24h_all():
        sym = row.get("symbol", "")
        # Binance lists some pairs with non-ASCII names (e.g. CJK meme tokens); one such
        # symbol makes a batched exchangeInfo request fail, so only A-Z/0-9 pairs qualify.
        if not sym.endswith("USDT") or not (sym.isascii() and sym.isalnum() and sym.isupper()):
            excluded["not_usdt_or_not_trading"] += 1
        elif _f(row.get("quoteVolume", 0)) < params["min_quote_volume"]:
            excluded["low_volume"] += 1
        elif params.get("max_quote_volume") and _f(row["quoteVolume"]) >= params["max_quote_volume"]:
            excluded["above_range"] = excluded.get("above_range", 0) + 1  # small-cap track only
        else:
            liquid.append(row)
    info = {s["symbol"]: s for s in client.exchange_info_many([r["symbol"] for r in liquid])}
    books = {b["symbol"]: b for b in client.book_ticker_all()}
    passing = []
    for row in liquid:
        sym = row["symbol"]
        meta = info.get(sym)
        if (meta is None or meta.get("status") != "TRADING"
                or meta.get("isSpotTradingAllowed") is not True or meta.get("quoteAsset") != "USDT"):
            excluded["not_usdt_or_not_trading"] += 1
            continue
        base = meta.get("baseAsset", sym[:-4])
        if base in STABLES or _stable_like(row):
            excluded["stablecoin"] += 1
            continue
        if base.endswith(LEVERAGED_SUFFIXES) and len(base) > 4:
            excluded["leveraged_token"] += 1
            continue
        qv = _f(row["quoteVolume"])
        book = books.get(sym, {})
        try:
            bid, ask = _f(book["bidPrice"]), _f(book["askPrice"])
            spread = (ask - bid) / ((ask + bid) / 2) * 10_000
        except (KeyError, ValueError, ZeroDivisionError):
            spread = float("inf")
        if spread > params["max_spread_bps"]:
            excluded["wide_spread"] += 1
            continue
        passing.append({"symbol": sym, "quote_volume_24h": round(qv), "spread_bps": round(spread, 2),
                        "change_24h": round(_f(row.get("priceChangePercent", 0)) / 100, 4)})
    passing.sort(key=lambda x: -x["quote_volume_24h"])
    candidates = []
    for item in passing[:params["age_checks"]]:
        first = client.klines(item["symbol"], "1d", start_ms=0, limit=1)
        age = (now_ms - first[0].open_time) // DAY if first else 0
        if age < params["min_age_days"]:
            excluded["too_new"] += 1
            continue
        candidates.append({**item, "listed_days": age})
        if len(candidates) >= params["max_candidates"]:
            break
    return {"candidates": candidates, "excluded": excluded, "params": params}


def snapshot(client, now_ms):
    return {"schema": "market-scan-v1", "generated_ms": now_ms,
            "overview": [overview(client, s, now_ms) for s in ("BTCUSDT", "ETHUSDT")],
            "screen": screen(client, now_ms)}


REGIME_KO = {"bull": "상승", "bear": "하락", "sideways": "횡보"}


def _pct(x):
    return f"{x * 100:+.1f}%"


def render(snap):
    lines = [f"[시장 분석 · Binance 현물] {kst(snap['generated_ms'])}", "", "시장 개요(일봉 종가 기준):"]
    for o in snap["overview"]:
        lines.append(f"- {o['symbol'][:-4]} {o['close']:,.2f} · 1일 {_pct(o['ret_1d'])} · 7일 "
                     f"{_pct(o['ret_7d'])} · 30일 {_pct(o['ret_30d'])}")
        lines.append(f"  200일선 대비 {_pct(o['vs_sma200'])} · 30일 변동성(연) {o['vol_30d_ann'] * 100:.0f}% "
                     f"· 국면 {REGIME_KO[o['regime']]}")
    sc = snap["screen"]
    p = sc["params"]
    lines += ["", f"유동성 후보 (24h 거래대금 ≥ {p['min_quote_volume'] / 1e6:.0f}M USDT, 스프레드 ≤ "
                  f"{p['max_spread_bps']}bp, 상장 {p['min_age_days']}일 이상):"]
    for c in sc["candidates"][:10]:
        lines.append(f"- {c['symbol']} 거래대금 {c['quote_volume_24h'] / 1e6:,.0f}M · 스프레드 "
                     f"{c['spread_bps']}bp · 24h {_pct(c['change_24h'])}")
    if not sc["candidates"]:
        lines.append("- 조건을 만족하는 거래쌍 없음")
    ex = sc["excluded"]
    lines.append(f"제외: 저유동성 {ex['low_volume']} · 스프레드 {ex['wide_spread']} · 신규상장 "
                 f"{ex['too_new']} · 스테이블 {ex['stablecoin']} · 레버리지 {ex['leveraged_token']}")
    lines += ["", "※ 공개 시세 기반 참고 정보입니다. 후보 목록은 자동 편입·주문 대상이 아니며 "
                  "전략 변경은 별도 검증과 승인이 필요합니다."]
    return "\n".join(lines)


def run(state_dir, client, *, now_ms, sender):
    state = Path(state_dir)
    day = datetime.fromtimestamp(now_ms / 1000, timezone.utc).date().isoformat()
    path = state / f"scan-{day}.json"
    if path.exists():
        snap = json.loads(path.read_text())
    else:
        snap = snapshot(client, now_ms)
        tmp = state / f".scan-{day}.tmp"
        tmp.write_text(json.dumps(snap, sort_keys=True))
        os.replace(tmp, path)
    outbox = Outbox(state / "market.sqlite")
    body = render(snap)
    key = f"market:{day}:{hashlib.sha256(body.encode()).hexdigest()[:12]}"
    try:
        if outbox.enqueue(key, body) and sender is not None:
            outbox.deliver(key, sender)
    except DeliveryError:
        return {"status": "delivery_unconfirmed", "day": day}
    return {"status": "ok", "day": day, "candidates": len(snap["screen"]["candidates"])}


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(prog="crypto-market-scan")
    p.add_argument("--state", required=True)
    p.add_argument("--init", action="store_true")
    a = p.parse_args(argv)
    if environ.get("GITHUB_ACTIONS"):
        print("refused in CI", file=sys.stderr)
        return 2
    if a.init:
        Outbox(Path(a.state) / "market.sqlite", create=True)
        print(json.dumps({"initialized": True}))
        return 0
    sender = None
    if environ.get("CRYPTO_REPORTING_ENABLED") == "true":
        sender = Telegram(environ.get("TELEGRAM_BOT_TOKEN"), environ.get("TELEGRAM_CHAT_ID"))
    try:
        out = run(a.state, PublicClient(), now_ms=int(time.time() * 1000), sender=sender)
    except BinanceDataError as error:
        print(json.dumps({"status": "data_error", "code": error.code}))
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
