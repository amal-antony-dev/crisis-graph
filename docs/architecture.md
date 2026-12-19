# CrisisGraph architecture

How the system is built, why it is built that way, and what it does not do.

CrisisGraph takes flood SOS reports for one pilot area (a 10 km radius around Aluva, Kerala), turns each into an incident, and sends a vehicle on a route that is calculated and checked by deterministic code. It is a working pilot with a simulated fleet and simulated responders. It is not a production dispatch system.

## 1. The rule everything follows

A language model reads the report. It never decides anything that can hurt someone if it is wrong.

| The model may | Deterministic code decides |
|---|---|
| extract where the victims are, how many, what vehicle was asked for, medical facts, candidate road hazards | urgency (Rust rules; the model can only raise it) |
| raise a doubt in its own words | where the victims are, when the caller is not on scene |
| | which vehicle goes, and which shelter receives |
| | the route, and whether every segment of it is passable right now |
| | whether a road is closed (an authorised operator records it) |

When something is missing, stale or unsafe, the incident goes to a person. This is "fail closed".

The rule exists because of a measured limit, not a principle alone. The best fine-tuned model still under-triages 7 of 57 critical cases on a blind test set (section 8).

## 2. The pipeline

```mermaid
flowchart LR
    C[Caller / field report] -->|POST /api/v1/reports| API[api role]
    API -->|report + outbox event,<br/>one transaction| DB[(Neo4j)]
    DB --> R[relay role]
    R -->|sos:extract| T[triage workers]
    T -->|extraction| LLM[LLM endpoint]
    T -->|incident + task + outbox,<br/>one transaction| DB
    R -->|ops:events| M[matcher role]
    M -->|hold, route, verify, commit| DB
    R -->|ops:events| API
    API -->|server-sent events| UI[Operations console]
    UI -->|dispatcher commands| API
    G[graph role] -->|hazard overlay| DB
```

One binary, `crisisgraph`, runs one **role** per process:

| Role | What it does |
|---|---|
| `api` | Accepts reports and hazard commands, serves the console and its API, streams live events |
| `relay` | Publishes outbox events from Neo4j to Redis Streams |
| `triage` | Calls the model, locates the victims, deduplicates, creates the incident |
| `matcher` | Assigns vehicles in batches, routes, verifies, commits |
| `graph` | Keeps the shared road snapshot and its hazard overlay current |
| `driver` | A simulated responder, for demos only |

Each role has `/healthz`, `/readyz` and `/metrics`. A role can be restarted, or run more than once, without the others noticing.

### One report, step by step

1. **Intake.** The api role stores the report and a `REPORT_RECEIVED` outbox event in one transaction, then answers `202`. A retry with the same `request_id` returns the original answer.
2. **Relay.** The relay publishes the event to the stream `sos:extract`.
3. **Triage.** A worker calls the model and saves the extraction on the report. It then locates the victims, derives urgency, and in one transaction (T1) either attaches the report to an open incident from the same device or creates a new incident with a queued task. A report that cannot be dispatched safely becomes a `REVIEW_REQUIRED` incident.
4. **Matching.** The matcher takes waiting tasks in priority order, builds a travel-time table, and chooses vehicles with the Hungarian algorithm, one urgency tier at a time. It looks at up to `MATCHER_BATCH_CAP` tasks *per vehicle type*: tasks of different types never compete for the same vehicle, and with one shared cap, boat legs waiting for busy boats filled the window and hid road pickups from idle road vehicles (found in the canonical 2018 run).
5. **Commit (T2).** For each pair: hold the vehicle, calculate the route, verify every segment live in Neo4j, then commit the reservation with drop-off beds.
6. **Completion (T5).** A responder (simulated here) completes the task. The vehicle becomes available at the drop-off and the matcher runs again.

Measured on one laptop, a vehicle is committed in under a second once a task is queued (`load-test-results.md`).

## 3. Design decisions

### 3.1 State changes and events commit together (transactional outbox)

