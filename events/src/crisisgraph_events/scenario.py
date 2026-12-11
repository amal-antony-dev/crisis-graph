"""Plan the synthetic 2018 flood run: hazard waves and SOS reports (plan steps A4 to A6).

Everything here is synthetic, built from the modelled extent (HAND, calibrated at 8 m) and
the gazetteer. Nothing is inserted into the database: the surge tool posts the reports to
the intake API and applies the hazards through T7, so the pipeline produces the run (ED-02).

The flood rises in three waves, as water levels on the HAND scale (an assumption, recorded
in the method doc):

    wave 1: 5 m  (the peak's deepest band: more than 3 m deep at 8 m; evening of 15 Aug)
    wave 2: 7 m  (16 Aug)
    wave 3: 8 m  (the calibrated peak; 17 Aug)

A segment closes in the first wave where water over it is deeper than `close_depth_m`
(level - its minimum HAND). A caller's situation follows the depth at their junction when
they call (level - the junction's HAND). The rendering of the words (English, Manglish,
Malayalam) and the simulated engine's ground truth is the Rust surge tool's job; this plan
says where, when, how deep, who and how many.
"""

from __future__ import annotations

import json
import math
import random
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Wave:
    wave: int
    level_m: float
    start_s: int
    share: float  # of the run's reports


DEFAULT_WAVES = (
    Wave(1, 5.0, 0, 0.40),
    Wave(2, 7.0, 600, 0.35),
    Wave(3, 8.0, 1200, 0.25),
)
WAVE_SECONDS = 600
REPORTS_START_AFTER_S = 90  # each wave's hazards land first (wave 1: 18,240 T7 in ~65 s)
SITUATIONS = ("critical", "urgent", "stable", "unknown")
LANGS = ("en", "manglish", "ml")


@dataclass(frozen=True)
class HazardPlan:
    segment_id: str
    wave: int
    at_s: int
    depth_at_wave_m: float
    peak_depth_m: float


@dataclass(frozen=True)
class SosPlan:
    seq: int
    at_ms: int
    wave: int
    junction_id: str
    lat: float
    lon: float
    device: str
    situation: str
    people: int
    lang: str
    near: str | None
    depth_m: float
    local_body: str | None
    neighbour: bool = False
    repeat: bool = False


@dataclass
class ScenarioPlan:
    hazards: list[HazardPlan] = field(default_factory=list)
    reports: list[SosPlan] = field(default_factory=list)


def closing_wave(min_hand: float | None, waves: tuple[Wave, ...], close_depth_m: float) -> Wave | None:
    if min_hand is None or math.isnan(min_hand):
        return None
    for w in waves:
        if w.level_m - min_hand > close_depth_m:
            return w
    return None


def situation_for(depth_m: float, rng: random.Random) -> str:
    """Situation from water depth at the caller's junction (an assumption, documented):
    >= 2 m: critical 40%, urgent 60%; 0.5 to 2 m: urgent 80%, critical 20%;
    below 0.5 m: stable 85%, urgent 15%. Then 10% of all calls are vague (unknown)."""
    if rng.random() < 0.10:
        return "unknown"
    r = rng.random()
    if depth_m >= 2.0:
        return "critical" if r < 0.40 else "urgent"
    if depth_m >= 0.5:
        return "urgent" if r < 0.80 else "critical"
    return "stable" if r < 0.85 else "urgent"


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(a))


def nearest_name(lat: float, lon: float, named: list[tuple[str, float, float]], within_m: float) -> str | None:
    best, best_d = None, within_m
    for name, plat, plon in named:
        d = _haversine_m(lat, lon, plat, plon)
        if d <= best_d:
            best, best_d = name, d
    return best


def plan(
    *,
    junction_hand: dict[str, float],
    junction_xy: dict[str, tuple[float, float]],
    junction_body: dict[str, str],
    routable: set[str],
    segment_min_hand: dict[str, float | None],
    named_places: list[tuple[str, float, float]],
    n_reports: int,
    seed: int,
    waves: tuple[Wave, ...] = DEFAULT_WAVES,
    close_depth_m: float = 0.3,
    neighbours: float = 0.10,
    repeats: float = 0.10,
    near_within_m: float = 1500.0,
) -> ScenarioPlan:
    rng = random.Random(seed)
    out = ScenarioPlan()

    for sid in sorted(segment_min_hand):
        mh = segment_min_hand[sid]
        w = closing_wave(mh, waves, close_depth_m)
        if w is not None:
            out.hazards.append(HazardPlan(sid, w.wave, w.start_s, round(w.level_m - mh, 2),
                                          round(waves[-1].level_m - mh, 2)))

    # Callers: junctions in the pilot, on the road graph, under water at that wave.
    candidates = sorted(j for j in routable if j in junction_body and j in junction_hand
                        and not math.isnan(junction_hand[j]))
    counts = [round(n_reports * w.share) for w in waves]
    counts[-1] = n_reports - sum(counts[:-1])
    seq = 0
    prev_level = 0.0
    for w, count in zip(waves, counts, strict=True):
        fresh = [j for j in candidates if prev_level <= junction_hand[j] < w.level_m]
        stranded = [j for j in candidates if junction_hand[j] < prev_level]
        span_ms = (WAVE_SECONDS - REPORTS_START_AFTER_S) * 1000
        gap = span_ms // max(count, 1)
        for i in range(count):
            at_ms = (w.start_s + REPORTS_START_AFTER_S) * 1000 + i * gap
            roll = rng.random()
            if out.reports and roll < repeats:
                e = out.reports[rng.randrange(len(out.reports))]
                j, device, nb, rp = e.junction_id, e.device, False, True
            elif out.reports and roll < repeats + neighbours:
                e = out.reports[rng.randrange(len(out.reports))]
                j, device, nb, rp = e.junction_id, f"dev-{seq}", True, False
            else:
                pool = stranded if (stranded and rng.random() < 0.25) else fresh
                j, device, nb, rp = pool[rng.randrange(len(pool))], f"dev-{seq}", False, False
            depth = max(w.level_m - junction_hand[j], 0.0)
            lat, lon = junction_xy[j]
            out.reports.append(SosPlan(
                seq=seq, at_ms=at_ms, wave=w.wave, junction_id=j, lat=lat, lon=lon,
                device=device, situation=situation_for(depth, rng), people=1 + rng.randrange(6),
                lang=LANGS[rng.randrange(3)], near=nearest_name(lat, lon, named_places, near_within_m),
                depth_m=round(depth, 2), local_body=junction_body.get(j), neighbour=nb, repeat=rp,
            ))
            seq += 1
        prev_level = w.level_m
    return out


def summary(p: ScenarioPlan) -> dict:
    return {
        "hazards_by_wave": dict(sorted(Counter(h.wave for h in p.hazards).items())),
        "reports_by_wave": dict(sorted(Counter(r.wave for r in p.reports).items())),
        "situations": dict(Counter(r.situation for r in p.reports).most_common()),
        "languages": dict(Counter(r.lang for r in p.reports).most_common()),
        "neighbours": sum(r.neighbour for r in p.reports),
        "repeats": sum(r.repeat for r in p.reports),
        "with_place_name": sum(r.near is not None for r in p.reports),
        "top_local_bodies": dict(Counter(r.local_body for r in p.reports).most_common(8)),
    }


def write(p: ScenarioPlan, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in (("hazard-plan.jsonl", p.hazards), ("sos-plan.jsonl", p.reports)):
        with (out_dir / name).open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
