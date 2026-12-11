//! Shared graph snapshot (M4, pipeline doc §4.6).
//!
//! The baseline road graph is loaded from Neo4j **once per process** into an
//! immutable [`RoutingGraph`]. Hazards are a small versioned overlay, swapped
//! in atomically (`arc-swap`) when `HAZARDS_CHANGED` arrives on the events
//! stream, with a periodic refresh as fallback. Routing masks the segments
//! whose hazard is in force at the moment of the query, so an expiring hazard
//! needs no new version.
//!
//! Since M11 the snapshot also holds the **water map**: the union of the
//! active flood areas on a grid over the junctions (`solver::water`). It is
//! rebuilt only when the dataset's `area_version` changes (or an area
//! expires), and is used only to plan boats; it never masks a road.
//!
//! Every route carries the `overlay_version` it was computed on. The snapshot
//! never certifies a route: verification stays live against Neo4j
//! (`StateManager::verify_path_segments`), which catches any hazard that
//! arrived after the route was computed.

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use arc_swap::ArcSwap;
use chrono::{DateTime, Utc};
use thiserror::Error;
use tracing::{info, warn};

use crate::db::{FloodAreaRead, OpsRepoError, OpsRepository, OverlayRead, RedisClient, StateManager};
use crate::models::in_force;
use crate::runtime::Shutdown;
use crate::solver::water::{parse_area_geometry, Polygon, WATER_CELL_M};
use crate::solver::{JunctionPositions, MultiModalPlan, PathfinderError, RouteResult, RoutingGraph, RoutingQuery, WaterMap};

pub const HAZARDS_CHANGED: &str = "HAZARDS_CHANGED";

#[derive(Debug, Error)]
pub enum SnapshotError {
    #[error("baseline graph for dataset '{0}' is empty")]
    EmptyBaseline(String),
    #[error("baseline load failed: {0}")]
    Baseline(String),
    #[error(transparent)]
    Repo(#[from] OpsRepoError),
}

/// Active hazards at one `overlay_version`.
#[derive(Debug, Clone, PartialEq)]
pub struct HazardOverlay {
    pub version: u64,
    pub loaded_at: DateTime<Utc>,
    hazards: HashMap<String, (DateTime<Utc>, Option<DateTime<Utc>>)>,
}

impl HazardOverlay {
    pub fn from_read(read: OverlayRead) -> Self {
        Self {
            version: read.overlay_version,
            loaded_at: Utc::now(),
            hazards: read
                .hazards
                .into_iter()
                .map(|(segment, from, until)| (segment, (from, until)))
                .collect(),
        }
    }

    /// Segments whose hazard is in force at `now`.
    pub fn blocked_at(&self, now: DateTime<Utc>) -> HashSet<String> {
        self.hazards
            .iter()
            .filter(|(_, (from, until))| in_force(*from, *until, now))
            .map(|(segment, _)| segment.clone())
            .collect()
    }

    pub fn len(&self) -> usize {
        self.hazards.len()
    }

    pub fn is_empty(&self) -> bool {
        self.hazards.is_empty()
    }
}

/// The water map of the flood areas in force, at one `area_version`.
#[derive(Debug)]
pub struct WaterState {
    pub area_version: u64,
    /// Areas in the map.
    pub areas: usize,
    pub map: Arc<WaterMap>,
    /// When the earliest area in the map ends (the map is rebuilt then).
    pub expires_at: Option<DateTime<Utc>>,
}

impl WaterState {
    fn build(positions: Arc<JunctionPositions>, read: &FloodAreaRead, now: DateTime<Utc>) -> Self {
        let mut areas: Vec<Vec<Polygon>> = Vec::new();
        let mut expires_at: Option<DateTime<Utc>> = None;
        for (area_id, geometry, from, until) in &read.areas {
            if !in_force(*from, *until, now) {
                // Not started yet: rebuild when it starts.
                if *from > now {
                    expires_at = Some(expires_at.map_or(*from, |e| e.min(*from)));
                }
                continue;
            }
            if let Some(until) = until {
                expires_at = Some(expires_at.map_or(*until, |e| e.min(*until)));
            }
            // Validated when written (T7a); a record that no longer parses is
            // left out and logged, never guessed.
            match serde_json::from_str(geometry).map_err(|e| e.to_string()).and_then(|g| {
                parse_area_geometry(&g).map_err(|e| e.to_string())
            }) {
                Ok(polygons) => areas.push(polygons),
                Err(error) => warn!(%area_id, %error, "Flood area geometry could not be read; left out of the water map"),
            }
        }
        let count = areas.len();
        Self { area_version: read.area_version, areas: count, map: Arc::new(WaterMap::build(positions, &areas)), expires_at }
    }

