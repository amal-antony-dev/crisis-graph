//! Boat-then-road conversion (M6b, M11), run by the matcher each cycle.
//!
//! A queued road pickup that no road vehicle can serve is checked for being
//! cut off by flood water: its junction must be unreachable by road from
//! every depot (not merely waiting for a free vehicle). Then:
//!
//! 1. **Across flood areas (M11)**, when any are in force: the victims must be
//!    in the water or within walking distance of it. The boat crosses the
//!    water body to a staging point on its shore that the road leg's vehicle
//!    can reach from a depot and drive from to a shelter, and that a boat can
//!    reach (launched in the same water, or towed by road). The staging point
//!    minimises water + road time (`solver::water`).
//! 2. **Along flooded roads (M6b)**, as before: the corridor planner from each
//!    boat start on the shared snapshot. Used when no flood area is in force,
//!    and as a fallback when the area plan finds nothing.
//!
//! A plan converts the task into a boat leg and a road leg (owner decision
//! 2026-11-01: automatic, with a dispatcher alert). No plan escalates
//! `NO_SURFACE_ROUTE`. Water legs are always unverified estimates; road legs
//! are routed and verified live when they are assigned.

use std::collections::HashMap;
use std::sync::Arc;

use chrono::{DateTime, Utc};
use serde_json::{json, Value};
use tracing::info;

use super::{escalated, CycleReport, Matcher, MatcherResult};
use crate::db::{MissionConversion, MissionReplan, ESCALATION_NO_SURFACE_ROUTE};
use crate::graph::WaterState;
use crate::models::{mission_road_legs, AssetType, QueuedTask};
use crate::solver::water::{AreaPlan, AreaPlanError, AreaTopology, WaterField, WALK_SPEED_KMH};
use crate::solver::{JunctionPositions, MitigationTopology, MultiModalPlan, RoutingQuery, TransportMode};

/// What area planning needs, computed once per cycle when it is used.
pub(super) struct AreaContext {
    pub water: Arc<WaterState>,
    positions: Arc<JunctionPositions>,
    /// Per road type: staging candidates (dry, on a shore, reachable from a
    /// depot, with a road to a shelter, reachable by some boat) and the road
    /// time from each to the nearest shelter with beds.
    staging: HashMap<AssetType, HashMap<String, f64>>,
}

impl AreaContext {
    /// Road types with at least one usable staging point on this map.
    pub fn usable_road_types(&self) -> Vec<AssetType> {
        [AssetType::Ambulance, AssetType::EvacTruck]
            .into_iter()
            .filter(|a| self.staging.get(a).is_some_and(|c| !c.is_empty()))
            .collect()
    }

    /// Plan for victims at `victim` whose road leg uses `road_asset`.
    pub fn plan(&self, victim: &str, road_asset: &AssetType, boat_speed_kmh: f64) -> Result<AreaPlan, AreaPlanError> {
        let empty = HashMap::new();
        let candidates = self.staging.get(road_asset).unwrap_or(&empty);
        self.water.map.plan(victim, candidates, boat_speed_kmh)
    }
}

