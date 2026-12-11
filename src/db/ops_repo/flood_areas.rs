//! Transaction T7a (M11), flood-area change: the `:FloodArea` record,
//! `overlay_version` + 1 and `area_version` + 1 on the dataset's
//! `:OverlayState`, an audit event and `HAZARDS_CHANGED`, committed
//! together. The same overlay lock as T7 serialises it with segment hazards.
//!
//! A flood area is a polygon of the water surface. It only says where a boat
//! can go (`solver::water`); it never opens or closes a road, and route
//! verification never reads it.

use chrono::{DateTime, Utc};
use neo4rs::{query, Row, Txn};
use serde_json::json;

use super::hazards::lock_next_version;
use super::{new_id, parse_enum, parse_time, txn_first_row, OpsRepoError, OpsRepository, MAX_WRITE_ATTEMPTS};
use crate::models::{ActorContext, FloodAreaCommand, FloodAreaOutcome, FloodAreaRecord, HazardSource, Permission};
use crate::solver::water::{bounds, parse_area_geometry};

/// Largest stored geometry (GeoJSON text), bytes.
pub const MAX_AREA_BYTES: usize = 8 * 1024 * 1024;
const MAX_REASON_CHARS: usize = 500;
const MAX_LABEL_CHARS: usize = 120;
const MAX_ID_CHARS: usize = 128;

const AREA_FIELDS: &str = "a.area_id AS area_id, a.request_id AS request_id, a.dataset AS dataset, a.label AS label, \
     toString(a.valid_from) AS valid_from, toString(a.valid_until) AS valid_until, a.actor_id AS actor_id, \
     a.reason AS reason, a.source AS source, a.overlay_version AS overlay_version, a.polygons AS polygons, \
     a.vertices AS vertices, a.bounds AS bounds, a.supersedes AS supersedes";

/// `(area_id, geometry_json, valid_from, valid_until)` of an active area.
pub type ActiveArea = (String, String, DateTime<Utc>, Option<DateTime<Utc>>);

/// The active flood areas of a dataset with the `area_version` they were
/// read at, for the snapshot's water map.
#[derive(Debug, Clone, PartialEq)]
pub struct FloodAreaRead {
    pub area_version: u64,
    pub areas: Vec<ActiveArea>,
}

/// A command checked before any write: the parsed geometry's counts.
struct Checked {
    geometry: String,
    polygons: u64,
    vertices: u64,
    bounds: [f64; 4],
}

impl OpsRepository {
    /// Apply a flood area (T7a). Requires `VerifyHazard`. The geometry must
    /// be a valid Polygon or MultiPolygon that overlaps the dataset's
    /// junctions. `supersedes`, if given, must be an active area of the
    /// dataset; it is ended in the same transaction. A repeated `request_id`
    /// returns `Replayed` and changes nothing.
    pub async fn apply_flood_area(
        &self,
        actor: &ActorContext,
        command: &FloodAreaCommand,
    ) -> Result<FloodAreaOutcome, OpsRepoError> {
        authorize(actor)?;
        let checked = validate(command)?;
        let mut attempt = 0;
        loop {
            attempt += 1;
            let mut txn = self.neo4j.graph.start_txn().await?;
            let outcome = finish(apply_in(&mut txn, actor, command, &checked).await, txn).await;
            match outcome {
                Err(OpsRepoError::Transient(_)) if attempt < MAX_WRITE_ATTEMPTS => {
                    tokio::time::sleep(super::jittered_backoff(attempt)).await;
                }
                Err(OpsRepoError::Conflict(_)) => {
                    return match self.flood_area_by_request(&command.request_id).await? {
                        Some(area) => Ok(FloodAreaOutcome::Replayed { area }),
                        None => Err(OpsRepoError::Conflict("concurrent flood-area change".into())),
                    };
                }
                other => return other,
            }
        }
    }

