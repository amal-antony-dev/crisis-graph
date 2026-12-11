"""Flood extent (stage 4b) on synthetic terrain: no real DEM, no 2018 record."""

from __future__ import annotations

import json

import numpy as np
import pytest

from crisisgraph_events import flood

rasterio = pytest.importorskip("rasterio")
pyproj = pytest.importorskip("pyproj")


def valley(rows: int = 30, cols: int = 31) -> tuple[np.ndarray, np.ndarray]:
    """A V-shaped valley draining south, with the river down the middle column."""
    mid = cols // 2
    r, c = np.mgrid[0:rows, 0:cols]
    z = np.abs(c - mid) * 1.0 + (rows - r) * 0.1
    river = np.zeros_like(z, dtype=bool)
    river[:, mid] = True
    return z, river


def test_hand_in_a_valley_is_height_above_the_river():
    z, river = valley()
    hand, st = flood.priority_flood_hand(z, np.ones_like(river), river)
    assert st.unreached == 0
    mid = z.shape[1] // 2
    assert np.all(hand[:, mid] == 0)
    # interior cells: about their distance from the river (1 m per column), within the slope
    for col in (mid - 5, mid + 3, mid + 10):
        assert np.allclose(hand[5:25, col], abs(col - mid), atol=0.35)


def test_a_closed_depression_still_gets_a_value():
    # pysheds left cells like this without HAND (ED-12); the priority flood must not
    z, river = valley()
    z[10, 5] = -5.0  # a pit far below its neighbours
    hand, st = flood.priority_flood_hand(z, np.ones_like(river), river)
    assert st.unreached == 0
    assert np.isfinite(hand[10, 5]) and hand[10, 5] == 0.0  # clipped: below the river level


def test_cells_beyond_a_ridge_drain_to_the_edge_and_get_no_value():
    z, river = valley()
    z[:, 2] = 100.0  # a wall between the west edge and the river
    hand, st = flood.priority_flood_hand(z, np.ones_like(river), river)
    assert np.all(np.isnan(hand[1:-1, 0:2]))
    assert st.to_edge > 0 and st.unreached == 0


def test_invalid_cells_are_not_crossed_and_stay_empty():
    z, river = valley()
    valid = np.ones_like(river)
    valid[:, 20] = False  # nodata column cuts the east side off from the river
    hand, _ = flood.priority_flood_hand(z, valid, river)
    assert np.all(np.isnan(hand[:, 20]))
    assert np.all(np.isnan(hand[1:-1, 21:-1]))  # east of the gap: drains to the edge


def _raster(tmp_path, arr: np.ndarray, x0=600000.0, y0=1100000.0, cell=30.0):
    from rasterio.transform import from_origin

    path = tmp_path / "hand.tif"
    with rasterio.open(path, "w", driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
                       dtype="float32", crs="EPSG:32643", transform=from_origin(x0, y0, cell, cell),
                       nodata=np.nan) as dst:
        dst.write(arr.astype("float32"), 1)
    return path


def _lonlat(x, y):
    t = pyproj.Transformer.from_crs(32643, 4326, always_xy=True)
    return list(t.transform(x, y))


def test_segment_flood_depth_and_wet_share(tmp_path):
    # HAND rises 1 m per column, west to east
    arr = np.tile(np.arange(20, dtype="float64"), (10, 1))
    hand = _raster(tmp_path, arr)
    y = 1100000.0 - 5 * 30 + 15
    a, b = _lonlat(600000.0 + 15, y), _lonlat(600000.0 + 19 * 30 + 15, y)  # col 0 -> col 19
    segs = {"type": "FeatureCollection", "features": [{
        "type": "Feature", "geometry": {"type": "LineString", "coordinates": [a, b]},
        "properties": {"segment_id": "s1", "from_junction_id": "j1", "to_junction_id": "j2"}}]}
    sp = tmp_path / "segs.geojson"
    sp.write_text(json.dumps(segs))
    [row] = flood.segment_flood(hand, sp, threshold_m=8.0, junction_body={"j1": "body-a"})
    assert row.min_hand_m == pytest.approx(0.0, abs=0.01)
    assert row.max_depth_m == pytest.approx(8.0, abs=0.01)
    assert row.wet_share == pytest.approx(8 / 20, abs=0.06)
    assert row.local_body == "body-a"


def test_targets_must_cite_a_claim_and_have_a_known_kind(tmp_path):
    p = tmp_path / "t.json"
    p.write_text(json.dumps([{"target_id": "x", "claim_id": "", "kind": "place_dry", "place": "a"}]))
    with pytest.raises(ValueError, match="cite a claim"):
        flood.load_targets(p)
    p.write_text(json.dumps([{"target_id": "x", "claim_id": "C1", "kind": "vibes"}]))
    with pytest.raises(ValueError, match="unknown kind"):
        flood.load_targets(p)


def test_evaluate_and_the_best_interval():
    targets = [
        flood.Target("dry", "C1", "place_dry", place="station"),
        flood.Target("wet", "C2", "place_wet", place="temple"),
        flood.Target("road", "C3", "road_wet_in_area", road="nh", area="town"),
        flood.Target("bld", "C4", "buildings_wet_share_above", area="town", share=0.5),
    ]
    inp = flood.CalibrationInputs(
        point_hand={"station": 9.7, "temple": 3.0},
        road_seg_min={("nh", "town"): [12.0, 6.5, float("nan")]},
        building_hand={"town": [1, 2, 6, 6.5, 7.5, 11, 12, float("nan")]},
    )
    assert flood.evaluate(targets, inp, 5.0) == {"dry": True, "wet": True, "road": False, "bld": False}
    assert all(flood.evaluate(targets, inp, 8.0).values())
    assert flood.evaluate(targets, inp, 10.0)["dry"] is False
    assert flood.valid_interval(targets, inp, [float(t) for t in range(2, 15)]) == [7.0, 8.0, 9.0]
