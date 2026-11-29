"""Walk-forward selection and market-regime breakdown (research only).

Walk-forward: at each UTC year boundary Y, pick the candidate with the best
Sharpe over the previous ``train_years`` (ties: higher CAGR), then trade ONLY
year Y with it, starting flat (entry costs included). Chained yearly returns
are the out-of-sample record of the *selection process*, which is what an
automatic strategy chooser would actually have earned.

Regimes: each bar is labelled from BTC's previous close — bull (above its
200-day SMA and up over 30 days), bear (below and down) or sideways (mixed).

    python -m astral_stock_agent.crypto.research_wf --symbols BTCUSDT ETHUSDT ... \\
        --interval 1d --start 2018-03-01 --cache DIR --out result.json
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
from pathlib import Path

from .backtest import CostModel, run_backtest
from .binance_data import INTERVAL_MS, PublicClient
from .research_cli import load_bars
from .strategies import default_candidates


def _ms(year):
    return int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _year(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).year


def walk_forward(bars, rules, interval, *, costs, train_years=2, candidates=None):
    candidates = candidates or default_candidates(interval)
    first = min(b.open_time for v in bars.values() for b in v)
    last = max(b.open_time for v in bars.values() for b in v)
    first_full = _year(first) + (1 if first > _ms(_year(first)) else 0)
    years, chained, curve, peak, mdd = [], Decimal(1), [], 1.0, 0.0
    for year in range(first_full + train_years, _year(last) + 1):
        train = []
        for spec in candidates:
            m, *_ = run_backtest(spec, bars, rules, interval, costs=costs,
                                 start_ms=_ms(year - train_years), end_ms=_ms(year) - 1)
            train.append(((m.get("sharpe") or -99, m.get("cagr") or -99), spec, m))
        _, chosen, train_m = max(train, key=lambda x: x[0])
        m, oos_curve, *_ = run_backtest(chosen, bars, rules, interval, costs=costs,
                                        start_ms=_ms(year), end_ms=_ms(year + 1) - 1)
        if m.get("insufficient"):
            continue
        for t, e in oos_curve:
            value = float(chained) * float(e) / 10_000
            curve.append((t, value))
            peak = max(peak, value)
            mdd = max(mdd, 1 - value / peak)
        chained *= Decimal(str(m["final_equity"])) / Decimal(10_000)
        years.append({"year": year, "chosen": chosen["id"], "train_sharpe": train_m.get("sharpe"),
                      "oos_return": m["total_return"], "oos_max_drawdown": m["max_drawdown"],
                      "oos_sharpe": m.get("sharpe")})
    rets = [curve[i][1] / curve[i - 1][1] - 1 for i in range(1, len(curve))]
    per_year = 365 * 86_400_000 / INTERVAL_MS[interval]
    sharpe = None
    if len(rets) > 2:
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        sharpe = round(mean / sd * math.sqrt(per_year), 2) if sd > 0 else None
    span = (curve[-1][0] - curve[0][0]) / (365 * 86_400_000) if len(curve) > 1 else 0
    total = float(chained) - 1
    return {"years": years, "total_return": round(total, 4),
            "cagr": round((1 + total) ** (1 / span) - 1, 4) if span > 0 and total > -1 else None,
            "max_drawdown": round(mdd, 4), "sharpe": sharpe, "train_years": train_years}


def fixed_yearly(spec, bars, rules, interval, *, costs, years):
    out = {}
    for year in years:
        m, *_ = run_backtest(spec, bars, rules, interval, costs=costs,
                             start_ms=_ms(year), end_ms=_ms(year + 1) - 1)
        out[year] = None if m.get("insufficient") else m["total_return"]
    return out


def regimes(btc_daily):
    """{utc_day_ms: 'bull'|'bear'|'sideways'} decided from the previous close."""
    labels, closes = {}, [float(b.close) for b in btc_daily]
    for i in range(201, len(btc_daily)):
        prev = closes[i - 1]
        sma = sum(closes[i - 201:i - 1]) / 200
        up = prev > closes[i - 31]
        labels[btc_daily[i].open_time] = ("bull" if prev > sma and up else
                                          "bear" if prev < sma and not up else "sideways")
    return labels


def regime_breakdown(curve, labels):
    """Annualised return and share of time per regime for an equity curve."""
    buckets = {}
    for i in range(1, len(curve)):
        label = labels.get(curve[i][0] // 86_400_000 * 86_400_000)
        if label is None:
            continue
        b = buckets.setdefault(label, [0.0, 0, set()])
        b[0] += math.log(float(curve[i][1]) / float(curve[i - 1][1]))
        b[1] += 1
        b[2].add(curve[i][0] // 86_400_000)
    total_days = sum(len(d) for *_, d in buckets.values()) or 1
    out = {}
    for k, (s, n, days) in sorted(buckets.items()):
        out[k] = {"days_share": round(len(days) / total_days, 3),
                  "annualised_return": round(math.exp(s / len(days) * 365) - 1, 3)}
    return out


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    p.add_argument("--interval", default="1d")
    p.add_argument("--start", default="2018-03-01")
    p.add_argument("--train-years", type=int, default=2)
    p.add_argument("--cache")
    p.add_argument("--out")
    a = p.parse_args(argv)
    client = PublicClient()
    server = client.server_time()
    start = int(datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc).timestamp() * 1000)
    rules = {s: client.symbol_rules(s) for s in a.symbols}
    bars = {s: load_bars(client, s, a.interval, start, server, a.cache) for s in a.symbols}
    btc = load_bars(client, "BTCUSDT", "1d", start, server, a.cache)
    costs = CostModel()
    wf = walk_forward(bars, rules, a.interval, costs=costs, train_years=a.train_years)
    years = [y["year"] for y in wf["years"]]
    labels = regimes(btc)
    fixed = {}
    for spec in default_candidates(a.interval):
        m, curve, *_ = run_backtest(spec, bars, rules, a.interval, costs=costs,
                                    start_ms=_ms(years[0]) if years else None)
        fixed[spec["id"]] = {"cagr": m.get("cagr"), "max_drawdown": m.get("max_drawdown"),
                             "sharpe": m.get("sharpe"), "fills": m.get("fills"),
                             "yearly": fixed_yearly(spec, bars, rules, a.interval, costs=costs,
                                                    years=years),
                             "regimes": regime_breakdown(curve, labels)}
    result = {"symbols": a.symbols, "interval": a.interval, "start": a.start,
              "walk_forward": wf, "fixed_over_same_years": fixed}
    text = json.dumps(result, indent=1)
    if a.out:
        Path(a.out).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