    /// End an active flood area (T7a). Requires `VerifyHazard`.
    /// `NothingToClear` (and no change) if it is not active.
    pub async fn clear_flood_area(
        &self,
        actor: &ActorContext,
        dataset: &str,
        area_id: &str,
        reason: &str,
    ) -> Result<FloodAreaOutcome, OpsRepoError> {
        authorize(actor)?;
        check_text(reason, "reason", MAX_REASON_CHARS)?;
        let mut attempt = 0;
        loop {
            attempt += 1;
            let mut txn = self.neo4j.graph.start_txn().await?;
            let outcome = finish(clear_in(&mut txn, actor, dataset, area_id, reason).await, txn).await;
            match outcome {
                Err(OpsRepoError::Transient(_)) if attempt < MAX_WRITE_ATTEMPTS => {
                    tokio::time::sleep(super::jittered_backoff(attempt)).await;
                }
                other => return other,
            }
        }
    }

    pub async fn flood_area_by_request(&self, request_id: &str) -> Result<Option<FloodAreaRecord>, OpsRepoError> {
        let q = query(&format!("MATCH (a:FloodArea {{request_id: $request_id}}) RETURN {AREA_FIELDS}"))
            .param("request_id", request_id);
        let mut result = self.neo4j.graph.execute(q).await?;
        match result.next().await? {
            Some(row) => Ok(Some(area_from_row(&row)?)),
            None => Ok(None),
        }
    }

    /// Active flood areas of a dataset, without geometry, oldest first.
    pub async fn active_flood_areas(&self, dataset: &str) -> Result<Vec<FloodAreaRecord>, OpsRepoError> {
        let q = query(&format!(
            "MATCH (a:FloodArea {{dataset: $dataset, active: true}}) RETURN {AREA_FIELDS} ORDER BY a.valid_from, a.area_id"
        ))
        .param("dataset", dataset);
        let mut result = self.neo4j.graph.execute(q).await?;
        let mut areas = Vec::new();
        while let Some(row) = result.next().await? {
            areas.push(area_from_row(&row)?);
        }
        Ok(areas)
    }

    /// One area (active or not) with its geometry as GeoJSON text.
    pub async fn flood_area_geometry(&self, area_id: &str) -> Result<Option<(FloodAreaRecord, String)>, OpsRepoError> {
        let q = query(&format!("MATCH (a:FloodArea {{area_id: $area_id}}) RETURN {AREA_FIELDS}, a.geometry_json AS geometry"))
            .param("area_id", area_id);
        let mut result = self.neo4j.graph.execute(q).await?;
        match result.next().await? {
            Some(row) => Ok(Some((area_from_row(&row)?, row.get("geometry")?))),
            None => Ok(None),
        }
    }

    /// `(overlay_version, area_version)` of a dataset (0 if none yet).
    pub async fn overlay_versions(&self, dataset: &str) -> Result<(u64, u64), OpsRepoError> {
        let q = query(
            "OPTIONAL MATCH (o:OverlayState {dataset: $dataset}) \
             RETURN coalesce(o.overlay_version, 0) AS v, coalesce(o.area_version, 0) AS a",
        )
        .param("dataset", dataset);
        let mut result = self.neo4j.graph.execute(q).await?;
        match result.next().await? {
            Some(row) => Ok((row.get::<i64>("v")? as u64, row.get::<i64>("a")? as u64)),
            None => Ok((0, 0)),
        }
    }

    /// The area version and the active areas with geometry, in one statement.
    pub async fn read_flood_areas(&self, dataset: &str) -> Result<FloodAreaRead, OpsRepoError> {
        let q = query(
            "OPTIONAL MATCH (o:OverlayState {dataset: $dataset}) \
             WITH coalesce(o.area_version, 0) AS version \
             OPTIONAL MATCH (a:FloodArea {dataset: $dataset, active: true}) \
             WITH version, a ORDER BY a.valid_from, a.area_id \
             RETURN version, collect([a.area_id, a.geometry_json, toString(a.valid_from), toString(a.valid_until)]) AS areas",
        )
        .param("dataset", dataset);
        let mut result = self.neo4j.graph.execute(q).await?;
        let row = result.next().await?.ok_or_else(|| OpsRepoError::Database("area read returned no row".into()))?;
        let mut areas = Vec::new();
        for entry in row.get::<Vec<Vec<Option<String>>>>("areas")? {
            let (Some(Some(id)), Some(Some(geometry)), Some(Some(from))) = (entry.first(), entry.get(1), entry.get(2)) else {
                continue;
            };
            let until = entry.get(3).cloned().flatten().map(|t| parse_time(&t)).transpose()?;
            areas.push((id.clone(), geometry.clone(), parse_time(from)?, until));
        }
        Ok(FloodAreaRead { area_version: row.get::<i64>("version")? as u64, areas })
    }
}

