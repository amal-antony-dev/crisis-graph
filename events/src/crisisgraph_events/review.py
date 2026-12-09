"""The review gate: a review sheet for people, and approval that only accepts grounded claims."""

from __future__ import annotations

import json
from pathlib import Path

from .models import Claim, ReviewMode, Scope, Source, SourceKind, Status
from .validate import Report, load_claims, load_sources, validate


def write_claims(path: Path, claims: list[Claim]) -> None:
    rows = (c.model_dump(mode="json", exclude_none=True) for c in claims)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")


def approve(
    sources_path: Path,
    claims_path: Path,
    root: Path,
    ids: list[str],
    reviewer: str,
    mode: ReviewMode,
) -> list[str]:
    """Mark claims verified. Returns problems; writes nothing unless every id is approvable."""
    report = validate(sources_path, claims_path, root)
    if report.errors:
        return ["record has errors; fix them first", *report.errors]
    scratch = Report()
    sources = load_sources(sources_path, scratch)
    claims = load_claims(claims_path, scratch)
    problems = []
    for cid in ids:
        c = claims.get(cid)
        if c is None:
            problems.append(f"{cid}: no such claim")
            continue
        g = report.grounding.get(cid)
        if g is None or not g.found:
            problems.append(f"{cid}: not grounded in its source text")
        elif sources[c.source_id].kind is SourceKind.LLM_RESEARCH:
            problems.append(f"{cid}: source is an LLM report")
        elif c.status is Status.REJECTED:
            problems.append(f"{cid}: rejected")
        elif c.scope is None:
            problems.append(f"{cid}: no scope (aluva, periyar or kerala)")
    if problems:
        return problems
    for cid in ids:
        update = {"status": Status.VERIFIED, "reviewed_by": reviewer, "review": mode}
        # Re-validate rather than model_copy, which would skip the model's checks.
        claims[cid] = Claim.model_validate({**claims[cid].model_dump(), **update})
    write_claims(claims_path, list(claims.values()))
    return []


def sheet(sources_path: Path, claims_path: Path, root: Path) -> str:
    """Markdown sheet of every grounded lead, for a person to read against the sources."""
    report = validate(sources_path, claims_path, root)
    scratch = Report()
    sources = load_sources(sources_path, scratch)
    claims = load_claims(claims_path, scratch)
    lines = [
        "# Claims ready for review",
        "",
        "Each quote below was found in the source text by code. Check that the statement says",
        "what the quote says, and that the measure kind is right. Approve with",
        "`crisisgraph-events approve --ids ... --mode batch|individual`.",
        "",
    ]
    headings = {
        Scope.ALUVA: "Aluva (inside the pilot boundary)",
        Scope.PERIYAR: "Periyar upstream (drives the flood in Aluva)",
        Scope.KERALA: "Kerala-wide or other districts (assistant context, not the scenario)",
        None: "No scope yet",
    }
    ready = [
        c
        for c in claims.values()
        if c.status is Status.LEAD
        and (g := report.grounding.get(c.claim_id)) is not None
        and g.found
    ]
    for scope, heading in headings.items():
        group = [c for c in ready if c.scope == scope]
        if not group:
            continue
        ids = ",".join(c.claim_id for c in group)
        lines += [f"# {heading}: {len(group)} claims", "", f"IDs: `{ids}`", ""]
        for c in group:
            lines += _entry(c, sources[c.source_id], report.grounding[c.claim_id].pages)
    return "\n".join(lines)


def _entry(c: Claim, src: Source, pages: list[int]) -> list[str]:
    page_list = ", ".join(map(str, pages))
    lines = [
        f"## {c.claim_id}: {c.statement}",
        "",
        f"- **Source:** {src.publisher}, {src.title} ({c.locator}; PDF page {page_list})",
    ]
    if c.measure:
        mm = c.measure
        lines.append(f"- **Measure:** {mm.quantity} = {mm.value:g} {mm.unit} ({mm.kind})")
    if c.time:
        end = f" to {c.time.end.isoformat()}" if c.time.end else ""
        lines.append(f"- **Time:** {c.time.start.isoformat()}{end} ({c.time.precision})")
    if c.places:
        lines.append(f"- **Places:** {', '.join(c.places)}")
    if c.conflicts_with:
        lines.append(f"- **Conflicts with:** {', '.join(c.conflicts_with)}")
    lines.append(f'- **Quote:** "{c.quote}"')
    if c.notes:
        lines.append(f"- **Notes:** {c.notes}")
    lines.append("")
    return lines
