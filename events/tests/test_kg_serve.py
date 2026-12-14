"""The localhost service: request checks and the public view (no Neo4j, no model)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from crisisgraph_events import kg_serve as ks


@pytest.fixture
def server():
    asked = []

    def answer(question):
        asked.append(question)
        return {"outcome": "answered", "answer": "7 people.", "seconds": 0.1}

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ks.make_handler(answer))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", asked
    httpd.shutdown()
    httpd.server_close()


def post(url, payload):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_question_is_answered(server):
    base, asked = server
    status, body = post(f"{base}/ask", {"question": "  How many?  ", "actor_id": "asha"})
    assert status == 200 and body["outcome"] == "answered" and asked == ["How many?"]


@pytest.mark.parametrize("payload, status", [
    ({"question": ""}, 400),
    ({"question": "x" * 501}, 400),
    ({"nothing": 1}, 400),
    (b"not json", 400),
    (b"{" + b" " * 5000 + b"}", 413),
])
def test_bad_requests_never_reach_the_flow(server, payload, status):
    base, asked = server
    assert post(f"{base}/ask", payload)[0] == status and asked == []


def test_unknown_path(server):
    base, _ = server
    assert post(f"{base}/other", {"question": "x"})[0] == 404


def test_public_view_keeps_the_rows_back():
    state = {"outcome": "answered", "answer": "7 people.", "records": ["pa"], "attempts": 1, "problems": [],
             "resolved": [{"template": "area_summary", "args": {"local_body": "pa"}}],
             "results": [{"result": {"areas": [{"sos": 12}]}}]}
    view = ks.public_view(state, [{"model": "gemini"}], "r1", 1.234)
    assert "results" not in view and view["queries"][0]["template"] == "area_summary"
    assert view["seconds"] == 1.23 and view["checks"]["attempts"] == 1
    assert ks.public_view({"outcome": "refused", "reason": "Routes come from the engine."}, [], "r1", 0)["answer"]
