use super::neo4j::Neo4jClient;
use crate::geospatial::{AccessFlags, BaselineStatus};
use crate::models::AssetType;
use crate::solver::RoutingEdge;
use neo4rs::query;

#[derive(Clone)]
pub struct StateManager {
    neo4j: Neo4jClient,
}

/// Who traverses the segments checked by `verify_path_segments`.
#[derive(Debug, Clone)]
pub enum TraversalProfile {
    Vehicle(AssetType),
    /// Stretcher/foot transfer: vehicle access flags and UNSUITABLE baseline do not apply.
    OnFoot,
}

impl StateManager {
    pub fn new(neo4j: Neo4jClient) -> Self {
        Self { neo4j }
    }

    /// Fetch directed routing edges for a dataset from Neo4j, incorporating dynamic operational status
    pub async fn get_passable_directed_subgraph(
        &self,
        dataset: &str,
    ) -> Result<Vec<RoutingEdge>, Box<dyn std::error::Error + Send + Sync>> {
        let q = query(
            "MATCH (a:Junction {dataset: $dataset})-[r:CONNECTS_TO {dataset: $dataset}]->(b:Junction {dataset: $dataset}) \
             WHERE (r.baseline_status = 'OPEN' OR r.baseline_status = 'RESTRICTED') \
               AND NOT EXISTS { MATCH (h:Hazard {dataset: $dataset, segment_id: r.segment_id}) \
                                WHERE h.active_key IS NOT NULL AND h.valid_from <= datetime() \
                                     AND (h.valid_until IS NULL OR h.valid_until > datetime()) } \
             RETURN r.segment_id AS segment_id, \
                    a.id AS source, \
                    b.id AS target, \
                    r.length_m AS length_m, \
                    r.travel_time_s AS travel_time_s, \
                    r.road_class AS road_class, \
                    r.oneway AS oneway, \
                    r.emergency AS emergency, \
                    r.motorcar AS motorcar, \
                    r.hgv AS hgv, \
                    r.baseline_status AS baseline_status"
        )
        .param("dataset", dataset);

        let mut result = self.neo4j.graph.execute(q).await?;
        let mut edges = Vec::new();

        while let Some(row) = result.next().await? {
            let segment_id: String = row.get("segment_id")?;
            let source: String = row.get("source")?;
            let target: String = row.get("target")?;
            let length_m: f64 = row.get("length_m")?;
            let travel_time_s: f64 = row.get("travel_time_s")?;
            let road_class: String = row.get("road_class")?;
            let oneway: bool = row.get("oneway")?;
            let emergency: bool = row.get("emergency")?;
            let motorcar: bool = row.get("motorcar")?;
            let hgv: bool = row.get("hgv")?;
            let status_str: String = row.get("baseline_status")?;
            let baseline_status = match status_str.as_str() {
                "OPEN" => BaselineStatus::Open,
                "RESTRICTED" => BaselineStatus::Restricted,
                _ => BaselineStatus::Unsuitable,
            };

            edges.push(RoutingEdge {
                segment_id,
                source,
                target,
                length_m,
                travel_time_s,
                road_class,
                access: AccessFlags {
                    motorcar,
                    emergency,
                    hgv,
                },
                baseline_status,
                oneway,
            });
        }

        Ok(edges)
    }

