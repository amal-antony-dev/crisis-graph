import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from crisisgraph_events.grounding import ground
from crisisgraph_events.models import Claim
from crisisgraph_events.text import normalise, numbers_in
from crisisgraph_events.validate import sha256_file, validate

SOURCE = (
    "Chapter 1\n"
    "The maximum discharge at the gauge was about 8,800 cumec on 16th August\n"
    "2018 at 14:00 hours. Water levels were re-\n   corded hourly.\n"
    + "Unrelated narrative text. "
    * 20
    + "\f"
    "Page two. Table 1\n"
    "16-08-2018            234.53        793.93       29.54\n"
    "                                  Both roads were       \n"
    "  Transport    the town area.     inundated and closed.\n"
)


def claim(**kw) -> Claim:
    base = {
        "claim_id": "C2018-0001",
        "event_id": "test",
        "statement": "s",
        "source_id": "src",
        "confidence": "high",
        "status": "lead",
    }
    base.update(kw)
    return Claim.model_validate(base)


def test_layout_differences_are_ignored():
    q = "maximum discharge at the gauge was about 8800 cumec on 16th August 2018"
    g = ground(claim(quote=q), normalise(SOURCE))
    assert g.found and g.pages == [1]


def test_hyphen_at_line_break_is_joined():
    g = ground(claim(quote="Water levels were recorded hourly"), normalise(SOURCE))
    assert g.found


def test_table_row_and_page_number():
    g = ground(claim(quote="16-08-2018 234.53 793.93 29.54"), normalise(SOURCE))
    assert g.found and g.pages == [2]


def test_fragments_of_a_split_cell():
    q = "Both roads were … inundated and closed."
    assert ground(claim(quote=q), normalise(SOURCE)).found


def test_fragments_too_far_apart_fail():
    q = "maximum discharge … inundated and closed."
    assert not ground(claim(quote=q), normalise(SOURCE)).found


def test_paraphrase_is_not_accepted():
    q = "the peak discharge at the gauge was about 8800 cumec"
    g = ground(claim(quote=q), normalise(SOURCE))
    assert not g.found and "not found" in g.problems[0]


def test_value_must_be_in_the_quote():
    m = {"quantity": "river_discharge", "value": 8600, "unit": "m3/s", "kind": "observed"}
    g = ground(claim(quote="about 8,800 cumec", measure=m), normalise(SOURCE))
    assert not g.found and "8600" in g.problems[0]
    m["value"] = 8800
    assert ground(claim(quote="about 8,800 cumec", measure=m), normalise(SOURCE)).found


def test_numbers_keep_lists_apart():
    assert numbers_in("wards 1,2,3 and 6,500 cumecs, 46.10 MCM") == [1, 2, 3, 6500, 46.1]


def test_verified_needs_quote_and_reviewer():
    with pytest.raises(ValidationError):
        claim(status="verified", quote="x")
    with pytest.raises(ValidationError):
        claim(status="verified", reviewed_by="owner")


def test_unknown_unit_rejected():
    with pytest.raises(ValidationError):
        claim(measure={"quantity": "q", "value": 1, "unit": "cumec", "kind": "observed"})


def test_naive_time_rejected():
    with pytest.raises(ValidationError):
        claim(time={"start": "2018-08-16T15:00", "precision": "hour"})


def _record(tmp_path: Path, claims: list[dict], kind: str = "official") -> tuple[Path, Path]:
    (tmp_path / "doc.txt").write_text(SOURCE, encoding="utf-8")
    src = {
        "source_id": "src",
        "title": "t",
        "publisher": "p",
        "kind": kind,
        "text_path": "doc.txt",
        "text_sha256": sha256_file(tmp_path / "doc.txt"),
    }
    sp, cp = tmp_path / "sources.jsonl", tmp_path / "claims.jsonl"
    sp.write_text(json.dumps(src) + "\n")
    cp.write_text("".join(json.dumps(c) + "\n" for c in claims))
    return sp, cp


def _c(cid: str, **kw) -> dict:
    d = {"claim_id": cid, "event_id": "t", "statement": "s", "source_id": "src"}
    d["confidence"] = "high"
    d.update(kw)
    return d


