"""The machine-readable evaluation set matches the frozen question document."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from crisisgraph_events import kg_eval as ev
from crisisgraph_events import kg_queries as q

FROZEN = Path(__file__).resolve().parents[2] / "docs/internal/knowledge-graph-questions-2026-12-14.md"


def test_set_shape():
    ids = [x.qid for x in ev.QUESTIONS]
    assert len(ids) == 32 and len(set(ids)) == 32
    assert "A8" not in ids
    for x in ev.QUESTIONS:
        assert (x.refuse is None) == bool(x.calls), x.qid
        assert (x.gold is None) == (x.refuse is not None), x.qid
        for alternative in x.calls:
            for name, _ in alternative:
                assert name in q.TEMPLATES, (x.qid, name)
    assert sum(x.refuse is not None for x in ev.QUESTIONS) == 5


@pytest.mark.skipif(not FROZEN.exists(), reason="the frozen question document is git-ignored")
def test_matches_the_frozen_document():
    rows = dict(re.findall(r"^\| ([A-H]\d) \| ([^|]+?) \|", FROZEN.read_text(encoding="utf-8"), re.MULTILINE))
    assert set(rows) == {x.qid for x in ev.QUESTIONS}
    for x in ev.QUESTIONS:
        # Up to the incident-ID placeholder, the text is the frozen wording.
        frozen = re.split(r"`?<id>`?", rows[x.qid])[0].strip()
        assert x.text.startswith(frozen), (x.qid, frozen, x.text)
