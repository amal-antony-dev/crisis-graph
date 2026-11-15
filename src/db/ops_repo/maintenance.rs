//! Maintenance of the database itself: removing what the first, all-in-one
//! server left behind (M9), and trimming history that no longer points at
//! anything. Run from `migrate_ops`; nothing here runs in a role.

use neo4rs::query;

use super::{OpsRepoError, OpsRepository};

/// Constraints and indexes the first server created.
const LEGACY_CONSTRAINTS: [&str; 3] =
    ["incident_id_unique", "incident_audit_event_id_unique", "resource_reservation_incident_role_unique"];
const LEGACY_INDEXES: [&str; 3] = ["incident_status", "incident_updated_at", "ops_incident_location"];

/// What the first server left in the database.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct LegacyCounts {
    pub incidents: u64,
    pub audit_events: u64,
    pub reservations: u64,
    /// Drop-off beds its open reservations still hold.
    pub beds_held: u64,
    /// Shelters that still carry its per-type vehicle counters.
    pub shelters_with_counters: u64,
}

impl LegacyCounts {
    pub fn is_empty(&self) -> bool {
        *self == Self::default()
    }
}

impl OpsRepository {
    /// Count what the first server left behind. Read-only.
    pub async fn legacy_counts(&self) -> Result<LegacyCounts, OpsRepoError> {
        let q = query(
            "CALL { MATCH (i:Incident) RETURN count(i) AS incidents } \
             CALL { MATCH (a:IncidentAuditEvent) RETURN count(a) AS audit_events } \
             CALL { MATCH (r:ResourceReservation) \
                    RETURN count(r) AS reservations, \
                           coalesce(sum(CASE WHEN r.status = 'RESERVED' THEN r.headcount ELSE 0 END), 0) AS beds_held } \
             CALL { MATCH (s:Shelter) \
                    WHERE s.ambulances_available IS NOT NULL OR s.trucks_available IS NOT NULL \
                       OR s.boats_available IS NOT NULL \
                    RETURN count(s) AS shelters } \
             RETURN incidents, audit_events, reservations, beds_held, shelters",
        );
        let mut result = self.neo4j.graph.execute(q).await?;
        let row = result.next().await?.ok_or_else(|| OpsRepoError::Database("legacy count returned no row".into()))?;
        let count = |name: &str| row.get::<i64>(name).map(|n| n.max(0) as u64);
        Ok(LegacyCounts {
            incidents: count("incidents")?,
            audit_events: count("audit_events")?,
            reservations: count("reservations")?,
            beds_held: count("beds_held")?,
            shelters_with_counters: count("shelters")?,
        })
    }

    /// Remove the first server's data model: its incidents, audit events and
    /// reservations, the per-shelter vehicle counters, and its constraints
    /// and indexes. Beds its open reservations held are returned first (that
    /// server added the headcount to `current_occupancy` when it reserved).
    /// Nothing of the current model is touched. Idempotent. Returns what was
    /// there before.
    pub async fn drop_legacy_model(&self) -> Result<LegacyCounts, OpsRepoError> {
        let before = self.legacy_counts().await?;
        for statement in [
            "MATCH (r:ResourceReservation {status: 'RESERVED'}) \
             MATCH (s:Shelter {id: r.shelter_id}) \
             WITH s, sum(coalesce(r.headcount, 0)) AS beds \
             SET s._lock = true \
             REMOVE s._lock \
             SET s.current_occupancy = CASE WHEN s.current_occupancy >= beds THEN s.current_occupancy - beds ELSE 0 END, \
                 s.version = coalesce(s.version, 0) + 1, s.last_updated = datetime()",
            "MATCH (r:ResourceReservation) DETACH DELETE r",
            "MATCH (a:IncidentAuditEvent) DETACH DELETE a",
            "MATCH (i:Incident) DETACH DELETE i",
            "MATCH (s:Shelter) REMOVE s.ambulances_available, s.trucks_available, s.boats_available",
        ] {
            self.neo4j.graph.run(query(statement)).await?;
        }
        // Schema commands take no parameters; the names are constants.
        for name in LEGACY_CONSTRAINTS {
            self.neo4j.graph.run(query(&format!("DROP CONSTRAINT {name} IF EXISTS"))).await?;
        }
        for name in LEGACY_INDEXES {
            self.neo4j.graph.run(query(&format!("DROP INDEX {name} IF EXISTS"))).await?;
        }
        Ok(before)
    }

    /// Delete vehicle audit events of `dataset` whose task no longer exists.
    ///
    /// Removing a load-test run or a test deletes its tasks, but every hold,
    /// assignment and release also wrote an audit event on the vehicle, and
    /// the pilot's vehicles are permanent. Those events name their task in
    /// the reason ("held for task <id>"); once the task is gone they describe
    /// nothing. Events of tasks that still exist are kept. Returns how many
    /// were removed.
    pub async fn purge_orphan_vehicle_history(&self, dataset: &str) -> Result<u64, OpsRepoError> {
        let mut purged = 0;
        loop {
            let q = query(
                "MATCH (:Shelter {dataset: $dataset})<-[:BASED_AT]-(v:Vehicle)-[:HAS_AUDIT_EVENT]->(a:AuditEvent) \
                 WITH a, [w IN split(a.reason, ' ') WHERE size(w) = 36 AND w CONTAINS '-'][0] AS task_id \
                 WHERE task_id IS NOT NULL AND NOT EXISTS { MATCH (:Task {task_id: task_id}) } \
                 WITH a LIMIT 5000 \
                 DETACH DELETE a \
                 RETURN count(*) AS purged",
            )
            .param("dataset", dataset);
            let batch = match self.write_first_row(q).await? {
                Some(row) => row.get::<i64>("purged")?.max(0) as u64,
                None => 0,
            };
            purged += batch;
            if batch == 0 {
                return Ok(purged);
            }
        }
    }
}