    fn expired(&self, now: DateTime<Utc>) -> bool {
        self.expires_at.is_some_and(|at| at <= now)
    }
}

/// A route and the overlay version it was computed on.
#[derive(Debug, Clone)]
pub struct SnapshotRoute {
    pub route: RouteResult,
    pub overlay_version: u64,
}

pub struct GraphSnapshot {
    dataset: String,
    baseline: Arc<RoutingGraph>,
    overlay: ArcSwap<HazardOverlay>,
    positions: Arc<JunctionPositions>,
    water: ArcSwap<WaterState>,
    repo: OpsRepository,
    /// When the overlay was last confirmed current against Neo4j (Unix ms).
    checked_at_ms: AtomicI64,
}

impl GraphSnapshot {
    /// Load the baseline (once) and the current overlay. Fails if the
    /// dataset has no baseline edges: routing on nothing must not look like
    /// "no route".
    pub async fn load(repo: OpsRepository, state: &StateManager, dataset: &str) -> Result<Self, SnapshotError> {
        let started = Instant::now();
        let edges = state
            .get_directed_baseline_edges(dataset)
            .await
            .map_err(|e| SnapshotError::Baseline(e.to_string()))?;
        if edges.is_empty() {
            return Err(SnapshotError::EmptyBaseline(dataset.to_string()));
        }
        let baseline = Arc::new(RoutingGraph::from_edges(&edges));
        let points = state
            .get_junction_positions(dataset)
            .await
            .map_err(|e| SnapshotError::Baseline(e.to_string()))?;
        let positions = Arc::new(
            JunctionPositions::new(points, WATER_CELL_M).map_err(|e| SnapshotError::Baseline(e.to_string()))?,
        );
        let overlay = HazardOverlay::from_read(repo.read_overlay(dataset).await?);
        let areas = repo.read_flood_areas(dataset).await?;
        let water = {
            let positions = positions.clone();
            tokio::task::spawn_blocking(move || WaterState::build(positions, &areas, Utc::now()))
                .await
                .map_err(|e| SnapshotError::Baseline(e.to_string()))?
        };
        info!(
            dataset,
            nodes = baseline.node_count(),
            edges = baseline.edge_count(),
            overlay_version = overlay.version,
            hazards = overlay.len(),
            area_version = water.area_version,
            flood_areas = water.areas,
            wet_cells = water.map.stats().wet_cells,
            elapsed_ms = started.elapsed().as_millis() as u64,
            "Graph snapshot loaded"
        );
        let snapshot = Self {
            dataset: dataset.to_string(),
            baseline,
            overlay: ArcSwap::from_pointee(overlay),
            positions,
            water: ArcSwap::from_pointee(water),
            repo,
            checked_at_ms: AtomicI64::new(Utc::now().timestamp_millis()),
        };
        snapshot.publish_metrics();
        Ok(snapshot)
    }

    pub fn dataset(&self) -> &str {
        &self.dataset
    }

    /// The immutable baseline (the same `Arc` for the life of the snapshot).
    pub fn baseline(&self) -> Arc<RoutingGraph> {
        self.baseline.clone()
    }

    pub fn overlay(&self) -> Arc<HazardOverlay> {
        self.overlay.load_full()
    }

    /// The water map of the flood areas in force (M11).
    pub fn water(&self) -> Arc<WaterState> {
        self.water.load_full()
    }

    /// Junction positions (static, loaded with the baseline).
    pub fn positions(&self) -> Arc<JunctionPositions> {
        self.positions.clone()
    }

    /// Cost from every junction to `query.origin` with the hazards in force
    /// at `now` masked (reverse search), and the overlay version used.
    pub fn costs_to(
        &self,
        query: &RoutingQuery,
        now: DateTime<Utc>,
    ) -> Result<(HashMap<String, f64>, u64), PathfinderError> {
        let overlay = self.overlay.load();
        let mut query = query.clone();
        query.blocked_segments.extend(overlay.blocked_at(now));
        Ok((self.baseline.costs_to(&query)?, overlay.version))
    }

    /// Route on the baseline with every hazard in force at `now` masked, in
    /// addition to any segments the query already blocks.
    pub fn route(&self, query: &RoutingQuery, now: DateTime<Utc>) -> Result<SnapshotRoute, PathfinderError> {
        let overlay = self.overlay.load();
        let mut query = query.clone();
        query.blocked_segments.extend(overlay.blocked_at(now));
        let route = self.baseline.route(&query)?;
        Ok(SnapshotRoute { route, overlay_version: overlay.version })
    }

    /// Travel cost from `query.origin` to every reachable junction, with the
    /// hazards in force at `now` masked, and the overlay version used.
    pub fn costs_from(
        &self,
        query: &RoutingQuery,
        now: DateTime<Utc>,
    ) -> Result<(HashMap<String, f64>, u64), PathfinderError> {
        let overlay = self.overlay.load();
        let mut query = query.clone();
        query.blocked_segments.extend(overlay.blocked_at(now));
        Ok((self.baseline.costs_from(&query)?, overlay.version))
    }

