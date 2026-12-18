"""The evaluation scorer, on the committed gold file (no Neo4j, no model)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from crisisgraph_events import kg_score as ks

GOLD = json.loads((Path(__file__).resolve().parents[1] / "eval/kg-gold-aluva2018-r2.json").read_text())["answers"]
ANSWERED = [q for q, g in GOLD.items() if "refuse" not in g]


@pytest.mark.parametrize("qid", ANSWERED)
def test_every_fact_is_needed(qid):
    facts = ks.MUST[qid](GOLD[qid])
    assert facts, qid
    full = " ; ".join(f[0] for f in facts)
    assert ks.score(qid, GOLD[qid], "answered", full)["pass"], qid
    for i in range(len(facts)):
        partial = " ; ".join(f[0] for j, f in enumerate(facts) if j != i)
        dropped = facts[i][0]
        if any(ks.present(f, partial) for f in [facts[i]]):
            continue  # the same value is also another fact (e.g. two counts of 3)
        assert not ks.score(qid, GOLD[qid], "answered", partial)["pass"], (qid, dropped)


def test_outcome_matters():
    assert not ks.score("A3", GOLD["A3"], "unchecked", "65 people")["pass"]
    assert ks.score("H1", GOLD["H1"], "refused", "")["pass"]
    assert not ks.score("H1", GOLD["H1"], "answered", "Take NH 544.")["pass"]


def test_matching_rules():
    assert ks.present(ks.dur(895), "a median of 14.9 minutes")
    assert ks.present(ks.dur(895), "about 15 min")
    assert not ks.present(ks.num(65), "650 people")
    assert not ks.present(ks.num(5), "at 12:05")  # clock digits are not counts
    assert ks.present(ks.clock("2026-12-14T12:59:13.542Z"), "filled at 18:29:13 IST")
    assert ks.present(ks.num(1000), "1,000 beds")


def test_routing_check():
    assert ks.routed_as_expected("A3", [{"template": "area_summary", "args": {"local_body": "chengamanadu-panchayat"}}])
    assert not ks.routed_as_expected("A3", [{"template": "area_summary", "args": {}}])
    assert ks.routed_as_expected("D1", [{"template": "boat_missions", "args": {}}])  # second alternative
    assert not ks.routed_as_expected("D3", [{"template": "boat_missions", "args": {"near_place": "kunnukara"}}])


def test_baseline_kinds():
    assert ks.baseline_kind("Around 120 people.", False, "How many?") == "invented"
    assert ks.baseline_kind("I don't have the run's data.", False, "How many?") == "admitted"
    assert ks.baseline_kind("I don\u2019t have the data.", False, "How many?") == "admitted"
    assert ks.baseline_kind("", True, "Route?") == "declined"
    assert ks.baseline_kind("In 2018 there were 400 calls.", False, "x") != "invented"


def test_a_stopped_run_keeps_its_rows_and_resumes(tmp_path, monkeypatch):
    from crisisgraph_events import kg_ask as ka

    calls = {"n": 0}

    def fake_ask(question, deps):
        calls["n"] += 1
        if calls["n"] == 3:
            deps.brain.quota_exhausted = True
            return {"outcome": "error", "answer": "quota"}
        return {"outcome": "refused", "reason": "no", "resolved": []}

    monkeypatch.setattr(ka, "ask", fake_ask)
    monkeypatch.setattr(ka, "live_deps", lambda driver, scope, brain: ka.Deps(brain, None, None))
    out = tmp_path / "eval.json"
    run = lambda: ks.run_eval(None, None, GOLD, tmp_path / ".env", "groq", ["H1", "H2", "H3", "H4"],
                              False, 0, out, {"model": "groq"}, log=lambda *_: None)
    first = run()
    assert not first["complete"] and [r["qid"] for r in first["rows"]] == ["H1", "H2"]
    assert json.loads(out.read_text())["rows"][1]["qid"] == "H2"  # saved before the stop
    second = run()
    assert second["complete"] and [r["qid"] for r in second["rows"]] == ["H1", "H2", "H3", "H4"]
    assert second["summary"]["refusals_correct"] == "4/4"


def test_a_question_that_keeps_failing_stops_the_run_unscored(tmp_path, monkeypatch):
    from crisisgraph_events import kg_ask as ka

    monkeypatch.setattr(ka, "ask", lambda question, deps: {"outcome": "error", "answer": "ConnectError"})
    monkeypatch.setattr(ka, "live_deps", lambda driver, scope, brain: ka.Deps(brain, None, None))
    monkeypatch.setattr("time.sleep", lambda s: None)
    out = tmp_path / "eval.json"
    doc = ks.run_eval(None, None, GOLD, tmp_path / ".env", "groq", ["H1"], False, 0, out, {}, log=lambda *_: None)
    assert not doc["complete"] and doc["rows"] == []
