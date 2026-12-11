# Event data: decision records

Numbered, dated decisions for the event data pipeline ([`event-data-engineering.md`](event-data-engineering.md)).
Each has the context, the options considered, the decision and its consequences. A
decision is never edited away: a later one supersedes it, and both stay.

| # | Date | Decision | Status |
|---|---|---|---|
| ED-01 | 2026-11-30 | The event pipeline, and all RAG, knowledge graph and agent work, is Python | Accepted |
| ED-02 | 2026-11-28 | Only 2018 is simulated, and the scenario is run through the pipeline, never inserted | Accepted |
| ED-03 | 2026-11-30 | Claims are reviewed in batches, except those that set a scenario parameter | Accepted |
| ED-04 | 2026-12-08 | Every claim has a scope: `aluva`, `periyar` or `kerala` | Accepted |
| ED-05 | 2026-11-30 | The 2018 record is published only with the canonical run | Accepted |
| ED-06 | 2026-12-10 | Place data comes from a dated Geofabrik extract, not Overpass | Accepted |
| ED-07 | 2026-11-29 | Place names match exactly after normalisation, never fuzzily | Accepted |
| ED-08 | 2026-12-10 | The scenario's area unit is the local body, not the Aluva ward | Accepted |
| ED-09 | 2026-12-10 | The NRSC map of 21 Aug is not the peak flood extent | Accepted; supersedes part of 2026-11-30 decision "digitise the NRSC map first" |
| ED-10 | 2026-12-10 | The peak extent is modelled from terrain (HAND), calibrated to the record | Accepted |
| ED-11 | 2026-12-10 | The DEM is FABDEM (bare earth), not Copernicus GLO-30 (surface) | Accepted (owner); licence CC BY-NC-SA 4.0 |
| ED-12 | 2026-12-10 | HAND drainage by Priority-Flood + epsilon conditioning and D8, seeded at the mapped rivers, not pysheds conditioning | Accepted; amended the same day (see below) |

---

## ED-01: Python for the event pipeline

**Context.** The dispatch system is Rust. The event pipeline is document processing,
geospatial work and, later, retrieval and an agent: work whose libraries (pydantic, shapely,
GDAL, LLM and graph clients) live in Python. The ML work is already Python, in `ml/`.

**Options.** (a) Rust, one language; (b) Python beside `ml/`.

**Decision.** (b), in `events/`. Rust stays the dispatch system.

**Consequences.** Two toolchains. The boundary between them is files (the scenario) and the
HTTP intake API, never shared code, so the Rust safety rules are untouched.

## ED-02: only 2018, run through the pipeline

**Context.** Real data rich enough to drive CrisisGraph does not exist publicly: there is no
per-street SOS log for any Kerala flood. Synthetic data shaped by real records is the honest
option.

**Decision.** Simulate only the August 2018 flood. Post the scenario's SOS reports and road
closures through the intake API on a scenario clock, so every operational record satisfies
the system's own invariants. Never write records into Neo4j directly. Records carry a
`scenario_id`.

**Consequences.** The run tests the pipeline as well as filling the graph. Another year needs
only a new scenario file.

## ED-03: review gate

**Context.** 57 grounded claims are waiting for review. Reviewing each one individually is
slow; batch review risks waving through a wrong number that then shapes the scenario.

**Decision.** Batch review by default. A claim that sets a scenario parameter must be
reviewed individually (`--mode individual`), and the compiler checks this.

**Consequences.** 22 claims (river flows, peak times, levels, Aluva ward findings) need
individual review; the other 35 can be approved together.

## ED-04: scope on every claim

**Context.** The CAG and CWC reports cover all of Kerala. A statewide figure presented as an
Aluva one would be a silent error, in the scenario or later in retrieval.

**Decision.** Every claim gets a scope: `aluva`, `periyar` or `kerala`. A claim cannot be
verified without one. The compiler uses only `aluva` and `periyar` claims. `kerala` claims
are context, and must be labelled statewide wherever they are shown.

**Consequences.** Of the 57 grounded claims, 12 are Aluva, 35 Periyar and 10 Kerala.

## ED-05: publish with the canonical run

**Decision.** The record (sources, claims, places, review sheets) stays in the git-ignored
`docs/internal/aluva-floods/` until the canonical scenario run, then goes public with its
findings. Method documents and code are tracked from the start.

**Consequences.** Source texts are never redistributed (copyright), only quotes and summaries.

## ED-06: Geofabrik extract for place data

**Context.** The road network was downloaded through Overpass in September. In December the
mirror the project used (`overpass.kumi.systems`) returned an error (its database was
missing), and `overpass-api.de` answered that this machine's IP is permanently banned.

**Options.** (a) Another public Overpass mirror; (b) a Geofabrik `.osm.pbf` extract, clipped
locally with GDAL.

**Decision.** (b). The ban's own message asks users to run their own instance or use another
service, and AGENTS.md already recommends Geofabrik beyond the first pilot download. An
extract is a dated file with a published checksum, so place data is reproducible.

