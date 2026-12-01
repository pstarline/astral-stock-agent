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
