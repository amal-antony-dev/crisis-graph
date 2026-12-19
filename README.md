# CrisisGraph

A flood emergency-dispatch pipeline in Rust. It reads SOS reports in English, Malayalam and Manglish, turns them into incidents, and sends vehicles on routes that are calculated and verified by deterministic code.

**A language model extracts facts from the report. It never sets the final urgency, chooses a vehicle, or plans or certifies a route.**

> **Status:** a working pilot built to production standards, for one area (a 10 km radius around Aluva, Kerala) with a simulated fleet and simulated responders. It is not a production dispatch system, and it has known limitations, listed in [docs/architecture.md](docs/architecture.md#9-known-limitations).

![A report is submitted, extracted, ranked CRITICAL by rules, and an ambulance is assigned on a verified route](docs/media/sos-to-dispatch.gif)

*One report on the operations console, with the fine-tuned model running on a laptop CPU. The wait for the model is shortened.*

## What it does

1. **Intake.** A report is stored and acknowledged. A retry with the same request ID returns the original answer.
2. **Triage.** A fine-tuned Qwen3-4B extracts the facts. Rust rules derive the urgency; the model can only raise it. Anything missing or doubtful goes to a person.
3. **Matching.** Waiting incidents are assigned in batches with the Hungarian algorithm, strictly by urgency tier, over travel times from a 48,626-segment directed road graph built from OpenStreetMap.
4. **Verification.** Before a vehicle is committed, every segment of its route is checked against the live hazard records.
5. **Dispatch.** An operations console shows incidents, routes, the fleet and alerts live. Dispatchers can review, merge, split and re-queue.

It also handles victims cut off by flood water (a boat leg, then a road leg) and groups too large for one vehicle. After a run, operators can ask questions about it in the console ("Ask the run"): a model picks fixed read-only graph queries, and code checks every number in the answer against the rows.

## How it is built

```mermaid
flowchart LR
    C[Reports] --> API[api]
    API --> DB[(Neo4j)]
    DB --> R[relay]
    R -->|Redis Streams| T[triage]
    T --> LLM[LLM endpoint]
    T --> DB
    R -->|Redis Streams| M[matcher]
    M --> DB
    API --> UI[Operations console]
```

- **One role per process** (api, relay, triage, matcher, graph), connected by Redis Streams consumer groups.
- **Transactional outbox:** a state change and its event commit together, so a crash neither loses an event nor announces something that did not happen.
- **Leader leases with fencing tokens:** one matcher decides at a time, and a former leader's late commit is rejected. A standby took over 5.6 s after the leader was killed, with a 10 s lease.
- **Overbooking is refused by the database:** uniqueness constraints allow one active reservation per vehicle, whatever the code does.
- **Observable:** Prometheus metrics and alerts, a Grafana dashboard, and one OpenTelemetry trace per SOS.

The reasons behind each decision, and the alternatives rejected, are in **[docs/architecture.md](docs/architecture.md)**.

![One SOS as a single trace across the roles](docs/results/jaeger-one-sos-trace.jpg)

*One SOS as a single trace in Jaeger, from intake to assignment.*

## Results

All measured on one laptop with no GPU, unless stated. Details, seeds and scenarios are in the linked reports.

| | Result | Source |
|---|---|---|
| Batch assignment against one-at-a-time dispatch | 16% less total travel time, 17% shorter worst wait (60 incidents, vehicles spread out). 4.6% with the fleet still at its depots. | `bench_matcher` |
| Load test, simulated extraction | 3,120 reports at up to 20 per second: all accepted, intake p50 about 8 ms, no dead letters, no route-verification failures | [load-test-results](docs/load-test-results.md) |
| Load test, real model (Gemini, synthetic reports) | 52 of 58 incidents dispatched automatically; 6 held for review on the model's own doubt | [load-test-results](docs/load-test-results.md) |
| Regional flood (synthetic 2018-scale: about 1,100 km of road, 40% of the network, under water; 50 SOS) | Boat missions planned across flood areas: 40 of 43 incidents, from 0 when boats could only follow flooded roads. At 400 SOS: 351 of 354 incidents planned, none left unseen; the 10 boats are the bottleneck | [event-data-engineering](docs/event-data-engineering.md) |
| Questions about a run (knowledge graph, 32 frozen questions, `gpt-oss-120b`) | 25 of 32 by the automatic score, 27 correct by hand; all 5 route, dispatch and out-of-scope questions declined; no invented numbers or records. The same model without the graph answered none of the 27 | [event-data-engineering](docs/event-data-engineering.md) |
| Fine-tuning (blind 120-case set) | Exact match on core fields 40 → 81; critical under-triage 12 → 7 of 57. **The gate of at most 1 was missed.** | [SFT-V4 evaluation](ml/reports/qwen3-4b-qlora-sft-v4-evaluation.md) |
| Serving on one T4 (vLLM) | 12 → 39 extractions per minute by changing the grammar library, with identical outputs on all 120 cases | [T4 serving study](ml/reports/qwen3-4b-sft-v4-serving-t4.md) |
| Serving on a laptop CPU (llama.cpp) | About 20 s per extraction; a start-up warm-up cut the first one from 54 s to 21.5 s | [local inference study](ml/reports/local-inference-optimisation.md) |

The load tests were also used to find defects. They exposed queue starvation that left the fleet idle, among others; each fix is recorded with the run that found it.

## Stack

Rust (Tokio, axum) · Neo4j · Redis Streams · Petgraph · OpenTelemetry, Prometheus, Grafana, Jaeger · Qwen3-4B with QLoRA · llama.cpp and vLLM · Python for training and evaluation (`ml/`)

## Running it

You need Rust, Neo4j 5, Redis, and an OpenAI-compatible model endpoint. Everything runs natively; no containers are required.

```bash
cp .env.example .env                 # set the Neo4j password and the model endpoint

# 1. Build the road graph (once)
cargo run --bin download_osm -- \
  --boundary data/boundaries/aluva-periyar-pilot.geojson \
  --output data/raw/osm/aluva-periyar-pilot.osm.json \
  --endpoint https://overpass.kumi.systems/api/interpreter
cargo run --bin normalize_osm -- \
  --input data/raw/osm/aluva-periyar-pilot.osm.json \
  --boundary data/boundaries/aluva-periyar-pilot.geojson \
  --output-dir data/processed/aluva-periyar-pilot \
  --source-version "aluva-periyar-pilot-2026-09-04" \
  --boundary-policy intersect
cargo run --bin load_baseline_graph -- \
  --junctions data/processed/aluva-periyar-pilot/junctions.geojson \
  --segments data/processed/aluva-periyar-pilot/road_segments.geojson \
  --dataset aluva-periyar-pilot --clean

# 2. Create the operational model, shelters and fleet (safe to repeat)
cargo run --bin migrate_ops

# 3. Run the roles, one per terminal
cargo run --bin crisisgraph -- --role api        # console at http://localhost:3100
cargo run --bin crisisgraph -- --role relay
cargo run --bin crisisgraph -- --role triage
cargo run --bin crisisgraph -- --role matcher
cargo run --bin crisisgraph -- --role graph
cargo run --bin crisisgraph -- --role driver     # simulated responders, demo only
```

Submit a report:

```bash
curl -X POST localhost:3100/api/v1/reports -H 'content-type: application/json' \
  -d '{"request_id":"'"$(uuidgen)"'","device_id":"demo-1",
       "raw_text":"We are 3 people at Aluva Railway Station, water is rising, send an ambulance",
       "latitude":10.10816,"longitude":76.35651,"accuracy_m":20}'
```

Without a model, set `INFERENCE_BACKEND=simulated` for the triage role and use the load-test tool, which supplies the extraction itself:

```bash
cargo run --release --bin surge -- run --run-id demo --steps 1:60 --out /tmp/surge-demo
cargo run --release --bin surge -- cleanup --run-id demo      # removes everything the run created
```

Serving the fine-tuned model is described in [docs/triage-inference-integration.md](docs/triage-inference-integration.md). The adapter weights are not in this repository.

Dispatcher actions in the console need an operator token (`OPERATOR_TOKENS` in `.env.example`).

Questions about the kept run ("Ask the run" in the console, or the command line) need the `events` package with its `graph` extra, and `GEMINI_KEY` or `GROQ_API_KEY`:

```bash
events/.venv/bin/crisisgraph-events serve          # 127.0.0.1:8766, used by the api role
events/.venv/bin/crisisgraph-events ask "Which relief hubs ran out of beds, and when?"
```

## Tests

```bash
cargo test --lib                 # 107 unit tests
cargo test                       # plus 11 suites that need live Neo4j and Redis
cargo clippy --all-targets
```

The live suites run on their own `TEST-<uuid>` datasets and clean up after themselves.

## Documentation

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Design decisions, data model, known limitations |
| [docs/load-test-results.md](docs/load-test-results.md) | Every load-test run, with what it found |
| [docs/triage-inference-integration.md](docs/triage-inference-integration.md) | The model boundary and how to serve the model |
| [docs/geospatial-data-engineering.md](docs/geospatial-data-engineering.md) | From OpenStreetMap to a routable directed graph |
| [docs/ai-engineering-strategy.md](docs/ai-engineering-strategy.md) | Why no agent controls the workflow (dated decision record) |
| [ml/README.md](ml/README.md), [ml/reports/](ml/reports/) | Datasets, training and evaluation reports |
| [AGENTS.md](AGENTS.md) | Engineering context for AI coding assistants |

## How this was built

The Rust code was written with AI coding assistants under my direction. The design decisions, the experiments and their gates, the review of the results and the fine-tuning work are mine. I include this because it is the accurate description of the work.

## Licence and data

The code is under the [MIT licence](LICENSE). Road data © OpenStreetMap contributors, under the Open Database Licence. All reports in tests and load tests are synthetic.
