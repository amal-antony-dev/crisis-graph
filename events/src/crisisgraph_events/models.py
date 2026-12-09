"""Typed records for the source registry and claims.

A source is a document we hold (or only know the address of). A claim is one checkable
statement taken from one source, with a verbatim quote that code finds in the source text.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
CLAIM_ID = re.compile(r"^C\d{4}-\d{4}$")
PLACE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Units are normalised at extraction time; anything else is a schema error.
KNOWN_UNITS = {
    "m3/s",  # discharge (cumec)
    "MCM",  # million cubic metres
    "m",  # level or depth
    "mm",  # rainfall
    "km2",
    "km",
    "days",
    "hours",
    "people",
    "families",
    "count",
    "percent",
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceKind(StrEnum):
    OFFICIAL = "official"
    RESEARCH = "research"
    NEWS = "news"
    SECONDARY = "secondary"
    # A model-written report. It can produce leads, never verify a claim.
    LLM_RESEARCH = "llm_research"


class Source(Strict):
    source_id: str
    title: str
    publisher: str
    date_published: str | None = None  # YYYY, YYYY-MM or YYYY-MM-DD
    url: str | None = None
    accessed: str | None = None
    kind: SourceKind
    # Paths relative to the repository root. Both null: registered, not acquired.
    file_path: str | None = None
    text_path: str | None = None
    sha256: str | None = None
    text_sha256: str | None = None
    licence_note: str = "Not redistributed; quotes and summaries only."
    notes: str = ""

    @field_validator("source_id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not SOURCE_ID.match(v):
            raise ValueError(f"bad source_id {v!r}")
        return v

    @property
    def acquired(self) -> bool:
        return self.text_path is not None


class MeasureKind(StrEnum):
    OBSERVED = "observed"  # measured by an instrument or a count
    MODELLED = "modelled"  # output of a model or simulation
    ESTIMATED = "estimated"  # an approximation by the author
    REPORTED = "reported"  # stated by someone the source quotes


class Measure(Strict):
    quantity: str
    value: float
    unit: str
    kind: MeasureKind

    @field_validator("unit")
    @classmethod
    def _unit(cls, v: str) -> str:
        if v not in KNOWN_UNITS:
            raise ValueError(f"unknown unit {v!r}; known: {sorted(KNOWN_UNITS)}")
        return v


class Precision(StrEnum):
    MINUTE = "minute"
    HOUR = "hour"
    DAY = "day"
    RANGE = "range"
    MONTH = "month"


class TimeSpan(Strict):
    start: datetime
    end: datetime | None = None
    precision: Precision

    @field_validator("start", "end")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("times need an explicit offset (IST is +05:30)")
        return v

    @model_validator(mode="after")
    def _order(self) -> TimeSpan:
        if self.end is not None and self.end < self.start:
            raise ValueError("end before start")
        return self


class Status(StrEnum):
    LEAD = "lead"
    VERIFIED = "verified"
    REJECTED = "rejected"


class Scope(StrEnum):
    """How far a claim is from the pilot area. The scenario compiler uses only the first two."""

    ALUVA = "aluva"  # inside the 10 km pilot boundary
    PERIYAR = "periyar"  # the river system upstream that drives the flood in Aluva
    KERALA = "kerala"  # statewide or other districts: context for the assistant only


SCENARIO_SCOPES = frozenset({Scope.ALUVA, Scope.PERIYAR})


class ReviewMode(StrEnum):
    # Scenario parameters may only derive from claims reviewed one by one (owner, 2026-11-30).
    INDIVIDUAL = "individual"
    BATCH = "batch"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Claim(Strict):
    claim_id: str
    event_id: str
    statement: str
    measure: Measure | None = None
    time: TimeSpan | None = None
    places: list[str] = Field(default_factory=list)
    # Null only on a lead not yet scoped; required once verified.
    scope: Scope | None = None
    # Null only for a lead whose source has not been identified yet.
    source_id: str | None
    locator: str | None = None
    # Verbatim from the source text. Fragments of one passage are joined with " … ".
    quote: str | None = None
    confidence: Confidence
    status: Status
    conflicts_with: list[str] = Field(default_factory=list)
    supersedes: str | None = None
    derived_from_fact: str | None = None
    derived_from_lead: str | None = None
    reviewed_by: str | None = None
    review: ReviewMode | None = None
    notes: str = ""

    @field_validator("claim_id")
    @classmethod
    def _cid(cls, v: str) -> str:
        if not CLAIM_ID.match(v):
            raise ValueError(f"bad claim_id {v!r}")
        return v

    @field_validator("places")
    @classmethod
    def _places(cls, v: list[str]) -> list[str]:
        for p in v:
            if not PLACE_ID.match(p):
                raise ValueError(f"bad place id {p!r}")
        return v

    @model_validator(mode="after")
    def _shape(self) -> Claim:
        if self.status is not Status.LEAD and self.source_id is None:
            raise ValueError("only a lead may lack a source")
        if self.status is Status.VERIFIED and not (
            self.quote and self.reviewed_by and self.review and self.scope
        ):
            raise ValueError(
                "a verified claim needs a quote, a reviewer, a review mode and a scope"
            )
        if self.claim_id in self.conflicts_with:
            raise ValueError("a claim cannot conflict with itself")
        return self