**Consequences.** A 561 MB download (`southern-zone`, 2026-12-08, MD5 verified) and a GDAL
dependency. The road network still comes from the September Overpass download; moving it to
the same extract is a later option.

## ED-07: exact matching only

**Context.** Place names in sources and SOS messages vary in spelling (Alwaye, Aluva,
ആലുവ). Fuzzy matching would link more names, and would sometimes link a name to the wrong
place without saying so.

**Decision.** Match exactly on name or alias after normalisation. Spelling variants are
added as aliases or as transliteration rules, each with a source. A name that matches nothing
is unresolved, and one that matches several places is ambiguous: both are reported, never
guessed. This is the same rule as the triage location policy (F-1).

**Consequences.** Lower recall, by design: unmatched names show up as reports for a person to
fix. Normalisation must not damage non-Latin scripts (see the Malayalam defect in the
method document).

## ED-08: local bodies as the area unit

**Context.** NIUA gives flood impact by Aluva municipal ward. But Aluva municipality is only
6.1 km² of the 312.2 km² pilot, and its wards are not in OSM.

**Options.** (a) Aluva wards; (b) local bodies (municipalities and gram panchayats), which
OSM has as polygons with Wikidata IDs; (c) a regular grid.

**Decision.** (b). The 29 local bodies tile the pilot exactly; every junction gets one.
Aluva's wards are an optional finer layer inside the municipality, to digitise from NIUA's
ward map if its impact classes are to weight SOS inside the town.

**Consequences.** Areas have real names and match how relief was organised (by panchayat).
Within Aluva town, the scenario cannot reflect ward-level differences until the ward map is
digitised.

## ED-09: the NRSC map of 21 Aug is not the peak extent

**Context.** On 2026-11-30 the plan was to digitise the NRSC/ISRO map 2018/13 first, and use
Sentinel-1 only if a second date were needed. On inspection, the map is a 21 Aug 18:30
observation, 4 to 5 days after Aluva's peak. Around Aluva it shows only scattered flood
pixels, at about 150 m per pixel.

**Options.** (a) Digitise it anyway as the extent; (b) keep it as a recession-state
observation and find the peak extent elsewhere.

**Decision.** (b). The peak extent is to come from, in order: existing processed peak data
(the Dartmouth Flood Observatory, the Michigan Tech and University of Kerala map); our own
Sentinel-1 processing, if a pass on 15 to 18 Aug exists; otherwise a terrain model (height
above nearest drainage), calibrated to the record and labelled `modelled`.

**Consequences.** More work than digitising, but option (a) would have produced a scenario
in which Aluva barely flooded, contradicting the record (every Aluva ward but one flooded,
per NIUA).

## ED-10: model the peak extent from terrain, calibrated to the record

**Context.** ED-09 ranked three ways to get the peak extent. The first two failed:

- Sentinel-1 has no acquisition over Aluva between 10 and 20 Aug 2018 (ASF archive
  search);
- the Dartmouth Flood Observatory's event page returns 404;
- the Michigan Tech and University of Kerala map is an image of other regions, built
  from the same 21 Aug passes.

**Options.**

- (a) Use the 21 Aug extent and scale it up by hand: arbitrary.
- (b) Hydraulic modelling (HEC-RAS 2D, as in the IISc study the CWC cites): needs channel
  cross-sections and boundary flows we do not have, and weeks of work.
- (c) Height above nearest drainage (HAND) from a 30 m DEM, thresholded. The threshold is
  calibrated against places the record says were flooded or dry at the peak.

**Decision.** (c). HAND is a standard, documented proxy for flood-prone ground. The
calibration turns record statements into a measurable fit. Examples: Muttom metro yard
flooded; the Chowara pump house hit; Aluva railway station used as a dry landing point;
the UC College camp dry; NIUA's ward 13 on high ground and unflooded.

**Consequences.**

- The extent is labelled `modelled`, never observed. The threshold, the calibration set
  and the agreement score are written down as an assumption.
- Calibration points must come from claims. Several are still leads whose news sources
  need saving and grounding, so the final threshold waits for review.
- The 21 Aug NRSC map stays as an observed lower bound: what was still wet 4 to 5 days
  later must be inside the modelled peak.
- HAND ignores flow dynamics: backwater, embankments and drains. That is a stated
  limitation.

## ED-11: FABDEM, a bare-earth DEM

**Context.** On Copernicus GLO-30, no HAND threshold satisfied the calibration targets. The
building target needed at least 9 m and the dry station at most 8.8 m. GLO-30 is a surface
model: at 30 m, roofs and coconut canopy raise the "ground" exactly where NIUA's statements
apply.

**Options.**

- (a) Keep GLO-30 and report the failure.
- (b) FABDEM V1-2: the same Copernicus data with forests and buildings removed by machine
  learning (Hawker et al. 2022), built for flood modelling. Licence CC BY-NC-SA 4.0.