def test_record_passes_and_counts_ready(tmp_path):
    sp, cp = _record(tmp_path, [_c("C2018-0001", status="lead", quote="Both roads were")])
    r = validate(sp, cp, tmp_path)
    assert r.ok and r.counts["lead: grounded, ready for review"] == 1


def test_verified_with_bad_quote_fails(tmp_path):
    bad = _c(
        "C2018-0001",
        status="verified",
        quote="not in the text",
        reviewed_by="owner",
        review="batch",
        scope="aluva",
    )
    sp, cp = _record(tmp_path, [bad])
    assert any("quote not found" in e for e in validate(sp, cp, tmp_path).errors)


def test_llm_report_cannot_verify(tmp_path):
    c = _c(
        "C2018-0001",
        status="verified",
        quote="Both roads were",
        reviewed_by="owner",
        review="batch",
        scope="aluva",
    )
    sp, cp = _record(tmp_path, [c], kind="llm_research")
    r = validate(sp, cp, tmp_path)
    assert any("LLM" in e for e in r.errors)


def test_conflicts_must_be_mutual(tmp_path):
    a = _c("C2018-0001", status="lead", conflicts_with=["C2018-0002"])
    b = _c("C2018-0002", status="lead")
    sp, cp = _record(tmp_path, [a, b])
    assert any("not mutual" in e for e in validate(sp, cp, tmp_path).errors)


def test_changed_source_is_detected(tmp_path):
    sp, cp = _record(tmp_path, [])
    (tmp_path / "doc.txt").write_text(SOURCE + "edit", encoding="utf-8")
    assert any("changed" in e for e in validate(sp, cp, tmp_path).errors)


def test_approve_refuses_ungrounded_and_writes_nothing(tmp_path):
    from crisisgraph_events.review import approve

    good = _c("C2018-0001", status="lead", quote="Both roads were")
    bad = _c("C2018-0002", status="lead", quote="not in the text")
    sp, cp = _record(tmp_path, [good, bad])
    before = cp.read_text()
    problems = approve(sp, cp, tmp_path, ["C2018-0001", "C2018-0002"], "owner", "batch")
    assert problems and cp.read_text() == before


def test_approve_records_reviewer_and_mode(tmp_path):
    from crisisgraph_events.review import approve

    lead = _c("C2018-0001", status="lead", quote="Both roads were", scope="aluva")
    sp, cp = _record(tmp_path, [lead])
    assert approve(sp, cp, tmp_path, ["C2018-0001"], "owner", "individual") == []
    row = json.loads(cp.read_text())
    assert (row["status"], row["reviewed_by"], row["review"]) == ("verified", "owner", "individual")
    assert validate(sp, cp, tmp_path).ok


def test_verified_needs_review_mode():
    with pytest.raises(ValidationError):
        claim(status="verified", quote="x", reviewed_by="owner")


def test_verified_needs_scope():
    with pytest.raises(ValidationError):
        claim(status="verified", quote="x", reviewed_by="owner", review="batch")
    ok = claim(status="verified", quote="x", reviewed_by="owner", review="batch", scope="kerala")
    assert ok.scope == "kerala"


def test_unknown_scope_rejected():
    with pytest.raises(ValidationError):
        claim(scope="ernakulam")


def test_grounded_lead_without_scope_warns(tmp_path):
    sp, cp = _record(tmp_path, [_c("C2018-0001", status="lead", quote="Both roads were")])
    r = validate(sp, cp, tmp_path)
    assert r.ok and any("no scope" in w for w in r.warnings)


def test_sheet_groups_by_scope(tmp_path):
    from crisisgraph_events.review import sheet

    a = _c("C2018-0001", status="lead", quote="Both roads were", scope="kerala")
    b = _c("C2018-0002", status="lead", quote="inundated and closed.", scope="aluva")
    sp, cp = _record(tmp_path, [a, b])
    text = sheet(sp, cp, tmp_path)
    assert text.index("# Aluva") < text.index("C2018-0002") < text.index("# Kerala")
    assert text.index("# Kerala") < text.index("## C2018-0001")


def test_approve_refuses_unscoped(tmp_path):
    from crisisgraph_events.review import approve

    sp, cp = _record(tmp_path, [_c("C2018-0001", status="lead", quote="Both roads were")])
    problems = approve(sp, cp, tmp_path, ["C2018-0001"], "owner", "batch")
    assert problems and "no scope" in problems[0]
