"""Knowledge layer: reference geography loaded beside the operational graph.

Plan: docs/internal/knowledge-graph-plan-2026-12-14.md, part 1 (owner-approved).

The layer is rebuilt whole on every load, in one transaction:

- ``(:Place)`` for every gazetteer place; local bodies also carry ``:LocalBody``. Road
  places carry ``segment_ids`` (their directed segments, from the place bindings: OSM
  ways with that road's ``ref``), so queries find a road's segments and hazards without
  new edges on the baseline.
- ``(:Place)-[:PART_OF]->(:Place)`` from the gazetteer's ``parent``.
- ``(:Place)-[:BOUND_TO {distance_m}]->(:Junction)`` from the place bindings.
- ``(:Junction)-[:IN_AREA]->(:LocalBody)`` from point-in-polygon on the local-body
  boundaries (owner decision 2026-12-14, option A). Relationships only: no baseline
  property changes. A baseline reload (``--clean``) deletes them; load the layer again.
- ``(:ScenarioRun)-[:MODELLED_BY]->(:FloodModel)`` for the kept run.

Nothing is written onto operational records (reports, incidents, tasks, hazards, flood
areas); queries join on keys. Every node of the layer carries ``dataset``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LOCAL_BODY_TYPES = {"panchayat", "municipality", "corporation"}
BATCH = 5000

FLOOD_MODEL = {
    "model_id": "hand-v3-fabdem-8m",
    "dem": "FABDEM V1-2",
    "method": "HAND v3 (least-cost priority flood, ED-12)",
    "threshold_m": 8.0,
    "licence": "CC BY-NC-SA 4.0",
    "decision": "ED-10, ED-11, ED-12",
}


class LayerError(ValueError):
    """The input files disagree with each other; nothing is loaded."""


@dataclass
class Layer:
    dataset: str
    places: list[dict[str, Any]]
    local_body_ids: set[str]
    junction_areas: dict[str, str]
    place_junctions: list[dict[str, Any]]
    road_segments: dict[str, list[str]]
    run: dict[str, Any] | None = None
    flood_model: dict[str, Any] = field(default_factory=lambda: dict(FLOOD_MODEL))

    def counts(self) -> dict[str, int]:
        return {
            "places": len(self.places),
            "local_bodies": len(self.local_body_ids),
            "in_area": len(self.junction_areas),
            "bound_to": len(self.place_junctions),
            "part_of": sum(1 for p in self.places if p.get("parent") in self._ids()),
        }

    def _ids(self) -> set[str]:
        return {p["place_id"] for p in self.places}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def run_record(results: dict[str, Any], results_file: str, code_commit: str | None) -> dict[str, Any]:
    scenario = results.get("scenario", {})
    return {
        "run_id": scenario["run_id"],
        "seed": scenario.get("seed"),
        "extraction": scenario.get("extraction"),
        "notes": scenario.get("notes", ""),
        "started_at": results.get("started_at"),
        "results_commit": results.get("git_commit"),
        "code_commit": code_commit,
        "results_file": results_file,
        "reports_accepted": results.get("results", {}).get("reports", {}).get("accepted"),
        "synthetic": True,
    }


def build_layer(
    *,
    dataset: str,
    places: list[dict[str, Any]],
    local_bodies: dict[str, Any],
    junction_areas: dict[str, str],
    place_bindings: list[dict[str, Any]],
    run: dict[str, Any] | None = None,
) -> Layer:
    """Check the inputs against each other and return the layer to load."""
    ids = {p["place_id"] for p in places}
    if len(ids) != len(places):
        raise LayerError("duplicate place_id in the gazetteer")
    by_id = {p["place_id"]: p for p in places}
    lb_ids = {f["properties"]["place_id"] for f in local_bodies["features"]}
    errors: list[str] = []
    for pid in sorted(lb_ids):
        if pid not in by_id:
            errors.append(f"local body {pid} is not in the gazetteer")
        elif by_id[pid]["type"] not in LOCAL_BODY_TYPES:
            errors.append(f"local body {pid} has type {by_id[pid]['type']}")
    stray = sorted(set(junction_areas.values()) - lb_ids)
    if stray:
        errors.append(f"junctions assigned to unknown local bodies: {stray[:5]}")
    point_bindings = [b for b in place_bindings if "junction_id" in b]
    road_segments = {b["place_id"]: list(b["segment_ids"]) for b in place_bindings if "segment_ids" in b}
    for b in place_bindings:
        if b["place_id"] not in ids:
            errors.append(f"binding for unknown place {b['place_id']}")
    for pid, segs in road_segments.items():
        if not segs:
            errors.append(f"road {pid} has no segments")
    if errors:
        raise LayerError("; ".join(errors))
    shares = {f["properties"]["place_id"]: f["properties"].get("pilot_share") for f in local_bodies["features"]}
    rows = []
    for p in places:
        row = {
            "place_id": p["place_id"],
            "name": p["name"],
            "aliases": list(p.get("aliases", [])),
            "type": p["type"],
            "parent": p.get("parent"),
            "approximate": bool(p.get("approximate", False)),
            "resolution": p.get("resolution"),
            "osm_id": p.get("osm_id"),
            "evidence": p.get("evidence", ""),
            "lat": (p.get("point") or {}).get("lat"),
            "lon": (p.get("point") or {}).get("lon"),
            "local_body": p["place_id"] in lb_ids,
            "pilot_share": shares.get(p["place_id"]),
            "segment_ids": road_segments.get(p["place_id"], []),
        }
        rows.append(row)
    return Layer(
        dataset=dataset,
        places=rows,
        local_body_ids=lb_ids,
        junction_areas=dict(junction_areas),
        place_junctions=[dict(b) for b in point_bindings],
        road_segments=road_segments,
        run=run,
    )


# ------------------------------------------------------------------ Neo4j

SCHEMA = [
    "CREATE INDEX kg_place IF NOT EXISTS FOR (p:Place) ON (p.dataset, p.place_id)",
    "CREATE INDEX kg_local_body IF NOT EXISTS FOR (p:LocalBody) ON (p.dataset, p.place_id)",
    "CREATE INDEX kg_run IF NOT EXISTS FOR (r:ScenarioRun) ON (r.run_id)",
]


def _batches(items: list[Any], size: int = BATCH):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _load_tx(tx, layer: Layer) -> None:
    d = layer.dataset
    # Rebuild whole: remove the previous layer of this dataset (and its IN_AREA links).
    tx.run("MATCH (:Junction {dataset: $d})-[r:IN_AREA]->() DELETE r", d=d)
    tx.run("MATCH (p:Place {dataset: $d}) DETACH DELETE p", d=d)
    tx.run(
        "UNWIND $rows AS row CREATE (p:Place) SET p = row, p.dataset = $d "
        "WITH p, row WHERE row.local_body SET p:LocalBody",
        rows=layer.places,
        d=d,
    )
    tx.run(
        "MATCH (p:Place {dataset: $d}) WHERE p.parent IS NOT NULL "
        "MATCH (q:Place {dataset: $d, place_id: p.parent}) CREATE (p)-[:PART_OF]->(q)",
        d=d,
    )
    tx.run(
        "UNWIND $rows AS row MATCH (p:Place {dataset: $d, place_id: row.place_id}) "
        "MATCH (j:Junction {id: row.junction_id, dataset: $d}) "
        "CREATE (p)-[:BOUND_TO {distance_m: row.distance_m}]->(j)",
        rows=layer.place_junctions,
        d=d,
    )
    pairs = [{"j": j, "a": a} for j, a in sorted(layer.junction_areas.items())]
    for chunk in _batches(pairs):
        tx.run(
            "UNWIND $rows AS row MATCH (j:Junction {id: row.j, dataset: $d}) "
            "MATCH (a:LocalBody {dataset: $d, place_id: row.a}) CREATE (j)-[:IN_AREA]->(a)",
            rows=chunk,
            d=d,
        )
    tx.run("MERGE (m:FloodModel {model_id: $m.model_id}) SET m += $m", m=layer.flood_model)
    if layer.run:
        tx.run(
            "MERGE (r:ScenarioRun {run_id: $r.run_id}) SET r += $r, r.dataset = $d "
            "WITH r MATCH (m:FloodModel {model_id: $model}) MERGE (r)-[:MODELLED_BY]->(m)",
            r=layer.run,
            d=d,
            model=layer.flood_model["model_id"],
        )


def load(driver, layer: Layer, database: str | None = None) -> None:
    with driver.session(database=database) as session:
        for statement in SCHEMA:
            session.run(statement).consume()
        session.execute_write(_load_tx, layer)


def check(driver, layer: Layer, database: str | None = None) -> list[str]:
    """Post-load checks; an empty list means the layer is complete."""
    d = layer.dataset
    want = layer.counts()
    failures: list[str] = []

    def one(session, cypher: str, **params) -> Any:
        return session.run(cypher, d=d, **params).single()[0]

    with driver.session(database=database, default_access_mode="READ") as s:
        got = {
            "places": one(s, "MATCH (p:Place {dataset: $d}) RETURN count(p)"),
            "local_bodies": one(s, "MATCH (p:LocalBody {dataset: $d}) RETURN count(p)"),
            "in_area": one(s, "MATCH (:Junction {dataset: $d})-[r:IN_AREA]->() RETURN count(r)"),
            "bound_to": one(s, "MATCH (:Place {dataset: $d})-[r:BOUND_TO]->() RETURN count(r)"),
            "part_of": one(s, "MATCH (:Place {dataset: $d})-[r:PART_OF]->() RETURN count(r)"),
        }
        for key, n in want.items():
            if got[key] != n:
                failures.append(f"{key}: expected {n}, found {got[key]}")
        double = one(
            s,
            "MATCH (j:Junction {dataset: $d})-[r:IN_AREA]->() WITH j, count(r) AS n "
            "WHERE n > 1 RETURN count(j)",
        )
        if double:
            failures.append(f"{double} junctions are in more than one local body")
        missing = one(
            s,
            "MATCH (j:Junction {dataset: $d}) WHERE NOT (j)-[:IN_AREA]->() RETURN count(j)",
        )
        total = one(s, "MATCH (j:Junction {dataset: $d}) RETURN count(j)")
        if total - missing != len(layer.junction_areas):
            failures.append(
                f"{missing} of {total} junctions have no local body; "
                f"the bindings cover {len(layer.junction_areas)}"
            )
        if layer.run:
            prefix = f"SURGE-{layer.run['run_id']}-"
            reports = one(
                s, "MATCH (r:Report) WHERE r.request_id STARTS WITH $p RETURN count(r)", p=prefix
            )
            if layer.run.get("reports_accepted") is not None and reports != layer.run["reports_accepted"]:
                failures.append(f"run has {reports} reports, the results file says {layer.run['reports_accepted']}")
            unplaced = one(
                s,
                "MATCH (r:Report)-[:REPORTS]->(i:OpsIncident)-[:LOCATED_AT]->(j:Junction) "
                "WHERE r.request_id STARTS WITH $p AND NOT (j)-[:IN_AREA]->() "
                "RETURN count(DISTINCT i)",
                p=prefix,
            )
            if unplaced:
                failures.append(f"{unplaced} incidents of the run are at junctions with no local body")
    return failures


def connect(env_file: Path):
    """A driver with the repo's Neo4j settings; server notices (performance hints,
    deprecations) are not printed."""
    from neo4j import GraphDatabase

    uri, user, password = neo4j_settings(env_file)
    return GraphDatabase.driver(uri, auth=(user, password), notifications_min_severity="OFF")


def neo4j_settings(env_file: Path) -> tuple[str, str, str]:
    """NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD from the environment, else from ``.env``.
    Values are never printed."""
    import os

    values: dict[str, str] = {}
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    get = lambda k, default=None: os.environ.get(k) or values.get(k) or default
    uri, user, password = get("NEO4J_URI", "bolt://localhost:7687"), get("NEO4J_USER", "neo4j"), get("NEO4J_PASSWORD")
    if not password:
        raise LayerError("NEO4J_PASSWORD is not set (environment or .env)")
    return uri, user, password
