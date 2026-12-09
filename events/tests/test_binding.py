"""Binding places to a tiny synthetic road graph."""

from __future__ import annotations

import json

from shapely.geometry import box, mapping

from crisisgraph_events.binding import bind
from crisisgraph_events.gazetteer import Place

# About 111 m per 0.001 degree of latitude.
JUNCTIONS = [("node/1", 0.0, 0.0), ("node/2", 0.0, 0.01), ("node/3", 0.0, 0.5)]


def write(tmp_path, name, data):
    p = tmp_path / name
    p.write_text(json.dumps(data))
    return p


def fc(features):
    return {"type": "FeatureCollection", "features": features}


def files(tmp_path):
    junctions = fc(
        [
            {"properties": {"junction_id": j}, "geometry": {"type": "Point", "coordinates": [x, y]}}
            for j, x, y in JUNCTIONS
        ]
    )
    segments = fc(
        [
            {"properties": {"segment_id": "way/7/seg/0/fwd", "osm_way_id": 7}, "geometry": None},
            {"properties": {"segment_id": "way/8/seg/0/fwd", "osm_way_id": 8}, "geometry": None},
        ]
    )
    areas = fc(
        [
            {
                "properties": {"place_id": "low-panchayat"},
                "geometry": mapping(box(-1, -1, 1, 0.005)),
            },
            {
                "properties": {"place_id": "high-panchayat"},
                "geometry": mapping(box(-1, 0.005, 1, 0.3)),
            },
        ]
    )
    raw = {"elements": [{"type": "way", "id": 7, "tags": {"ref": "NH544"}}]}
    return (
        write(tmp_path, "j.geojson", junctions),
        write(tmp_path, "s.geojson", segments),
        write(tmp_path, "a.geojson", areas),
        write(tmp_path, "raw.json", raw),
    )


def place(pid, lat, lon, ptype="landmark", evidence="test", **kw):
    return Place.model_validate(
        {
            "place_id": pid,
            "name": pid,
            "type": ptype,
            "resolution": "bound",
            "point": {"lat": lat, "lon": lon},
            "evidence": evidence,
            **kw,
        }
    )


def test_bind_junctions_places_and_roads(tmp_path):
    places = [
        place("near", 0.0005, 0.0),  # about 55 m from node/1
        place("far-landmark", 0.003, 0.0),  # about 330 m: beyond 150 m for a landmark
        place("far-locality", 0.003, 0.0, ptype="locality"),  # within 500 m for a locality
        place("panchayat", 0.0, 0.0, ptype="panchayat"),  # areas are not bound to a junction
        place("nh-544", 0.0, 0.0, ptype="road"),
    ]
    b = bind(places, *files(tmp_path))
    assert b.junction_body == {"node/1": "low-panchayat", "node/2": "high-panchayat"}
    assert b.place_junction["near"][0] == "node/1"
    assert 50 < b.place_junction["near"][1] < 60
    assert "far-landmark" not in b.place_junction
    assert any(u.startswith("far-landmark:") for u in b.unbound)
    assert b.place_junction["far-locality"][0] == "node/1"
    assert "panchayat" not in b.place_junction
    assert b.road_segments == {"nh-544": ["way/7/seg/0/fwd"]}
    assert b.problems == []


def test_a_pipeline_landmark_must_bind_to_the_pipelines_junction(tmp_path):
    ev = "existing landmark in src/ingestion/spatial_resolver.rs, junction node/2"
    b = bind([place("station", 0.0, 0.0, evidence=ev)], *files(tmp_path))
    assert b.problems == ["station: bound to node/1, but the pipeline uses node/2"]
