"""Generate gazetteer places from an OSM extract, deterministically.

Input: a Geofabrik .osm.pbf, clipped by ogr2ogr (GDAL's OSM driver) to the pilot area's
bounding box. Output: places for

- local bodies (municipalities, gram panchayats, the corporation) that intersect the pilot
  boundary, with their polygons, and the taluks that contain them;
- tagged place nodes (town, village, suburb, neighbourhood, quarter, locality) inside it;
- railway and metro stations inside it.

Hand-curated places (claims' places, outside places, approximate ones) are merged on top by
the caller; a curated place_id wins.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from shapely.geometry import Polygon, mapping, shape
from shapely.geometry.base import BaseGeometry
from shapely.prepared import prep

from .gazetteer import Place, PlaceType, Resolution

LOCAL_BODY_SUFFIX = {
    "municipality": ("municipality", PlaceType.MUNICIPALITY),
    "gram_panchayat": ("panchayat", PlaceType.PANCHAYAT),
    "municipal_corporation": ("corporation", PlaceType.MUNICIPALITY),
}
PLACE_NODES = {"town", "village", "suburb", "neighbourhood", "quarter", "locality"}
ALIAS_TAGS = ("name:en", "name:ml", "alt_name", "old_name", "official_name")
TAG = re.compile(r'"([^"]+)"=>"((?:[^"\\]|\\.)*)"')


def slug(name: str) -> str:
    s = re.sub(r"\(.*?\)", "", name).casefold()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def other_tags(props: dict) -> dict[str, str]:
    return dict(TAG.findall(props.get("other_tags") or ""))


@dataclass
class Extract:
    points: list[dict]
    areas: list[dict]
    label: str  # e.g. "Geofabrik southern-zone 2026-12-08"


def clip(pbf: Path, bbox: tuple[float, float, float, float], out_dir: Path) -> None:
    """Run ogr2ogr to clip points and areas of interest from the PBF (needs GDAL)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    spat = [str(v) for v in bbox]
    layers = {
        "points": 'place IS NOT NULL OR other_tags LIKE \'%"railway"=>"station"%\'',
        "multipolygons": "boundary IN ('local_authority', 'administrative')",
    }
    for layer, where in layers.items():
        target = out_dir / f"{layer}.geojson"
        target.unlink(missing_ok=True)
        subprocess.run(
            [
                "ogr2ogr",
                "-f",
                "GeoJSON",
                str(target),
                str(pbf),
                layer,
                "-spat",
                *spat,
                "-where",
                where,
            ],
            check=True,
            capture_output=True,
        )


def load_extract(out_dir: Path, label: str) -> Extract:
    def feats(name: str) -> list[dict]:
        return json.loads((out_dir / name).read_text(encoding="utf-8"))["features"]

    return Extract(feats("points.geojson"), feats("multipolygons.geojson"), label)


def _aliases(name: str, tags: dict[str, str]) -> list[str]:
    out = []
    for k in ALIAS_TAGS:
        for v in tags.get(k, "").split(";"):
            v = v.strip()
            if v and v != name and v not in out:
                out.append(v)
    bare = re.sub(r"\s*\(.*?\)\s*", " ", name).strip()
    if bare != name and bare not in out:
        out.append(bare)
    return out


def _evidence(osm: str, ex: Extract, what: str) -> str:
    return f"OSM {osm} ({ex.label}); {what}"


