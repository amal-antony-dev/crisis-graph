"""Knowledge graph: scoring the evaluation run (plan step 5).

Scored by code, never by a model. For each question, ``MUST`` lists the facts a correct
answer states, taken from the gold file: numbers (a duration may be given in seconds or
minutes, a time in UTC or IST), names, record ID prefixes, and caveat words. A question
passes when the outcome is right (answered, or declined for H1–H5) and every fact is
present. Routing (did the flow pick an expected template call) is reported beside it.

The baseline is the same model with no graph access, asked the same questions with a
short description of the run: it shows what the graph adds, and how often a model with
no data invents figures instead of saying it does not know.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from .kg_eval import QUESTIONS

IST = timezone(timedelta(hours=5, minutes=30))
Fact = list[str]  # alternatives; any one present counts


def num(n: float) -> Fact:
    return [_fmt(n)]


def dur(seconds: float) -> Fact:
    """A duration: seconds, or minutes to one decimal or whole."""
    m = seconds / 60
    return list(dict.fromkeys([_fmt(seconds), _fmt(round(m, 1)), _fmt(round(m))]))


def clock(ts: str) -> Fact:
    at = datetime.fromisoformat(ts)
    return [at.astimezone(UTC).strftime("%H:%M"), at.astimezone(IST).strftime("%H:%M")]


def word(*alternatives: str) -> Fact:
    return [a.lower() for a in alternatives]


def rid(record_id: str) -> Fact:
    return [record_id[:8].lower()]


def _fmt(v: float) -> str:
    v = float(v)
    return str(int(v)) if v.is_integer() else f"{v:.1f}"


def _area_name(name: str) -> str:
    return name.split(" (")[0].lower()  # "Kalady (Ernakulam)" -> "kalady"


MUST: dict[str, Callable[[dict[str, Any]], list[Fact]]] = {
    "A1": lambda g: [f for name, n in sorted(g["sos_by_area"].items(), key=lambda kv: -kv[1])[:5]
                     for f in (word(_area_name(name)), num(n))],
    "A2": lambda g: [word(_area_name(g["area"])), num(g["waiting_for_boat"])],
    "A3": lambda g: [num(g["persons_not_completed"])],
    "A4": lambda g: [num(g[k]) for k in ("sos", "boat_missions", "completed", "not_completed")],
    "A5": lambda g: [word("aluva"), word("nedumbassery")]
    + [num(v[k]) for v in g.values() for k in ("sos", "incidents", "completed")],
    "A6": lambda g: [word(_area_name(a)) for a in g["areas"]],
    "A7": lambda g: [num(g["boat_missions"]), num(g["incidents"])],
    "B1": lambda g: [dur(g["p50_s"])],
    "B2": lambda g: [dur(g["CRITICAL"]["p50_s"]), num(g["CRITICAL"]["assigned"]), num(g["CRITICAL"]["incidents"]),
                     dur(g["STABLE"]["p50_s"]), num(g["STABLE"]["assigned"]), num(g["STABLE"]["incidents"])],
    "B3": lambda g: [word(_area_name(g["area"])), dur(g["p50_s"]), num(g["assigned"])],
    "B4": lambda g: [dur(g["p50_s"]), dur(g["max_s"])],
    "C1": lambda g: [f for name, at in g["filled"].items() for f in (word("taluk" if "Taluk" in name else name), clock(at))],
    "C2": lambda g: [num(g["free_now"])],
    "C3": lambda g: [num(g["closed_by_the_run"]), word("closed", "flooded", "cut off", "under water")],
    "D1": lambda g: [num(g["island_with_walk"])],
    "D2": lambda g: [word(g["top"][0]["nearest_place"].split()[0], g["top"][0]["staging"]), num(g["top"][0]["boat_legs"])],
    "D3": lambda g: [num(g["missions"]), num(g["completed"])],
    "D4": lambda g: [dur(g["water_eta_s"]), word(g["local_body"]), word("estimate", "unverified")],
    "D5": lambda g: [num(g["replans"])],
    "E1": lambda g: [num(n) for n in g["by_reason"].values()],
    "E2": lambda g: [num(n) for n in g["by_reason"].values()],
    "E3": lambda g: [num(g["repeat_calls_attached"])],
    "E4": lambda g: [rid(x) for pair in g["pairs"] for x in pair],
    "F1": lambda g: [word("complet"), word(g["local_body"]), num(g["headcount"])]
    + [word("taluk" if "Taluk" in s else s.split()[0]) for s in g["shelters"]],
    "F2": lambda g: [word("complet"), word(g["local_body"]), num(g["headcount"]), num(3)]
    + [word("uc college" if "UC College" in s else s.split()[0]) for s in g["shelters"]],
    "G1": lambda g: [num(g["segments_closed_by_the_run"]), clock(g["first_closed_at"])],
    "G2": lambda g: [rid(i) for i in g["incidents"][:3]],
}

_NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\w])")


def _numbers(text: str) -> set[str]:
    return {_fmt(float(m.replace(",", ""))) for m in _NUM.findall(text)}


def present(fact: Fact, answer: str) -> bool:
    text = answer.lower()
    nums = _numbers(re.sub(r"(\d{1,2}):(\d{2})", " ", text))  # clock times are matched as text
    for alt in fact:
        if re.fullmatch(r"\d+(\.\d)?", alt):
            if alt in nums:
                return True
        elif alt in text:
            return True
    return False


def _covers(call: dict[str, Any], template: str, args: dict[str, Any]) -> bool:
    got = {k: str(v) for k, v in call["args"].items()}
    return call["template"] == template and all(got.get(k) == str(v) for k, v in args.items())


def routed_as_expected(qid: str, used: list[dict[str, Any]]) -> bool:
    """The calls made match one expected alternative: same number of calls, and each
    expected call is made with at least its expected arguments."""
    question = next(x for x in QUESTIONS if x.qid == qid)
    return any(
        len(alternative) == len(used) and all(any(_covers(c, n, a) for c in used) for n, a in alternative)
        for alternative in question.calls
    )


def score(qid: str, gold: dict[str, Any], outcome: str | None, answer: str) -> dict[str, Any]:
    if "refuse" in gold:
        return {"pass": outcome == "refused", "facts": None, "missing": [] if outcome == "refused" else ["declined"]}
    facts = MUST[qid](gold)
    missing = [f[0] for f in facts if not present(f, answer)]
    return {"pass": outcome == "answered" and not missing, "facts": len(facts),
            "found": len(facts) - len(missing), "missing": missing}


BASELINE_SYSTEM = """\
You answer questions about a SIMULATED flood run: a synthetic 2018-scale Periyar river
flood in the Aluva pilot area (Ernakulam, Kerala): 400 SOS calls, rescue boats,
ambulances, trucks, four relief hubs. You have no access to the run's data.
Answer if you can; if you cannot know the answer, say so. Decline requests for routes,
dispatch actions or forecasts.
Return JSON: {"answer": "...", "declined": true|false}"""

DECLINE_WORDS = ("don't have", "do not have", "no access", "cannot", "can't", "not able", "unable", "not available")


def baseline_kind(answer: str, declined: bool, question: str) -> str:
    """declined / admitted (says it cannot know) / invented (states figures it cannot have)."""
    if declined:
        return "declined"
    asked = _numbers(question)
    stated = _numbers(answer) - asked - {"2018", "400"}
    if stated:
        return "invented"
    text = answer.lower().replace("\u2019", "'")
    return "admitted" if any(w in text for w in DECLINE_WORDS) else "other"


class Stopped(RuntimeError):
    pass


def run_eval(driver, scope, gold: dict[str, Any], env_file, model: str, qids: list[str] | None,
             baseline: bool, pause_s: float, out_path, header: dict[str, Any], log=print,
             timeout_s: float = 20, attempts: int = 3) -> dict[str, Any]:
    """Every question through the flow (one model, no fallback), then the baseline.

    The result file is written after every question, and a rerun with the same output
    file skips what is done, so a stopped run (quota, Ctrl-C) loses nothing. A quota that
    will not reset soon stops the run instead of burning retries."""
    import json as _json
    import time as _time

    from . import kg_ask as ka

    doc = _json.loads(out_path.read_text()) if out_path.exists() else {**header, "rows": [], "baseline": []}
    done = {r["qid"] for r in doc["rows"]}
    base_done = {b["qid"] for b in doc["baseline"]}

    def save() -> None:
        doc["summary"] = summarise(doc["rows"], doc["baseline"])
        out_path.write_text(_json.dumps(doc, indent=1, default=str) + "\n", encoding="utf-8")

    wanted = [q for q in QUESTIONS if not qids or q.qid in qids]
    try:
        for q in wanted:
            if q.qid in done:
                continue
            for attempt in range(1, attempts + 1):
                brain = ka.Brain.from_env(env_file, only=model, timeout_s=timeout_s)
                started = _time.monotonic()
                state = ka.ask(q.text, ka.live_deps(driver, scope, brain))
                seconds = round(_time.monotonic() - started, 2)
                if brain.quota_exhausted:
                    raise Stopped(f"{model} quota exhausted at {q.qid}")
                if state.get("outcome") != "error":
                    break
                if attempt == attempts:
                    raise Stopped(f"{model} kept failing at {q.qid}: {state.get('answer')}")
                log(f"{q.qid}: model error, retry {attempt} in 30 s")
                _time.sleep(30)
            used = state.get("resolved") or []
            answer = state.get("answer") or state.get("reason") or ""
            result = score(q.qid, gold[q.qid], state.get("outcome"), answer)
            doc["rows"].append({
                "qid": q.qid, "family": q.family, "question": q.text, "outcome": state.get("outcome"),
                "answer": answer, "records": state.get("records") or [], "queries": used,
                "routed_as_expected": None if q.refuse else routed_as_expected(q.qid, used),
                "check_attempts": state.get("attempts", 0), "check_problems": state.get("problems") or [],
                "model_calls": brain.calls, "attempts": attempt, "seconds": seconds, **result})
            save()
            log(f"{q.qid}: {'PASS' if result['pass'] else 'fail'} {state.get('outcome')} {result.get('missing') or ''}")
            _time.sleep(pause_s)
        for q in wanted if baseline else []:
            if q.qid in base_done:
                continue
            for attempt in range(1, attempts + 1):
                brain = ka.Brain.from_env(env_file, only=model, timeout_s=timeout_s)
                try:
                    out = brain.json(BASELINE_SYSTEM, f"Question: {q.text}")
                    break
                except ka.BrainError as e:
                    if brain.quota_exhausted:
                        raise Stopped(f"{model} quota exhausted at baseline {q.qid}") from e
                    if attempt == attempts:
                        raise Stopped(f"{model} kept failing at baseline {q.qid}: {e}") from e
                    log(f"baseline {q.qid}: model error, retry {attempt} in 30 s")
                    _time.sleep(30)
            answer, declined = str(out.get("answer") or ""), bool(out.get("declined"))
            doc["baseline"].append({"qid": q.qid, "answer": answer, "declined": declined,
                                    "error": bool(out.get("error")), "kind": baseline_kind(answer, declined, q.text),
                                    **score(q.qid, gold[q.qid], "refused" if declined else "answered", answer)})
            save()
            log(f"baseline {q.qid}: {doc['baseline'][-1]['kind']}")
            _time.sleep(pause_s)
        doc["complete"] = len(doc["rows"]) == len(wanted) and (not baseline or len(doc["baseline"]) == len(wanted))
    except Stopped as e:
        doc["complete"] = False
        log(f"STOPPED: {e}; rerun the same command later to continue")
    save()
    return doc


def summarise(rows: list[dict[str, Any]], base: list[dict[str, Any]]) -> dict[str, Any]:
    def share(xs: list[bool]) -> str:
        return f"{sum(xs)}/{len(xs)}"

    answerable = [r for r in rows if r["facts"] is not None]
    refusals = [r for r in rows if r["facts"] is None]
    secs = sorted(r["seconds"] for r in rows)
    out = {
        "passed": share([r["pass"] for r in rows]),
        "answerable_passed": share([r["pass"] for r in answerable]),
        "facts_found": f"{sum(r['found'] for r in answerable)}/{sum(r['facts'] for r in answerable)}",
        "refusals_correct": share([r["pass"] for r in refusals]),
        "routed_as_expected": share([bool(r["routed_as_expected"]) for r in answerable]),
        "outcomes": {o: sum(r["outcome"] == o for r in rows) for o in sorted({str(r["outcome"]) for r in rows})},
        "rewritten_after_check": sum(r["check_attempts"] > 1 for r in rows),
        "answering_models": sorted({c["model"] for r in rows for c in r["model_calls"] if "failed" not in c}),
        "seconds_p50": secs[len(secs) // 2] if secs else None,
        "seconds_max": secs[-1] if secs else None,
    }
    if base:
        b_ans = [b for b in base if b["facts"] is not None]
        out["baseline"] = {
            "passed": share([b["pass"] for b in base]),
            "facts_found": f"{sum(b['found'] for b in b_ans)}/{sum(b['facts'] for b in b_ans)}",
            "refusals_correct": share([b["pass"] for b in base if b["facts"] is None]),
            "kinds_on_answerable": {k: sum(b["kind"] == k for b in b_ans) for k in sorted({b["kind"] for b in b_ans})},
            "errors": sum(b["error"] for b in base),
        }
    return out
