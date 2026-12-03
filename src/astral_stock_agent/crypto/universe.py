"""Point-in-time dynamic trading universe from weekly discovery snapshots.

Rules (user-approved 2026-12-01, chosen by principle, not optimised):
* core pairs (BTC, ETH) are always in the universe;
* an alt joins after being a discovery "review" candidate in TWO consecutive
  snapshots, at most ``max_alts`` alts at once (earlier joiners keep priority);
* a member leaves after being absent from "review" in two consecutive
  snapshots;
* only snapshots generated at or before the decision time are used, so the
  universe never uses future information and is reproducible from files.

Weights: each alt gets min(per-alt cap, total-alt cap / k, 1 / n); the core
pairs share the remainder equally (k alts, n = core + k).
"""
from decimal import Decimal
import json
from pathlib import Path

SCHEMA = "discovery-v1"


def load_snapshots(directory):
    snaps = []
    for path in sorted(Path(directory).glob("discovery-*.json")):
        data = json.loads(path.read_text())
        if data.get("schema") != SCHEMA or type(data.get("generated_ms")) is not int:
            raise ValueError(f"unexpected discovery snapshot {path.name}")
        snaps.append(data)
    return sorted(snaps, key=lambda s: s["generated_ms"])


def dynamic_universe(snapshots, *, core, max_alts, as_of_ms):
    members, previous = [], set()
    for snap in snapshots:
        if snap["generated_ms"] > as_of_ms:
            break
        review = [r["symbol"] for r in snap["results"]
                  if r.get("status") == "review" and r["symbol"] not in core]
        current = set(review)
        members = [m for m in members if m in current or m in previous]
        for sym in review:
            if sym in previous and sym not in members and len(members) < max_alts:
                members.append(sym)
        previous = current
    return list(core) + members


def base_weights(universe, core, *, alt_each_cap, alt_total_cap):
    alts = [s for s in universe if s not in core]
    k, n = len(alts), len(universe)
    alt_w = min(Decimal(alt_each_cap), Decimal(alt_total_cap) / k, Decimal(1) / n) if k else Decimal(0)
    core_in = [s for s in universe if s in core]
    core_w = (Decimal(1) - alt_w * k) / len(core_in)
    return {s: (core_w if s in core else alt_w) for s in universe}


# -- small-cap momentum rotation (user-approved 2026-12-03, aggressive PAPER experiment) --

def small_track_pool(snapshots, *, as_of_ms):
    """Symbols evaluated in the small-cap track of the latest snapshot at or before
    ``as_of_ms`` (point-in-time). Empty when no such snapshot exists."""
    pool = []
    for snap in snapshots:
        if snap["generated_ms"] > as_of_ms:
            break
        track = snap.get("small_track")
        if track is not None:
            pool = [r["symbol"] for r in track["results"]]
    return pool


def _above_trend(closes, trend):
    return len(closes) >= trend and closes[-1] > sum(closes[-trend:]) / trend


def momentum_selection(closes, *, previous, rebalance, top_k, lookback, trend):
    """Long-only cross-sectional momentum (after Liu-Tsyvinski-Wu 2022, whose
    3-week crypto momentum was strongest; here long-only, top-k, no shorts).

    On a rebalance day: the ``top_k`` symbols with the highest ``lookback``-day
    return, counting only those with a positive return and a close above their
    ``trend``-day average. On other days: keep the previous picks that are
    still above their trend average (a broken trend exits; no replacement until
    the next rebalance)."""
    if rebalance:
        scored = []
        for sym, c in closes.items():
            if len(c) <= max(lookback, trend):
                continue
            ret = c[-1] / c[-1 - lookback] - 1
            if ret > 0 and _above_trend(c, trend):
                scored.append((ret, sym))
        return [sym for _, sym in sorted(scored, reverse=True)[:top_k]]
    return [s for s in previous if s in closes and _above_trend(closes[s], trend)]
