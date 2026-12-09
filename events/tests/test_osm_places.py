"""OSM place generation on a tiny synthetic extract (no real OSM data)."""

from __future__ import annotations

from shapely.geometry import box, mapping

from crisisgraph_events.gazetteer import Place
from crisisgraph_events.osm_places import Extract, build, merge, slug

PILOT = box(0.0, 0.0, 10.0, 10.0)


def area(osm_id, name, geom, **props):
    return {"properties": {"osm_id": osm_id, "name": name, **props}, "geometry": mapping(geom)}


def point(osm_id, name, x, y, place=None, tags=""):
    return {
        "properties": {"osm_id": osm_id, "name": name, "place": place, "other_tags": tags},
        "geometry": {"type": "Point", "coordinates": [x, y]},
    }


def extract():
    lb = {"boundary": "local_authority", "admin_level": "8"}
    return Extract(
        points=[
            point("1", "Kadavu", 2.0, 2.0, place="village", tags='"name:ml"=>"കടവ്"'),
            point("2", "Outside", 20.0, 2.0, place="village"),
            point("3", "Kadavu", 7.0, 7.0, place="neighbourhood"),
            point("4", "Kadavu", 2.5, 2.5, tags='"railway"=>"station","name:ml"=>"കടവ്"'),
            point("5", "Mukku", 7.5, 7.5, tags='"railway"=>"station","station"=>"subway"'),
            point("6", "Nameless shop", 3.0, 3.0, tags='"shop"=>"yes"'),
        ],
        areas=[
            area(
                "10",
                "Kadavu",
                box(0, 0, 5, 10),
                **lb,
                other_tags='"local_authority:IN"=>"gram_panchayat"',
            ),
            area(
                "11",
                "Mukku",
                box(5, 0, 15, 10),
                **lb,
                other_tags='"local_authority:IN"=>"municipality"',
            ),
            area(
                "12",
                "Far (East)",
                box(30, 0, 40, 10),
                **lb,
                other_tags='"local_authority:IN"=>"gram_panchayat"',
            ),
            area(
                "13",
                "Block",
                box(0, 0, 10, 10),
                boundary="local_authority",
                admin_level="7",
                other_tags='"local_authority:IN"=>"block_panchayat"',
            ),
            area("20", "West", box(-5, -5, 5, 15), boundary="administrative", admin_level="6"),
            area("21", "East", box(5, -5, 15, 15), boundary="administrative", admin_level="6"),
        ],
        label="test extract",
    )


def test_local_bodies_inside_the_pilot_with_share_and_taluk():
    places, areas = build(extract(), PILOT, "district")
    by_id = {p.place_id: p for p in places}
    assert by_id["kadavu-panchayat"].type == "panchayat"
    assert by_id["kadavu-panchayat"].parent == "west-taluk"
    assert by_id["mukku-municipality"].parent == "east-taluk"
    assert "far-panchayat" not in by_id
    assert "block-panchayat" not in by_id  # level 7 blocks are not local bodies here
    assert "50% of its area" in by_id["mukku-municipality"].evidence
    # A body that straddles the boundary is bound at a point inside the pilot.
    assert by_id["mukku-municipality"].point.lon < 10
    assert {f["properties"]["place_id"] for f in areas["features"]} == {
        "kadavu-panchayat",
        "mukku-municipality",
    }


def test_place_nodes_and_stations():
    places, _ = build(extract(), PILOT, "district")
    by_id = {p.place_id: p for p in places}
    assert by_id["kadavu"].parent == "kadavu-panchayat"
    assert by_id["kadavu"].aliases == ["കടവ്"]
    # Same name again: kept, distinguished by its local body.
    assert by_id["kadavu-mukku-municipality"].parent == "mukku-municipality"
    assert "outside" not in by_id
    station = by_id["kadavu-railway-station"]
    assert station.name == "Kadavu railway station"
    assert station.aliases == ["Kadavu station"]  # not the town's Malayalam name
    assert by_id["mukku-metro-station"].type == "landmark"
    assert not any("nameless" in p.place_id for p in places)


def test_curated_place_replaces_generated_one():
    places, _ = build(extract(), PILOT, "district")
    curated = Place.model_validate(
        {
            "place_id": "kadavu",
            "name": "Kadavu",
            "type": "locality",
            "resolution": "unresolved",
            "evidence": "reviewed",
        }
    )
    merged = {p.place_id: p for p in merge(places, [curated])}
    assert merged["kadavu"].evidence == "reviewed"
    assert len(merged) == len(places)


def test_slug():
    assert slug("Kalady (Ernakulam)") == "kalady"
    assert slug("S N Puram") == "s-n-puram"