Every state change writes its event into Neo4j in the same transaction, as an `OutboxEvent`. The relay publishes it to Redis afterwards and then marks it published.

- **Why:** publishing from the request handler after the commit loses the event if the process dies in between. Publishing before the commit can announce something that never happened.
- **Cost:** delivery is at least once. A crash between "publish" and "mark" sends the event twice, so every consumer discards duplicates by `event_id`.
- Published events older than 7 days are deleted.

### 3.2 One decision-maker per job (leader lease and fencing token)

Exactly one matcher per dataset assigns vehicles, and exactly one relay publishes. Each holds a Redis lease and renews it. A standby takes over when the lease expires. In a live test a standby became leader 5.6 s after the leader was killed, with a 10 s lease.

A lease alone is not enough. A leader that pauses (a long garbage collection, a network stall) can wake up still believing it leads. So each lease carries a **fencing token**, a number that only rises. Every commit checks the token against a `LeaseFence` record in Neo4j, in the same transaction. A commit from a former leader is rejected.

- **Why one matcher, not several in parallel:** the assignment is a single optimisation over all waiting tasks and free vehicles. Parallel workers would contend for the same vehicles, retry, and produce results that depend on timing. Extra matcher processes exist for failover, not throughput.
- **Limit:** the matcher's cycle is the ceiling for one dataset. Scaling would mean one leader per region, not more workers per region.

### 3.3 The database refuses a double booking

An active reservation carries two properties, `active_vehicle_key` and `active_task_key`, each with a uniqueness constraint. They are removed when the reservation ends. So a vehicle can have at most one active reservation, and a task at most one per resource kind.

If the matcher, a dispatcher command and a merge collide, the later transaction fails with a constraint error. Safety does not depend on every query being written correctly.

Shelter beds are counters, which a uniqueness constraint cannot protect. They change only under the shelter's write lock, with a version check.

Transactions that touch several records take their locks in one fixed order, so two of them cannot deadlock by each holding what the other needs.

### 3.4 Batch assignment, strictly by urgency tier

The matcher does not send the nearest vehicle to each incident as it arrives. Every 2 s, or 250 ms after a relevant event, it takes up to 200 waiting tasks and solves the assignment as a whole.

- **Tiers are strict.** All CRITICAL tasks are assigned before any URGENT task is considered. A single weighted solve could trade a critical victim's minutes for a better total.
- **Aging.** A STABLE task that waits long enough is ranked as URGENT, so it cannot wait forever.
- **Measured:** with vehicles spread across the area and 60 incidents, batch assignment cut total travel time by 16% and the worst wait by 17% against one-at-a-time dispatch. With the whole fleet still at its depots, the gain was 4.6%, because vehicles at one depot are interchangeable (`cargo run --release --bin bench_matcher`).

Two automatic repairs, both decided on graph reachability and never by the model:

- **Group plans (T8).** A group too big for one vehicle, or with no route for the requested vehicle type, gets a different type or several vehicles. The dispatcher is alerted.
- **Boat-then-road missions.** When flood water cuts the victims off from every depot, the task becomes a boat leg to a staging point and a road leg from there. The water leg is stored as an unverified estimate. Only road legs are verified. Two planners (3.6a):
  - **across flood areas** (M11), when any are in force: the boat crosses the water body to a dry staging point on its shore. The staging point must be reachable by the road leg's vehicle from a depot, have a road to a shelter, and be reachable by a boat. It is chosen to minimise water plus road time. Victims on a dry pocket within 500 m of the water get a landing and a walk. A boat already in the water launches in place;
  - **along flooded roads** (M6b), when no area is in force or the area plan finds nothing: road to a staging point, then one crossing of flooded segments. More than one crossing is a fragmented cut.

  No plan escalates `NO_SURFACE_ROUTE`. The road leg follows the group-plan rule: a group too big for the requested vehicle gets a truck, or several road legs (one trigger sends them all).

### 3.5 Route on a snapshot, verify against the database

The road graph has 21,256 junctions and 48,626 directed segments. Each role loads it once into memory (Petgraph) and swaps in a new hazard overlay atomically when hazards change.