    /// Every directed baseline edge of a dataset, ignoring hazards (the
    /// immutable baseline the graph snapshot is built from once, M4).
    pub async fn get_directed_baseline_edges(
        &self,
        dataset: &str,
    ) -> Result<Vec<RoutingEdge>, Box<dyn std::error::Error + Send + Sync>> {
        let q_edges = query(
            "MATCH (a:Junction {dataset: $dataset})-[r:CONNECTS_TO {dataset: $dataset}]->(b:Junction {dataset: $dataset}) \
             RETURN r.segment_id AS segment_id, \
                    a.id AS source, \
                    b.id AS target, \
                    r.length_m AS length_m, \
                    r.travel_time_s AS travel_time_s, \
                    r.road_class AS road_class, \
                    r.oneway AS oneway, \
                    r.emergency AS emergency, \
                    r.motorcar AS motorcar, \
                    r.hgv AS hgv, \
                    r.baseline_status AS baseline_status"
        )
        .param("dataset", dataset);

        let mut result = self.neo4j.graph.execute(q_edges).await?;
        let mut edges = Vec::new();

        while let Some(row) = result.next().await? {
            let segment_id: String = row.get("segment_id")?;
            let source: String = row.get("source")?;
            let target: String = row.get("target")?;
            let length_m: f64 = row.get("length_m")?;
            let travel_time_s: f64 = row.get("travel_time_s")?;
            let road_class: String = row.get("road_class")?;
            let oneway: bool = row.get("oneway")?;
            let emergency: bool = row.get("emergency")?;
            let motorcar: bool = row.get("motorcar")?;
            let hgv: bool = row.get("hgv")?;
            let status_str: String = row.get("baseline_status")?;
            let baseline_status = match status_str.as_str() {
                "OPEN" => BaselineStatus::Open,
                "RESTRICTED" => BaselineStatus::Restricted,
                _ => BaselineStatus::Unsuitable,
            };

            edges.push(RoutingEdge {
                segment_id,
                source,
                target,
                length_m,
                travel_time_s,
                road_class,
                access: AccessFlags {
                    motorcar,
                    emergency,
                    hgv,
                },
                baseline_status,
                oneway,
            });
        }

        Ok(edges)
    }

    /// `(junction_id, lon, lat)` of every junction of the dataset that has a
    /// position (M11: the water map's grid).
    pub async fn get_junction_positions(
        &self,
        dataset: &str,
    ) -> Result<Vec<(String, f64, f64)>, Box<dyn std::error::Error + Send + Sync>> {
        let q = query(
            "MATCH (j:Junction {dataset: $dataset}) WHERE j.lon IS NOT NULL AND j.lat IS NOT NULL \
             RETURN j.id AS id, toFloat(j.lon) AS lon, toFloat(j.lat) AS lat",
        )
        .param("dataset", dataset);
        let mut result = self.neo4j.graph.execute(q).await?;
        let mut points = Vec::new();
        while let Some(row) = result.next().await? {
            points.push((row.get::<String>("id")?, row.get::<f64>("lon")?, row.get::<f64>("lat")?));
        }
        Ok(points)
    }

    /// Retrieve the complete directed topology along with the set of currently active hazard segment IDs.
    pub async fn get_directed_topology_with_hazards(
        &self,
        dataset: &str,
    ) -> Result<(Vec<RoutingEdge>, std::collections::HashSet<String>), Box<dyn std::error::Error + Send + Sync>> {
        let edges = self.get_directed_baseline_edges(dataset).await?;

        // Hazard records in force now (open-ended ones included: fail closed).
        let q_hazards = query(
            "MATCH (h:Hazard {dataset: $dataset}) \
             WHERE h.active_key IS NOT NULL AND h.valid_from <= datetime() \
               AND (h.valid_until IS NULL OR h.valid_until > datetime()) \
             RETURN h.segment_id AS segment_id"
        )
        .param("dataset", dataset);

        let mut haz_result = self.neo4j.graph.execute(q_hazards).await?;
        let mut blocked_segments = std::collections::HashSet::new();
        while let Some(row) = haz_result.next().await? {
            let segment_id: String = row.get("segment_id")?;
            blocked_segments.insert(segment_id);
        }

        Ok((edges, blocked_segments))
    }

