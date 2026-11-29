"""Fetch Binance public daily/4h bars and compare pre-declared candidates.

    python -m astral_stock_agent.crypto.research_cli --symbols BTCUSDT ETHUSDT \
        --interval 1d --start 2019-01-01 --cache ./.cache/binance --out result.json

Runs on a research machine or CI-free sandbox, never on the 1GB Paper host by
default. Output is hypothetical research, not an operating approval.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

from .backtest import CostModel, run_backtest, split_ms
from .binance_data import Bar, PublicClient, clean_bars, fetch_bars
from .risk import RESEARCH_LIMITS
from .strategies import default_candidates


def _cache_path(cache, symbol, interval):
    return Path(cache) / f"{symbol}_{interval}.json"


def load_bars(client, symbol, interval, start_ms, server_ms, cache=None):
    if cache:
        path = _cache_path(cache, symbol, interval)
        if path.exists():
            rows = json.loads(path.read_text())
            bars = [Bar(r[0], r[1], *(Decimal(x) for x in r[2:8]), r[8]) for r in rows]
            if bars and bars[0].open_time <= start_ms:
                tail = fetch_bars(client, symbol, interval, start_ms=bars[-1].open_time + 1,
                                  server_time_ms=server_ms, strict=False) \
                    if bars[-1].close_time < server_ms else []
                bars = clean_bars([b for b in bars if b.close_time < server_ms] + tail, interval)[0]
                _save(path, bars)
                return [b for b in bars if b.open_time >= start_ms]
    bars = fetch_bars(client, symbol, interval, start_ms=start_ms, server_time_ms=server_ms,
                      strict=False)  # research: maintenance bars dropped, see clean_bars
    if cache:
        Path(cache).mkdir(parents=True, exist_ok=True)
        _save(_cache_path(cache, symbol, interval), bars)
    return bars


def _save(path, bars):
    path.write_text(json.dumps([[b.open_time, b.close_time, str(b.open), str(b.high), str(b.low),
                                 str(b.close), str(b.volume), str(b.quote_volume), b.trades]
                                for b in bars]))


def compare(bars, rules, interval, *, costs, fraction=0.6):
    boundary = split_ms(bars, fraction)
    rows = []
    for spec in default_candidates():
        for label, kwargs in (("full", {}), ("in_sample", {"end_ms": boundary - 1}),
                              ("out_of_sample", {"start_ms": boundary})):
            for risk in (None, RESEARCH_LIMITS):
                m, *_ = run_backtest(spec, bars, rules, interval, costs=costs, limits=risk, **kwargs)
                m["period"] = label
                rows.append(m)
    return rows


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    p.add_argument("--interval", default="1d")
    p.add_argument("--start", default="2019-01-01")
    p.add_argument("--cache")
    p.add_argument("--out")
    p.add_argument("--fee", default="0.001")
    p.add_argument("--slippage-bps", default="5")
    a = p.parse_args(argv)
    client = PublicClient()
    server = client.server_time()
    start = int(datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc).timestamp() * 1000)
    rules = {s: client.symbol_rules(s) for s in a.symbols}
    bars = {s: load_bars(client, s, a.interval, start, server, a.cache) for s in a.symbols}
    rows = compare(bars, rules, a.interval,
                   costs=CostModel(Decimal(a.fee), Decimal(a.slippage_bps)))
    text = json.dumps(rows, indent=1)
    if a.out:
        Path(a.out).write_text(text)
    cols = ("strategy", "period", "risk_label", "total_return", "cagr", "max_drawdown",
            "sharpe", "sortino", "fills", "win_rate", "profit_factor", "fees_quote", "avg_exposure")
    print("\t".join(cols))
    for r in rows:
        print("\t".join(str(r.get(c)) if c != "avg_exposure" else f"{r[c]:.2f}" for c in cols))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
