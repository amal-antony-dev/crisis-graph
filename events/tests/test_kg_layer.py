"""Knowledge layer: input checks (pure) and load + check on a throwaway Neo4j dataset.

The live test runs only when Neo4j answers with the settings in the repo's .env; it uses
its own TEST-<uuid> dataset and removes it afterwards.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from crisisgraph_events import kg_layer as kg

ROOT = Path(__file__).resolve().parents[2]


def places() -> list[dict]:
    return [
        {"place_id": "state", "name": "State", "type": "state", "parent": None},
        {"place_id": "pa", "name": "Pa", "aliases": ["Paa"], "type": "panchayat", "parent": "state"},
        {"place_id": "mb", "name": "Mb", "type": "municipality", "parent": "state"},
        {"place_id": "temple", "name": "Temple", "type": "landmark", "parent": "pa",
         "point": {"lat": 10.1, "lon": 76.3}},
        {"place_id": "nh", "name": "NH 1", "type": "road", "parent": "state"},
    ]


def bodies(*ids: str) -> dict:
    return {"features": [{"properties": {"place_id": i, "pilot_share": 0.5}} for i in ids]}


def build(**over):
    args = {
        "dataset": "D",
        "places": places(),
        "local_bodies": bodies("pa", "mb"),
        "junction_areas": {"J1": "pa", "J2": "pa", "J3": "mb"},
        "place_bindings": [
            {"place_id": "temple", "junction_id": "J1", "distance_m": 4.0},
            {"place_id": "nh", "segment_ids": ["S1", "S2"]},
        ],
    }
    args.update(over)
    return kg.build_layer(**args)


def test_layer_rows_and_counts():
    layer = build()
    assert layer.counts() == {"places": 5, "local_bodies": 2, "in_area": 3, "bound_to": 1, "part_of": 4}
    rows = {r["place_id"]: r for r in layer.places}
    assert rows["pa"]["local_body"] and rows["pa"]["pilot_share"] == 0.5
    assert not rows["temple"]["local_body"]
    assert rows["nh"]["segment_ids"] == ["S1", "S2"]
    assert rows["temple"]["lat"] == 10.1


@pytest.mark.parametrize(
    "over, message",
    [
        ({"local_bodies": bodies("pa", "nowhere")}, "nowhere is not in the gazetteer"),
        ({"local_bodies": bodies("pa", "temple")}, "temple has type landmark"),
        ({"junction_areas": {"J1": "temple"}}, "unknown local bodies"),
        ({"place_bindings": [{"place_id": "ghost", "junction_id": "J1", "distance_m": 1}]}, "unknown place ghost"),
        ({"place_bindings": [{"place_id": "nh", "segment_ids": []}]}, "nh has no segments"),
    ],
)
def test_inconsistent_inputs_load_nothing(over, message):
    with pytest.raises(kg.LayerError, match=message):
        build(**over)


def test_duplicate_place_ids_are_refused():
    with pytest.raises(kg.LayerError, match="duplicate"):
        build(places=places() + [places()[1]])


def test_run_record_keeps_both_commits():
    results = {"git_commit": "aaa", "started_at": "t", "scenario": {"run_id": "r", "seed": 1, "extraction": "simulated"},
               "results": {"reports": {"accepted": 3}}}
    run = kg.run_record(results, "docs/results/r.json", "bbb")
    assert run["results_commit"] == "aaa" and run["code_commit"] == "bbb"
    assert run["synthetic"] is True and run["reports_accepted"] == 3


# ------------------------------------------------------------------ live


@pytest.fixture
def neo4j():
    neo4j_mod = pytest.importorskip("neo4j")
    try:
        uri, user, password = kg.neo4j_settings(ROOT / ".env")
        driver = neo4j_mod.GraphDatabase.driver(uri, auth=(user, password))
        driver.verify_connectivity()
    except Exception as e:  # noqa: BLE001 - any failure means "no live Neo4j here"
        pytest.skip(f"Neo4j not reachable: {type(e).__name__}")
    dataset = f"TEST-{uuid.uuid4()}"
    with driver.session() as s:
        s.run(
            "UNWIND ['J1', 'J2', 'J3', 'J4'] AS id CREATE (:Junction {id: $d + '/' + id, dataset: $d})",
            d=dataset,
        ).consume()
    yield driver, dataset
    with driver.session() as s:
        s.run("MATCH (n) WHERE n.dataset = $d DETACH DELETE n", d=dataset).consume()
    driver.close()


def live_layer(dataset: str, areas: dict[str, str] | None = None):
    def j(x: str) -> str:
        return f"{dataset}/{x}"

    return build(
        dataset=dataset,
        junction_areas={j(k): v for k, v in (areas or {"J1": "pa", "J2": "pa", "J3": "mb"}).items()},
        place_bindings=[{"place_id": "temple", "junction_id": j("J1"), "distance_m": 4.0},
                        {"place_id": "nh", "segment_ids": ["S1"]}],
    )


def test_load_then_check_passes_and_reload_replaces(neo4j):
    driver, dataset = neo4j
    kg.load(driver, live_layer(dataset))
    assert kg.check(driver, live_layer(dataset)) == []
    # A second load with J3 moved to `pa` replaces the layer: no duplicate links.
    moved = live_layer(dataset, {"J1": "pa", "J2": "pa", "J3": "pa"})
    kg.load(driver, moved)
    assert kg.check(driver, moved) == []
    with driver.session() as s:
        rows = s.run(
            "MATCH (j:Junction {dataset: $d})-[:IN_AREA]->(a:LocalBody) RETURN a.place_id AS a, count(j) AS n",
            d=dataset,
        ).data()
        labels = s.run("MATCH (p:Place {dataset: $d, place_id: 'pa'}) RETURN labels(p) AS l", d=dataset).single()["l"]
    assert rows == [{"a": "pa", "n": 3}]
    assert "LocalBody" in labels


def test_check_catches_links_lost_in_a_baseline_reload(neo4j):
    driver, dataset = neo4j
    layer = live_layer(dataset)
    kg.load(driver, layer)
    with driver.session() as s:  # what `load_baseline_graph --clean` does to one junction
        s.run("MATCH (j:Junction {id: $id}) DETACH DELETE j", id=f"{dataset}/J2").consume()
        s.run("CREATE (:Junction {id: $id, dataset: $d})", id=f"{dataset}/J2", d=dataset).consume()
    failures = kg.check(driver, layer)
    assert any(f.startswith("in_area: expected 3, found 2") for f in failures), failures