async fn finish(outcome: Result<FloodAreaOutcome, OpsRepoError>, txn: Txn) -> Result<FloodAreaOutcome, OpsRepoError> {
    if matches!(outcome, Ok(FloodAreaOutcome::Applied { .. } | FloodAreaOutcome::Cleared { .. })) {
        txn.commit().await?;
    } else {
        let _ = txn.rollback().await;
    }
    outcome
}

fn authorize(actor: &ActorContext) -> Result<(), OpsRepoError> {
    if actor.can(Permission::VerifyHazard) {
        Ok(())
    } else {
        Err(OpsRepoError::Forbidden(format!("{} may not change flood areas", actor.actor_id)))
    }
}

fn check_text(value: &str, name: &str, max: usize) -> Result<(), OpsRepoError> {
    let chars = value.trim().chars().count();
    if chars == 0 || chars > max {
        return Err(OpsRepoError::InvalidData(format!("{name} must be 1..={max} characters")));
    }
    Ok(())
}

fn validate(command: &FloodAreaCommand) -> Result<Checked, OpsRepoError> {
    check_text(&command.request_id, "request_id", MAX_ID_CHARS)?;
    check_text(&command.dataset, "dataset", MAX_ID_CHARS)?;
    check_text(&command.label, "label", MAX_LABEL_CHARS)?;
    check_text(&command.reason, "reason", MAX_REASON_CHARS)?;
    if let Some(supersedes) = &command.supersedes {
        check_text(supersedes, "supersedes", MAX_ID_CHARS)?;
    }
    if command.valid_until.is_some_and(|until| until <= Utc::now()) {
        return Err(OpsRepoError::InvalidData("valid_until must be in the future".into()));
    }
    let geometry = command.geometry.to_string();
    if geometry.len() > MAX_AREA_BYTES {
        return Err(OpsRepoError::InvalidData(format!(
            "geometry is {} bytes, more than the limit of {MAX_AREA_BYTES}; simplify it first",
            geometry.len()
        )));
    }
    let polygons = parse_area_geometry(&command.geometry).map_err(|e| OpsRepoError::InvalidData(e.to_string()))?;
    let vertices = polygons.iter().flatten().map(Vec::len).sum::<usize>() as u64;
    let bounds = bounds(&polygons).ok_or_else(|| OpsRepoError::InvalidData("geometry has no polygon".into()))?;
    Ok(Checked { geometry, polygons: polygons.len() as u64, vertices, bounds })
}

