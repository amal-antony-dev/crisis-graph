//! Creates and maintains the operational data model.
//!
//! Idempotent: creates constraints and indexes, the pilot shelters, the
//! hazard `OverlayState`, and vehicle records for the baseline fleet, and
//! moves hazards stored on road segments into hazard records (M4). Existing
//! records are not modified.
//!
//! Two opt-in clean-ups (M9), each only when its flag is given:
//! - `--drop-legacy`: remove what the first, all-in-one server left in the
//!   database (its incidents, audit events and reservations, the per-shelter
//!   vehicle counters, its constraints and indexes), returning the beds its
//!   open reservations still held. That server was removed from the code;
//!   the tag `legacy-server-final` keeps it.
//! - `--purge-orphan-history`: delete vehicle audit events whose task no
//!   longer exists (left by earlier load-test and demo runs), and published
//!   outbox events past their retention.
//!
//! Without a flag, both are only counted and reported.
//!
//! Examples:
//! cargo run --bin migrate_ops
//! cargo run --bin migrate_ops -- --drop-legacy --purge-orphan-history

use neo4rs::query;
use tracing::info;

use crisis_graph::config::Config;
use crisis_graph::db::{
    ensure_ops_schema, FleetCapacities, Neo4jClient, OpsRepository, StateManager,
};

const DATASET: &str = "aluva-periyar-pilot";
const FLAGS: [&str; 2] = ["--drop-legacy", "--purge-orphan-history"];

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if let Some(unknown) = args.iter().find(|a| !FLAGS.contains(&a.as_str())) {
        return Err(format!("unknown argument '{unknown}' (flags: {})", FLAGS.join(", ")).into());
    }
    let drop_legacy = args.iter().any(|a| a == "--drop-legacy");
    let purge_history = args.iter().any(|a| a == "--purge-orphan-history");

    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info".into()),
        )
        .init();

    let config = Config::from_env();
    let neo4j = Neo4jClient::connect(&config).await?;
    neo4j.ping().await?;

    print_counts(&neo4j, "before").await?;

    ensure_ops_schema(&neo4j).await?;
    info!("Operational constraints and indexes ensured");

    // Shelters must exist before vehicles can be based at them.
    StateManager::new(neo4j.clone()).ensure_aluva_shelters().await?;

    neo4j
        .graph
        .run(
            query(
                "MERGE (o:OverlayState {dataset: $dataset}) \
                 ON CREATE SET o.overlay_version = 0, o.updated_at = datetime()",
            )
            .param("dataset", DATASET),
        )
        .await?;

    let migrated = OpsRepository::new(neo4j.clone()).migrate_segment_hazards().await?;
    info!(migrated, "Road-segment hazards moved into hazard records");

    let created = OpsRepository::new(neo4j.clone())
        .seed_baseline_fleet(FleetCapacities::default())
        .await?;
    info!(created, "Baseline fleet vehicles created (existing vehicles unchanged)");

    print_counts(&neo4j, "after").await?;

    let repo = OpsRepository::new(neo4j.clone());
    let legacy = repo.legacy_counts().await?;
    if drop_legacy {
        let removed = repo.drop_legacy_model().await?;
        println!(
            "Legacy model removed: {} incidents, {} audit events, {} reservations ({} beds returned), \
             vehicle counters on {} shelters, and its constraints and indexes.",
            removed.incidents, removed.audit_events, removed.reservations, removed.beds_held, removed.shelters_with_counters
        );
    } else if !legacy.is_empty() {
        println!(
            "Legacy model still present: {} incidents, {} audit events, {} reservations holding {} beds, \
             vehicle counters on {} shelters. Re-run with --drop-legacy to remove it.",
            legacy.incidents, legacy.audit_events, legacy.reservations, legacy.beds_held, legacy.shelters_with_counters
        );
    }

    let orphans = orphan_vehicle_history(&neo4j).await?;
    if purge_history {
        let events = repo.purge_orphan_vehicle_history(DATASET).await?;
        let mut outbox = 0;
        loop {
            let batch = repo.purge_published(config.params.outbox_retention_days).await?;
            outbox += batch;
            if batch == 0 {
                break;
            }
        }
        println!("Orphan history purged: {events} vehicle audit events, {outbox} published outbox events past retention.");
    } else if orphans > 0 {
        println!("{orphans} vehicle audit events refer to tasks that no longer exist. Re-run with --purge-orphan-history to remove them.");
    }
    Ok(())
}

/// Vehicle audit events of the pilot whose task no longer exists (the same
/// rule as `purge_orphan_vehicle_history`).
async fn orphan_vehicle_history(neo4j: &Neo4jClient) -> Result<i64, Box<dyn std::error::Error + Send + Sync>> {
    let mut result = neo4j
        .graph
        .execute(
            query(
                "MATCH (:Shelter {dataset: $dataset})<-[:BASED_AT]-(:Vehicle)-[:HAS_AUDIT_EVENT]->(a:AuditEvent) \
                 WITH a, [w IN split(a.reason, ' ') WHERE size(w) = 36 AND w CONTAINS '-'][0] AS task_id \
                 WHERE task_id IS NOT NULL AND NOT EXISTS { MATCH (:Task {task_id: task_id}) } \
                 RETURN count(a) AS n",
            )
            .param("dataset", DATASET),
        )
        .await?;
    Ok(match result.next().await? {
        Some(row) => row.get("n")?,
        None => 0,
    })
}

async fn print_counts(
    neo4j: &Neo4jClient,
    label: &str,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let mut result = neo4j
        .graph
        .execute(query(
            "MATCH (v:Vehicle) WITH v.home_shelter_id AS shelter, v.asset_type AS asset, count(*) AS n \
             RETURN shelter, asset, n ORDER BY shelter, asset",
        ))
        .await?;
    println!("Vehicles ({label}):");
    let mut total = 0;
    while let Some(row) = result.next().await? {
        let shelter: String = row.get("shelter")?;
        let asset: String = row.get("asset")?;
        let n: i64 = row.get("n")?;
        total += n;
        println!("  {shelter:<22} {asset:<12} {n}");
    }
    println!("  total: {total}");
    Ok(())
}
