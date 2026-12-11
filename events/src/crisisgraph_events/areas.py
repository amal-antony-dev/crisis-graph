"""Flood areas (M11): the modelled water surface of each wave, as polygons for the surge tool.

A wave is a water level on the HAND raster. A cell is under water when the level is more
than `min_depth` above its HAND, the same rule that closes a road segment in the scenario
plan. The wet cells are polygonised, simplified, cleaned of specks and small holes, and
written in WGS84 as one GeoJSON MultiPolygon per wave.

The polygons only tell the pipeline where a boat can go (T7a). Roads are still closed only
by segment hazards.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

#: Douglas-Peucker tolerance, metres: half a 30 m HAND cell.
SIMPLIFY_M = 15.0
#: Polygons and holes smaller than this are dropped or filled (0.5 ha).
MIN_AREA_M2 = 5_000.0
#: Limits the pipeline checks (T7a): vertices per area and GeoJSON size.
MAX_VERTICES = 200_000
MAX_BYTES = 8 * 1024 * 1024
#: Coordinate decimals in WGS84 (about 0.1 m).
DECIMALS = 6


@dataclass(frozen=True)
class AreaStats:
    wave: int
    level_m: float
    wet_cells: int
    polygons: int
    holes: int
    vertices: int
    area_km2: float
    bytes: int


def wet_mask(hand: np.ndarray, level_m: float, min_depth_m: float) -> np.ndarray:
    """Cells under more than `min_depth_m` of water at `level_m`; NaN HAND is dry."""
    with np.errstate(invalid="ignore"):
        return np.isfinite(hand) & (level_m - hand > min_depth_m)


def polygonise(mask: np.ndarray, transform, simplify_m: float = SIMPLIFY_M, min_area_m2: float = MIN_AREA_M2):
    """Wet cells to a shapely MultiPolygon in the raster's CRS (metres)."""
    from rasterio import features
    from shapely.geometry import MultiPolygon, Polygon, shape

    polygons = []
    for geom, value in features.shapes(mask.astype("uint8"), mask=mask, transform=transform, connectivity=8):
        if value != 1:
            continue
        poly = shape(geom)
        holes = [h for h in poly.interiors if Polygon(h).area >= min_area_m2]
        poly = Polygon(poly.exterior, holes)
        poly = poly.simplify(simplify_m, preserve_topology=True)
        if not poly.is_valid:
            poly = poly.buffer(0)
        parts = poly.geoms if poly.geom_type == "MultiPolygon" else [poly]
        polygons.extend(p for p in parts if p.area >= min_area_m2)
    return MultiPolygon(polygons)


def to_wgs84(multi, crs) -> dict[str, Any]:
    """A MultiPolygon in `crs` to a GeoJSON MultiPolygon in WGS84 with rounded positions."""
    from pyproj import Transformer

    fwd = Transformer.from_crs(crs, 4326, always_xy=True).transform

    def ring(coords) -> list[list[float]]:
        xs, ys = zip(*coords, strict=True)
        lons, lats = fwd(np.array(xs), np.array(ys))
        out = [[round(float(lo), DECIMALS), round(float(la), DECIMALS)] for lo, la in zip(lons, lats, strict=True)]
        if out[0] != out[-1]:
            out.append(out[0])
        return out

    return {
        "type": "MultiPolygon",
        "coordinates": [[ring(p.exterior.coords)] + [ring(h.coords) for h in p.interiors] for p in multi.geoms],
    }


def build_areas(hand_path: Path, levels: list[float], min_depth_m: float) -> list[tuple[dict[str, Any], AreaStats]]:
    """One area per level (wave), in order."""
    import rasterio

    with rasterio.open(hand_path) as src:
        hand = src.read(1).astype("float64")
        transform, crs = src.transform, src.crs
    out = []
    for wave, level in enumerate(levels, start=1):
        mask = wet_mask(hand, level, min_depth_m)
        multi = polygonise(mask, transform)
        geometry = to_wgs84(multi, crs)
        text = json.dumps(geometry, separators=(",", ":"))
        vertices = sum(len(r) for p in geometry["coordinates"] for r in p)
        stats = AreaStats(
            wave=wave,
            level_m=level,
            wet_cells=int(mask.sum()),
            polygons=len(geometry["coordinates"]),
            holes=sum(len(p) - 1 for p in geometry["coordinates"]),
            vertices=vertices,
            area_km2=round(multi.area / 1e6, 2),
            bytes=len(text.encode()),
        )
        if stats.vertices > MAX_VERTICES or stats.bytes > MAX_BYTES:
            raise ValueError(f"wave {wave}: {stats.vertices} vertices, {stats.bytes} bytes; over the pipeline limits")
        row = {
            "wave": wave,
            "level_m": level,
            "label": f"wave {wave}, {level:g} m HAND",
            "min_depth_m": min_depth_m,
            "geometry": geometry,
        }
        out.append((row, stats))
    return out


def write(rows: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
