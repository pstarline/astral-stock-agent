"""Independent risk gate between strategy targets and order planning.

Strategies propose target weights; this layer alone decides what may trade.
Limits must be supplied explicitly. Values used in Paper/backtests are
research settings, NOT approved live-trading limits (those need the user).
"""
from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal(0)
LIMIT_FIELDS = ("label", "max_asset_weight", "max_gross_exposure", "max_positions",
                "daily_loss_limit", "max_drawdown", "max_data_age_ms",
                "max_spread_bps", "max_bar_move")


@dataclass(frozen=True)
class RiskLimits:
    label: str
    max_asset_weight: Decimal
    max_gross_exposure: Decimal
    max_positions: int
    daily_loss_limit: Decimal   # fraction of UTC-day starting equity
    max_drawdown: Decimal       # fraction from peak equity -> flatten + halt entries
    max_data_age_ms: int
    max_spread_bps: Decimal
    max_bar_move: Decimal       # |close/open - 1| of last closed bar

    @classmethod
    def from_dict(cls, data):
        if set(data) != set(LIMIT_FIELDS):
            raise ValueError("risk limits need exactly: " + ", ".join(LIMIT_FIELDS))
        if data["label"] not in ("research", "paper"):
            raise ValueError("only research/paper risk labels exist; live limits need approval")
        limits = cls(data["label"], *(Decimal(str(data[k])) if k not in ("max_positions", "max_data_age_ms")
                                       else int(data[k]) for k in LIMIT_FIELDS[1:]))
        for name in ("max_asset_weight", "max_gross_exposure"):
            if not 0 < getattr(limits, name) <= 1:
                raise ValueError(f"{name} must be in (0, 1] (no leverage)")
        for name in ("daily_loss_limit", "max_drawdown", "max_bar_move"):
            if not 0 < getattr(limits, name) < 1:
                raise ValueError(f"{name} must be in (0, 1)")
        if limits.max_positions < 1 or limits.max_data_age_ms < 1 or limits.max_spread_bps <= 0:
            raise ValueError("positions/age/spread limits must be positive")
        return limits


@dataclass(frozen=True)
class MarketCheck:
    data_age_ms: int
    spread_bps: Decimal | None  # None when no live book (backtest)
    last_bar_move: Decimal


@dataclass(frozen=True)
class RiskDecision:
    targets: dict
    entries_blocked: bool
    flatten: bool
    halted: bool
    reasons: tuple


def gate(targets, *, current, limits, equity, day_start_equity, peak_equity,
         checks, kill_switch=False, drawdown_latched=False):
    """Return the weights that may be pursued now plus a status record.

    * kill switch: no trading at all (targets = current).
    * per-symbol bad data (stale, wide spread, abnormal bar): hold that symbol.
    * daily loss breach: increases blocked, reductions allowed.
    * drawdown breach (or already latched): all targets 0 and entries halted
      until an operator explicitly clears the latch.
    """
    reasons = []
    if kill_switch:
        return RiskDecision(dict(current), True, False, True, ("kill switch active",))
    drawdown = ZERO if peak_equity <= 0 else 1 - equity / peak_equity
    if drawdown_latched or drawdown >= limits.max_drawdown:
        reasons.append(f"max drawdown {drawdown:.2%} >= {limits.max_drawdown:.0%}: flatten"
                       if not drawdown_latched else "drawdown latch set: flatten")
        out = {s: ZERO for s in set(current) | set(targets)}
        for s in list(out):
            if s in checks and _bad(checks[s], limits):
                out[s] = current.get(s, ZERO)
                reasons.append(f"{s}: data check failed, exit deferred")
        return RiskDecision(out, True, True, False, tuple(reasons))
    daily = ZERO if day_start_equity <= 0 else equity / day_start_equity - 1
    entries_blocked = daily <= -limits.daily_loss_limit
    if entries_blocked:
        reasons.append(f"daily loss {daily:.2%} breached -{limits.daily_loss_limit:.0%}: entries blocked")
    out = {}
    for s in sorted(set(targets) | set(current)):
        cur, want = current.get(s, ZERO), min(Decimal(targets.get(s, ZERO)), limits.max_asset_weight)
        check = checks.get(s)
        if check is None or _bad(check, limits):
            reasons.append(f"{s}: " + (_bad(check, limits) if check else "no market check") + "; hold")
            out[s] = cur
            continue
        out[s] = min(want, cur) if entries_blocked else want
    held = [s for s, w in out.items() if w > 0]
    if len(held) > limits.max_positions:
        keep = sorted(held, key=lambda s: (current.get(s, ZERO) > 0, out[s]), reverse=True)
        for s in keep[limits.max_positions:]:
            if current.get(s, ZERO) == 0:
                out[s] = ZERO
                reasons.append(f"{s}: max positions reached")
    gross = sum(out.values(), ZERO)
    if gross > limits.max_gross_exposure:
        scale = limits.max_gross_exposure / gross
        out = {s: (w * scale).quantize(Decimal("0.0001")) for s, w in out.items()}
        reasons.append("gross exposure scaled")
    return RiskDecision(out, entries_blocked, False, False, tuple(reasons))


def _bad(check, limits):
    if check.data_age_ms > limits.max_data_age_ms:
        return "market data stale"
    if check.spread_bps is not None and check.spread_bps > limits.max_spread_bps:
        return "spread too wide"
    if abs(check.last_bar_move) > limits.max_bar_move:
        return "abnormal bar move"
    return ""


RESEARCH_LIMITS = RiskLimits.from_dict({
    "label": "research", "max_asset_weight": "0.5", "max_gross_exposure": "1",
    "max_positions": 4, "daily_loss_limit": "0.05", "max_drawdown": "0.35",
    "max_data_age_ms": 15 * 60_000, "max_spread_bps": 20, "max_bar_move": "0.3",
})
