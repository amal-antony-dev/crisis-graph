"""Stage 4 (first part): bind gazetteer places to the imported road graph.

- every junction gets the local body whose polygon contains it (the scenario's area unit);
- point places (localities, landmarks, stations) get their nearest junction, if it is within a
  tolerance for their type; otherwise they stay unbound and are reported;
- roads get their directed segments, matched through the OSM ways tagged with their ref.

Areas (local bodies, taluks, districts), rivers, dams and other outside places are not bound
to a junction: they are not places a vehicle is sent to.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from shapely import STRtree
from shapely.geometry import Point as SPoint
from shapely.geometry import shape

from .gazetteer import Place, PlaceType, Point, Resolution, haversine_m

# How far a place's point may be from its junction, by type (metres).
TOLERANCE_M = {
    PlaceType.LANDMARK: 150.0,
    PlaceType.CAMP: 150.0,
    PlaceType.LOCALITY: 500.0,
}
ROAD_REFS = {"nh-544": "NH544", "sh-16": "SH16"}
CODE_JUNCTION = re.compile(r"spatial_resolver\.rs, junction (node/\d+)")


@dataclass
class Bindings:
    junction_body: dict[str, str] = field(default_factory=dict)
    place_junction: dict[str, tuple[str, float]] = field(default_factory=dict)
    road_segments: dict[str, list[str]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    unbound: list[str] = field(default_factory=list)


def _features(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["features"]


def bind(
    places: list[Place],
    junctions_path: Path,
    segments_path: Path,
    areas_path: Path,
    raw_osm_path: Path,
) -> Bindings:
    out = Bindings()
    junctions = _features(junctions_path)
    j_ids = [f["properties"]["junction_id"] for f in junctions]
    j_pts = [shape(f["geometry"]) for f in junctions]

    # Junction -> local body. Bodies tile the pilot, so an unmatched junction is outside it.
    areas = _features(areas_path)
    a_geoms = [shape(f["geometry"]) for f in areas]
    tree = STRtree(a_geoms)
    for jid, pt in zip(j_ids, j_pts, strict=True):
        hits = [int(i) for i in tree.query(pt, predicate="within")]
        if len(hits) > 1:
            out.problems.append(f"junction {jid} lies in {len(hits)} local bodies")
        if hits:
            out.junction_body[jid] = areas[hits[0]]["properties"]["place_id"]

    # Point places -> nearest junction within tolerance.
    j_tree = STRtree(j_pts)
    for p in places:
        tol = TOLERANCE_M.get(p.type)
        if tol is None or p.resolution is not Resolution.BOUND or p.point is None:
            continue
        i = int(j_tree.nearest(SPoint(p.point.lon, p.point.lat)))
        jp = j_pts[i]
        dist = haversine_m(p.point, Point(lat=jp.y, lon=jp.x))
        if dist > tol:
            out.unbound.append(f"{p.place_id}: nearest junction {j_ids[i]} is {dist:.0f} m away")
            continue
        out.place_junction[p.place_id] = (j_ids[i], round(dist, 1))
        m = CODE_JUNCTION.search(p.evidence)
        if m and m.group(1) != j_ids[i]:
            out.problems.append(
                f"{p.place_id}: bound to {j_ids[i]}, but the pipeline uses {m.group(1)}"
            )

    # Roads -> segments whose OSM way carries the road's ref.
    raw = json.loads(raw_osm_path.read_text(encoding="utf-8"))["elements"]
    ways_by_ref: dict[str, set[int]] = {}
    for e in raw:
        if e["type"] == "way" and "ref" in e.get("tags", {}):
            for ref in e["tags"]["ref"].replace(" ", "").split(";"):
                ways_by_ref.setdefault(ref, set()).add(e["id"])
    segments = _features(segments_path)
    known = {p.place_id for p in places}
    for pid, ref in ROAD_REFS.items():
        if pid not in known:
            continue
        ways = ways_by_ref.get(ref, set())
        segs = sorted(
            f["properties"]["segment_id"] for f in segments if f["properties"]["osm_way_id"] in ways
        )
        if not segs:
            out.problems.append(f"{pid}: no segments with ref {ref}")
        out.road_segments[pid] = segs
    return out


def write(b: Bindings, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "junction-local-body.json").write_text(
        json.dumps(dict(sorted(b.junction_body.items())), indent=0), encoding="utf-8"
    )
    rows = [
        {"place_id": pid, "junction_id": jid, "distance_m": d}
        for pid, (jid, d) in sorted(b.place_junction.items())
    ] + [{"place_id": pid, "segment_ids": segs} for pid, segs in sorted(b.road_segments.items())]
    (out_dir / "place-bindings.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
