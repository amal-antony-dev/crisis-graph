//! CrisisGraph pipeline process. One binary, one role per process; scale a
//! role by running more processes.
//!
//! Example:
//! cargo run --bin crisisgraph -- --role api
//! cargo run --bin crisisgraph -- --role triage --port 9111
//!
//! Every role starts the shared runtime (config, Neo4j/Redis, operational
//! schema, `/healthz`, `/readyz`, `/metrics`, heartbeat, graceful shutdown).
//! Role work so far:
//! - `api`: intake API (`POST /api/v1/reports`, `GET /api/v1/reports/{id}`),
//!   the hazard command (`/api/v1/hazards`, operator tokens), the console API
//!   (reads, review and task-complete commands, `/api/v1/dispatch`), live
//!   events (`/api/v1/events`, SSE) and the operations console (`web/`)
//! - `relay`: outbox relay (leader-elected) publishing to Redis Streams
//! - `triage`: consumes `sos:extract`, extracts (llama.cpp/vLLM), applies the
//!   minimal deduplication rules and creates or attaches incidents
//! - `graph`: loads the baseline road graph once and keeps the hazard overlay
//!   current (`HAZARDS_CHANGED` + periodic refresh); `/readyz` waits for it
//! - `matcher`: leader-elected batch allocation (priority queue, cost table on
//!   its own graph snapshot, Hungarian per tier, hold → verify → commit)
//! - `driver`: simulated responders for demos only; completes assigned tasks
//!   after a simulated mission time through the task-complete command

use std::env;
use std::error::Error;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use tracing::{info, warn};

use crisis_graph::api::{
    ask_routes, console_routes, event_routes, hazard_routes, intake_routes, ApiState, AskApiState, ConsoleApiState,
    EventHub, HazardApiState, DEFAULT_ASK_URL,
    OperatorTokens,
};
use crisis_graph::config::Config;
use crisis_graph::db::{ensure_ops_schema, Neo4jClient, OpsRepository, RedisClient, StateManager};
use crisis_graph::graph::GraphSnapshot;
use crisis_graph::ingestion::TriageExtractor;
use crisis_graph::matcher::Matcher;
use crisis_graph::sim::SimDriver;
use crisis_graph::triage::{simulated::SimulatedEngine, ExtractionEngine, TriageEngine, TriageWorker, TRIAGE_GROUP};
use crisis_graph::relay::OutboxRelay;
use crisis_graph::runtime::{self, instrument, ops_routes, sample_streams, OpsState, ReadyGate, Role, SampledStream, Shutdown};

const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(5);

#[derive(Debug)]
struct Args {
    role: Role,
    port: u16,
}

fn usage() -> String {
    let roles: Vec<&str> = Role::ALL.iter().map(|r| r.as_str()).collect();
    format!(
        "Usage: cargo run --bin crisisgraph -- --role <{}> [--port <port>]",
        roles.join("|")
    )
}