async fn apply_in(
    txn: &mut Txn,
    actor: &ActorContext,
    command: &FloodAreaCommand,
    checked: &Checked,
) -> Result<FloodAreaOutcome, OpsRepoError> {
    if let Some(row) = txn_first_row(
        txn,
        query(&format!("MATCH (a:FloodArea {{request_id: $request_id}}) RETURN {AREA_FIELDS}"))
            .param("request_id", command.request_id.clone()),
    )
    .await?
    {
        return Ok(FloodAreaOutcome::Replayed { area: area_from_row(&row)? });
    }

    // The area must overlap the dataset's junctions (bounding boxes).
    let extent = txn_first_row(
        txn,
        query(
            "MATCH (j:Junction {dataset: $dataset}) \
             RETURN count(j) AS n, min(j.lon) AS w, min(j.lat) AS s, max(j.lon) AS e, max(j.lat) AS nn",
        )
        .param("dataset", command.dataset.clone()),
    )
    .await?
    .ok_or_else(|| OpsRepoError::Database("dataset extent returned no row".into()))?;
    if extent.get::<i64>("n")? == 0 {
        return Err(OpsRepoError::NotFound(format!("dataset {} has no junctions", command.dataset)));
    }
    let [w, s, e, n] = checked.bounds;
    let (dw, ds, de, dn): (f64, f64, f64, f64) = (extent.get("w")?, extent.get("s")?, extent.get("e")?, extent.get("nn")?);
    if e < dw || w > de || n < ds || s > dn {
        return Err(OpsRepoError::InvalidData(format!("the flood area does not overlap dataset {}", command.dataset)));
    }

    let version = lock_next_version(txn, &command.dataset).await?;
    if let Some(old) = &command.supersedes {
        let active = txn_first_row(
            txn,
            query("MATCH (a:FloodArea {area_id: $id, dataset: $dataset, active: true}) RETURN a.area_id AS id")
                .param("id", old.clone())
                .param("dataset", command.dataset.clone()),
        )
        .await?;
        if active.is_none() {
            return Err(OpsRepoError::NotAvailable(format!("flood area {old} is not active in {}", command.dataset)));
        }
    }
    let area_id = new_id();
    let payload = json!({
        "dataset": command.dataset, "overlay_version": version, "change": "AREA_APPLIED",
        "area_id": area_id, "label": command.label.trim(), "supersedes": command.supersedes,
        "polygons": checked.polygons, "vertices": checked.vertices,
    })
    .to_string();
    let row = txn_first_row(
        txn,
        query(&format!(
            "MATCH (o:OverlayState {{dataset: $dataset}}) \
             SET o.overlay_version = $version, o.area_version = coalesce(o.area_version, 0) + 1, \
                 o.updated_at = datetime() \
             WITH o \
             OPTIONAL MATCH (old:FloodArea {{area_id: $supersedes, dataset: $dataset, active: true}}) \
             FOREACH (x IN CASE WHEN old IS NULL THEN [] ELSE [old] END | \
                 SET x.active = false, x.ended_at = datetime(), x.end_reason = 'SUPERSEDED', \
                     x.superseded_by = $area_id, x.ended_by = $actor_id) \
             WITH o, old \
             CREATE (a:FloodArea {{ \
                 area_id: $area_id, request_id: $request_id, dataset: $dataset, label: $label, \
                 geometry_json: $geometry, polygons: $polygons, vertices: $vertices, bounds: $bounds, \
                 valid_from: datetime(), \
                 valid_until: CASE WHEN $valid_until IS NULL THEN null ELSE datetime($valid_until) END, \
                 actor_id: $actor_id, reason: $reason, source: $source, overlay_version: $version, \
                 area_version: o.area_version, supersedes: $supersedes, active: true, created_at: datetime() }}) \
             CREATE (a)-[:HAS_AUDIT_EVENT]->(:AuditEvent {{ \
                 event_id: $audit_id, aggregate_type: 'FloodArea', aggregate_id: $area_id, \
                 action: 'FLOOD_AREA_APPLIED', actor_id: $actor_id, to_state: 'ACTIVE', new_version: $version, \
                 reason: $reason, occurred_at: datetime(), details_json: $payload }}) \
             CREATE (:OutboxEvent {{ \
                 event_id: $outbox_id, aggregate_id: $dataset, type: 'HAZARDS_CHANGED', \
                 payload_json: $payload, created_at: datetime(), published: false, attempts: 0 }}) \
             RETURN {AREA_FIELDS}, o.area_version AS area_version, old.area_id AS superseded"
        ))
        .param("dataset", command.dataset.clone())
        .param("version", version as i64)
        .param("area_id", area_id)
        .param("request_id", command.request_id.clone())
        .param("label", command.label.trim())
        .param("geometry", checked.geometry.clone())
        .param("polygons", checked.polygons as i64)
        .param("vertices", checked.vertices as i64)
        .param("bounds", checked.bounds.to_vec())
        .param("valid_until", command.valid_until.map(|t| t.to_rfc3339()))
        .param("actor_id", actor.actor_id.clone())
        .param("reason", command.reason.trim())
        .param("source", command.source.as_str())
        .param("supersedes", command.supersedes.clone())
        .param("audit_id", new_id())
        .param("outbox_id", new_id())
        .param("payload", payload),
    )
    .await?
    .ok_or_else(|| OpsRepoError::Database("flood-area write returned no row".into()))?;
    Ok(FloodAreaOutcome::Applied {
        area: area_from_row(&row)?,
        overlay_version: version,
        area_version: row.get::<i64>("area_version")? as u64,
        superseded: row.get("superseded")?,
    })
}