    /// Spatial Snapper: Find the nearest junction to a given (latitude, longitude) within max_radius_m
    pub async fn find_nearest_junction(
        &self,
        dataset: &str,
        lat: f64,
        lon: f64,
        max_radius_m: f64,
    ) -> Result<Option<(String, f64)>, Box<dyn std::error::Error + Send + Sync>> {
        let q = query(
            "MATCH (j:Junction {dataset: $dataset}) \
             WHERE j.location IS NOT NULL AND point.distance(j.location, point({latitude: $lat, longitude: $lon})) <= $radius \
             RETURN j.id AS id, point.distance(j.location, point({latitude: $lat, longitude: $lon})) AS dist \
             ORDER BY dist ASC LIMIT 1"
        )
        .param("dataset", dataset)
        .param("lat", lat)
        .param("lon", lon)
        .param("radius", max_radius_m);

        let mut result = self.neo4j.graph.execute(q).await?;
        if let Some(row) = result.next().await? {
            let id: String = row.get("id")?;
            let dist: f64 = row.get("dist")?;
            Ok(Some((id, dist)))
        } else {
            // Fallback for nodes where location point hasn't been precomputed
            let fallback_q = query(
                "MATCH (j:Junction {dataset: $dataset}) \
                 WITH j, point.distance(point({latitude: j.lat, longitude: j.lon}), point({latitude: $lat, longitude: $lon})) AS dist \
                 WHERE dist <= $radius \
                 RETURN j.id AS id, dist \
                 ORDER BY dist ASC LIMIT 1"
            )
            .param("dataset", dataset)
            .param("lat", lat)
            .param("lon", lon)
            .param("radius", max_radius_m);

            let mut fallback_result = self.neo4j.graph.execute(fallback_q).await?;
            if let Some(row) = fallback_result.next().await? {
                let id: String = row.get("id")?;
                let dist: f64 = row.get("dist")?;
                Ok(Some((id, dist)))
            } else {
                Ok(None)
            }
        }
    }

    /// Distance in metres from a point to a junction, or `None` if the
    /// junction is unknown or has no coordinates.
    pub async fn distance_to_junction(
        &self,
        dataset: &str,
        junction_id: &str,
        lat: f64,
        lon: f64,
    ) -> Result<Option<f64>, Box<dyn std::error::Error + Send + Sync>> {
        let q = query(
            "MATCH (j:Junction {dataset: $dataset, id: $id}) \
             WHERE j.lat IS NOT NULL AND j.lon IS NOT NULL \
             RETURN point.distance(point({latitude: j.lat, longitude: j.lon}), \
                                   point({latitude: $lat, longitude: $lon})) AS dist \
             LIMIT 1",
        )
        .param("dataset", dataset)
        .param("id", junction_id)
        .param("lat", lat)
        .param("lon", lon);
        let mut result = self.neo4j.graph.execute(q).await?;
        match result.next().await? {
            Some(row) => Ok(Some(row.get::<f64>("dist")?)),
            None => Ok(None),
        }
    }

    /// Register missing Aluva pilot shelters without changing existing
    /// occupancy or timestamps. Vehicles are separate records
    /// (`OpsRepository::seed_baseline_fleet`).
    pub async fn ensure_aluva_shelters(
        &self,
    ) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let cypher = r#"
            MERGE (s1:Shelter {id: 'S_ALUVA_TOWNHALL'})
            ON CREATE SET s1.name = 'Aluva Town Hall Relief Hub',
                s1.junction_id = 'node/4664235729',
                s1.capacity = 250,
                s1.current_occupancy = 0,
                s1.dataset = 'aluva-periyar-pilot',
                s1.last_updated = datetime()

            MERGE (s2:Shelter {id: 'S_UC_COLLEGE'})
            ON CREATE SET s2.name = 'UC College Campus Relief Camp',
                s2.junction_id = 'node/9903123560',
                s2.capacity = 600,
                s2.current_occupancy = 0,
                s2.dataset = 'aluva-periyar-pilot',
                s2.last_updated = datetime()

            MERGE (s3:Shelter {id: 'S_MANAPPURAM_DEPOT'})
            ON CREATE SET s3.name = 'Periyar Riverside Rescue Boat Depot',
                s3.junction_id = 'node/7048449098',
                s3.capacity = 50,
                s3.current_occupancy = 0,
                s3.dataset = 'aluva-periyar-pilot',
                s3.last_updated = datetime()