- (c) SRTM or other 30 m DEMs: older (2000), also surface models.
- (d) Kerala's LiDAR or Cartosat DEMs: not openly available.

**Decision.** (b), the owner's decision of 2026-12-10, accepting the licence.

**Consequences.**

- Non-commercial use only. Anything derived from FABDEM, including the published flood
  extent, must carry CC BY-NC-SA 4.0 and attribute FABDEM.
- Two 10° × 10° zips are downloaded (1.33 GB and 90 MB). Only the two 1° tiles needed are
  kept (42 MB); the zip checksums are recorded so the download can be repeated and
  checked.
- On the same grid, the median HAND in the window drops from 12.1 m (GLO-30) to 7.4 m.
  This is what removing buildings and canopy should do.

## ED-12: HAND by least-cost priority flood

**Context.** pysheds conditioning (fill pits, fill depressions, resolve flats, then D8)
left 979 pits and 2,156 flat cells on FABDEM. Removing buildings makes the delta flatter.
Every cell upstream of a pit gets no HAND. Around CIAL, 88% of cells within 1 km had none:
the flow path stopped at a pit 1.7 km north, near Chengal Thodu. Repeating the
conditioning did not converge: about 260 pits and 2,200 flats remained after 8 passes.

**Options.**

- (a) Keep pysheds and accept the gaps.
- (b) Another library (WhiteboxTools, RichDEM): a new binary dependency to fix one step.
- (c) Write the drainage step: a least-cost priority flood (Priority-Flood, Barnes et al.
  2014; the same idea as GRASS `r.watershed`). It is seeded with the river cells and the
  window edge, and each cell inherits the drain cell of the cell that reached it.

**Decision.** (c). It is about 60 lines, runs in about 8 s on 2.6 million cells, and by
construction reaches every valid cell. Rivers become outlets directly, so the 20 m stream
burn is no longer needed.

**Consequences.**

- Cells whose least-cost path reaches the window edge before a mapped river get no HAND.
  That is 0% of the pilot, and 19% of the window (the sea, backwaters and far corners).
- pysheds and the numpy pin can leave the `flood` extra when the code moves into the
  package.
- On the same method, GLO-30 also improves (the CIAL gap disappears), but it passes all
  targets only at exactly 12 m. There, one SH 16 segment floods and the station clears by
  0.3 m. That fit is fragile, so ED-11 stands.

**Amendment (2026-12-10, when the code moved into the package).** A synthetic test (a valley
with a sloping river) showed that pure least-cost inheritance assigns cells to river cells
*downstream* of them. The lowest river cell is popped first, so the drain slides one cell
down-valley for every cell of distance from the river. The valley test gave 5.5 m where
5 m is right; on the Periyar the bias could reach about a metre several kilometres from the
river. The method is now the standard pairing (Barnes et al. 2014):

1. the priority flood only *conditions* the surface, raising depressions and flats by
   1e-5 m per step so every non-seed cell has a strictly lower neighbour;
2. each cell follows steepest descent (D8) on that surface, and inherits the seed it ends
   at.

Every cell is still reached, with no pits and no flats. On the real data, the
calibration's pass/fail pattern did not change, and the point values moved by less than
0.1 m.


## ED-13: flood areas for boats (pipeline milestone M11)

**Date:** 2026-12-10. **Decided by:** the owner (option C, then the plan approved as
written).

**Context.** The first dry run of the synthetic flood (Stage 5) escalated all 43 tasks as
`NO_SURFACE_ROUTE`. The boat planner models one cut corridor in the road graph. In a
regional flood the victims are several water crossings from any dry road, and in a road
graph water exists only where a road is flooded. A better planner on roads alone served
only 7 to 21 of 40 victims.

**Options.**

- (a) Accept the limit and run the scenario with fewer, closer victims.
- (b) A better corridor planner on roads only (three phases, boats ignore one-way rules).
- (c) Add the water surface itself: a flood-area overlay, and boat legs across it.

**Decision.** (c). Choices inside it, all as proposed in the plan:

- flood areas only say where a boat can go; segment hazards stay the only authority for
  roads and route verification;
- a 50 m grid, a shore within 60 m of a wet cell, walks of at most 500 m, and boats ignore
  one-way rules and segment hazards on water;
- the polygon fill is written in the crate (scanline, about 40 lines), not the `geo`
  crate;
- the work is milestone M11, done before the knowledge-graph run.

**Consequences.**

- `flood areas` writes one polygon per wave: the HAND cells more than 0.3 m under that
  wave's level (the same depth that closes a road), polygonised, simplified at 15 m, with
  specks and holes under 0.5 ha removed. About 50,000 vertices and 1.1 MB per wave.
- The water legs remain estimates. The grid has no current, depth or obstacles, and the
  areas in the synthetic run are modelled.
- The corridor planner stays, for when no area is in force and as a fallback.