fn parse_args() -> Result<Args, Box<dyn Error + Send + Sync>> {
    let mut role = None;
    let mut port = None;
    let mut values = env::args().skip(1);

    while let Some(flag) = values.next() {
        if flag == "--help" || flag == "-h" {
            println!("{}", usage());
            std::process::exit(0);
        }
        let value = values
            .next()
            .ok_or_else(|| format!("Missing value for {flag}.\n{}", usage()))?;
        match flag.as_str() {
            "--role" => {
                role = Some(
                    Role::parse(&value)
                        .ok_or_else(|| format!("Unknown role: {value}.\n{}", usage()))?,
                )
            }
            "--port" => {
                port = Some(
                    value
                        .parse::<u16>()
                        .map_err(|_| format!("Invalid port: {value}.\n{}", usage()))?,
                )
            }
            _ => return Err(format!("Unknown option: {flag}.\n{}", usage()).into()),
        }
    }

    let role = role.ok_or_else(|| format!("--role is required.\n{}", usage()))?;
    Ok(Args {
        role,
        port: port.unwrap_or_else(|| role.default_port()),
    })
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error + Send + Sync>> {
    let args = parse_args()?;

    // Load `.env` before tracing starts: the OTLP endpoint is read from the
    // environment here, earlier than `Config::from_env` loads the file.
    dotenvy::dotenv().ok();

    // Logs, plus OpenTelemetry spans exported when OTEL_EXPORTER_OTLP_ENDPOINT
    // is set; flushed when `_telemetry` drops at exit.
    let _telemetry = runtime::telemetry::init(&format!("crisisgraph-{}", args.role.as_str()))?;
    if let Some(endpoint) = &_telemetry.exporting_to {
        info!(%endpoint, "Exporting traces over OTLP");
    }

    let role = args.role;
    let config = Config::from_env();
    info!(role = role.as_str(), port = args.port, "Starting CrisisGraph role");

    let metrics = runtime::metrics::install(role)?;
    let neo4j = Neo4jClient::connect(&config).await?;
    let redis = RedisClient::connect(&config).await?;
    ensure_ops_schema(&neo4j).await?;

    let shutdown = Shutdown::from_os_signals();
    let repo = OpsRepository::new(neo4j.clone());
    let repo_neo4j = neo4j.clone();

    let snapshot_gate = ReadyGate::new("graph_snapshot");
    // Triage is ready once the model server has the system prompt cached.
    let model_gate = ReadyGate::new("model_warm");
    let gates = match role {
        Role::Graph | Role::Matcher => vec![snapshot_gate.clone()],
        Role::Triage => vec![model_gate.clone()],
        _ => Vec::new(),
    };
    let mut routes = ops_routes(OpsState {
        role,
        neo4j,
        redis: redis.clone(),
        metrics,
        gates,
    });
    let mut event_hub = None;
    if role == Role::Api {
        let (operators, problems) = OperatorTokens::from_env();
        for problem in &problems {
            warn!("{problem}");
        }
        if operators.is_empty() {
            warn!("No operator tokens configured; hazard commands will be refused (401)");
        } else {
            info!(operators = operators.len(), "Operator tokens loaded");
        }
        let operators = Arc::new(operators);
        let hub = EventHub::new(redis.clone(), config.params.events_stream.clone());
        event_hub = Some(hub.clone());
        routes = routes
            .merge(intake_routes(ApiState { repo: repo.clone() }))
            .merge(hazard_routes(HazardApiState {
                repo: repo.clone(),
                operators: operators.clone(),
                default_dataset: config.params.graph_dataset.clone(),
            }))
            .merge(ask_routes(AskApiState::new(
                operators.clone(),
                std::env::var("KG_ASK_URL").unwrap_or_else(|_| DEFAULT_ASK_URL.to_string()),
            )))
            .merge(console_routes(ConsoleApiState {
                repo: repo.clone(),
                state: StateManager::new(repo_neo4j.clone()),
                redis: redis.clone(),
                operators,
                params: config.params.clone(),
            }))
            .merge(event_routes(hub))
            .merge(console_files());
    }
    let app = instrument(routes);

    let role_task = match role {
        Role::Relay => {
            tokio::spawn(sample_streams(
                redis.clone(),
                vec![SampledStream { stream: config.params.events_stream.clone(), group: None }],
                None,
                shutdown.clone(),
            ));
            let relay = OutboxRelay::new(repo.clone(), redis.clone(), config.params.clone());
            Some(tokio::spawn(relay.run(shutdown.clone())))
        }
        Role::Triage => {
            let extractor = TriageExtractor::new(&config);
            let extraction = ExtractionEngine::new(extractor.clone(), StateManager::new(repo_neo4j.clone()), &config.params);
            let consumer = format!("triage-{}", &uuid::Uuid::new_v4().to_string()[..8]);
            tokio::spawn(sample_streams(
                redis.clone(),
                vec![SampledStream { stream: config.params.extract_stream.clone(), group: Some(TRIAGE_GROUP.to_string()) }],
                Some(format!("{}:dead", config.params.extract_stream)),
                shutdown.clone(),
            ));
            // Load tests only: facts come from the report's ground-truth tag.
            let simulated = config.inference_backend.eq_ignore_ascii_case("simulated");
            let engine: Arc<dyn TriageEngine> = if simulated {
                warn!(median_ms = config.params.sim_extraction_median_ms, "SIMULATED extraction engine (load tests only)");
                Arc::new(SimulatedEngine::new(config.params.sim_extraction_median_ms))
            } else {
                Arc::new(extraction)
            };
            let worker = TriageWorker::new(
                repo.clone(),
                redis.clone(),
                engine,
                config.params.clone(),
                config.inference_max_concurrency,
                consumer,
            )
            .with_reader(redis.dedicated().await?);
            let gate = model_gate.clone();
            let shutdown = shutdown.clone();
            Some(tokio::spawn(async move {
                // Warm the model's prompt cache before taking reports, so the
                // first SOS after a restart is not a cold request. A failed
                // warm-up only costs speed: extraction failures still go to
                // review, so the worker starts anyway.
                if !simulated && extractor.warms_up() {
                    tokio::select! {
                        result = extractor.warm_up() => match result {
                            Ok(took) => info!(secs = took.as_secs_f64(), "Model warm-up done; system prompt cached"),
                            Err(error) => warn!(%error, "Model warm-up failed; starting anyway"),
                        },
                        _ = shutdown.wait() => return,
                    }
                }
                gate.set_ready();
                worker.run(shutdown).await
            }))
        }
        Role::Graph => {
            let repo = repo.clone();
            let state = StateManager::new(repo_neo4j.clone());
            let redis = redis.clone();
            let params = config.params.clone();
            let shutdown = shutdown.clone();
            let gate = snapshot_gate.clone();
            Some(tokio::spawn(async move {
                let Some(snapshot) = load_snapshot(repo, &state, &params.graph_dataset, &shutdown).await else {
                    return;
                };
                gate.set_ready();
                let reader = match redis.dedicated().await {
                    Ok(reader) => reader,
                    Err(error) => {
                        warn!(%error, "No dedicated Redis connection for the refresher; sharing the main one");
                        redis.clone()
                    }
                };
                snapshot
                    .run_refresher(
                        reader,
                        params.events_stream.clone(),
                        Duration::from_secs(params.overlay_refresh_secs),
                        shutdown,
                    )
                    .await;
            }))
        }
        Role::Matcher => {
            let repo = repo.clone();
            let neo4j = repo_neo4j.clone();
            let redis = redis.clone();
            let params = config.params.clone();
            let shutdown = shutdown.clone();
            let gate = snapshot_gate.clone();
            Some(tokio::spawn(async move {
                let state = StateManager::new(neo4j.clone());
                let Some(snapshot) = load_snapshot(repo.clone(), &state, &params.graph_dataset, &shutdown).await else {
                    return;
                };
                gate.set_ready();
                let dedicated = || async {
                    match redis.dedicated().await {
                        Ok(reader) => reader,
                        Err(error) => {
                            warn!(%error, "No dedicated Redis connection; sharing the main one");
                            redis.clone()
                        }
                    }
                };
                let refresher_reader = dedicated().await;
                let matcher_reader = dedicated().await;
                let refresher = tokio::spawn(snapshot.clone().run_refresher(
                    refresher_reader,
                    params.events_stream.clone(),
                    Duration::from_secs(params.overlay_refresh_secs),
                    shutdown.clone(),
                ));
                Matcher::new(repo, redis.clone(), StateManager::new(neo4j), snapshot, params)
                    .with_event_reader(matcher_reader)
                    .run(shutdown)
                    .await;
                let _ = refresher.await;
            }))
        }
        Role::Driver => {
            let driver = SimDriver::new(repo.clone(), redis.clone(), config.params.clone());
            Some(tokio::spawn(driver.run(shutdown.clone())))
        }
        Role::Api => {
            let hub = event_hub.expect("api role builds the event hub");
            let reader = redis.dedicated().await?;
            Some(tokio::spawn(hub.run(reader, shutdown.clone())))
        }
    };
    let listener = tokio::net::TcpListener::bind(SocketAddr::from(([0, 0, 0, 0], args.port))).await?;
    info!(role = role.as_str(), addr = %listener.local_addr()?, "Ops endpoints listening");

    let server_shutdown = shutdown.clone();
    let server = tokio::spawn(async move {
        axum::serve(listener, app)
            .with_graceful_shutdown(async move { server_shutdown.wait().await })
            .await
    });

    let heartbeat_shutdown = shutdown.clone();
    let heartbeat = tokio::spawn(async move {
        let mut interval = tokio::time::interval(HEARTBEAT_INTERVAL);
        loop {
            tokio::select! {
                _ = interval.tick() => {
                    runtime::metrics::heartbeat(role);
                    tracing::debug!(role = role.as_str(), "heartbeat");
                }
                _ = heartbeat_shutdown.wait() => break,
            }
        }
    });

    shutdown.wait().await;
    runtime::metrics::role_down(role);
    info!(role = role.as_str(), "Draining");

    let drain = Duration::from_secs(config.params.role_drain_timeout_secs);
    let drained = tokio::time::timeout(drain, async {
        let _ = heartbeat.await;
        let _ = server.await;
        if let Some(task) = role_task {
            let _ = task.await;
        }
    })
    .await;

    match drained {
        Ok(()) => info!(role = role.as_str(), "Stopped cleanly"),
        Err(_) => warn!(
            role = role.as_str(),
            timeout_secs = drain.as_secs(),
            "Drain timeout exceeded; exiting"
        ),
    }
    Ok(())
}

/// Load the graph snapshot, retrying every 5 s until it loads (readiness
/// stays false meanwhile). `None` if shutdown came first.
async fn load_snapshot(
    repo: OpsRepository,
    state: &StateManager,
    dataset: &str,
    shutdown: &Shutdown,
) -> Option<Arc<GraphSnapshot>> {
    loop {
        match GraphSnapshot::load(repo.clone(), state, dataset).await {
            Ok(snapshot) => return Some(Arc::new(snapshot)),
            Err(error) => {
                warn!(%error, dataset, "Graph snapshot load failed; retrying");
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_secs(5)) => {}
                    _ = shutdown.wait() => return None,
                }
            }
        }
    }
}

/// The operations console (`web/`): each view's path serves the single-page
/// app; everything else is a static file.
fn console_files() -> axum::Router {
    use tower_http::services::{ServeDir, ServeFile};
    let mut router = axum::Router::new();
    for path in ["/", "/intake", "/incidents", "/hazards", "/fleet", "/alerts", "/ask"] {
        router = router.route_service(path, ServeFile::new("web/index.html"));
    }
    router.fallback_service(ServeDir::new("web"))
}
