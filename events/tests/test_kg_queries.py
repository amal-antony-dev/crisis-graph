"""Knowledge-graph templates on a small hand-built run (live Neo4j, TEST- dataset).

The fixture: 4 junctions in two local bodies (pa: J1, J2; mb: J3, J4), one road segment
J3->J4 that is "NH 1", one shelter at J4. Four reports of run R:

- r1 (new) and r2 (repeat caller, D-2) -> I1 at J1: CRITICAL, 4 people, boat mission
  (island), completed; first vehicle 100 s after r1.
- r3 -> I2 at J3: URGENT, 2 people, boat mission (terminal), boat still queued, escalated
  OVERDUE, re-planned once.
- r4 -> I3 at J2: STABLE, 1 person, road pickup assigned 50 s after r4; flagged as a
  possible duplicate of I1, 30 m away.

Shelter SH: capacity 5; the run reserves 4 beds (I1) then 1 (I3), so it fills at the
second reservation. NH 1's only segment is closed by the run.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from crisisgraph_events import kg_layer as kg
from crisisgraph_events import kg_queries as q

ROOT = Path(__file__).resolve().parents[2]
T0 = "2026-01-01T10:00:00Z"


@pytest.fixture(scope="module")
def world():
    pytest.importorskip("neo4j")
    try:
        driver = kg.connect(ROOT / ".env")
        driver.verify_connectivity()
    except Exception as e:  # noqa: BLE001 - any failure means "no live Neo4j here"
        pytest.skip(f"Neo4j not reachable: {type(e).__name__}")
    d = f"TEST-{uuid.uuid4()}"
    run = f"TESTRUN-{uuid.uuid4().hex[:8]}"
    p = f"SURGE-{run}-"
    with driver.session() as s:
        s.run(
            """
            UNWIND [['J1', 10.00, 76.00], ['J2', 10.00, 76.01], ['J3', 10.01, 76.00], ['J4', 10.01, 76.01]] AS j
            CREATE (:Junction {id: $d + '/' + j[0], dataset: $d, lat: j[1], lon: j[2],
                               location: point({latitude: j[1], longitude: j[2]})})
            """,
            d=d,
        ).consume()
        s.run(
            "MATCH (a:Junction {id: $d + '/J3'}), (b:Junction {id: $d + '/J4'}) "
            "CREATE (a)-[:CONNECTS_TO {segment_id: $d + '/S1', dataset: $d}]->(b)",
            d=d,
        ).consume()
    layer = kg.build_layer(
        dataset=d,
        places=[
            {"place_id": "st", "name": "State", "type": "state"},
            {"place_id": "pa", "name": "Paadam", "type": "panchayat", "parent": "st"},
            {"place_id": "mb", "name": "Mbtown", "type": "municipality", "parent": "st"},
            {"place_id": "mbtown", "name": "Mbtown", "type": "locality", "parent": "mb",
             "point": {"lat": 10.01, "lon": 76.0}},
            {"place_id": "temple", "name": "Big Temple", "aliases": ["Valiya Kshetram"], "type": "landmark",
             "parent": "pa", "point": {"lat": 10.0, "lon": 76.0}},
            {"place_id": "nh", "name": "NH 1", "type": "road", "parent": "st"},
        ],
        local_bodies={"features": [{"properties": {"place_id": "pa"}}, {"properties": {"place_id": "mb"}}]},
        junction_areas={f"{d}/J1": "pa", f"{d}/J2": "pa", f"{d}/J3": "mb", f"{d}/J4": "mb"},
        place_bindings=[{"place_id": "nh", "segment_ids": [f"{d}/S1"]}],
    )
    kg.load(driver, layer)
    with driver.session() as s:
        s.run(
            """
            WITH datetime($t0) AS t0
            MATCH (j1:Junction {id: $d + '/J1'}), (j2:Junction {id: $d + '/J2'}), (j3:Junction {id: $d + '/J3'})
            CREATE (i1:OpsIncident {incident_id: $d + '/I1', dataset: $d, status: 'COMPLETED',
                    mission: 'BOAT_THEN_ROAD', headcount: 4, urgency: 'CRITICAL'})-[:LOCATED_AT]->(j1)
            CREATE (i2:OpsIncident {incident_id: $d + '/I2', dataset: $d, status: 'TRIAGE_APPROVED',
                    mission: 'BOAT_THEN_ROAD', headcount: 2, urgency: 'URGENT'})-[:LOCATED_AT]->(j3)
            CREATE (i3:OpsIncident {incident_id: $d + '/I3', dataset: $d, status: 'ASSIGNED',
                    headcount: 1, urgency: 'STABLE'})-[:LOCATED_AT]->(j2)
            CREATE (:Report {request_id: $p + '1', dataset: $d, dedup_rule: 'NEW', received_at: t0,
                    raw_text: 'water rising, 4 of us on the roof'})-[:REPORTS]->(i1)
            CREATE (:Report {request_id: $p + '2', dataset: $d, dedup_rule: 'D-2',
                    received_at: t0 + duration({seconds: 20})})-[:REPORTS]->(i1)
            CREATE (:Report {request_id: $p + '3', dataset: $d, dedup_rule: 'NEW', received_at: t0})-[:REPORTS]->(i2)
            CREATE (:Report {request_id: $p + '4', dataset: $d, dedup_rule: 'NEW', received_at: t0})-[:REPORTS]->(i3)
            CREATE (i1)-[:HAS_TASK]->(:Task {task_id: $d + '/W1', dataset: $d, kind: 'WATER_EXTRACTION',
                    status: 'COMPLETED', topology: 'AREA_ISLAND', water_eta_s: 600.0,
                    staging_junction_id: $d + '/J2', assigned_at: t0 + duration({seconds: 100}), created_at: t0})
            CREATE (i1)-[:HAS_TASK]->(:Task {task_id: $d + '/R1', dataset: $d, kind: 'ROAD_EVACUATION',
                    status: 'COMPLETED', assigned_at: t0 + duration({seconds: 900}), created_at: t0})
            CREATE (i2)-[:HAS_TASK]->(w2:Task {task_id: $d + '/W2', dataset: $d, kind: 'WATER_EXTRACTION',
                    status: 'QUEUED', topology: 'AREA_TERMINAL', water_eta_s: 1200.0,
                    staging_junction_id: $d + '/J2', escalations: ['OVERDUE'], created_at: t0})
            CREATE (w2)-[:HAS_AUDIT_EVENT]->(:AuditEvent {dataset: $d, action: 'TASK_ESCALATED', reason: 'OVERDUE',
                    occurred_at: t0 + duration({seconds: 700}), details_json: '{"waited_s":700}'})
            CREATE (i2)-[:HAS_AUDIT_EVENT]->(:AuditEvent {dataset: $d, action: 'MISSION_REPLANNED',
                    occurred_at: t0 + duration({seconds: 300})})
            CREATE (i3)-[:HAS_TASK]->(:Task {task_id: $d + '/P3', dataset: $d, kind: 'ROAD_PICKUP',
                    status: 'ASSIGNED', assigned_at: t0 + duration({seconds: 50}), created_at: t0})
            CREATE (i3)-[:POSSIBLE_DUPLICATE {distance_m: 30.0, resolution: 'OPEN', rule: 'D-3'}]->(i1)
            CREATE (:Shelter {id: $d + '/SH', dataset: $d, name: 'Hub', capacity: 5, current_occupancy: 5,
                    junction_id: $d + '/J4'})
            CREATE (:Reservation {reservation_id: $d + '/B1', dataset: $d, shelter_id: $d + '/SH', beds: 4,
                    incident_id: $d + '/I1', created_at: t0 + duration({seconds: 1000})})
            CREATE (:Reservation {reservation_id: $d + '/B2', dataset: $d, shelter_id: $d + '/SH', beds: 1,
                    incident_id: $d + '/I3', created_at: t0 + duration({seconds: 2000})})
            CREATE (:Hazard {hazard_id: $d + '/H1', dataset: $d, segment_id: $d + '/S1', request_id: $p + 'HZ-1',
                    active_key: $d + '/S1', valid_from: t0})
            """,
            d=d, p=p, t0=T0,
        ).consume()
    yield driver, q.Scope(run, dataset=d), d
    with driver.session() as s:
        s.run("MATCH (n) WHERE n.dataset = $d DETACH DELETE n", d=d).consume()
    driver.close()


def by(rows, key):
    return {r[key]: r for r in rows}


def test_area_summary(world):
    driver, scope, _ = world
    out = q.area_summary(driver, scope)
    areas = by(out["areas"], "local_body")
    assert {k: areas["pa"][k] for k in ("sos", "incidents", "persons", "boat_missions", "completed",
                                        "waiting_for_boat", "escalated_tasks")} == \
        {"sos": 3, "incidents": 2, "persons": 5, "boat_missions": 1, "completed": 1,
         "waiting_for_boat": 0, "escalated_tasks": 0}
    assert {k: areas["mb"][k] for k in ("sos", "incidents", "persons_not_completed", "waiting_for_boat",
                                        "escalated_tasks")} == \
        {"sos": 1, "incidents": 1, "persons_not_completed": 2, "waiting_for_boat": 1, "escalated_tasks": 1}
    assert out["whole_run"] == [{"sos": 4, "incidents": 3, "boat_missions": 2, "completed": 1}]
    assert [a["local_body"] for a in q.area_summary(driver, scope, "mb")["areas"]] == ["mb"]
    with pytest.raises(q.TemplateError, match="not a local body"):
        q.area_summary(driver, scope, "temple")


def test_wait_times(world):
    driver, scope, _ = world
    [all_] = q.wait_times(driver, scope)["groups"]
    assert (all_["incidents"], all_["assigned"], all_["never_assigned"]) == (3, 2, 1)
    assert (all_["p50_s"], all_["p95_s"], all_["max_s"]) == (50, 100, 100)
    tiers = by(q.wait_times(driver, scope, group_by="tier")["groups"], "group")
    assert tiers["CRITICAL"]["p50_s"] == 100 and tiers["STABLE"]["p50_s"] == 50
    assert tiers["URGENT"]["assigned"] == 0 and tiers["URGENT"]["p50_s"] is None
    assert [g["group"] for g in q.wait_times(driver, scope, group_by="area")["groups"]] == ["Paadam", "Mbtown"]
    with pytest.raises(q.TemplateError):
        q.wait_times(driver, scope, tier="PANIC")


def test_shelter_load(world):
    driver, scope, d = world
    [hub] = q.shelter_load(driver, scope)["shelters"]
    assert (hub["beds_reserved_by_the_run"], hub["occupied_before_the_run"], hub["free_now"]) == (5, 0, 0)
    assert hub["filled_at"].startswith("2026-01-01T10:33:20")
    assert hub["filled_by_incident"] == f"{d}/I3"
    assert (hub["road_segments_at_hub"], hub["closed_by_the_run"]) == (1, 1)


def test_boat_missions(world):
    driver, scope, d = world
    out = q.boat_missions(driver, scope)
    assert out["summary"] == [{"missions": 2, "completed": 1, "island_with_walk": 1, "boat_not_yet_assigned": 1}]
    assert out["top_staging_points"][0]["staging"] == f"{d}/J2"
    assert out["top_staging_points"][0]["boat_legs"] == 2
    assert out["longest_water_legs"][0]["incident_id"] == f"{d}/I2"
    assert out["replanned"] == [{"replans": 1, "missions_replanned": 1}]
    near = q.boat_missions(driver, scope, near_place="temple", within_m=500)
    assert near["summary"][0]["missions"] == 1
    assert q.boat_missions(driver, scope, topology="AREA_ISLAND")["summary"][0]["missions"] == 1
    with pytest.raises(q.TemplateError):
        q.boat_missions(driver, scope, near_place="nh")


def test_escalations_and_duplicates(world):
    driver, scope, d = world
    esc = q.escalations(driver, scope)
    assert esc["counts"] == [{"reason": "OVERDUE", "task_kind": "WATER_EXTRACTION", "tasks": 1}]
    assert esc["tasks"][0]["local_body"] == "Mbtown"
    assert q.escalations(driver, scope, local_body="pa")["counts"] == []
    dup = q.duplicates(driver, scope)
    assert dup["repeat_calls"] == [{"repeat_calls_attached": 1}]
    assert dup["possible_duplicates"] == [{"possible_duplicate_pairs": 1}]
    assert dup["pairs"][0]["possible_duplicate_of"] == f"{d}/I1"
    assert q.duplicates(driver, scope, "mb")["possible_duplicates"] == [{"possible_duplicate_pairs": 0}]


def test_incident_and_closed_roads(world):
    driver, scope, d = world
    one = q.incident(driver, scope, f"{d}/I1")
    assert one["incident"][0]["local_body"] == "Paadam"
    assert [r["dedup"] for r in one["reports"]] == ["NEW", "D-2"]
    assert {t["kind"] for t in one["tasks"]} == {"WATER_EXTRACTION", "ROAD_EVACUATION"}
    assert [(x["shelter"], x["beds"]) for x in one["dropoff"]] == [("Hub", 4)]
    with pytest.raises(q.TemplateError, match="not part of run"):
        q.incident(driver, scope, "someone-else")
    road = q.closed_roads(driver, scope, "nh")
    assert road["road"][0]["segments_closed_by_the_run"] == 1
    assert road["road"][0]["first_closed_at"].startswith("2026-01-01T10:00:00")
    assert [i["incident_id"] for i in road["incidents_near_closed_stretches"]] == [f"{d}/I2"]
    with pytest.raises(q.TemplateError, match="not a road"):
        q.closed_roads(driver, scope, "temple")


def test_place_resolution(world):
    driver, scope, _ = world
    ids = lambda text, **kw: [r["place_id"] for r in q.resolve_place(driver, scope, text, **kw)]
    assert ids("Paadam") == ["pa"]
    assert ids("Paadam panchayat") == ["pa"]
    assert ids("Paadamu") == ["pa"]                     # spelling variant (Chengamanad/u)
    assert ids("Padam") == []                           # short names: exact only
    assert ids("temple") == ["temple"]                  # a word of the name
    assert ids("valiya kshetram") == ["temple"]         # alias
    assert sorted(ids("Mbtown")) == ["mb", "mbtown"]    # ambiguous: ask back
    assert ids("Mbtown", prefer_area=True) == ["mb"]
    assert ids("Atlantis") == []


def test_queries_cannot_write(world):
    driver, _, d = world
    from neo4j.exceptions import ClientError

    with pytest.raises(ClientError):
        q._read(driver, "CREATE (n:Nope {dataset: $d}) RETURN n", {"d": d})
