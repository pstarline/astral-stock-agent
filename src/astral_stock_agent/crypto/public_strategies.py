"""Role ③: publicly documented strategy rules, implemented independently.

Each candidate records its source, what the source states, and how this
implementation adapts it. Only rules described in published research are
used; no third-party code is copied. Every candidate is evaluated with the
same engine, costs and periods as the in-house ones. Inclusion here is not an
endorsement or an operating approval.

    python -m astral_stock_agent.crypto.public_strategies --cache DIR --out FILE
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from .backtest import CostModel, run_backtest, split_ms
from .binance_data import PublicClient
from .research_cli import load_bars
from .research_wf import fixed_yearly, regime_breakdown, regimes
from .strategies import validate_spec

DETZEL = ("Detzel, Liu, Strauss, Zhou, Zhu (2021), 'Learning and predictability via technical "
          "analysis: Evidence from bitcoin and stocks with hard-to-value fundamentals', Financial "
          "Management 50(1):107-137, doi:10.1111/fima.12310")
MOP = ("Moskowitz, Ooi, Pedersen (2012), 'Time series momentum', Journal of Financial "
       "Economics 104(2):228-250")
MM = "Moreira, Muir (2017), 'Volatility-managed portfolios', Journal of Finance 72(4):1611-1644"
LTW = ("Liu, Tsyvinski, Wu (2022), 'Common risk factors in cryptocurrency', Journal of Finance "
       "77(2):1133-1177, doi:10.1111/jofi.13119")

CANDIDATES = [
    {"spec": {"id": "pub_detzel_sma10", "version": 1, "rule": "sma_trend", "params": {"window": 10}},
     "source": DETZEL, "states": "price-to-MA ratios (5-100 day) forecast daily BTC returns; hold "
     "when price is above the MA, cash otherwise", "adaptation": "10-day MA, BTC+ETH equal weight"},
    {"spec": {"id": "pub_detzel_sma20", "version": 1, "rule": "sma_trend", "params": {"window": 20}},
     "source": DETZEL, "states": "as above", "adaptation": "20-day MA, BTC+ETH equal weight"},
    {"spec": {"id": "pub_detzel_ensemble", "version": 1, "rule": "ma_ensemble", "params": {"base": 5}},
     "source": DETZEL, "states": "as above (each MA tested separately)",
     "adaptation": "own combination: exposure = share of the 5/10/20/50/100-day MAs below price"},
    {"spec": {"id": "pub_golden_cross", "version": 1, "rule": "ma_cross",
              "params": {"fast": 50, "slow": 200}},
     "source": "widely published 50/200-day moving-average crossover (practitioner rule)",
     "states": "long while the 50-day MA is above the 200-day MA", "adaptation": "none"},
    {"spec": {"id": "pub_tsmom_12m", "version": 1, "rule": "tsmom", "params": {"lookback": 365}},
     "source": MOP, "states": "go long assets whose past 12-month excess return is positive "
     "(the paper also scales by volatility and allows shorts)",
     "adaptation": "12-month (365 calendar days) lookback, long/cash only, no vol scaling"},
    {"spec": {"id": "pub_volmanaged_hold", "version": 1, "rule": "buy_hold",
              "params": {"vol_target": 0.6, "vol_window": 30}},
     "source": MM, "states": "scale exposure inversely to recent realised variance",
     "adaptation": "long-only, exposure = min(1, 60% / 30-day realised vol) (vol, not variance)"},
]
DEFERRED = [{"source": LTW, "reason": "cross-sectional long-short momentum needs shorting and a "
             "broad, survivorship-free coin universe; not testable faithfully with BTC/ETH spot"}]
BASELINES = [
    {"id": "sma50", "version": 1, "rule": "sma_trend", "params": {"window": 50}},
    {"id": "tsmom30", "version": 1, "rule": "tsmom", "params": {"lookback": 30}},
    {"id": "buy_hold", "version": 1, "rule": "buy_hold", "params": {}},
]


def evaluate(bars, rules, *, costs=CostModel(), fraction=0.6, last_year=None):
    boundary = split_ms(bars, fraction)
    btc = bars.get("BTCUSDT")
    labels = regimes(btc) if btc else {}
    last_year = last_year or datetime.now(timezone.utc).year
    rows = []
    for item in [{"spec": s, "source": "in-house baseline"} for s in BASELINES] + CANDIDATES:
        spec = validate_spec(item["spec"])
        full, curve, *_ = run_backtest(spec, bars, rules, "1d", costs=costs)
        ins, *_ = run_backtest(spec, bars, rules, "1d", costs=costs, end_ms=boundary - 1)
        oos, *_ = run_backtest(spec, bars, rules, "1d", costs=costs, start_ms=boundary)
        rows.append({"id": spec["id"], "source": item["source"],
                     "adaptation": item.get("adaptation"),
                     "full": {k: full.get(k) for k in
                              ("cagr", "max_drawdown", "sharpe", "fills", "fees_quote")},
                     "in_sample_sharpe": ins.get("sharpe"), "out_of_sample_sharpe": oos.get("sharpe"),
                     "out_of_sample_mdd": oos.get("max_drawdown"),
                     "yearly": fixed_yearly(spec, bars, rules, "1d", costs=costs,
                                            years=range(2019, last_year + 1)),
                     "regimes": regime_breakdown(curve, labels)})
    return {"boundary_ms": boundary, "rows": rows, "deferred": DEFERRED}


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
    result = evaluate(bars, rules)
    text = json.dumps(result, indent=1)
    if a.out:
        Path(a.out).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
