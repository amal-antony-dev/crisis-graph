"""The question-answering flow with a scripted model and fake templates (no network)."""

from __future__ import annotations

import json

import pytest

from crisisgraph_events import kg_ask as ka
from crisisgraph_events import kg_queries as q

AREA_ROWS = {
    "areas": [{"local_body": "pa", "name": "Paadam", "sos": 12, "persons_not_completed": 7}],
    "definitions": {"sos": "reports"},
}


class ScriptedBrain:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def json(self, system, user):
        self.prompts.append((system, user))
        return self.replies.pop(0)


def deps(brain, places=None, rows=None, error=None):
    calls = []

    def run_template(name, args):
        calls.append((name, args))
        if error:
            raise error
        return rows if rows is not None else AREA_ROWS

    def resolve(text, prefer_area):
        found = (places or {}).get(text.lower(), [])
        return [p for p in found if p["local_body"]] if prefer_area and any(p["local_body"] for p in found) else found

    d = ka.Deps(brain=brain, run_template=run_template, resolve=resolve)
    d.calls = calls
    return d


PA = {"place_id": "pa", "name": "Paadam", "type": "panchayat", "local_body": True}
PA_TOWN = {"place_id": "pa-town", "name": "Paadam", "type": "locality", "local_body": False}
ROUTE_PA = {"action": "query", "calls": [{"template": "area_summary", "args": {"local_body": "Paadam"}}]}


def test_answer_with_numbers_from_the_rows():
    brain = ScriptedBrain(ROUTE_PA, {"answer": "In the simulated run, 7 people in Paadam were still waiting; 12 calls.",
                                     "records": ["pa"]})
    d = deps(brain, places={"paadam": [PA, PA_TOWN]})
    state = ka.ask("How many people in Paadam are waiting?", d)
    assert state["outcome"] == "answered"
    assert d.calls == [("area_summary", {"local_body": "pa"})]  # resolved by code, area preferred
    assert "untrusted" in brain.prompts[1][0]


def test_invented_number_gets_one_retry_then_the_rows():
    bad = {"answer": "In the simulated run, 9 people were waiting.", "records": []}
    brain = ScriptedBrain(ROUTE_PA, bad, bad)
    state = ka.ask("How many?", deps(brain, places={"paadam": [PA]}))
    assert state["outcome"] == "unchecked"
    assert state["answer"].startswith("I could not write a checked answer")
    assert "number not in the results: 9" in brain.prompts[2][1]  # the retry was told why


def test_retry_that_fixes_the_number_is_accepted():
    brain = ScriptedBrain(ROUTE_PA, {"answer": "9 people.", "records": []},
                          {"answer": "In the simulated run, 7 people.", "records": []})
    assert ka.ask("How many?", deps(brain, places={"paadam": [PA]}))["outcome"] == "answered"


def test_unknown_record_is_a_problem():
    brain = ScriptedBrain(ROUTE_PA, {"answer": "In the simulated run, 7 people.", "records": ["made-up-id"]},
                          {"answer": "In the simulated run, 7 people.", "records": []})
    state = ka.ask("How many?", deps(brain, places={"paadam": [PA]}))
    assert state["outcome"] == "answered" and state["attempts"] == 2


def test_refusal_runs_no_query():
    brain = ScriptedBrain({"action": "refuse", "reason": "Routes come from the routing engine."})
    d = deps(brain)
    state = ka.ask("Which route should the boat take?", d)
    assert state["outcome"] == "refused" and d.calls == []


@pytest.mark.parametrize("places, expected", [({}, "don't know"), ({"paadam": [PA_TOWN, {**PA_TOWN, "place_id": "x"}]}, "Which")])
def test_unknown_or_ambiguous_place_asks_back(places, expected):
    brain = ScriptedBrain({"action": "query", "calls": [{"template": "boat_missions", "args": {"near_place": "Paadam"}}]})
    d = deps(brain, places=places)
    state = ka.ask("Boats near Paadam?", d)
    assert state["outcome"] == "clarify" and expected in state["reason"] and d.calls == []


def test_unknown_template_from_the_model_is_not_run():
    brain = ScriptedBrain({"action": "query", "calls": [{"template": "drop_database", "args": {}}]})
    d = deps(brain)
    assert ka.ask("x", d)["outcome"] == "clarify" and d.calls == []


def test_template_error_asks_back():
    brain = ScriptedBrain({"action": "query", "calls": [{"template": "wait_times", "args": {"tier": "PANIC"}}]})
    state = ka.ask("x", deps(brain, error=q.TemplateError("tier must be one of ...")))
    assert state["outcome"] == "clarify"


