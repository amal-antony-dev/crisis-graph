"""Knowledge graph: the question-answering flow as a local HTTP service (plan step 4b).

``crisisgraph-events serve`` listens on 127.0.0.1 only. The Rust api role is the one way
in (``POST /api/v1/ask``, operator token required); it forwards ``{"question",
"actor_id"}`` here. One Neo4j driver per process; one ``Brain`` per question, so the
model-call trace belongs to that question.
"""

from __future__ import annotations

import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import kg_ask as ka
from . import kg_queries as q

MAX_BODY = 4096
MAX_QUESTION_CHARS = 500
log = logging.getLogger("crisisgraph.ask")


def public_view(state: dict[str, Any], brain_calls: list[dict[str, Any]], run_id: str, seconds: float) -> dict[str, Any]:
    """What the console shows: the answer, what was queried, and how it was checked.
    The rows themselves stay here."""
    return {
        "run_id": run_id,
        "outcome": state.get("outcome"),
        "answer": state.get("answer") or state.get("reason") or "",
        "records": state.get("records") or [],
        "queries": state.get("resolved") or [],
        "checks": {"attempts": state.get("attempts", 0), "problems": state.get("problems") or []},
        "model_calls": brain_calls,
        "seconds": round(seconds, 2),
    }


def make_handler(answer_fn):
    """``answer_fn(question) -> dict`` (the public view)."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "crisisgraph-ask"

        def _send(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, default=str).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/ask":
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("content-length") or 0)
            if length <= 0 or length > MAX_BODY:
                self._send(413 if length > MAX_BODY else 400, {"error": "body must be 1 to 4096 bytes"})
                return
            try:
                body = json.loads(self.rfile.read(length))
                question = str(body["question"]).strip()
                actor = str(body.get("actor_id") or "unknown")[:64]
            except (ValueError, KeyError, TypeError):
                self._send(400, {"error": "expected JSON {\"question\": ...}"})
                return
            if not question or len(question) > MAX_QUESTION_CHARS:
                self._send(400, {"error": "question must be 1 to 500 characters"})
                return
            view = answer_fn(question)
            log.info("ask actor=%s outcome=%s seconds=%s", actor, view.get("outcome"), view.get("seconds"))
            self._send(200, view)

        def log_message(self, format: str, *args: Any) -> None:
            pass  # one line per question above; no default access log

    return Handler


def serve(port: int, run_id: str, dataset: str, env_file: Path) -> None:
    from . import kg_layer as kg

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    scope = q.Scope(run_id, dataset=dataset)
    driver = kg.connect(env_file)
    driver.verify_connectivity()

    def answer(question: str) -> dict[str, Any]:
        brain = ka.Brain.from_env(env_file)
        started = time.monotonic()
        state = ka.ask(question, ka.live_deps(driver, scope, brain))
        return public_view(state, brain.calls, run_id, time.monotonic() - started)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(answer))
    log.info("knowledge-graph questions on http://127.0.0.1:%d/ask (run %s)", port, run_id)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        driver.close()