- **Why:** the first version read the passable graph from Neo4j for every request, so the cost grew with load.
- **The risk:** a snapshot can be seconds old. So the chosen route is checked again, segment by segment, against the live hazard records before the vehicle is committed. A failed check releases the hold, refreshes the overlay and retries. Three failures escalate to a dispatcher.

### 3.6 Hazards are records, never edits to the map

A flooded road is a `:Hazard` record with an author, a reason, a validity period and a version. The imported road data is never changed. This keeps the map rebuildable from source and every closure traceable. One active hazard per segment; a new one supersedes the old, and both stay as history.

### 3.6a Flood areas say where a boat can go, and nothing else (M11)

In a road graph, water exists only where a road is flooded. The first dry run of a synthetic 2018-scale flood (about 1,100 km of road under water, 40% of the network: 18,240 directed segments) showed what that means: every victim needed several water crossings with kilometres of dry road between them, so the corridor planner escalated all 43 tasks. In 2018 the boats crossed the fields between the roads.

A **flood area** (`:FloodArea`, transaction T7a) is a polygon of the water surface, applied by a hazard verifier: an EOC loading a flood extent map, or the surge tool in a synthetic run. The rules:

- **Segment hazards stay the only authority for roads.** A flood area never opens or closes a road, and route verification never reads it.
- Each role's snapshot rasterises the active areas onto a 50 m grid over the junctions and labels the water bodies (8-connected). It is rebuilt only when the areas change (`area_version`) or one expires.
- Boat legs across an area are a grid search over one water body. They are stored with their path and shown as unverified estimates.
- A boat leg records the `area_version` it was planned on. If the areas change before a boat is committed, it is planned again (the staging point can move); a lost plan counts as a failed check towards the three-failure escalation.

### 3.7 Deduplication is deliberately minimal

Merging two reports wrongly can leave a family unrescued, which is worse than sending two vehicles. So:

- the same `request_id` is the same report;
- the same device within 30 minutes is a follow-up, attached to the open incident;
- nearby open incidents from different devices are **flagged** as possible duplicates, never merged;
- a dispatcher merges or splits by hand.

### 3.8 Commands are safe to repeat

Every dispatcher command carries a `request_id`, an expected version and the operator's role. A repeated command returns the first result. A command based on a stale version is refused.

### 3.9 Neo4j as the system of record

This is a trade-off, stated plainly.

