"""Stage 3: the gazetteer, one record per real place, and deterministic name lookup.

A place string resolves only by exact match on a name or alias after normalisation (case,
diacritics, punctuation, a short list of known transliterations). There is no fuzzy match: a
string that matches nothing is unresolved, and one that matches two places is ambiguous. Both
are reported, never guessed (the same rule as the triage location policy, F-1).
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from pydantic import Field, ValidationError, field_validator, model_validator

from .models import PLACE_ID, Strict

OSM_ID = re.compile(r"^(node|way|relation)/\d+$")


class PlaceType(StrEnum):
    STATE = "state"
    DISTRICT = "district"
    TALUK = "taluk"
    MUNICIPALITY = "municipality"
    PANCHAYAT = "panchayat"
    WARD = "ward"
    LOCALITY = "locality"
    ROAD = "road"
    BRIDGE = "bridge"
    LANDMARK = "landmark"
    CAMP = "camp"
    DAM = "dam"
    GAUGE = "gauge"
    RIVER = "river"
    BASIN = "basin"
    AIRPORT = "airport"


class Resolution(StrEnum):
    BOUND = "bound"  # located inside the pilot boundary
    OUTSIDE_BOUNDARY = "outside_boundary"  # located, but outside: timeline only, not routing
    UNRESOLVED = "unresolved"  # a real place we cannot locate yet; never guessed


class Point(Strict):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class Place(Strict):
    place_id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    type: PlaceType
    parent: str | None = None
    # A representative point (a node, or a polygon's centre). Areas keep their polygon in
    # the generated areas file, keyed by place_id.
    point: Point | None = None
    osm_id: str | None = None
    # True when the point is only near the place: e.g. taken from a shop or junction that
    # carries its name. Fine for naming an area, not for placing a victim.
    approximate: bool = False
    resolution: Resolution
    # Where the place and its location come from: an OSM element, a source page, or both.
    evidence: str

    @field_validator("place_id", "parent")
    @classmethod
    def _slug(cls, v: str | None) -> str | None:
        if v is not None and not PLACE_ID.match(v):
            raise ValueError(f"bad place id {v!r}")
        return v

    @field_validator("osm_id")
    @classmethod
    def _osm(cls, v: str | None) -> str | None:
        if v is not None and not OSM_ID.match(v):
            raise ValueError(f"bad osm_id {v!r}; expected node/…, way/… or relation/…")
        return v

    @model_validator(mode="after")
    def _shape(self) -> Place:
        if not self.evidence.strip():
            raise ValueError("every place needs evidence")
        if self.resolution is Resolution.UNRESOLVED and self.point is not None:
            raise ValueError("an unresolved place cannot have a point")
        if self.resolution is not Resolution.UNRESOLVED and self.point is None:
            raise ValueError(f"a {self.resolution} place needs a point")
        if self.parent == self.place_id:
            raise ValueError("a place cannot be its own parent")
        return self


# Spellings that differ only by transliteration. Applied word by word after normalisation;
# extend only with a source showing both spellings for the same place.
TRANSLITERATIONS = {
    "alwaye": "aluva",
    "alway": "aluva",
    "elookkara": "elukkara",
    "elookara": "elukkara",
    "manjaly": "manjali",
}


MALAYALAM = chr(0x0D00) + "-" + chr(0x0D7F)  # the Malayalam Unicode block
# Zero-width space, non-joiner, joiner and BOM: invisible, and Malayalam chillu forms vary by them.
ZERO_WIDTH = dict.fromkeys([0x200B, 0x200C, 0x200D, 0xFEFF])


def _fold_latin(s: str) -> str:
    """Drop diacritics from Latin letters only; Malayalam vowel signs are combining marks too."""
    out: list[str] = []
    for ch in s:
        if ch.isascii() or not ("LATIN" in unicodedata.name(ch, "")):
            out.append(ch)
            continue
        base = unicodedata.normalize("NFKD", ch)
        out.append("".join(c for c in base if not unicodedata.combining(c)))
    return "".join(out)


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(ZERO_WIDTH)
    s = _fold_latin(s).casefold()
    s = re.sub(rf"[^\w\s{MALAYALAM}]", " ", s)
    words = [TRANSLITERATIONS.get(w, w) for w in s.split()]
    return " ".join(words)


@dataclass
class GazetteerReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class Gazetteer:
    def __init__(self, places: list[Place]):
        self.places = {p.place_id: p for p in places}
        self._index: dict[str, set[str]] = {}
        for p in places:
            for label in (p.name, *p.aliases):
                self._index.setdefault(norm_name(label), set()).add(p.place_id)

    def lookup(self, text: str) -> list[str]:
        """Place ids whose name or alias equals the text after normalisation (sorted)."""
        return sorted(self._index.get(norm_name(text), ()))

    def ancestors(self, place_id: str) -> list[str]:
        out, seen = [], {place_id}
        p = self.places[place_id]
        while p.parent is not None and p.parent in self.places and p.parent not in seen:
            out.append(p.parent)
            seen.add(p.parent)
            p = self.places[p.parent]
        return out


def load_places(path: Path, report: GazetteerReport) -> list[Place]:
    places = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            places.append(Place.model_validate(json.loads(line)))
        except ValidationError as e:
            err = e.errors()[0]
            where = ".".join(str(x) for x in err["loc"])
            report.errors.append(f"{path.name}:{n}: {where}: {err['msg']}")
    return places


def check(places: list[Place], boundary: list[tuple[float, float]]) -> GazetteerReport:
    """Integrity of the gazetteer itself; `boundary` is the pilot polygon as (lon, lat)."""
    report = GazetteerReport()
    ids: dict[str, int] = {}
    for p in places:
        ids[p.place_id] = ids.get(p.place_id, 0) + 1
    for pid, n in ids.items():
        if n > 1:
            report.errors.append(f"{pid}: duplicate place_id")
    by_id = {p.place_id: p for p in places}
    for p in places:
        if p.parent is not None and p.parent not in by_id:
            report.errors.append(f"{p.place_id}: unknown parent {p.parent}")
        if p.point is not None:
            inside = point_in_polygon(p.point.lon, p.point.lat, boundary)
            if p.resolution is Resolution.BOUND and not inside:
                report.errors.append(f"{p.place_id}: bound but its point is outside the boundary")
            if p.resolution is Resolution.OUTSIDE_BOUNDARY and inside:
                report.errors.append(f"{p.place_id}: marked outside but its point is inside")
    for p in places:  # parent cycles
        seen, cur = {p.place_id}, p
        while cur.parent is not None and cur.parent in by_id:
            if cur.parent in seen:
                report.errors.append(f"{p.place_id}: parent cycle")
                break
            seen.add(cur.parent)
            cur = by_id[cur.parent]
    g = Gazetteer(places)
    for label, pids in sorted(g._index.items()):
        if len(pids) > 1 and not _one_lineage(g, pids):
            report.warnings.append(f"name {label!r} is shared by {', '.join(sorted(pids))}")
    return report


def _one_lineage(g: Gazetteer, pids: set[str]) -> bool:
    """True when the places sharing a name are nested (a village inside its panchayat)."""
    ordered = sorted(pids, key=lambda p: len(g.ancestors(p)))
    return all(
        ordered[i] in g.ancestors(ordered[i + 1]) or ordered[i] == ordered[i + 1]
        for i in range(len(ordered) - 1)
    )


def check_claim_places(gazetteer: Gazetteer, claims_path: Path) -> list[str]:
    """Every place a claim names must be a gazetteer place_id."""
    problems = []
    for line in claims_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        for pid in row.get("places", []):
            if pid not in gazetteer.places:
                problems.append(f"{row['claim_id']}: place {pid} not in the gazetteer")
    return problems


def load_boundary(path: Path) -> list[tuple[float, float]]:
    """The pilot boundary's outer ring as (lon, lat) pairs."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("type") == "FeatureCollection":
        data = data["features"][0]
    geom = data["geometry"] if data.get("type") == "Feature" else data
    if geom["type"] != "Polygon":
        raise ValueError(f"boundary must be a Polygon, got {geom['type']}")
    return [(float(x), float(y)) for x, y in geom["coordinates"][0]]


def point_in_polygon(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
    """Ray casting; adequate for a small polygon far from the poles and the antimeridian."""
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def haversine_m(a: Point, b: Point) -> float:
    r = 6_371_008.8
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp, dl = p2 - p1, math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))