async fn clear_in(
    txn: &mut Txn,
    actor: &ActorContext,
    dataset: &str,
    area_id: &str,
    reason: &str,
) -> Result<FloodAreaOutcome, OpsRepoError> {
    let version = lock_next_version(txn, dataset).await?;
    let active = txn_first_row(
        txn,
        query("MATCH (a:FloodArea {area_id: $id, dataset: $dataset, active: true}) RETURN a.area_id AS id")
            .param("id", area_id)
            .param("dataset", dataset),
    )
    .await?;
    if active.is_none() {
        return Ok(FloodAreaOutcome::NothingToClear);
    }
    let payload = json!({
        "dataset": dataset, "overlay_version": version, "change": "AREA_CLEARED", "area_id": area_id,
    })
    .to_string();
    let row = txn_first_row(
        txn,
        query(
            "MATCH (o:OverlayState {dataset: $dataset}), (a:FloodArea {area_id: $id, dataset: $dataset, active: true}) \
             SET o.overlay_version = $version, o.area_version = coalesce(o.area_version, 0) + 1, \
                 o.updated_at = datetime(), \
                 a.active = false, a.ended_at = datetime(), a.end_reason = 'CLEARED', a.ended_by = $actor_id, \
                 a.clear_reason = $reason \
             CREATE (a)-[:HAS_AUDIT_EVENT]->(:AuditEvent { \
                 event_id: $audit_id, aggregate_type: 'FloodArea', aggregate_id: a.area_id, \
                 action: 'FLOOD_AREA_CLEARED', actor_id: $actor_id, to_state: 'CLEARED', new_version: $version, \
                 reason: $reason, occurred_at: datetime(), details_json: $payload }) \
             CREATE (:OutboxEvent { \
                 event_id: $outbox_id, aggregate_id: $dataset, type: 'HAZARDS_CHANGED', \
                 payload_json: $payload, created_at: datetime(), published: false, attempts: 0 }) \
             RETURN o.area_version AS area_version",
        )
        .param("dataset", dataset)
        .param("id", area_id)
        .param("version", version as i64)
        .param("actor_id", actor.actor_id.clone())
        .param("reason", reason.trim())
        .param("audit_id", new_id())
        .param("outbox_id", new_id())
        .param("payload", payload),
    )
    .await?
    .ok_or_else(|| OpsRepoError::Database("flood-area clear returned no row".into()))?;
    Ok(FloodAreaOutcome::Cleared {
        area_id: area_id.to_string(),
        overlay_version: version,
        area_version: row.get::<i64>("area_version")? as u64,
    })
}

fn area_from_row(row: &Row) -> Result<FloodAreaRecord, OpsRepoError> {
    Ok(FloodAreaRecord {
        area_id: row.get("area_id")?,
        request_id: row.get("request_id")?,
        dataset: row.get("dataset")?,
        label: row.get("label")?,
        valid_from: parse_time(&row.get::<String>("valid_from")?)?,
        valid_until: row.get::<Option<String>>("valid_until")?.map(|t| parse_time(&t)).transpose()?,
        actor_id: row.get("actor_id")?,
        reason: row.get("reason")?,
        source: parse_enum(&row.get::<String>("source")?, HazardSource::parse, "hazard source")?,
        overlay_version: row.get::<i64>("overlay_version")? as u64,
        polygons: row.get::<i64>("polygons")? as u64,
        vertices: row.get::<i64>("vertices")? as u64,
        bounds: row.get("bounds")?,
        supersedes: row.get("supersedes")?,
    })
}