**What the build needs from its database** is one transactional store, so that a state change, its outbox event and its fencing check commit together. It also uses uniqueness constraints and point indexes. PostgreSQL with PostGIS provides all of these, with better tooling and metrics (Neo4j's metrics endpoint is Enterprise only). Routing does not run in Neo4j at all (3.5).

**What the build gets from a graph database today** is simpler queries: a report, its incident, tasks, reservations, vehicle and audit trail are one traversal. It was not chosen for performance, and none is claimed.

**Where a graph database would earn its place** is the realistic growth of this system: which incidents does this closure cut off, which areas are isolated, which reports form a duplicate cluster, which roads depend on which bridge. Those are graph questions. The current build does not ask them yet.

Incidents carry the label `:OpsIncident`. The name dates from when the first server kept its own `:Incident` nodes. It was not renamed.

### 3.10 Questions about a run: fixed queries, checked answers

After a run, an operator can ask what happened: which areas are still waiting, when a hub filled, which escalations happened where. This is the first use of the graph questions in 3.9. It works on a kept run (`aluva2018-r2`), never on live dispatch.

- **The knowledge layer** adds places (163, from the gazetteer), local bodies and one `IN_AREA` link per junction to the same Neo4j. Operational records get no new edges: a question about an area walks report → incident → junction → local body.
- **Fixed queries only.** Eight read-only Cypher templates, scoped to the run. The model chooses a template and its arguments; code resolves place names and runs the query in a read transaction with a 10 s limit. No text-to-Cypher: a generated query could read the wrong scope or write.
- **The answer is checked by code.** Every number in the answer must be in the rows, and every record it cites must exist; one rewrite, then the rows are shown as they are. Code adds minutes and India time beside the raw values, so the model never converts anything.
- **It never routes and never acts.** Route, dispatch and forecast questions are declined; the panel is read-only.
- **Where it runs.** The flow is Python (`events/`, LangGraph) as a service on `127.0.0.1`. The api role is the only way in (`POST /api/v1/ask`, any operator token, 500 characters at most); the console's "Ask the run" page uses it. Models: `gemini-3.5-flash`, then Groq `gpt-oss-120b` when Gemini fails or takes more than 20 s. Only the synthetic run's rows are sent.

## 4. Data model

| Node | Meaning |
|---|---|
| `Report` | One message from one caller, with its extraction |
| `OpsIncident` | One victim group |
| `Task` | One leg of work: `ROAD_PICKUP`, `WATER_EXTRACTION` or `ROAD_EVACUATION` |
| `Vehicle` | One vehicle (43 in the pilot: 19 ambulances, 14 trucks, 10 boats) |
| `Reservation` | A vehicle or beds held for a task: `HELD`, `COMMITTED`, `RELEASED`, `EXPIRED` |
| `Shelter` | A relief hub and depot, with bed counters |
| `Hazard` | A road closure with provenance and validity |
| `FloodArea` | A polygon of the water surface, for boats only (M11) |
| `AuditEvent` | Permanent history |
| `OutboxEvent` | Events waiting to be published (temporary) |
| `Command` | A dispatcher command and its result, for replay safety |
| `LeaseFence` | The highest fencing token seen for a lease |
| `OverlayState` | The hazard overlay version and the flood-area version for a dataset |
| `Junction`, `CONNECTS_TO` | The imported road graph |

Every operational record carries a `dataset` property (one region's data). Tests use their own `TEST-<uuid>` datasets.

Redis holds only what can be rebuilt: the streams `sos:extract` and `ops:events`, the matcher's priority queue, and the leases.

### Transactions

| | What | Atomic contents |
|---|---|---|
| T1 | Triage commit | report, incident or follow-up, task, duplicate flags, audit, outbox |
| T2 | Assignment | vehicle held, reservation, task assigned, beds, audit, outbox |
| T3 | Hold expiry or failed verification | reservation ended, vehicle free, task re-queued |
| T4 | Merge | absorbed incident closed, one vehicle kept, headcount covered |
| T5 | Task complete | reservation released, vehicle available |
| T6 | Road leg trigger | the waiting road leg is queued |
| T7 | Hazard change | hazard record, overlay version + 1 |
| T7a | Flood-area change | area record (superseding one), overlay version + 1, area version + 1 |
| T8 | Group plan | vehicle type switched or more vehicles added |

## 5. Observability

- **Metrics:** every role exports Prometheus metrics: stream length and lag, dead letters, extraction latency and failures, time to assignment by tier, verification failures, blocked reservation conflicts, outbox backlog, lease state.
- **Tracing:** intake starts an OpenTelemetry trace and its `traceparent` travels with the report through the outbox, the stream, triage, the matcher and the driver. One SOS is one trace in Jaeger.
- **Alerts:** Prometheus rules cover dead letters, a critical task waiting too long, a stuck outbox, no matcher leader, an open circuit breaker and a stale overlay.

Configuration and the Grafana dashboard are in `ops/`.

## 6. Testing

- 107 unit tests, including the urgency rules checked against a labelled vector file.
- 11 suites against live Neo4j and Redis, each on its own dataset. They cover concurrent holds on few vehicles, a dispatcher racing the matcher, a fenced former leader, relay crash recovery, redelivery without a second model call, hazards changing mid-assignment, merge and split, boat missions and surge cleanup.
- A seeded load-test tool (`surge`) with recorded results.

## 7. Load-test results in brief

Full numbers, scenarios and seeds are in `load-test-results.md`. All runs are on one laptop.

- **Capacity run, simulated extraction:** 3,120 reports at up to 20 per second. All accepted, intake p50 about 8 ms, no dead letters, no route-verification failures. The system saturates at triage first, then at the size of the fleet. This run is far above realistic load for the area.
- **Real model run (Gemini, synthetic reports):** 60 reports became 58 incidents. 52 were dispatched automatically and 6 went to review because the model itself expressed doubt.
- **Defects the runs found:** queue starvation that left the fleet idle, an empty latency histogram, a false alert, and a review rule applied in two places. Each was fixed, and the earlier runs are kept for comparison.

## 8. The model

- Qwen3-4B with a QLoRA adapter (SFT-V4), trained for English, Malayalam and Manglish reports.
- On a blind 120-case set, exact match on the core fields rose from 40 (base model) to 81, and critical under-triage fell from 12 to 7 of 57 (`../ml/reports/qwen3-4b-qlora-sft-v4-evaluation.md`).
- Served two ways: llama.cpp on a laptop CPU (about 20 s per extraction), and vLLM on one T4 (about 39 extractions per minute) (`../ml/reports/local-inference-optimisation.md`, `../ml/reports/qwen3-4b-sft-v4-serving-t4.md`).
- Running it: `triage-inference-integration.md`.

## 9. Known limitations

**The model**
- **The under-triage gate was missed.** The gate was at most 1 missed critical case; SFT-V4 misses 7 of 57, and recall for unconscious victims is 77% against a 90% gate. Manglish is the weakest language (5 of the 7). The system limits the damage (rule-based urgency, review on doubt), but it does not remove it.
- On the T4, the model missed the invented-fact gate by one case.
- The test sets are small (120 cases) and written for this project, not drawn from real emergency traffic.

**Deduplication**
- Only the minimal rules of 3.7. Several people reporting the same victims from different phones are flagged, not resolved. Vague locations, shared phones, forwarded messages and reports sent after rescue are not handled.

**Scope of testing**
- One region, one machine. Nothing here was tested across regions, across machines or under a network partition.
- The fleet, the responders and vehicle positions are simulated. There is no GPS feed.
- Load-test texts are synthetic.

**Routing**
- Travel times come from road class or `maxspeed`. There is no live traffic and no turn cost. A flooded road is closed or open, never slow.
- Water legs are never verified. Along flooded roads they follow road geometry; across flood areas they follow a 50 m grid. Both use one assumed boat speed: no current, depth or obstacles.
- When a repeat caller raises the headcount after a boat mission is planned, the extra people get an extra road leg (same staging point, same trigger); the boat's own capacity is not checked, because water legs are estimates.
- A victim in a water body no boat can reach (the boats are elsewhere and cannot be towed there) escalates. The system does not plan bringing boats in from outside the area.
- Flood areas are as good as their source. The synthetic run's areas are modelled (HAND), not observed.
- A route already committed is not re-checked when a new hazard appears on it.
- Only seven landmarks in the pilot area resolve to a location. Any other described place goes to a person.

**Questions about a run (3.10)**
- Eight templates answer a fixed range of questions; anything else is declined or asked back. A question can be routed to a template that answers a nearby question (for example "near" for "in"); the number check cannot catch that.
- The answers depend on a hosted model. When both providers fail, the panel says so. The evaluation (25 of 32 automatic, 27 correct by hand) ran on the fallback model; Gemini's free tier could not carry a run.

**Operations and security**
- Operators authenticate with static tokens. There is no user management and no TLS; it runs on localhost.
- The console's read endpoints are open.
- No privacy or retention policy for caller data has been built.
- Neo4j Community has no clustering and no metrics endpoint. The database is a single point of failure.

**Database**
- The trade-off in 3.9: the current build would run as well on PostgreSQL with PostGIS.

## 10. History

The first version was one server that ran the whole pipeline inside a single request, with per-shelter vehicle counters, Redis locks and a periodic sweeper. Its faults (reservations guarded by an unverified conditional update, a lock that did not wait, three components acting on the same incident) led to the rebuild described here. That code was removed; the tag `legacy-server-final` keeps it.
