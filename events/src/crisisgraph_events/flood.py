"""Stage 4b: the modelled peak flood extent (HAND), its calibration, and flood per road segment.

HAND (height above nearest drainage) is computed by a least-cost priority flood (ED-12):
every river cell and every window-edge cell is a seed; the lowest cell in the queue floods
its unvisited neighbours, which inherit its drain cell. HAND is a cell's height minus its
drain cell's height, clipped at 0, or NaN when the cell drains to the window edge rather
than to a mapped river. Every valid cell is reached by construction (Barnes et al. 2014;
the idea behind GRASS r.watershed).

A threshold T turns HAND into an extent: cells with HAND < T are under water, at a depth of
about T - HAND. T is calibrated against statements from the record (a targets file), not
chosen by eye.
"""

from __future__ import annotations

import heapq
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

EDGE = -1
UNVISITED = -2
NEIGHBOURS = ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1))


@dataclass(frozen=True)
class HandStats:
    valid: int
    to_river: int
    to_edge: int
    unreached: int
    p50: float


EPSILON_M = 1e-5


def condition(z: np.ndarray, valid: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """Priority-Flood + epsilon (Barnes et al. 2014): raise every depression and flat just
    enough that each non-seed cell has a strictly lower neighbour, so steepest descent from
    any cell ends at a seed. Cells never reached (cut off by invalid cells) stay NaN."""
    h, w = z.shape
    zf = z.astype("float64").ravel()
    out = np.full(h * w, np.nan)
    vflat = valid.ravel()
    heap: list[tuple[float, int]] = []
    for idx in np.flatnonzero((seeds & valid).ravel()):
        out[idx] = zf[idx]
        heap.append((zf[idx], int(idx)))
    heapq.heapify(heap)
    while heap:
        level, i = heapq.heappop(heap)
        r, c = divmod(i, w)
        for dr, dc in NEIGHBOURS:
            rr, cc = r + dr, c + dc
            if 0 <= rr < h and 0 <= cc < w:
                j = rr * w + cc
                if vflat[j] and np.isnan(out[j]):
                    out[j] = max(zf[j], level + EPSILON_M)
                    heapq.heappush(heap, (out[j], j))
    return out.reshape(h, w)


def steepest_descent(zc: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """D8 target (flat index) of every cell on the conditioned surface; -1 for seeds and
    cells with no lower neighbour."""
    h, w = zc.shape
    best = np.zeros((h, w))
    target = np.full((h, w), -1, dtype=np.int64)
    rows, cols = np.mgrid[0:h, 0:w]
    pad = np.pad(zc, 1, constant_values=np.nan)
    for dr, dc in NEIGHBOURS:
        nb = pad[1 + dr: 1 + dr + h, 1 + dc: 1 + dc + w]
        slope = (zc - nb) / (np.sqrt(2.0) if dr and dc else 1.0)
        better = np.nan_to_num(slope, nan=-np.inf) > best
        best[better] = slope[better]
        target[better] = ((rows + dr) * w + (cols + dc))[better]
    target[seeds] = -1
    return target


def priority_flood_hand(z: np.ndarray, valid: np.ndarray, river: np.ndarray) -> tuple[np.ndarray, HandStats]:
    """HAND for every valid cell of `z` (metres). `river` marks the drainage cells.

    Seeds are the river cells and the window edge. The surface is conditioned
    (Priority-Flood + epsilon), each cell follows steepest descent on it, and inherits the
    seed it ends at. HAND is measured on the unconditioned heights.
    """
    h, w = z.shape
    river = river & valid
    edge = np.zeros_like(valid)
    edge[0, :] = edge[-1, :] = edge[:, 0] = edge[:, -1] = True
    edge &= valid & ~river
    seeds = river | edge
    zc = condition(z, valid, seeds)
    target = steepest_descent(zc, seeds).ravel()
    zf = z.astype("float64").ravel()
    vflat = valid.ravel()
    drain = np.full(h * w, UNVISITED, dtype=np.int64)
    rflat, eflat = river.ravel(), edge.ravel()
    drain[rflat] = np.flatnonzero(rflat)
    drain[eflat] = EDGE
    # Ascending conditioned height: every cell's D8 target is strictly lower, so it is
    # already resolved when the cell is reached.
    zcf = zc.ravel()
    order = np.flatnonzero(np.isfinite(zcf) & ~rflat & ~eflat)
    order = order[np.argsort(zcf[order], kind="stable")]
    tl = target.tolist()
    dl = drain.tolist()
    for i in order.tolist():
        t = tl[i]
        if t >= 0:
            dl[i] = dl[t]
    drain = np.asarray(dl, dtype=np.int64)
    hand = np.full(h * w, np.nan)
    ok = drain >= 0
    hand[ok] = np.maximum(zf[ok] - zf[drain[ok]], 0.0)
    finite = hand[np.isfinite(hand)]
    stats = HandStats(
        valid=int(vflat.sum()),
        to_river=int(ok.sum()),
        to_edge=int((drain == EDGE).sum()),
        unreached=int(((drain == UNVISITED) & vflat).sum()),
        p50=float(np.median(finite)) if finite.size else float("nan"),
    )
    return hand.reshape(h, w), stats


def _features(path: Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["features"]


def river_geometries(osm_dir: Path) -> list:
    """OSM `waterway=river` lines and `water=river` polygons, in the DEM's CRS.

    Irrigation canals are excluded on purpose: they follow contours and are often raised,
    so they do not drain floodwater.
    """
    from shapely.geometry import shape

    lines = [shape(f["geometry"]) for f in _features(osm_dir / "rivers-utm.geojson")
             if f["properties"].get("waterway") == "river"]
    polys = [shape(f["geometry"]).buffer(0) for f in _features(osm_dir / "water-utm.geojson")
             if '"water"=>"river"' in (f["properties"].get("other_tags") or "")]
    return lines + polys


def build_hand(dem_path: Path, osm_dir: Path, out_path: Path) -> HandStats:
    import rasterio
    from rasterio.features import rasterize

    with rasterio.open(dem_path) as src:
        z = src.read(1).astype("float64")
        transform, crs, nodata = src.transform, src.crs, src.nodata
    valid = np.isfinite(z) if nodata is None else np.isfinite(z) & (z != nodata)
    geoms = river_geometries(osm_dir)
    river = rasterize([(g, 1) for g in geoms], out_shape=z.shape, transform=transform,
                      all_touched=True, dtype="uint8").astype(bool)
    hand, stats = priority_flood_hand(z, valid, river)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out_path, "w", driver="GTiff", height=z.shape[0], width=z.shape[1], count=1,
                       dtype="float32", crs=crs, transform=transform, nodata=np.nan,
                       compress="deflate") as dst:
        dst.write(hand.astype("float32"), 1)
    return stats


class HandRaster:
    """A HAND raster sampled at WGS84 or native coordinates."""

    def __init__(self, path: Path):
        import rasterio
        from pyproj import Transformer

        with rasterio.open(path) as src:
            self.h = src.read(1).astype("float64")
            self.transform = src.transform
            self.crs = src.crs
        self._inv = ~self.transform
        self._to_native = Transformer.from_crs(4326, self.crs, always_xy=True).transform

    def native(self, lon: float, lat: float) -> tuple[float, float]:
        return self._to_native(lon, lat)

    def at(self, x: float, y: float) -> float:
        c, r = self._inv @ (x, y)
        r, c = int(np.floor(r)), int(np.floor(c))
        if 0 <= r < self.h.shape[0] and 0 <= c < self.h.shape[1]:
            return float(self.h[r, c])
        return float("nan")

    def around(self, x: float, y: float, cells: int = 1) -> float:
        """Median HAND in a (2*cells+1)^2 window: a point label is a small area, not a pixel."""
        c, r = self._inv @ (x, y)
        r, c = int(np.floor(r)), int(np.floor(c))
        win = self.h[max(r - cells, 0): r + cells + 1, max(c - cells, 0): c + cells + 1]
        win = win[np.isfinite(win)]
        return float(np.median(win)) if win.size else float("nan")

    def line_min(self, native_line, step_m: float = 15.0) -> float:
        n = max(2, int(native_line.length // step_m) + 1)
        vals = [self.at(*native_line.interpolate(i / (n - 1), normalized=True).coords[0]) for i in range(n)]
        vals = [v for v in vals if np.isfinite(v)]
        return min(vals) if vals else float("nan")

    def line_wet_share(self, native_line, threshold: float, step_m: float = 15.0) -> float:
        n = max(2, int(native_line.length // step_m) + 1)
        vals = [self.at(*native_line.interpolate(i / (n - 1), normalized=True).coords[0]) for i in range(n)]
        vals = [v for v in vals if np.isfinite(v)]
        return sum(v < threshold for v in vals) / len(vals) if vals else 0.0


def _to_native(raster: HandRaster, geom):
    from shapely import transform as stransform

    def fn(coords: np.ndarray) -> np.ndarray:
        x, y = raster._to_native(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return stransform(geom, fn)


@dataclass(frozen=True)
class SegmentFlood:
    segment_id: str
    from_junction_id: str
    to_junction_id: str
    min_hand_m: float | None
    max_depth_m: float
    wet_share: float
    local_body: str | None


def segment_flood(
    hand_path: Path,
    segments_path: Path,
    threshold_m: float,
    junction_body: dict[str, str] | None = None,
) -> list[SegmentFlood]:
    """Flood on every directed segment: the deepest point (threshold - min HAND, at least 0)
    and the share of the segment's length below the threshold."""
    from shapely.geometry import shape

    raster = HandRaster(hand_path)
    out = []
    for f in _features(segments_path):
        p = f["properties"]
        line = _to_native(raster, shape(f["geometry"]))
        mn = raster.line_min(line)
        finite = np.isfinite(mn)
        out.append(SegmentFlood(
            segment_id=p["segment_id"],
            from_junction_id=p["from_junction_id"],
            to_junction_id=p["to_junction_id"],
            min_hand_m=round(mn, 2) if finite else None,
            max_depth_m=round(max(threshold_m - mn, 0.0), 2) if finite else 0.0,
            wet_share=round(raster.line_wet_share(line, threshold_m), 3),
            local_body=(junction_body or {}).get(p["from_junction_id"]),
        ))
    return out


def write_jsonl(rows: list[Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(asdict(r) if hasattr(r, "__dataclass_fields__") else r, ensure_ascii=False) + "\n")


# --- calibration -----------------------------------------------------------------------------

TARGET_KINDS = ("place_dry", "place_wet", "road_wet_in_area", "buildings_wet_share_above")


@dataclass(frozen=True)
class Target:
    """One statement from the record, turned into a test of a threshold.

    - place_dry / place_wet: median HAND around the place's point vs the threshold;
    - road_wet_in_area: at least one segment of the road (centroid inside the area) has a
      point below the threshold;
    - buildings_wet_share_above: share of buildings (centroids inside the area) below the
      threshold is above `share`.
    """

    target_id: str
    claim_id: str
    kind: str
    place: str | None = None
    road: str | None = None
    area: str | None = None
    share: float | None = None


def load_targets(path: Path) -> list[Target]:
    targets = [Target(**t) for t in json.loads(Path(path).read_text(encoding="utf-8"))]
    for t in targets:
        if t.kind not in TARGET_KINDS:
            raise ValueError(f"{t.target_id}: unknown kind {t.kind!r}")
        if not t.claim_id:
            raise ValueError(f"{t.target_id}: a target must cite a claim")
    return targets


@dataclass
class CalibrationInputs:
    """What each target measures, precomputed once; thresholds are then cheap to test."""

    point_hand: dict[str, float]
    road_seg_min: dict[tuple[str, str], list[float]]
    building_hand: dict[str, list[float]]


def prepare_calibration(
    targets: list[Target],
    hand_path: Path,
    places: dict[str, dict],
    areas_path: Path,
    road_segments: dict[str, list[str]],
    segments_path: Path,
    buildings_path: Path | None,
) -> CalibrationInputs:
    from shapely.geometry import shape

    raster = HandRaster(hand_path)
    areas = {f["properties"]["place_id"]: _to_native(raster, shape(f["geometry"]))
             for f in _features(areas_path)}
    point_hand = {}
    for t in targets:
        if t.kind in ("place_dry", "place_wet"):
            pt = places[t.place]["point"]
            point_hand[t.place] = raster.around(*raster.native(pt["lon"], pt["lat"]))
    road_seg_min: dict[tuple[str, str], list[float]] = {}
    road_targets = [t for t in targets if t.kind == "road_wet_in_area"]
    if road_targets:
        by_id = {f["properties"]["segment_id"]: f for f in _features(segments_path)}
        for t in road_targets:
            area = areas[t.area]
            mins = []
            for sid in road_segments[t.road]:
                line = _to_native(raster, shape(by_id[sid]["geometry"]))
                if area.contains(line.centroid):
                    mins.append(raster.line_min(line))
            road_seg_min[(t.road, t.area)] = mins
    building_hand: dict[str, list[float]] = {}
    btargets = [t for t in targets if t.kind == "buildings_wet_share_above"]
    if btargets:
        if buildings_path is None:
            raise ValueError("a buildings target needs --buildings")
        # buildings file is in the raster's CRS already (clipped and reprojected with ogr2ogr)
        cents = [shape(f["geometry"]).centroid for f in _features(buildings_path)]
        for t in btargets:
            area = areas[t.area]
            building_hand[t.area] = [raster.at(c.x, c.y) for c in cents if area.contains(c)]
    return CalibrationInputs(point_hand, road_seg_min, building_hand)


def evaluate(targets: list[Target], inp: CalibrationInputs, threshold: float) -> dict[str, bool]:
    res = {}
    for t in targets:
        if t.kind == "place_dry":
            v = inp.point_hand[t.place]
            res[t.target_id] = bool(np.isfinite(v) and v >= threshold)
        elif t.kind == "place_wet":
            v = inp.point_hand[t.place]
            res[t.target_id] = bool(np.isfinite(v) and v < threshold)
        elif t.kind == "road_wet_in_area":
            mins = [m for m in inp.road_seg_min[(t.road, t.area)] if np.isfinite(m)]
            res[t.target_id] = any(m < threshold for m in mins)
        elif t.kind == "buildings_wet_share_above":
            vals = [v for v in inp.building_hand[t.area] if np.isfinite(v)]
            share = sum(v < threshold for v in vals) / len(vals) if vals else 0.0
            res[t.target_id] = share > (t.share or 0.0)
    return res


def valid_interval(targets: list[Target], inp: CalibrationInputs, thresholds: list[float]) -> list[float]:
    """Thresholds that pass the most targets (ties kept, in order)."""
    scores = [(sum(evaluate(targets, inp, t).values()), t) for t in thresholds]
    best = max(s for s, _ in scores)
    return [t for s, t in scores if s == best]
