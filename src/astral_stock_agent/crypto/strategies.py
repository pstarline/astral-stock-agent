"""Explainable single-asset signal rules → target exposure in [0, 1].

``decide(spec, bars)`` returns one target per bar, using ONLY bars[: i + 1]
for element i (no look-ahead). The target is acted on at the next bar's open.
These are research hypotheses; none is validated or approved for operation.
"""
from decimal import Decimal
import hashlib
import json
import math

from .binance_data import INTERVAL_MS

STRATEGIES = ("buy_hold", "sma_trend", "tsmom", "donchian", "ma_cross", "ma_ensemble")
_PARAMS = {
    "buy_hold": set(),
    "sma_trend": {"window"},
    "tsmom": {"lookback"},
    "donchian": {"entry", "exit"},
    "ma_cross": {"fast", "slow"},
    "ma_ensemble": {"base"},  # windows base*(1,2,4,10,20) days, e.g. base 5 -> 5..100
}
_OPTIONAL = {"vol_target", "vol_window"}


def validate_spec(spec):
    if set(spec) != {"id", "version", "rule", "params"}:
        raise ValueError("spec needs exactly id, version, rule, params")
    rule, params = spec["rule"], spec["params"]
    if rule not in STRATEGIES:
        raise ValueError("unknown rule")
    keys = set(params)
    if not _PARAMS[rule] <= keys or keys - _PARAMS[rule] - _OPTIONAL:
        raise ValueError("invalid params for rule")
    for key, value in params.items():
        if key == "vol_target":
            if not (type(value) in (int, float) and 0 < value <= 5):
                raise ValueError("vol_target must be in (0, 5]")
        elif type(value) is not int or not 2 <= value <= 2000:
            raise ValueError(f"{key} must be an int in [2, 2000]")
    if ("vol_target" in params) != ("vol_window" in params):
        raise ValueError("vol_target and vol_window go together")
    if type(spec["version"]) is not int or spec["version"] < 1:
        raise ValueError("version must be a positive int")
    return spec


def spec_hash(spec):
    raw = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _raw(rule, params, closes, highs, lows):
    n = len(closes)
    out = [None] * n
    if rule == "buy_hold":
        return [1.0] * n
    if rule == "sma_trend":
        w = params["window"]
        running = 0.0
        for i, c in enumerate(closes):
            running += c
            if i >= w:
                running -= closes[i - w]
            if i >= w - 1:
                out[i] = 1.0 if c > running / w else 0.0
        return out
    if rule == "tsmom":
        lb = params["lookback"]
        for i in range(lb, n):
            out[i] = 1.0 if closes[i] > closes[i - lb] else 0.0
        return out
    if rule == "ma_cross":
        fast, slow = params["fast"], params["slow"]
        if fast >= slow:
            raise ValueError("ma_cross needs fast < slow")
        for i in range(slow - 1, n):
            out[i] = 1.0 if (sum(closes[i - fast + 1:i + 1]) / fast
                             > sum(closes[i - slow + 1:i + 1]) / slow) else 0.0
        return out
    if rule == "ma_ensemble":
        # graded exposure = share of moving averages the close is above
        windows = [params["base"] * k for k in (1, 2, 4, 10, 20)]
        for i in range(windows[-1] - 1, n):
            votes = sum(closes[i] > sum(closes[i - w + 1:i + 1]) / w for w in windows)
            out[i] = votes / len(windows)
        return out
    if rule == "donchian":
        entry, exit_ = params["entry"], params["exit"]
        state = 0.0
        for i in range(n):
            if i < max(entry, exit_):
                continue
            if closes[i] > max(highs[i - entry:i]):
                state = 1.0
            elif closes[i] < min(lows[i - exit_:i]):
                state = 0.0
            out[i] = state
        return out
    raise ValueError("unknown rule")


def decide(spec, bars, interval):
    validate_spec(spec)
    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    params = spec["params"]
    raw = _raw(spec["rule"], params, closes, highs, lows)
    if "vol_target" in params:
        window = params["vol_window"]
        per_year = 365 * 86_400_000 / INTERVAL_MS[interval]
        for i in range(len(raw)):
            if raw[i] is None:
                continue
            if i < window:
                raw[i] = None
                continue
            rets = [math.log(closes[j] / closes[j - 1]) for j in range(i - window + 1, i + 1)]
            mean = sum(rets) / window
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (window - 1)) * math.sqrt(per_year)
            raw[i] = raw[i] * min(1.0, params["vol_target"] / vol) if vol > 0 else raw[i]
    return [None if x is None else Decimal(str(round(x, 2))) for x in raw]


def default_candidates(interval="1d"):
    """Small, fixed, pre-declared research grid (not optimized).

    Windows are declared in DAYS and converted to bars, so a 4h candidate
    looks back over the same calendar span as its daily twin; ids stay the same.
    """
    k = 86_400_000 // INTERVAL_MS[interval]
    specs = [{"id": "buy_hold", "version": 1, "rule": "buy_hold", "params": {}}]
    for w in (50, 100, 200):
        specs.append({"id": f"sma{w}", "version": 1, "rule": "sma_trend",
                      "params": {"window": w * k}})
    for lb in (30, 90):
        specs.append({"id": f"tsmom{lb}", "version": 1, "rule": "tsmom",
                      "params": {"lookback": lb * k}})
    specs.append({"id": "donchian20_10", "version": 1, "rule": "donchian",
                  "params": {"entry": 20 * k, "exit": 10 * k}})
    specs.append({"id": "sma100_vt60", "version": 1, "rule": "sma_trend",
                  "params": {"window": 100 * k, "vol_target": 0.6, "vol_window": 30 * k}})
    return specs
