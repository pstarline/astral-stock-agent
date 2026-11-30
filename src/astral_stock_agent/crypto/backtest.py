"""Portfolio backtest that reuses the exact Paper accounting and risk gate.

Decision from bars closed up to T, fill at the open of the bar starting at T,
fees in received asset, adverse slippage, exchange lot/notional filters. Equal
signal weight per tradable symbol (signal / N_t), times ``exposure`` (capital
fraction the strategy may use; the rest stays cash). Hypothetical research only.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import math

from .binance_data import INTERVAL_MS
from .risk import MarketCheck, gate
from .spot_paper import SpotPortfolio, plan_rebalance
from .strategies import decide, spec_hash

ZERO = Decimal(0)


@dataclass(frozen=True)
class CostModel:
    fee_rate: Decimal = Decimal("0.001")   # Binance spot base taker/maker 0.1%
    slippage_bps: Decimal = Decimal("5")


def _utc_day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date()


def run_backtest(spec, bars_by_symbol, rules, interval, *, initial_cash=Decimal(10_000),
                 costs=CostModel(), limits=None, band=Decimal("0.05"),
                 start_ms=None, end_ms=None, exposure=Decimal(1)):
    symbols = sorted(bars_by_symbol)
    quote = {rules[s].quote_asset for s in symbols}
    if len(quote) != 1:
        raise ValueError("one quote asset per backtest")
    decisions = {s: decide(spec, bars_by_symbol[s], interval) for s in symbols}
    index = {s: {b.open_time: i for i, b in enumerate(bars_by_symbol[s])} for s in symbols}
    times = sorted({b.open_time for s in symbols for b in bars_by_symbol[s]})
    if start_ms is not None:
        times = [t for t in times if t >= start_ms]
    if end_ms is not None:
        times = [t for t in times if t <= end_ms]
    pf = SpotPortfolio(quote.pop(), Decimal(initial_cash))
    curve, fills, last_close = [], [], {}
    peak = day_start = Decimal(initial_cash)
    day, latched, exposure_sum = None, False, ZERO
    for t in times:
        opens = {}
        targets, checks = {}, {}
        for s in symbols:
            i = index[s].get(t)
            if i is None or i == 0:
                continue
            bar, prev = bars_by_symbol[s][i], bars_by_symbol[s][i - 1]
            opens[s] = bar.open
            signal = decisions[s][i - 1]
            targets[s] = ZERO if signal is None else signal
            checks[s] = MarketCheck(0, None, prev.close / prev.open - 1)
        if not opens:
            continue
        # Equal weight across symbols tradable at t (later listings join when
        # they have a prior closed bar); avoids parking cash for unlisted pairs.
        targets = {s: w / len(opens) * Decimal(exposure) for s, w in targets.items()}
        marks = {**last_close, **opens}
        equity = pf.equity(marks)
        if _utc_day(t) != day:
            day, day_start = _utc_day(t), equity
        current = pf.weights(marks)
        if limits is not None:
            decision = gate(targets, current=current, limits=limits, equity=equity,
                            day_start_equity=day_start, peak_equity=peak, checks=checks,
                            drawdown_latched=latched)
            latched = latched or decision.flatten
            targets = decision.targets
        tradeable = {s: targets.get(s, current.get(s, ZERO)) for s in opens}
        held_elsewhere = {s: w for s, w in current.items() if s not in opens}
        intents, _ = plan_rebalance(pf, {**held_elsewhere, **tradeable},
                                    marks, rules, band=band,
                                    slippage_bps=costs.slippage_bps, fee_rate=costs.fee_rate)
        for intent in intents:
            if intent.symbol not in opens:
                continue
            fill = pf.apply(intent, open_price=opens[intent.symbol],
                            base_asset=rules[intent.symbol].base_asset,
                            fee_rate=costs.fee_rate, slippage_bps=costs.slippage_bps)
            fills.append((t, fill))
        for s in symbols:
            i = index[s].get(t)
            if i is not None:
                last_close[s] = bars_by_symbol[s][i].close
        equity = pf.equity(last_close)
        peak = max(peak, equity)
        exposure_sum += sum(pf.weights(last_close).values(), ZERO)
        curve.append((t, equity))
    metrics = compute_metrics(curve, fills, interval, initial_cash=Decimal(initial_cash))
    metrics["slippage_quote_est"] = round(sum(float(f.notional) for _, f in fills)
                                          * float(costs.slippage_bps) / 10_000, 2)
    metrics["avg_exposure"] = float(exposure_sum / len(curve)) if curve else 0.0
    metrics["drawdown_latched"] = latched
    metrics.update(strategy=spec["id"], version=spec["version"], spec_hash=spec_hash(spec),
                   symbols=symbols, interval=interval,
                   fee_rate=str(costs.fee_rate), slippage_bps=str(costs.slippage_bps),
                   risk_label=limits.label if limits else "none")
    return metrics, curve, fills, pf


def compute_metrics(curve, fills, interval, *, initial_cash):
    if len(curve) < 2:
        return {"bars": len(curve), "insufficient": True}
    values = [float(e) for _, e in curve]
    rets = [values[i] / values[i - 1] - 1 for i in range(1, len(values))]
    per_year = 365 * 86_400_000 / INTERVAL_MS[interval]
    years = (curve[-1][0] - curve[0][0]) / (365 * 86_400_000)
    total = values[-1] / float(initial_cash) - 1
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) if len(rets) > 1 else 0
    downside = math.sqrt(sum(min(r, 0) ** 2 for r in rets) / len(rets))
    peak, mdd = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        mdd = max(mdd, 1 - v / peak)
    sells = [f.realized_pnl for _, f in fills if f.side == "SELL"]
    wins = [float(p) for p in sells if p > 0]
    losses = [float(p) for p in sells if p <= 0]
    return {
        "bars": len(curve),
        "start": _utc_day(curve[0][0]).isoformat(), "end": _utc_day(curve[-1][0]).isoformat(),
        "final_equity": round(values[-1], 2),
        "total_return": round(total, 4),
        "cagr": round((1 + total) ** (1 / years) - 1, 4) if years > 0 and total > -1 else None,
        "max_drawdown": round(mdd, 4),
        "sharpe": round(mean / sd * math.sqrt(per_year), 2) if sd > 0 else None,
        "sortino": round(mean / downside * math.sqrt(per_year), 2) if downside > 0 else None,
        "fills": len(fills), "closing_sells": len(sells),
        "win_rate": round(len(wins) / len(sells), 3) if sells else None,
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "payoff_ratio": (round((sum(wins) / len(wins)) / (-sum(losses) / len(losses)), 2)
                         if wins and losses and sum(losses) < 0 else None),
        "fees_quote": round(sum(float(f.fee_quote) for _, f in fills), 2),
    }


def split_ms(bars_by_symbol, fraction=0.6):
    """Common time at ``fraction`` of the shared history (IS/OOS boundary)."""
    times = sorted({b.open_time for bars in bars_by_symbol.values() for b in bars})
    return times[int(len(times) * fraction)]