impl Matcher {
    /// Convert or escalate the cut-off tasks among `candidates` (queued road
    /// pickups with no feasible vehicle this cycle).
    pub(super) async fn convert_cut_off(
        &self,
        candidates: Vec<&QueuedTask>,
        fleet: &HashMap<String, u32>,
        now: DateTime<Utc>,
        report: &mut CycleReport,
    ) -> MatcherResult<()> {
        let candidates: Vec<&QueuedTask> = candidates.into_iter().filter(|t| !t.boat_plan_declined).collect();
        if candidates.is_empty() {
            return Ok(());
        }
        let dataset = self.snapshot.dataset().to_string();
        // Cut off: no road vehicle type can reach the victims from any depot,
        // with the same per-type access rules the routes use (an unsuitable
        // track or an hgv=no lane counts as closed to that type). The same
        // reachability decides group plans (T8), so a task is never left
        // between the two checks.
        let reach = self.reach_by_type(now).await?;
        let reachable = |junction: &str| reach.values().any(|r| r.contains(junction));
        let cut_off: Vec<&QueuedTask> = candidates.into_iter().filter(|t| !reachable(&t.incident_junction_id)).collect();
        if cut_off.is_empty() {
            return Ok(());
        }
        let boat_starts = self.repo.boat_starts(&dataset).await?;
        let areas = if self.snapshot.water().map.has_water() { Some(self.area_context(&boat_starts, now).await?) } else { None };

        for task in cut_off {
            let medical = self.repo.incident_has_medical_need(&task.incident_id).await?;
            // The road leg's vehicle type and how many legs: the T8 group-plan
            // rule, for the road types that can serve a staging point.
            let road_legs = |reachable: &[AssetType]| {
                mission_road_legs(&task.required_asset, task.persons(), medical, reachable, fleet)
            };
            let area_plan = areas.as_ref().map(|ctx| {
                let (asset, shares) = road_legs(&ctx.usable_road_types());
                ctx.plan(&task.incident_junction_id, &asset, self.params.boat_speed_kmh).map(|plan| (plan, asset, shares))
            });
            let conversion = match &area_plan {
                Some(Ok((plan, road_asset, road_shares))) => {
                    let ctx = areas.as_ref().expect("an area plan has its context");
                    let (water_legs, water_eta_s) = area_legs(plan, &ctx.positions);
                    Some(MissionConversion {
                        task: task.clone(),
                        staging_junction_id: plan.staging_junction.clone(),
                        water_legs,
                        water_eta_s,
                        topology: plan.topology.as_str().to_string(),
                        road_asset: road_asset.clone(),
                        road_shares: road_shares.clone(),
                        overlay_version: self.snapshot.overlay().version,
                        area_version: Some(ctx.water.area_version),
                    })
                }
                _ => self.best_boat_plan(&boat_starts, &task.incident_junction_id, now).await?.map(|(plan, overlay_version)| {
                    let (water_legs, water_eta_s) = water_part(&plan);
                    let staging = plan.staging_junction.clone().unwrap_or_else(|| plan.origin.clone());
                    let reachable: Vec<AssetType> = [AssetType::Ambulance, AssetType::EvacTruck]
                        .into_iter()
                        .filter(|a| reach.get(a).is_some_and(|r| r.contains(&staging)))
                        .collect();
                    let (road_asset, road_shares) = road_legs(&reachable);
                    MissionConversion {
                        task: task.clone(),
                        staging_junction_id: staging,
                        water_legs,
                        water_eta_s,
                        topology: format!("{:?}", plan.topology),
                        road_asset,
                        road_shares,
                        overlay_version,
                        area_version: None,
                    }
                }),
            };
            let Some(conversion) = conversion else {
                if !escalated(task, ESCALATION_NO_SURFACE_ROUTE) {
                    let area = match &area_plan {
                        Some(Err(error)) => json!(error.to_string()),
                        _ => json!("no flood area in force"),
                    };
                    let details = json!({ "reason": "no boat-then-road plan reaches the victims",
                                          "flood_areas": area, "boat_starts": boat_starts.len() });
                    if self.repo.escalate_task(&task.task_id, ESCALATION_NO_SURFACE_ROUTE, details).await? {
                        report.escalated += 1;
                    }
                }
                continue;
            };
            if let Some((water, roads)) = self.repo.convert_to_mission(&conversion).await? {
                report.converted += 1;
                if roads.len() > 1 || conversion.road_asset != task.required_asset && task.required_asset != AssetType::RescueBoat {
                    metrics::counter!("crisisgraph_matcher_group_plans_total", "reason" => "MISSION_ROAD_LEG").increment(1);
                }
                let road = roads.join(",");
                metrics::counter!("crisisgraph_matcher_missions_converted_total", "topology" => conversion.topology.clone())
                    .increment(1);
                info!(task_id = %task.task_id, %water, %road, staging = %conversion.staging_junction_id,
                      topology = %conversion.topology, water_eta_s = conversion.water_eta_s,
                      road_asset = %conversion.road_asset, road_shares = ?conversion.road_shares,
                      "Cut-off task converted to a boat-then-road mission");
            }
        }
        Ok(())
    }