    /// Boat-then-road plan (M6b) from `query.origin` to `query.destination`
    /// with the hazards in force at `now` as the water stretches, water legs
    /// timed at `boat_speed_kmh`; and the overlay version used.
    pub fn plan_mission(
        &self,
        query: &RoutingQuery,
        now: DateTime<Utc>,
        boat_speed_kmh: f64,
    ) -> Result<(MultiModalPlan, u64), PathfinderError> {
        let overlay = self.overlay.load();
        let mut query = query.clone();
        query.blocked_segments.extend(overlay.blocked_at(now));
        Ok((self.baseline.multimodal(&query, Some(boat_speed_kmh))?, overlay.version))
    }

    /// Reload the overlay if its version changed, and rebuild the water map
    /// if the flood areas changed or one expired. Returns whether anything
    /// was swapped. Never goes back to an older version.
    pub async fn refresh(&self) -> Result<bool, OpsRepoError> {
        let (overlay_version, area_version) = self.repo.overlay_versions(&self.dataset).await?;
        let mut swapped = false;
        let current = self.overlay.load().version;
        if overlay_version != current {
            let fresh = HazardOverlay::from_read(self.repo.read_overlay(&self.dataset).await?);
            if fresh.version > current {
                info!(dataset = %self.dataset, from = current, to = fresh.version, hazards = fresh.len(), "Hazard overlay swapped");
                self.overlay.store(Arc::new(fresh));
                swapped = true;
            }
        }
        let water = self.water.load_full();
        let now = Utc::now();
        if area_version > water.area_version || (area_version == water.area_version && water.expired(now)) {
            let read = self.repo.read_flood_areas(&self.dataset).await?;
            if read.area_version >= water.area_version {
                let positions = self.positions.clone();
                let fresh = tokio::task::spawn_blocking(move || WaterState::build(positions, &read, now))
                    .await
                    .map_err(|e| OpsRepoError::Database(format!("water map build failed: {e}")))?;
                let stats = fresh.map.stats();
                info!(dataset = %self.dataset, from = water.area_version, to = fresh.area_version, areas = fresh.areas,
                      wet_cells = stats.wet_cells, bodies = stats.bodies, "Water map swapped");
                self.water.store(Arc::new(fresh));
                swapped = true;
            }
        }
        self.checked_at_ms.store(Utc::now().timestamp_millis(), Ordering::Relaxed);
        self.publish_metrics();
        Ok(swapped)
    }

    fn publish_metrics(&self) {
        let overlay = self.overlay.load();
        metrics::gauge!("crisisgraph_graph_overlay_version").set(overlay.version as f64);
        metrics::gauge!("crisisgraph_graph_overlay_hazards").set(overlay.len() as f64);
        let water = self.water.load();
        metrics::gauge!("crisisgraph_graph_flood_areas").set(water.areas as f64);
        metrics::gauge!("crisisgraph_graph_water_cells").set(water.map.stats().wet_cells as f64);
        // Staleness: time since the overlay was last confirmed current (a
        // refresh that found no change still counts), not since it changed.
        let checked = self.checked_at_ms.load(Ordering::Relaxed);
        let age = (Utc::now().timestamp_millis() - checked).max(0) as f64 / 1000.0;
        metrics::gauge!("crisisgraph_graph_overlay_age_seconds").set(age);
    }

    /// Keep the overlay current until shutdown: refresh on every
    /// `HAZARDS_CHANGED` on `events_stream` (read without a consumer group,
    /// so every process sees every event) and at least every `every`.
    pub async fn run_refresher(self: Arc<Self>, redis: RedisClient, events_stream: String, every: Duration, shutdown: Shutdown) {
        // Take the stream position first, then refresh: a change committed in
        // between is caught by the refresh or by its event.
        let mut last_id = redis.last_stream_id(&events_stream).await.unwrap_or_else(|e| {
            warn!(error = %e, "Could not read events stream position; starting from new events");
            "$".to_string()
        });
        let mut last_refresh = Instant::now();
        if let Err(e) = self.refresh().await {
            warn!(error = %e, "Overlay refresh failed");
            self.publish_metrics();
        }
        info!(dataset = %self.dataset, stream = %events_stream, "Overlay refresher started");

        while !shutdown.is_triggered() {
            let read = tokio::select! {
                read = redis.read_after(&events_stream, &last_id, 100, 1000) => read,
                _ = shutdown.wait() => break,
            };
            let mut changed = false;
            match read {
                Ok(messages) => {
                    for message in &messages {
                        changed |= message.field("type") == Some(HAZARDS_CHANGED);
                    }
                    if let Some(last) = messages.last() {
                        last_id = last.id.clone();
                    }
                }
                Err(e) => {
                    warn!(error = %e, "Events stream read failed; backing off");
                    tokio::time::sleep(Duration::from_secs(1)).await;
                }
            }
            if changed || last_refresh.elapsed() >= every {
                match self.refresh().await {
                    Ok(_) => last_refresh = Instant::now(),
                    Err(e) => {
                        warn!(error = %e, "Overlay refresh failed");
                        self.publish_metrics();
                    }
                }
            }
        }
        info!(dataset = %self.dataset, "Overlay refresher stopped");
    }
}
