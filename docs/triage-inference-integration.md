# Triage inference integration

How CrisisGraph calls a language model, what it trusts from the answer, and how to run the model locally or on a GPU.

The triage workers (`--role triage`) send each report to an OpenAI-compatible endpoint and get back a typed **candidate** extraction. The contract is schema `triage-extraction-v3` (`schemas/triage-extraction-v3.json`) with prompt `triage-extraction-v3.2` (`ml/prompts/triage-extraction-v3.2.txt`). Both are compiled into the binary, so the server and the evaluation harness send the same text.

The served model is Qwen3-4B-Instruct-2507 with the **SFT-V4** LoRA adapter. It is the best adapter measured, not a model that passed every gate: on the blind 120-case set it still under-triages 7 of 57 critical cases against a gate of 1 (`ml/reports/qwen3-4b-qlora-sft-v4-evaluation.md`). The system is built around that limit, as the next section describes.

## Safety boundary

The model may extract:

- where the victims are, as the caller described it;
- headcount and requested vehicle type;
- the victim profile (medical facts such as unconscious, bleeding, breathing difficulty);
- candidate road hazards.

The model never:

- sets the final urgency. Rust rules derive it from the victim profile (`src/models/victim.rs`, urgency-rules-v5). The model's `suggested_urgency` can only raise it;
- chooses a vehicle or shelter, or calculates or certifies a route;
- changes the hazard overlay. Hazards extracted from a report are shown to the dispatcher. Only an authorised operator can record one (transaction T7);
- decides where a remote caller's victims are. The caller's GPS counts only when the caller is on scene (finding F-1, `src/ingestion/location_policy.rs`).

A report goes to a person as a `REVIEW_REQUIRED` incident when:

- the endpoint is unavailable, times out, or the circuit breaker is open;
- the answer is malformed, or violates the schema or the typed value bounds;
- the victims cannot be located;
- no vehicle type was requested (finding F-2: an asset is never guessed; a category-based suggestion is shown to the dispatcher);
- the model raises a doubt in its own words.

Once the victims are located, checks the system has already satisfied no longer block dispatch (`models::blocking_review_reasons`). There is no fallback that invents a headcount, vehicle or hazard. `429` and `503` responses are retried, then the report fails closed.

The extraction is saved on the report before deduplication, so a redelivered message never calls the model twice.

## Running the adapter with llama.cpp (laptop, no GPU)

The weights and the converted adapter are local files, ignored by Git:

```text
ml/artifacts/qwen3-4b-triage-sft-v4/adapter-f16.gguf
```

```bash
llama-server \
  --model /path/to/Qwen3-4B-Instruct-2507-Q4_K_M.gguf \
  --lora ml/artifacts/qwen3-4b-triage-sft-v4/adapter-f16.gguf \
  --alias Qwen/Qwen3-4B-Instruct-2507 \
  --host 127.0.0.1 --port 8000 \
  --ctx-size 4096 -np 1
```

Then configure the Rust process (`.env`, from `.env.example`):

```bash
INFERENCE_BACKEND=llama-cpp
INFERENCE_BASE_URL=http://127.0.0.1:8000/v1
INFERENCE_MODEL=Qwen/Qwen3-4B-Instruct-2507
INFERENCE_TIMEOUT_SECS=60
INFERENCE_MAX_CONCURRENCY=1          # match llama-server's -np
TRIAGE_ADAPTER_ID=qwen3-4b-triage-sft-v4
TRIAGE_ADAPTER_SHA256=f31100c925b3b2f4540f481be0f9338d5024ca931c0368265f6b16eb5f520fbc
```

`TRIAGE_ADAPTER_ID` and `TRIAGE_ADAPTER_SHA256` are audit metadata attached to each extraction. They do not load the adapter; the server command does. Keep the two consistent.

`VLLM_BASE_URL` and `VLLM_MODEL` are still read as aliases for `INFERENCE_BASE_URL` and `INFERENCE_MODEL`. Use the `INFERENCE_*` names.

To check the extraction boundary alone, without Neo4j or Redis:

```bash
cargo run --bin triage_probe -- \
  "Send an ambulance for 3 people at Aluva Railway Station."
```

The probe prints the typed candidate and its provenance. It allocates nothing and changes nothing.

### Warm-up and latency

With a self-hosted backend, the triage role sends one warm-up request at start-up (the real system prompt, `max_tokens: 1`, its own 300 s timeout), so the prompt of about 2,350 tokens is cached before the first report. `/readyz` waits for it (`model_warm`). A failed warm-up only logs a warning.

On the development laptop a warm extraction takes about 20 s and a cold one about 54 s (`ml/reports/local-inference-optimisation.md`, Finding 6). Set `STREAM_CLAIM_IDLE_MS` to about three times the measured p99 extraction latency, so a slow extraction is not claimed by another worker.

## vLLM (GPU)

Set `INFERENCE_BACKEND=vllm` and serve the base model with the adapter under the name in `INFERENCE_MODEL`. CrisisGraph then sends vLLM's `structured_outputs.json` constraint in place of `response_format.json_schema`. Loading the adapter and naming the model are the server's job.

The grammar sent to vLLM leaves out `uniqueItems`, which vLLM's grammar libraries reject. The answer is still validated against the full schema.

Measured settings for one T4 (study ML-S1, `ml/reports/qwen3-4b-sft-v4-serving-t4.md`):

- `--structured-outputs-config '{"backend":"guidance"}'`: about three times the throughput of the default library, with identical outputs on the blind set;
- prefix caching on (the default);
- `VLLM_ATTENTION_BACKEND=TRITON_ATTN` on GPUs without FlashAttention 2.

With these, one T4 served about 39 extractions per minute at 32 in flight. On the blind set this setup missed the invented-fact gate by one case (35 against a limit of 34).

## Hosted and simulated backends

- `INFERENCE_BACKEND=openai` calls any hosted OpenAI-compatible API with the strict JSON schema. `INFERENCE_MAX_RPM` paces requests. It was used for load-test Run B with Gemini. Hosted models only ever receive **synthetic** reports, never the frozen test sets.
- `INFERENCE_BACKEND=simulated` is for load tests only. The surge tool puts the scenario's ground truth in the report as a `#sim{…}` tag, and the engine returns it after a seeded delay. Results from it are labelled "extraction: simulated".

## Provenance

Every extraction records:

- the backend and the served model name;
- the configured adapter ID and SHA-256;
- the prompt and schema versions;
- the request latency.

This describes the configured request path. It does not prove which weights a remote server actually loaded.

## Unprocessable messages

A message that cannot be processed (it names no report, or it still fails after `STREAM_MAX_RETRIES` attempts) goes to the dead-letter stream `sos:extract:dead`. An extraction failure is not a dead letter: the report becomes a `REVIEW_REQUIRED` incident for manual triage.