def build(ex: Extract, boundary: Polygon, district_id: str) -> tuple[list[Place], dict]:
    """Places generated from the extract, and a GeoJSON FeatureCollection of their areas."""
    inside = prep(boundary)
    places: list[Place] = []
    areas: list[dict] = []

    taluks: list[tuple[str, BaseGeometry, dict]] = []
    for f in ex.areas:
        p = f["properties"]
        if p.get("boundary") == "administrative" and p.get("admin_level") == "6" and p.get("name"):
            taluks.append((f"{slug(p['name'])}-taluk", shape(f["geometry"]).buffer(0), f))

    used_taluks: set[str] = set()
    bodies: list[tuple[str, BaseGeometry]] = []
    for f in ex.areas:
        p = f["properties"]
        if p.get("boundary") != "local_authority" or p.get("admin_level") != "8":
            continue
        tags = other_tags(p)
        kind = tags.get("local_authority:IN")
        if kind not in LOCAL_BODY_SUFFIX or not p.get("name"):
            continue
        geom = shape(f["geometry"]).buffer(0)
        part = geom.intersection(boundary)
        if part.is_empty or part.area == 0:
            continue
        suffix, ptype = LOCAL_BODY_SUFFIX[kind]
        pid = f"{slug(p['name'])}-{suffix}"
        rep = geom.representative_point()
        parent = next((t for t, g, _ in taluks if g.contains(rep)), None)
        if parent:
            used_taluks.add(parent)
        pt = part.representative_point()  # inside the pilot, so the place is bound
        osm = f"relation/{p['osm_id']}"
        share = part.area / geom.area
        places.append(
            Place(
                place_id=pid,
                name=p["name"],
                aliases=_aliases(p["name"], tags),
                type=ptype,
                parent=parent or district_id,
                point={"lat": round(pt.y, 6), "lon": round(pt.x, 6)},
                osm_id=osm,
                resolution=Resolution.BOUND,
                evidence=_evidence(
                    osm, ex, f"local_authority:IN={kind}; {share:.0%} of its area is in the pilot"
                ),
            )
        )
        bodies.append((pid, geom))
        areas.append(
            {
                "type": "Feature",
                "properties": {"place_id": pid, "osm_id": osm, "pilot_share": round(share, 3)},
                "geometry": mapping(geom),
            }
        )

    for pid, geom, f in taluks:
        if pid not in used_taluks:
            continue
        p = f["properties"]
        osm = f"relation/{p['osm_id']}"
        rep = geom.representative_point()
        res = Resolution.BOUND if inside.contains(rep) else Resolution.OUTSIDE_BOUNDARY
        places.append(
            Place(
                place_id=pid,
                name=f"{p['name']} taluk",
                aliases=[],
                type=PlaceType.TALUK,
                parent=district_id,
                point={"lat": round(rep.y, 6), "lon": round(rep.x, 6)},
                osm_id=osm,
                resolution=res,
                evidence=_evidence(osm, ex, "boundary=administrative, admin_level=6"),
            )
        )

    def body_of(geom: BaseGeometry) -> str | None:
        return next((pid for pid, g in bodies if g.contains(geom)), None)

    seen = {pl.place_id for pl in places}
    for f in ex.points:
        p = f["properties"]
        tags = other_tags(p)
        name = p.get("name")
        pt = shape(f["geometry"])
        if not name or not inside.contains(pt):
            continue
        if p.get("place") in PLACE_NODES:
            pid, ptype, what = slug(name), PlaceType.LOCALITY, f"place={p['place']}"
            aliases = _aliases(name, tags)
        elif tags.get("railway") == "station":
            metro = tags.get("station") in ("subway", "light_rail") or "Metro" in tags.get(
                "operator", ""
            )
            pid = f"{slug(name)}-{'metro' if metro else 'railway'}-station"
            ptype = PlaceType.LANDMARK
            what = f"railway=station{', Kochi Metro' if metro else ''}"
            # A station's name:ml is usually the town's name; only "<name> station" is safe.
            aliases = [f"{name} station"]
            name = f"{name} {'metro' if metro else 'railway'} station"
        else:
            continue
        if pid in seen:  # same name twice: keep both, distinguished by their local body
            pid = f"{pid}-{body_of(pt) or 'x'}"
        seen.add(pid)
        osm = f"node/{p['osm_id']}"
        places.append(
            Place(
                place_id=pid,
                name=name,
                aliases=aliases,
                type=ptype,
                parent=body_of(pt) or district_id,
                point={"lat": round(pt.y, 6), "lon": round(pt.x, 6)},
                osm_id=osm,
                resolution=Resolution.BOUND,
                evidence=_evidence(osm, ex, what),
            )
        )
    return places, {"type": "FeatureCollection", "features": areas}


def merge(generated: list[Place], curated: list[Place]) -> list[Place]:
    """Curated places replace generated ones with the same place_id."""
    by_id = {p.place_id: p for p in generated}
    for c in curated:
        by_id[c.place_id] = c
    return sorted(by_id.values(), key=lambda p: (p.type.value, p.place_id))
