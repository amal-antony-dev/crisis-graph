"""Gazetteer: exact lookup only, integrity checks, boundary test. Synthetic fixtures."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from crisisgraph_events.gazetteer import (
    Gazetteer,
    Place,
    check,
    check_claim_places,
    norm_name,
    point_in_polygon,
)

SQUARE = [(76.0, 10.0), (76.5, 10.0), (76.5, 10.5), (76.0, 10.5), (76.0, 10.0)]


def place(pid, **kw):
    base = {
        "place_id": pid,
        "name": pid.replace("-", " ").title(),
        "type": "locality",
        "resolution": "bound",
        "point": {"lat": 10.2, "lon": 76.2},
        "evidence": "test",
    }
    return Place.model_validate({**base, **kw})


def test_norm_name_folds_case_diacritics_punctuation_and_transliteration():
    assert norm_name("  ALWAYE  Rly. Stn ") == "aluva rly stn"
    assert norm_name("Elookkara") == "elukkara"
    assert norm_name("Café") == "cafe"


def test_lookup_is_exact_never_fuzzy():
    g = Gazetteer(
        [place("aluva-railway-station", name="Aluva Railway Station", aliases=["Alwaye station"])]
    )
    assert g.lookup("aluva railway station") == ["aluva-railway-station"]
    assert g.lookup("ALWAYE STATION") == ["aluva-railway-station"]
    assert g.lookup("aluva railway") == []
    assert g.lookup("Aluva Railway Statoin") == []


def test_lookup_returns_every_match_when_a_name_is_shared():
    g = Gazetteer(
        [
            place("kadungalloor-east", name="Kadungalloor", type="locality"),
            place("kadungalloor", name="Kadungalloor", type="panchayat"),
        ]
    )
    assert g.lookup("kadungalloor") == ["kadungalloor", "kadungalloor-east"]
    report = check(list(g.places.values()), SQUARE)
    assert any("shared by" in w for w in report.warnings)


def test_place_shape_rules():
    with pytest.raises(ValidationError, match="unresolved place cannot have a point"):
        place("x", resolution="unresolved")
    with pytest.raises(ValidationError, match="needs a point"):
        place("x", point=None)
    with pytest.raises(ValidationError, match="bad osm_id"):
        place("x", osm_id="12345")
    with pytest.raises(ValidationError, match="needs evidence"):
        place("x", evidence="  ")
    assert place("x", resolution="unresolved", point=None).point is None


def test_check_boundary_parents_and_cycles():
    places = [
        place("inside"),
        place("far", point={"lat": 9.0, "lon": 77.0}),
        place("far-ok", point={"lat": 9.0, "lon": 77.0}, resolution="outside_boundary"),
        place("wrongly-outside", resolution="outside_boundary"),
        place("orphan", parent="nowhere"),
        place("a", parent="b"),
        place("b", parent="a"),
    ]
    errors = "\n".join(check(places, SQUARE).errors)
    assert "far: bound but its point is outside" in errors
    assert "far-ok" not in errors
    assert "wrongly-outside: marked outside but its point is inside" in errors
    assert "orphan: unknown parent nowhere" in errors
    assert "a: parent cycle" in errors


def test_ancestors_follow_the_hierarchy():
    g = Gazetteer(
        [
            place("kerala", type="state"),
            place("ernakulam", parent="kerala"),
            place("aluva", parent="ernakulam"),
        ]
    )
    assert g.ancestors("aluva") == ["ernakulam", "kerala"]


def test_claim_places_must_exist(tmp_path):
    claims = tmp_path / "claims.jsonl"
    claims.write_text(json.dumps({"claim_id": "C2018-0001", "places": ["aluva", "mars"]}) + "\n")
    problems = check_claim_places(Gazetteer([place("aluva")]), claims)
    assert problems == ["C2018-0001: place mars not in the gazetteer"]


def test_point_in_polygon():
    assert point_in_polygon(76.2, 10.2, SQUARE)
    assert not point_in_polygon(76.6, 10.2, SQUARE)


def test_norm_name_keeps_malayalam_intact():
    assert norm_name("ആലുവ") == "ആലുവ"
    assert norm_name("ആലുവ") != norm_name("ആല")
    # Chillu written with a zero-width joiner and as its atomic code point match.
    assert norm_name("ആലുവ" + chr(0x200D)) == norm_name("ആലുവ")
    assert norm_name("Kalady (എറണാകുളം)") == "kalady എറണാകുളം"


def test_nested_places_may_share_a_name_but_unrelated_ones_warn():
    nested = [
        place("edathala-panchayat", name="Edathala", type="panchayat"),
        place("edathala", name="Edathala", parent="edathala-panchayat"),
    ]
    assert check(nested, SQUARE).warnings == []
    unrelated = [*nested, place("edathala-2", name="Edathala")]
    assert any("shared by" in w for w in check(unrelated, SQUARE).warnings)