    /// Staging candidates per road type on the current water map.
    pub(super) async fn area_context(&self, boat_starts: &[String], now: DateTime<Utc>) -> MatcherResult<AreaContext> {
        let dataset = self.snapshot.dataset().to_string();
        let reach = self.reach_by_type(now).await?;
        let shelters = self.repo.dropoff_shelters(&dataset).await?;
        let snapshot = self.snapshot.clone();
        let starts = boat_starts.to_vec();
        let speed = self.params.boat_speed_kmh;
        let staging = tokio::task::spawn_blocking(move || {
            let water = snapshot.water();
            let map = &water.map;
            // Where a boat can get to: launched in the water it is in or on
            // the shore of, or towed by road.
            let fields: Vec<WaterField> = starts.iter().filter_map(|s| map.boat_field(s, speed)).collect();
            let towed: Vec<HashMap<String, f64>> = starts
                .iter()
                .map(|s| {
                    let query = RoutingQuery::new(s.clone(), String::new()).with_asset_type(AssetType::RescueBoat);
                    snapshot.costs_from(&query, now).map(|(c, _)| c).unwrap_or_default()
                })
                .collect();
            let boat_reaches = |j: &str| fields.iter().any(|f| map.time_to(f, j).is_some()) || towed.iter().any(|t| t.contains_key(j));
            let mut staging = HashMap::new();
            for asset in [AssetType::Ambulance, AssetType::EvacTruck] {
                let Some(from_depot) = reach.get(&asset) else { continue };
                let mut to_shelter: HashMap<String, f64> = HashMap::new();
                for shelter in &shelters {
                    let query = RoutingQuery::new(shelter.junction_id.clone(), String::new()).with_asset_type(asset.clone());
                    for (j, cost) in snapshot.costs_to(&query, now).map(|(c, _)| c).unwrap_or_default() {
                        let best = to_shelter.entry(j).or_insert(f64::INFINITY);
                        *best = best.min(cost);
                    }
                }
                let candidates: HashMap<String, f64> = to_shelter
                    .into_iter()
                    .filter(|(j, cost)| cost.is_finite() && map.on_shore(j) && from_depot.contains(j) && boat_reaches(j))
                    .collect();
                staging.insert(asset, candidates);
            }
            staging
        })
        .await?;
        Ok(AreaContext { water: self.snapshot.water(), positions: self.snapshot.positions(), staging })
    }

    /// An area-planned boat leg whose areas changed before a boat was
    /// committed: plan it again on the current water map. Returns whether
    /// the task was moved to a new plan (`false`: no plan any more).
    pub(super) async fn replan_area_task(&self, task: &QueuedTask, now: DateTime<Utc>) -> MatcherResult<bool> {
        let boat_starts = self.repo.boat_starts(self.snapshot.dataset()).await?;
        let ctx = self.area_context(&boat_starts, now).await?;
        let road_asset = task.road_asset.clone().unwrap_or(AssetType::Ambulance);
        let plan = match ctx.plan(&task.incident_junction_id, &road_asset, self.params.boat_speed_kmh) {
            Ok(plan) => plan,
            Err(error) => {
                info!(task_id = %task.task_id, %error, "Flood areas changed and the boat leg has no plan any more");
                return Ok(false);
            }
        };
        let (water_legs, water_eta_s) = area_legs(&plan, &ctx.positions);
        let replan = MissionReplan {
            task: task.clone(),
            staging_junction_id: plan.staging_junction.clone(),
            water_legs,
            water_eta_s,
            topology: plan.topology.as_str().to_string(),
            area_version: ctx.water.area_version,
        };
        let changed = self.repo.replan_area_mission(&replan).await?;
        if changed {
            metrics::counter!("crisisgraph_matcher_missions_replanned_total").increment(1);
            info!(task_id = %task.task_id, from = %task.junction_id, to = %plan.staging_junction,
                  area_version = ctx.water.area_version, "Boat leg re-planned on the new flood areas");
        }
        Ok(changed)
    }

