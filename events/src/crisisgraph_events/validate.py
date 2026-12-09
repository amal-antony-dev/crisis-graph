"""Stage 2 checks over the whole record: schema, integrity, hashes, grounding, review gate."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from .grounding import Grounding, ground
from .models import Claim, Source, SourceKind, Status
from .text import NormText, normalise


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    grounding: dict[str, Grounding] = field(default_factory=dict)
    counts: Counter = field(default_factory=Counter)

    @property
    def ok(self) -> bool:
        return not self.errors


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_jsonl(path: Path) -> list[tuple[int, dict]]:
    rows = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            rows.append((n, json.loads(line)))
    return rows


def load_sources(path: Path, report: Report) -> dict[str, Source]:
    sources: dict[str, Source] = {}
    for n, row in read_jsonl(path):
        try:
            s = Source.model_validate(row)
        except ValidationError as e:
            report.errors.append(f"{path.name}:{n}: {e.errors()[0]['msg']}")
            continue
        if s.source_id in sources:
            report.errors.append(f"{path.name}:{n}: duplicate source_id {s.source_id}")
        sources[s.source_id] = s
    return sources


def load_claims(path: Path, report: Report) -> dict[str, Claim]:
    claims: dict[str, Claim] = {}
    for n, row in read_jsonl(path):
        try:
            c = Claim.model_validate(row)
        except ValidationError as e:
            err = e.errors()[0]
            where = ".".join(str(x) for x in err["loc"])
            report.errors.append(f"{path.name}:{n} ({row.get('claim_id')}): {where}: {err['msg']}")
            continue
        if c.claim_id in claims:
            report.errors.append(f"{path.name}:{n}: duplicate claim_id {c.claim_id}")
        claims[c.claim_id] = c
    return claims


def check_sources(sources: dict[str, Source], root: Path, report: Report) -> dict[str, NormText]:
    """Hashes must match; returns the normalised text of every acquired source."""
    texts: dict[str, NormText] = {}
    for s in sources.values():
        for rel, expected, label in (
            (s.file_path, s.sha256, "file"),
            (s.text_path, s.text_sha256, "text"),
        ):
            if rel is None:
                continue
            p = root / rel
            if not p.exists():
                report.errors.append(f"source {s.source_id}: {label} missing: {rel}")
                continue
            if expected is None:
                report.errors.append(f"source {s.source_id}: no recorded hash for {label}")
            elif sha256_file(p) != expected:
                report.errors.append(f"source {s.source_id}: {label} changed since registered")
        if s.text_path and (root / s.text_path).exists():
            texts[s.source_id] = normalise((root / s.text_path).read_text(encoding="utf-8"))
    return texts


def validate(sources_path: Path, claims_path: Path, root: Path) -> Report:
    report = Report()
    sources = load_sources(sources_path, report)
    claims = load_claims(claims_path, report)
    texts = check_sources(sources, root, report)

    for c in claims.values():
        report.counts[c.status.value] += 1
        src = sources.get(c.source_id) if c.source_id else None
        if c.source_id and src is None:
            report.errors.append(f"{c.claim_id}: unknown source {c.source_id}")
        for other in c.conflicts_with:
            o = claims.get(other)
            if o is None:
                report.errors.append(f"{c.claim_id}: conflicts_with unknown {other}")
            elif c.claim_id not in o.conflicts_with:
                report.errors.append(f"{c.claim_id}: conflict with {other} is not mutual")
        if c.supersedes and c.supersedes not in claims:
            report.errors.append(f"{c.claim_id}: supersedes unknown {c.supersedes}")

        if src is None or c.quote is None:
            if c.status is Status.LEAD:
                report.counts["lead: needs source text and quote"] += 1
            continue
        if src.source_id not in texts:
            if c.status is not Status.LEAD:
                report.errors.append(f"{c.claim_id}: {c.status} but its source has no text")
            else:
                report.counts["lead: source not acquired"] += 1
            continue

        g = ground(c, texts[src.source_id])
        report.grounding[c.claim_id] = g
        if c.status is Status.VERIFIED:
            if src.kind is SourceKind.LLM_RESEARCH:
                report.errors.append(f"{c.claim_id}: verified against an LLM report")
            if not g.found:
                report.errors.append(f"{c.claim_id}: verified but {'; '.join(g.problems)}")
        elif c.status is Status.LEAD:
            if g.found and src.kind is not SourceKind.LLM_RESEARCH:
                report.counts["lead: grounded, ready for review"] += 1
                if c.scope is None:
                    report.warnings.append(f"{c.claim_id}: grounded but has no scope")
            elif not g.found:
                report.warnings.append(f"{c.claim_id}: {'; '.join(g.problems)}")
                report.counts["lead: quote fails"] += 1
    return report
