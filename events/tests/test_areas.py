"""Flood areas from a HAND raster (M11)."""

from __future__ import annotations

import json

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
from rasterio.transform import from_origin

from crisisgraph_events import areas


def _raster(tmp_path, hand: np.ndarray):
    path = tmp_path / "hand.tif"
    # UTM 43N near Aluva, 30 m cells.
    transform = from_origin(560_000.0, 1_120_000.0, 30.0, 30.0)
    with rasterio.open(path, "w", driver="GTiff", height=hand.shape[0], width=hand.shape[1], count=1,
                       dtype="float32", crs="EPSG:32643", transform=transform, nodata=np.nan) as dst:
        dst.write(hand.astype("float32"), 1)
    return path


def _valley(n: int = 60) -> np.ndarray:
    """HAND rising 0.5 m per cell away from a river down the middle column."""
    cols = np.abs(np.arange(n) - n // 2) * 0.5
    return np.tile(cols, (n, 1))


def test_wet_mask_uses_the_closure_depth_and_treats_nan_as_dry():
    hand = np.array([[0.0, 4.5, 4.8, np.nan]])
    assert areas.wet_mask(hand, 5.0, 0.3).tolist() == [[True, True, False, False]]


def test_a_rising_level_widens_the_area(tmp_path):
    built = areas.build_areas(_raster(tmp_path, _valley()), [2.0, 5.0], 0.3)
    (w1, s1), (w2, s2) = built
    assert (s1.wave, s2.wave) == (1, 2)
    assert s2.area_km2 > s1.area_km2 > 0
    assert w1["geometry"]["type"] == "MultiPolygon"
    assert w2["label"] == "wave 2, 5 m HAND"
    ring = w1["geometry"]["coordinates"][0][0]
    assert ring[0] == ring[-1], "closed rings"
    lon, lat = ring[0]
    assert 75.0 < lon < 77.0 and 9.0 < lat < 11.0, "WGS84 in Kerala"
    # A straight-sided valley simplifies to a handful of vertices.
    assert s1.vertices < 20


def test_specks_are_dropped_and_small_holes_filled(tmp_path):
    hand = np.full((60, 60), 10.0)
    hand[10:50, 10:50] = 0.0  # a 1.2 km x 1.2 km lake
    hand[28:30, 28:30] = 10.0  # a 60 m islet: a hole of 0.36 ha, filled
    hand[5:15, 52:58] = 10.0
    hand[55, 55] = 0.0  # a single wet cell: 0.09 ha, dropped
    (_, st), = areas.build_areas(_raster(tmp_path, hand), [1.0], 0.3)
    assert st.polygons == 1
    assert st.holes == 0
    assert abs(st.area_km2 - 1.44) < 0.05


def test_a_large_island_stays_a_hole(tmp_path):
    hand = np.full((60, 60), 10.0)
    hand[5:55, 5:55] = 0.0
    hand[20:40, 20:40] = 10.0  # 600 m x 600 m island
    (_, st), = areas.build_areas(_raster(tmp_path, hand), [1.0], 0.3)
    assert (st.polygons, st.holes) == (1, 1)


def test_write_is_one_line_per_wave(tmp_path):
    built = areas.build_areas(_raster(tmp_path, _valley()), [2.0, 5.0, 6.0], 0.3)
    out = tmp_path / "areas.jsonl"
    areas.write([r for r, _ in built], out)
    lines = out.read_text().splitlines()
    assert [json.loads(x)["wave"] for x in lines] == [1, 2, 3]
