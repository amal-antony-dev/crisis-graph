"""Grounding: is the quote really in the source, and is the number really in the quote?

The check is deliberately literal. A quote that is close but not found is a failure to
fix by hand, never something to accept with a similarity score.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import Claim
from .text import NormText, norm, numbers_in

PART_SEPARATOR = re.compile(r"\s*(?:…|\.\.\.)\s*")
# Fragments of one quote must sit within this many normalised characters of each other,
# so a table cell split by layout still counts while unrelated passages do not.
MAX_GAP = 300
_LETTER_HYPHEN = re.compile(r"(?<=[a-z])-(?=[a-z])")


@dataclass
class Grounding:
    found: bool
    pages: list[int] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def quote_parts(quote: str) -> list[str]:
    return [p for p in PART_SEPARATOR.split(quote) if p.strip()]


def _find_parts(text: str, parts: list[str]) -> list[int] | None:
    """Start offsets of each part, in order, each within MAX_GAP of the previous one."""
    first = parts[0]
    start = text.find(first)
    while start != -1:
        offsets = [start]
        pos = start + len(first)
        for part in parts[1:]:
            nxt = text.find(part, pos)
            if nxt == -1 or nxt - pos > MAX_GAP:
                break
            offsets.append(nxt)
            pos = nxt + len(part)
        else:
            return offsets
        start = text.find(first, start + 1)
    return None


def locate(quote: str, source: NormText) -> list[int] | None:
    parts = [norm(p) for p in quote_parts(quote)]
    if not parts:
        return None
    hit = _find_parts(source.text, parts)
    if hit is None:
        # The source may have lost a hyphen at a line break ("flood-\naffected").
        dehyphenated = [_LETTER_HYPHEN.sub("", p) for p in parts]
        if dehyphenated != parts:
            hit = _find_parts(source.text, dehyphenated)
    return hit


def ground(claim: Claim, source: NormText) -> Grounding:
    if not claim.quote:
        return Grounding(found=False, problems=["no quote"])
    offsets = locate(claim.quote, source)
    if offsets is None:
        return Grounding(found=False, problems=["quote not found in source text"])
    result = Grounding(found=True, pages=sorted({source.page_at(o) for o in offsets}))
    if claim.measure is not None:
        value = claim.measure.value
        if not any(abs(n - value) < 1e-9 for n in numbers_in(claim.quote)):
            result.found = False
            result.problems.append(f"value {value:g} not in quote")
    return result