def test_fallback_is_recorded(monkeypatch):
    brain = ka.Brain(gemini_key="k", groq_key="k")

    def down(system, user):
        raise RuntimeError("503")

    monkeypatch.setattr(brain, "_gemini", down)
    monkeypatch.setattr(brain, "_groq", lambda system, user: ('{"ok": true}', 10))
    assert brain.json("s", "u") == {"ok": True}
    assert [c["model"] for c in brain.calls] == ["gemini", "groq"] and brain.calls[0]["failed"] == "RuntimeError"
    monkeypatch.setattr(brain, "_groq", down)
    with pytest.raises(ka.BrainError):
        brain.json("s", "u")


def test_number_check_details():
    rows = [{"result": {"groups": [{"p50_s": 895, "p50_min": 14.9, "share": 0.5}], "at": "2026-12-14T12:59:13Z"}}]
    assert ka.unsupported_numbers("Median 895 s (14.9 min), filled at 12:59.", rows) == []
    assert ka.unsupported_numbers("About 15 minutes.", rows) == []  # 14.9 rounds to 15
    assert ka.unsupported_numbers("Roughly 99% of calls.", rows) == ["99"]
    assert ka.unsupported_numbers("Incident 3943e8ad-f249-4218-8581-efd522097342 at node/123.", rows) == []
    assert ka.unsupported_numbers("1,000 people", [{"n": 1000}]) == []


def test_times_are_added_by_code():
    assert ka.with_minutes({"filled_at": "2026-12-14T12:59:13.542Z"})["filled_at_ist"] == "18:29:13 IST"


def test_near_place_prefers_the_point_over_the_area():
    brain = ScriptedBrain({"action": "query", "calls": [{"template": "boat_missions", "args": {"near_place": "Paadam"}}]},
                          {"answer": "In the simulated run, 12 calls.", "records": []})
    d = deps(brain, places={"paadam": [PA, PA_TOWN]})
    ka.ask("Boats near Paadam?", d)
    assert d.calls == [("boat_missions", {"near_place": "pa-town"})]


def test_minutes_are_added_by_code():
    assert ka.with_minutes({"p50_s": 900, "x": [{"max_s": 90}]}) == {"p50_s": 900, "p50_min": 15.0,
                                                                     "x": [{"max_s": 90, "max_min": 1.5}]}


@pytest.mark.parametrize("retry_after, exhausted", [("864", True), ("5", False)])
def test_groq_daily_cap_is_reported(monkeypatch, retry_after, exhausted):
    import httpx

    def post(*args, **kwargs):
        return httpx.Response(429, headers={"retry-after": retry_after},
                              request=httpx.Request("POST", "https://api.groq.com"))

    monkeypatch.setattr(httpx, "post", post)
    brain = ka.Brain(gemini_key=None, groq_key="k", only="groq")
    with pytest.raises(ka.BrainError):
        brain.json("s", "u")
    assert brain.quota_exhausted is exhausted


def test_gemini_daily_cap_is_reported(monkeypatch):
    from google.genai import errors

    def capped(client, types, system, user):
        raise errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                                 "message": "Generate content requests per day limit exceeded"}})

    monkeypatch.setattr(ka.Brain, "_gemini_call", staticmethod(capped))
    brain = ka.Brain(gemini_key="k", groq_key=None, only="gemini")
    with pytest.raises(ka.BrainError):
        brain.json("s", "u")
    assert brain.quota_exhausted


def test_rows_are_trimmed_to_the_budget_and_say_so():
    results = [{"template": "escalations", "args": {},
                "result": {"counts": [{"reason": "OVERDUE", "tasks": 269}],
                           "tasks": [{"task_id": f"t{i:03d}", "note": "x" * 200} for i in range(50)]}}]
    small = ka.fit_budget(results, budget=10**6)
    assert small == results  # under the budget: untouched
    out = ka.fit_budget(results, budget=3000)
    assert len(json.dumps(out)) <= 3000 or len(out[0]["result"]["tasks"]) == 5
    assert out[0]["result"]["counts"] == results[0]["result"]["counts"]  # totals kept whole
    kept = len(out[0]["result"]["tasks"])
    assert out[0]["result"]["truncated"]["tasks"] == f"first {kept} of 50 rows shown"
    assert [t["task_id"] for t in out[0]["result"]["tasks"]] == [f"t{i:03d}" for i in range(kept)]
    assert len(results[0]["result"]["tasks"]) == 50  # the input is not changed
