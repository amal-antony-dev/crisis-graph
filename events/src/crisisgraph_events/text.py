"""Text normalisation shared by source texts and quotes.

Both sides go through the same function, so a quote matches when it differs from the
extracted text only in layout: line breaks, runs of spaces, hyphenation at line ends,
typographic quotes, case, and thousands separators.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_TYPOGRAPHIC = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
_HYPHEN_BREAK = re.compile(r"(?<=[a-z])-\n\s*(?=[a-z])", re.IGNORECASE)
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class NormText:
    text: str
    # page_of[i] is the 1-based PDF page (form-feed count + 1) of normalised char i.
    page_of: list[int]

    def page_at(self, index: int) -> int:
        return self.page_of[index] if self.page_of else 1


def normalise(raw: str) -> NormText:
    """Normalise text and keep, for each output character, the page it came from."""
    raw = unicodedata.normalize("NFKC", raw).translate(_TYPOGRAPHIC)
    # Mark pages before whitespace collapsing removes the form feeds.
    pages: list[int] = []
    page = 1
    for ch in raw:
        pages.append(page)
        if ch == "\f":
            page += 1

    # Apply the rewrites while carrying page numbers along, one character at a time.
    keep = [True] * len(raw)
    for m in _HYPHEN_BREAK.finditer(raw):
        for i in range(m.start(), m.end()):
            keep[i] = False
    for m in _THOUSANDS.finditer(raw):
        keep[m.start()] = False

    out: list[str] = []
    out_pages: list[int] = []
    prev_space = True  # drops leading whitespace
    for ch, pg, k in zip(raw, pages, keep, strict=True):
        if not k:
            continue
        if ch.isspace():
            if prev_space:
                continue
            prev_space = True
            out.append(" ")
            out_pages.append(pg)
            continue
        prev_space = False
        for low in ch.lower():  # lower() may expand one character into several
            out.append(low)
            out_pages.append(pg)
    if out and out[-1] == " ":
        out.pop()
        out_pages.pop()
    return NormText("".join(out), out_pages)


def norm(s: str) -> str:
    return normalise(s).text


_NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?")


def numbers_in(s: str) -> list[float]:
    """Numbers in a quote, after normalisation (so '8,800' is 8800)."""
    return [float(n) for n in _NUMBER.findall(norm(s))]
