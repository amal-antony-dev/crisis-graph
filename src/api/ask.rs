//! Knowledge-graph questions from the console (`POST /api/v1/ask`), on the
//! `api` role.
//!
//! The question-answering flow is Python (`crisisgraph-events serve`, the
//! `events/` package) and listens on localhost only. This handler is the one
//! way in from the console: it requires an operator token with
//! `ReadOperations` (every operator role), checks the question's size, and
//! passes it on. The flow is read-only and the model it uses is never
//! reachable without a token. It never calculates routes and never changes
//! operational state.

use std::{sync::Arc, time::Duration};

use axum::{
    extract::State,
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
    Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use tracing::warn;

use super::auth::{authorize, OperatorTokens};
use crate::models::Permission;

/// Longest question accepted, in characters.
pub const MAX_QUESTION_CHARS: usize = 500;
/// The flow makes up to three model calls of at most 20 s each, plus one
/// fallback call each (`MODEL_TIMEOUT_S` in `kg_ask.py`), and read queries.
const ASK_TIMEOUT: Duration = Duration::from_secs(150);
/// Where the Python service listens unless `KG_ASK_URL` says otherwise.
pub const DEFAULT_ASK_URL: &str = "http://127.0.0.1:8766/ask";

#[derive(Clone)]
pub struct AskApiState {
    pub operators: Arc<OperatorTokens>,
    pub client: reqwest::Client,
    pub url: String,
}

impl AskApiState {
    pub fn new(operators: Arc<OperatorTokens>, url: impl Into<String>) -> Self {
        let client = reqwest::Client::builder().timeout(ASK_TIMEOUT).build().expect("http client");
        Self { operators, client, url: url.into() }
    }
}

pub fn ask_routes(state: AskApiState) -> Router {
    Router::new().route("/api/v1/ask", post(ask)).with_state(state)
}

#[derive(Debug, Deserialize)]
struct AskRequest {
    question: String,
}

fn refuse(status: StatusCode, message: &str, result: &'static str) -> Response {
    metrics::counter!("crisisgraph_ask_requests_total", "result" => result).increment(1);
    (status, Json(json!({ "error": message }))).into_response()
}

async fn ask(State(state): State<AskApiState>, headers: HeaderMap, Json(body): Json<AskRequest>) -> Response {
    let actor = match authorize(&state.operators, &headers, &[Permission::ReadOperations]) {
        Ok(actor) => actor,
        Err(refused) => {
            metrics::counter!("crisisgraph_ask_requests_total", "result" => "unauthorized").increment(1);
            return refused.into_response();
        }
    };
    let question = body.question.trim();
    if question.is_empty() || question.chars().count() > MAX_QUESTION_CHARS {
        return refuse(StatusCode::BAD_REQUEST, "question must be 1 to 500 characters", "invalid");
    }
    let sent = state
        .client
        .post(&state.url)
        .json(&json!({ "question": question, "actor_id": actor.actor_id }))
        .send()
        .await;
    let response = match sent {
        Ok(response) => response,
        Err(error) => {
            warn!(error = %error, "Knowledge-graph service unreachable");
            return refuse(StatusCode::SERVICE_UNAVAILABLE, "the knowledge-graph service is not running", "unavailable");
        }
    };
    if !response.status().is_success() {
        warn!(status = %response.status(), "Knowledge-graph service failed");
        return refuse(StatusCode::BAD_GATEWAY, "the knowledge-graph service failed", "upstream_error");
    }
    match response.json::<Value>().await {
        Ok(answer) => {
            metrics::counter!("crisisgraph_ask_requests_total", "result" => "ok").increment(1);
            (StatusCode::OK, Json(answer)).into_response()
        }
        Err(_) => refuse(StatusCode::BAD_GATEWAY, "the knowledge-graph service sent an unreadable answer", "upstream_error"),
    }
}
