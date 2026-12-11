"""Scenario planning (plan A4 to A6) on a synthetic town: no real data."""

from __future__ import annotations

import random

from crisisgraph_events import scenario as sc


def town(n=60):
    # junction j{i} at HAND i * 0.15 m (0 to ~9 m), all in one body, all routable
    hand = {f"j{i}": i * 0.15 for i in range(n)}
    xy = {f"j{i}": (10.1 + i * 1e-4, 76.35) for i in range(n)}
    body = {j: "body-a" for j in hand}
    return hand, xy, body


def run(**kw):
    hand, xy, body = town()
    args = {
        "junction_hand": hand, "junction_xy": xy, "junction_body": body, "routable": set(hand),
        "segment_min_hand": {"s-deep": 1.0, "s-mid": 5.5, "s-shallow": 7.6, "s-dry": 7.8,
                             "s-high": 12.0, "s-none": None},
        "named_places": [("Desom", 10.1, 76.35)], "n_reports": 100, "seed": 7,
    }
    args.update(kw)
    return sc.plan(**args)


def test_segments_close_in_the_first_wave_deeper_than_the_limit():
    p = run()
    by = {h.segment_id: h for h in p.hazards}
    assert by["s-deep"].wave == 1 and by["s-deep"].at_s == 0
    assert by["s-mid"].wave == 2 and by["s-mid"].depth_at_wave_m == 1.5
    assert by["s-shallow"].wave == 3
    assert "s-dry" not in by  # 8 - 7.8 = 0.2 m: passable at the peak
    assert "s-high" not in by and "s-none" not in by
    assert by["s-deep"].peak_depth_m == 7.0


def test_reports_split_by_wave_and_callers_are_under_water_when_they_call():
    p = run()
    waves = {w.wave: w for w in sc.DEFAULT_WAVES}
    assert [sum(r.wave == k for r in p.reports) for k in (1, 2, 3)] == [40, 35, 25]
    hand, _, _ = town()
    for r in p.reports:
        assert hand[r.junction_id] < waves[r.wave].level_m
        assert r.depth_m == round(waves[r.wave].level_m - hand[r.junction_id], 2)
        start = (waves[r.wave].start_s + sc.REPORTS_START_AFTER_S) * 1000
        assert start <= r.at_ms < (waves[r.wave].start_s + sc.WAVE_SECONDS) * 1000
    assert [r.at_ms for r in p.reports] == sorted(r.at_ms for r in p.reports)


def test_repeats_keep_device_and_place_and_neighbours_share_only_the_place():
    p = run(n_reports=300)
    first = {}
    for r in p.reports:
        if r.repeat:
            assert any(e.device == r.device and e.junction_id == r.junction_id for e in first.values())
        if r.neighbour:
            assert r.device == f"dev-{r.seq}"
            assert any(e.junction_id == r.junction_id for e in first.values())
        first[r.seq] = r
    assert 0 < sum(r.repeat for r in p.reports) < 60
    assert 0 < sum(r.neighbour for r in p.reports) < 60


def test_same_seed_same_plan_and_a_different_seed_differs():
    assert run() == run()
    assert run().reports != run(seed=8).reports


def test_situation_follows_depth():
    rng = random.Random(1)
    deep = [sc.situation_for(3.0, rng) for _ in range(2000)]
    shallow = [sc.situation_for(0.2, rng) for _ in range(2000)]
    assert "stable" not in deep and deep.count("critical") > 600
    assert "critical" not in shallow and shallow.count("stable") > 1400
    assert 120 < deep.count("unknown") < 280


def test_place_names_only_within_the_limit():
    assert sc.nearest_name(10.1, 76.35, [("Desom", 10.105, 76.35)], 1500) == "Desom"  # ~556 m
    assert sc.nearest_name(10.1, 76.35, [("Far", 10.2, 76.35)], 1500) is None
