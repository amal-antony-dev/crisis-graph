"""Reachability gate for a flood scenario (plan step A3).

Before a scenario is run, check what the road fleet can still do once the flooded segments
are closed: which junctions each hub's ambulances and trucks can reach, and which can still
get back to a shelter. The access rules are the Rust solver's (`road_access_allowed` in
`src/solver/pathfinder.rs`):

- truck: `access.hgv` and the segment is not UNSUITABLE;
- ambulance (and a towed boat): `access.emergency` and not UNSUITABLE.

This is a planning check, not routing: routes are still computed and verified by the
pipeline. Boat (water) legs are not modelled here.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

ASSETS = ("ambulance", "truck")


def allowed(asset: str, props: dict) -> bool:
    if props.get("baseline_status") == "UNSUITABLE":
        return False
    access = props.get("access") or {}
    if asset == "truck":
        return bool(access.get("hgv"))
    if asset == "ambulance":
        return bool(access.get("emergency"))
    raise ValueError(f"unknown asset {asset!r}")


@dataclass(frozen=True)
class Edge:
    segment_id: str
    src: str
    dst: str
    props: dict


def load_edges(segments_path: Path) -> list[Edge]:
    feats = json.loads(Path(segments_path).read_text(encoding="utf-8"))["features"]
    return [Edge(f["properties"]["segment_id"], f["properties"]["from_junction_id"],
                 f["properties"]["to_junction_id"], f["properties"]) for f in feats]


def reachable(edges: list[Edge], starts: list[str], asset: str, closed: set[str],
              reverse: bool = False) -> set[str]:
    """Junctions reachable from `starts` (or, with `reverse`, that can reach them)."""
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        if e.segment_id in closed or not allowed(asset, e.props):
            continue
        if reverse:
            adj[e.dst].append(e.src)
        else:
            adj[e.src].append(e.dst)
    seen = set(starts)
    q = deque(starts)
    while q:
        j = q.popleft()
        for k in adj[j]:
            if k not in seen:
                seen.add(k)
                q.append(k)
    return seen


@dataclass(frozen=True)
class HubReach:
    hub: str
    asset: str
    vehicles: int
    reaches: int
    hub_flooded: bool


@dataclass(frozen=True)
class ReachReport:
    junctions: int
    wet_junctions: int
    hubs: list[HubReach]
    # Junctions a road vehicle of that type can reach from a hub that has one, and drive
    # back from to some shelter: a road pickup there is possible.
    servable: dict[str, int]
    servable_wet: dict[str, int]
    # Wet junctions that no road vehicle can serve: boat candidates.
    wet_road_cut: int


def gate(
    edges: list[Edge],
    hubs: dict[str, str],
    fleet: dict[str, dict[str, int]],
    closed: set[str],
    wet_junctions: set[str],
) -> ReachReport:
    all_j = {e.src for e in edges} | {e.dst for e in edges}
    shelters = list(hubs.values())
    rows = []
    servable: dict[str, set[str]] = {}
    for asset in ASSETS:
        back = reachable(edges, shelters, asset, closed, reverse=True)
        out: set[str] = set()
        for hub, junction in hubs.items():
            n = fleet.get(hub, {}).get(asset, 0)
            r = reachable(edges, [junction], asset, closed)
            rows.append(HubReach(hub, asset, n, len(r), junction in wet_junctions))
            if n:
                out |= r
        servable[asset] = out & back
    any_road = servable["ambulance"] | servable["truck"]
    return ReachReport(
        junctions=len(all_j),
        wet_junctions=len(wet_junctions),
        hubs=rows,
        servable={a: len(s) for a, s in servable.items()},
        servable_wet={a: len(s & wet_junctions) for a, s in servable.items()},
        wet_road_cut=len(wet_junctions - any_road),
    )
