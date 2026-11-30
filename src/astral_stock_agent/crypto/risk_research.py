"""Position-sizing research to inform (not set) live risk limits.

For each strategy and capital fraction (exposure), report the historical
backtest's CAGR, max drawdown, worst day/month, longest time under water and
how often a daily loss limit would have triggered; then a moving-block
bootstrap of the daily returns gives 1-year outcome percentiles.

    python -m astral_stock_agent.crypto.risk_research --cache DIR --out FILE

Research only: the numbers describe the past and resampled pasts, not a
promise. Choosing real limits is the user's decision.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import random

from .backtest import CostModel, run_backtest
from .binance_data import PublicClient
from .research_cli import load_bars

SPECS = [
    {"id": "sma50", "version": 1, "rule": "sma_trend", "params": {"window": 50}},
    {"id": "tsmom30", "version": 1, "rule": "tsmom", "params": {"lookback": 30}},
    {"id": "buy_hold", "version": 1, "rule": "buy_hold", "params": {}},
]
EXPOSURES = (Decimal(1), Decimal("0.5"), Decimal("0.3"))


def curve_stats(curve):
    values = [float(e) for _, e in curve]
    rets = [values[i] / values[i - 1] - 1 for i in range(1, len(values))]
    peak, peak_i, longest, mdd = values[0], 0, 0, 0.0
    for i, v in enumerate(values):
        if v >= peak:
            peak, peak_i = v, i
        else:
            longest = max(longest, i - peak_i)
            mdd = max(mdd, 1 - v / peak)
    months = {}
    for t, e in curve:
        key = datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m")
        months.setdefault(key, [float(e), float(e)])[1] = float(e)
    keys = sorted(months)
    monthly = [months[k][1] / (months[keys[i - 1]][1] if i else months[k][0]) - 1
               for i, k in enumerate(keys)]
    return {"max_drawdown": round(mdd, 4), "worst_day": round(min(rets), 4),
            "worst_month": round(min(monthly), 4), "longest_underwater_days": longest,
            "days_loss_over_3pct": sum(r <= -0.03 for r in rets),
            "days_loss_over_5pct": sum(r <= -0.05 for r in rets)}, rets


def bootstrap(rets, *, exposure_scale=1.0, horizon=365, block=20, paths=2000, seed=7):
    """Moving-block bootstrap of daily returns -> 1-year return / MDD percentiles.
    ``exposure_scale`` linearly rescales returns (ignores fee differences)."""
    rnd = random.Random(seed)
    finals, mdds = [], []
    n = len(rets)
    for _ in range(paths):
        value, peak, mdd, day = 1.0, 1.0, 0.0, 0
        while day < horizon:
            start = rnd.randrange(0, n - block)
            for r in rets[start:start + block]:
                value *= 1 + r * exposure_scale
                peak = max(peak, value)
                mdd = max(mdd, 1 - value / peak)
                day += 1
                if day >= horizon:
                    break
        finals.append(value - 1)
        mdds.append(mdd)
    finals.sort()
    mdds.sort()

    def pct(xs, q):
        return round(xs[min(len(xs) - 1, int(q * len(xs)))], 4)
    return {"return_p05": pct(finals, 0.05), "return_p50": pct(finals, 0.5),
            "return_p95": pct(finals, 0.95), "mdd_p50": pct(mdds, 0.5), "mdd_p95": pct(mdds, 0.95),
            "prob_loss": round(sum(f < 0 for f in finals) / len(finals), 3)}


def study(bars, rules, *, costs=CostModel(), specs=SPECS, exposures=EXPOSURES, paths=2000):
    rows = []
    for spec in specs:
        base_rets = None
        for exposure in exposures:
            m, curve, *_ = run_backtest(spec, bars, rules, "1d", costs=costs, exposure=exposure)
            stats, rets = curve_stats(curve)
            if base_rets is None:
                base_rets = rets  # first exposure is 1.0: bootstrap source
            rows.append({"strategy": spec["id"], "exposure": float(exposure), "cagr": m["cagr"],
                         "sharpe": m["sharpe"], "fees": m["fees_quote"], **stats,
                         "bootstrap_1y": bootstrap(base_rets, exposure_scale=float(exposure),
                                                   paths=paths)})
    return rows


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    p.add_argument("--start", default="2018-03-01")
    p.add_argument("--cache")
    p.add_argument("--out")
    a = p.parse_args(argv)
    client = PublicClient()
    server = client.server_time()
    start = int(datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc).timestamp() * 1000)
    rules = {s: client.symbol_rules(s) for s in a.symbols}
    bars = {s: load_bars(client, s, "1d", start, server, a.cache) for s in a.symbols}
    rows = study(bars, rules)
    text = json.dumps(rows, indent=1)
    if a.out:
        Path(a.out).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