            MERGE (s4:Shelter {id: 'S_TALUK_HOSPITAL'})
            ON CREATE SET s4.name = 'Aluva Taluk Hospital Medical Outpost',
                s4.junction_id = 'node/343716109',
                s4.capacity = 120,
                s4.current_occupancy = 0,
                s4.dataset = 'aluva-periyar-pilot',
                s4.last_updated = datetime()
        "#;

        self.neo4j.graph.run(query(cypher)).await?;
        Ok(())
    }

    /// Independent post-routing safety verifier:
    /// Checks every traversed segment ID against current operational hazard timestamps in Neo4j.
    /// Returns a list of any hazardous or compromised segment IDs.
    ///
    /// Fails closed: a segment ID that does not exist in Neo4j, or a hazard with no
    /// `valid_until` (open-ended closure), is reported as compromised. Vehicle profiles
    /// also flag segments the vehicle may not legally or physically drive.
    pub async fn verify_path_segments(
        &self,
        segment_ids: &[String],
        profile: &TraversalProfile,
    ) -> Result<Vec<String>, Box<dyn std::error::Error + Send + Sync>> {
        if segment_ids.is_empty() {
            return Ok(Vec::new());
        }

        // Mirrors `solver::road_access_allowed`; rescue boats are trailered by an
        // emergency-cleared vehicle on dry road.
        let (on_foot, require_hgv, require_emergency) = match profile {
            TraversalProfile::OnFoot => (true, false, false),
            TraversalProfile::Vehicle(AssetType::EvacTruck) => (false, true, false),
            TraversalProfile::Vehicle(AssetType::Ambulance | AssetType::RescueBoat) => {
                (false, false, true)
            }
            TraversalProfile::Vehicle(AssetType::Helicopter) => (false, false, false),
        };

        let q = query(
            "UNWIND $ids AS seg_id \
             OPTIONAL MATCH ()-[r:CONNECTS_TO {segment_id: seg_id}]->() \
             WITH seg_id, r \
             WHERE r IS NULL \
                OR (NOT $on_foot AND r.baseline_status = 'UNSUITABLE') \
                OR ($require_hgv AND coalesce(r.hgv, false) = false) \
                OR ($require_emergency AND coalesce(r.emergency, false) = false) \
                OR EXISTS { MATCH (h:Hazard {dataset: r.dataset, segment_id: seg_id}) \
                            WHERE h.active_key IS NOT NULL AND h.valid_from <= datetime() \
                              AND (h.valid_until IS NULL OR h.valid_until > datetime()) } \
             RETURN DISTINCT seg_id"
        )
        .param("ids", segment_ids.to_vec())
        .param("on_foot", on_foot)
        .param("require_hgv", require_hgv)
        .param("require_emergency", require_emergency);

        let mut result = self.neo4j.graph.execute(q).await?;
        let mut hazardous = Vec::new();
        while let Some(row) = result.next().await? {
            let seg_id: String = row.get("seg_id")?;
            hazardous.push(seg_id);
        }

        Ok(hazardous)
    }

    /// Retrieve ordered GPS coordinates (lon, lat) for a list of junction IDs
    pub async fn get_junction_coordinates(
        &self,
        junction_ids: &[String],
    ) -> Result<Vec<[f64; 2]>, Box<dyn std::error::Error + Send + Sync>> {
        if junction_ids.is_empty() {
            return Ok(Vec::new());
        }

        let q = query(
            "UNWIND range(0, size($ids)-1) AS idx \
             WITH idx, $ids[idx] AS jid \
             MATCH (j:Junction {id: jid}) \
             RETURN idx, j.lat AS lat, j.lon AS lon \
             ORDER BY idx",
        )
        .param("ids", junction_ids.to_vec());

        let mut result = self.neo4j.graph.execute(q).await?;
        let mut coords = Vec::new();
        while let Some(row) = result.next().await? {
            let lat: f64 = row.get("lat")?;
            let lon: f64 = row.get("lon")?;
            // GeoJSON standard: [longitude, latitude]
            coords.push([lon, lat]);
        }

        Ok(coords)
    }

}
