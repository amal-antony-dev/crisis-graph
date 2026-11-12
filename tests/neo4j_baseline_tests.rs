use neo4rs::query;

use crisis_graph::config::Config;
use crisis_graph::db::{Neo4jClient, OpsRepository, StateManager, TraversalProfile};
use crisis_graph::models::{
    ActorContext, ActorRole, AssetType, HazardCommand, HazardOutcome, HazardSource, HazardStatus,
};
use crisis_graph::solver::{DeterministicPathfinder, PathfinderError, RoutingQuery};

fn verifier() -> ActorContext {
    ActorContext::new("baseline-test", [ActorRole::HazardVerifier])
}

/// End every active hazard of the dataset (each through T7).
async fn clear_hazards(repo: &OpsRepository, dataset: &str) -> i64 {
    let mut cleared = 0;
    for hazard in repo.active_hazards(dataset).await.expect("active hazards") {
        let outcome = repo.clear_hazard(&verifier(), dataset, &hazard.segment_id, "baseline test cleanup").await;
        if let Ok(HazardOutcome::Cleared { .. }) = outcome {
            cleared += 1;
        }
    }
    cleared
}

fn flood(dataset: &str, segment_id: &str, valid_until: Option<chrono::DateTime<chrono::Utc>>, reason: &str) -> HazardCommand {
    HazardCommand {
        request_id: format!("baseline-test-{}", uuid::Uuid::new_v4()),
        dataset: dataset.to_string(),
        segment_id: segment_id.to_string(),
        status: HazardStatus::Flooded,
        valid_until,
        reason: reason.to_string(),
        source: HazardSource::Operator,
    }
}