    /// The fastest terminal or island plan from any boat start, with the
    /// overlay version it used.
    async fn best_boat_plan(&self, starts: &[String], target: &str, now: DateTime<Utc>) -> MatcherResult<Option<(MultiModalPlan, u64)>> {
        let snapshot = self.snapshot.clone();
        let starts = starts.to_vec();
        let target = target.to_string();
        let speed = self.params.boat_speed_kmh;
        Ok(tokio::task::spawn_blocking(move || {
            starts
                .iter()
                .filter_map(|start| {
                    let query = RoutingQuery::new(start.clone(), target.clone()).with_asset_type(AssetType::RescueBoat);
                    snapshot.plan_mission(&query, now, speed).ok()
                })
                .filter(|(plan, _)| matches!(plan.topology, MitigationTopology::TerminalHazard | MitigationTopology::IslandHazard))
                .min_by(|a, b| a.0.total_travel_time_s.total_cmp(&b.0.total_travel_time_s))
        })
        .await?)
    }
}

/// The legs after the staging point of an area plan: the boat from the
/// staging point to the victims (or the landing), then any walk. Their
/// estimated one-way time. Recorded for the crew; never verified.
pub(super) fn area_legs(plan: &AreaPlan, positions: &JunctionPositions) -> (Value, f64) {
    // The plan's path runs victims -> staging; the boat goes the other way.
    let mut water_path: Vec<[f64; 2]> = plan.path.iter().rev().copied().collect();
    let victim_point = positions.lonlat(&plan.victim_junction);
    let mut legs = Vec::new();
    match (plan.topology, plan.landing_point) {
        (AreaTopology::Island, Some(landing)) => {
            // Stop the water path at the landing; the rest is on foot.
            water_path.pop();
            if water_path.last() != Some(&landing) {
                water_path.push(landing);
            }
            legs.push(water_leg(plan, &water_path, "landing"));
            legs.push(json!({
                "mode": format!("{:?}", TransportMode::FootWading), "from": "landing", "to": plan.victim_junction,
                "path": [landing, victim_point.unwrap_or(landing)], "distance_km": plan.walk_m / 1000.0,
                "travel_time_s": plan.walk_s, "speed_kmh": WALK_SPEED_KMH, "verified": false, "source": "FLOOD_AREA",
            }));
        }
        _ => legs.push(water_leg(plan, &water_path, &plan.victim_junction)),
    }
    (Value::Array(legs), plan.water_s + plan.walk_s)
}

fn water_leg(plan: &AreaPlan, path: &[[f64; 2]], to: &str) -> Value {
    json!({
        "mode": format!("{:?}", TransportMode::Watercraft), "from": plan.staging_junction, "to": to,
        "path": path, "waypoints": [], "segment_ids": [], "distance_km": plan.water_m / 1000.0,
        "travel_time_s": plan.water_s, "verified": false, "source": "FLOOD_AREA",
    })
}

/// The part of the plan after the staging point (water, then any dry pocket
/// on foot) and its estimated time. Recorded for the crew; never verified.
fn water_part(plan: &MultiModalPlan) -> (Value, f64) {
    let legs: Vec<&crate::solver::RouteLeg> = plan.legs.iter().filter(|l| l.mode != TransportMode::RoadVehicle).collect();
    let eta = legs.iter().map(|l| l.travel_time_s).sum();
    let json = legs
        .iter()
        .map(|l| {
            json!({
                "mode": format!("{:?}", l.mode), "from": l.origin_junction, "to": l.destination_junction,
                "waypoints": l.waypoints, "segment_ids": l.segment_ids, "distance_km": l.distance_km,
                "travel_time_s": l.travel_time_s, "verified": false,
            })
        })
        .collect();
    (Value::Array(json), eta)
}

/// Junctions a boat start can launch from into the water (for the cost
/// table and the assignment): `None` when not at the water.
pub fn water_approach_s(water: &WaterState, field: Option<&WaterField>, staging: &str) -> Option<f64> {
    field.and_then(|f| water.map.time_to(f, staging))
}