#[tokio::test]
async fn test_neo4j_pilot_graph_and_operational_overlay() {
    let config = Config::from_env();
    let neo4j = match Neo4jClient::connect(&config).await {
        Ok(client) => client,
        Err(e) => {
            eprintln!("Neo4j not reachable at {}: {e}. Skipping live test.", config.neo4j_uri);
            return;
        }
    };

    if let Err(e) = neo4j.ping().await {
        eprintln!("Neo4j ping failed: {e}. Skipping live test.");
        return;
    }

    let dataset = "aluva-periyar-pilot";

    // 1. Verify expected counts in Neo4j
    let count_j_q = query("MATCH (j:Junction {dataset: $dataset}) RETURN count(j) AS c")
        .param("dataset", dataset);
    let mut row_j = neo4j.graph.execute(count_j_q).await.expect("query junctions");
    let junction_count: i64 = row_j.next().await.unwrap().unwrap().get("c").unwrap();

    let count_r_q = query("MATCH ()-[r:CONNECTS_TO {dataset: $dataset}]->() RETURN count(r) AS c")
        .param("dataset", dataset);
    let mut row_r = neo4j.graph.execute(count_r_q).await.expect("query segments");
    let segment_count: i64 = row_r.next().await.unwrap().unwrap().get("c").unwrap();

    assert_eq!(junction_count, 21256, "Must have 21,256 junctions in Neo4j");
    assert_eq!(segment_count, 48626, "Must have 48,626 total road segments in Neo4j");

    // 2. Fetch directed graph snapshot from Neo4j via StateManager
    let state_mgr = StateManager::new(neo4j.clone());
    let repo = OpsRepository::new(neo4j.clone());

    // Ensure clean operational state initially
    clear_hazards(&repo, dataset).await;

    let baseline_edges = state_mgr.get_passable_directed_subgraph(dataset).await
        .expect("Fetch passable directed edges from Neo4j");
    // In Aluva pilot: 47,461 OPEN + 579 RESTRICTED = 48,040 passable edges (586 UNSUITABLE excluded)
    assert_eq!(baseline_edges.len(), 48040, "48,040 edges should be passable initially");

    // 3. Run multi-modal pathfinding on live Neo4j edges
    // Aluva test nodes:
    let origin = "node/343716201";
    let destination = "node/343716107";

    let clear_query = RoutingQuery::new(origin, destination)
        .with_asset_type(AssetType::Ambulance);

    let route_clear = DeterministicPathfinder::find_directed_route(&baseline_edges, &clear_query)
        .expect("Clear ambulance route should succeed");
    assert_eq!(route_clear.path[0], origin);
    assert_eq!(*route_clear.path.last().unwrap(), destination);
    assert_eq!(
        route_clear.segment_path,
        vec!["way/1009141757/seg/0/fwd", "way/1009141757/seg/1/fwd"]
    );

    // 4. Apply dynamic hazard to Neo4j (Periyar flood event)
    let flood_segment = "way/1009141757/seg/0/fwd";
    let six_hours = Some(chrono::Utc::now() + chrono::Duration::hours(6));
    let applied = repo
        .apply_hazard(&verifier(), &flood(dataset, flood_segment, six_hours, "Periyar flood test"))
        .await
        .expect("Apply hazard in Neo4j");
    assert!(matches!(applied, HazardOutcome::Applied { .. }), "one hazard record: {applied:?}");

    // 5. Query Neo4j again: flooded edge should be filtered out by DB query
    let post_flood_edges = state_mgr.get_passable_directed_subgraph(dataset).await
        .expect("Fetch updated passable edges");
    assert_eq!(
        post_flood_edges.len(),
        48039,
        "Passable edges count should be 48,039 (1 flooded edge excluded)"
    );
    assert!(
        !post_flood_edges.iter().any(|e| e.segment_id == flood_segment),
        "Flooded segment must not appear in passable edges"
    );

    // 6. Multi-modal cut-edge detection with live Neo4j topology & active hazard
    let (all_edges, active_hazards) = state_mgr
        .get_directed_topology_with_hazards(dataset)
        .await
        .expect("Fetch complete directed topology with hazards");
    assert!(active_hazards.contains(flood_segment), "Active hazards must contain the flooded segment");

    let multimodal_query = RoutingQuery::new(origin, destination)
        .with_asset_type(AssetType::Ambulance)
        .with_blocked_segments(active_hazards);

    let plan = DeterministicPathfinder::find_multimodal_route(&all_edges, &multimodal_query)
        .expect("Multi-modal route must resolve cut-edge even when direct route is blocked");

    assert_eq!(plan.origin, origin);
    assert_eq!(plan.destination, destination);
    // If a detour existed, plan.requires_mitigation is false; if no dry detour existed, it requires mitigation
    if plan.requires_mitigation {
        assert!(plan.staging_junction.is_some());
        assert_eq!(plan.mitigation_asset, Some(crisis_graph::models::AssetType::RescueBoat));
        assert!(plan.legs.iter().any(|l| l.is_hazard_stretch));
    }

    // 7. Cleanup: clear operational hazards
    let cleared = clear_hazards(&repo, dataset).await;
    assert_eq!(cleared, 1, "Should have cleared 1 hazard");

    // Verify pristine state restored
    let restored_edges = state_mgr.get_passable_directed_subgraph(dataset).await
        .expect("Fetch restored edges");
    assert_eq!(restored_edges.len(), 48040, "All 48,040 passable edges restored");

    // 8. Independent verifier must fail closed on edge cases
    let ambulance = TraversalProfile::Vehicle(AssetType::Ambulance);
    let clean_path = vec![
        "way/1009141757/seg/0/fwd".to_string(),
        "way/1009141757/seg/1/fwd".to_string(),
    ];
    let flagged = state_mgr.verify_path_segments(&clean_path, &ambulance).await
        .expect("Verify clean path");
    assert!(flagged.is_empty(), "Clean path must verify safe, got {:?}", flagged);

    // 8a. Segment ID absent from Neo4j is treated as compromised
    let mut unknown_path = clean_path.clone();
    unknown_path.push("way/0/seg/0/fwd".to_string());
    let flagged = state_mgr.verify_path_segments(&unknown_path, &ambulance).await
        .expect("Verify path with unknown segment");
    assert_eq!(flagged, vec!["way/0/seg/0/fwd".to_string()]);

    // 8b. Open-ended hazard (no valid_until) is treated as active
    repo.apply_hazard(&verifier(), &flood(dataset, flood_segment, None, "open-ended hazard test"))
        .await
        .expect("Apply open-ended hazard");

    let flagged = state_mgr.verify_path_segments(&clean_path, &ambulance).await
        .expect("Verify path with open-ended hazard");
    clear_hazards(&repo, dataset).await;
    assert_eq!(flagged, vec![flood_segment.to_string()]);

    // 9. Access restrictions are never turned into a "flood mitigation" plan.
    // The only approach to Aluva Railway Station ends in a no-HGV service alley.
    let town_hall = "node/4664235729";
    let railway_station = "node/4664235699";
    let (live_edges, live_hazards) = state_mgr
        .get_directed_topology_with_hazards(dataset)
        .await
        .expect("Fetch topology for access checks");
    assert!(live_hazards.is_empty(), "No hazards should be active for access checks");

    let truck_query = RoutingQuery::new(town_hall, railway_station)
        .with_asset_type(AssetType::EvacTruck)
        .with_blocked_segments(live_hazards.clone());
    assert!(
        matches!(
            DeterministicPathfinder::find_multimodal_route(&live_edges, &truck_query),
            Err(PathfinderError::NoPassableRouteFound { .. })
        ),
        "Truck blocked only by an access restriction must fail closed, not produce a boat plan"
    );

    // 9a. Verifier independently catches the same restriction on the ambulance's route.
    let ambulance_query = RoutingQuery::new(town_hall, railway_station)
        .with_asset_type(AssetType::Ambulance)
        .with_blocked_segments(live_hazards);
    let ambulance_route = DeterministicPathfinder::find_directed_route(&live_edges, &ambulance_query)
        .expect("Ambulance may use the service alley");
    let flagged = state_mgr
        .verify_path_segments(&ambulance_route.segment_path, &ambulance)
        .await
        .expect("Verify ambulance route");
    assert!(flagged.is_empty(), "Ambulance route must verify, got {:?}", flagged);
    let flagged = state_mgr
        .verify_path_segments(
            &ambulance_route.segment_path,
            &TraversalProfile::Vehicle(AssetType::EvacTruck),
        )
        .await
        .expect("Verify same route for a truck");
    assert!(!flagged.is_empty(), "Truck profile must flag the no-HGV alley");
}
