# Event Data Engineering: from public records of the 2018 flood to a scenario

Status: in progress, updated at every step
Started: 2026-11-29. Code: [`events/`](../events/) (Python). Decisions: [`event-data-decisions.md`](event-data-decisions.md).

## Purpose

CrisisGraph's operational graph holds a road network and no disaster. To show the platform
working on something close to a real event, we build a **synthetic** flood scenario for the
Aluva pilot area, grounded in what public records say about the August 2018 Kerala floods,
and run it through the pipeline (intake, triage, matcher, driver). Every record the run
creates is labelled synthetic; every number that shapes it traces back to a source or to a
written assumption.

The rule that makes "grounded in real records" checkable rather than a slogan:

> A model may find a source or suggest a claim. A claim is **verified** only when code finds
> its verbatim quote, and its number, in the source text, and a person approves it. A
> model-written report can never be the source a claim is verified against. The scenario
> compiler refuses any parameter that cites neither a verified claim nor a written
> assumption.

## Pipeline

```text
Stage 0  Source registry        sources.jsonl: every document, with sha256
Stage 1  Claim extraction       claims.jsonl: one checkable statement per claim, with a quote
Stage 2  Validation, grounding  quotes found in source text by code; review gate
Stage 3  Gazetteer              places.jsonl: every real place, with evidence
Stage 4  Geometry binding       places -> junctions and segments; flood extent -> segments
Stage 5  Scenario compilation   scenario + assumptions, each parameter cited
Stage 5b Scenario run           posted through the intake API on a scenario clock
Stage 6  Knowledge layer        claims, places and the run's records in Neo4j
```

Where things live:

| What | Where | In git |
|---|---|---|
| Code and tests | `events/` | yes |
| Method (this file) and decisions | `docs/event-data-*.md` | yes |
| The 2018 record (sources, claims, places, review sheets) | `docs/internal/aluva-floods/` | no, until the canonical run (decision ED-05) |
| Downloaded documents and OSM extracts | `data/raw/` | no (raw data) |

## Stage 0: source registry

Every document is a typed record (`Source`): publisher, date, URL, kind (`official`,
`research`, `news`, `secondary`, `llm_research`), local file paths and their **sha256**.
`crisisgraph-events hash` records missing hashes; `validate` fails if a file changed since
it was registered. A source can be registered before it is acquired (URL only).

State (2026-12-10): 43 sources; 6 acquired with text (CAG audit report chapters III and IV,
the CWC study of the flood, the NIUA report on Aluva, LBSNAA front matter, and one
model-written research report kept as `llm_research`); one map document (NRSC 2018/13).

## Stage 1: claims

A claim is one checkable statement from one source: statement, optional measure (quantity,
value, unit from a fixed list, kind: `observed`, `modelled`, `estimated`, `reported`), time
span with an explicit offset, places, **scope**, locator, verbatim quote, confidence,
status (`lead`, `verified`, `rejected`), and links (`conflicts_with`, `supersedes`).

- **Scope** (decision ED-04): `aluva` (inside the pilot), `periyar` (the river upstream that
  drives the flood), `kerala` (statewide or other districts). The scenario uses only the first
  two; `kerala` claims are context and must be labelled statewide wherever they appear.
- **Conflicts are kept, not resolved.** When sources disagree, both claims stay, linked both
  ways. Examples found: the CWC study gives the Neeleswaram peak at both 14:00 and 15:00 on
  16 Aug; CAG reports 12.10 m at Neeleswaram where CWC gives EL 12.4 m; CAG and CWC disagree
  on the dams' share of the flood.

## Stage 2: validation and grounding

`crisisgraph-events validate` checks the whole record:

- schema (typed models; unknown units, naive times, bad IDs are errors);
- source files unchanged (sha256);
- **every quote found in its source text** after a normalisation that ignores layout only
  (Unicode NFKC, typographic quotes, hyphenation at line ends, whitespace, case, thousands
  separators). A quote broken up by table layout is written as fragments joined by ` … `;
  they must appear in order, at most 300 characters apart. The page is reported from the
  PDF's form feeds;
- the claim's number appears in its quote;
- IDs unique, sources known, conflict links mutual;
- the **review gate**: `verified` needs a found quote, a non-model source, a reviewer, a
  review mode (`individual` or `batch`) and a scope. Claims that set a scenario parameter
  must be reviewed one by one (decision ED-03).

`sheet` renders a review sheet grouped by scope; `approve` marks claims verified and writes
nothing if any one of them fails the gate.

Checked by mutation: changing one word of a quote, or the claim's value, makes validation
fail. While migrating the first notes into this form, a fabricated source URL was caught by
comparing against the original record.

State (2026-12-10): 105 claims, all `lead`; 57 grounded and waiting for owner review
(12 Aluva, 35 Periyar, 10 Kerala); 48 still need their source text saved or a source.

## Stage 3: gazetteer

**What:** a list of every real place the record or the scenario refers to, with its name,
spellings, type, parent, a representative point, and the evidence for it.

**Source:** OpenStreetMap through a Geofabrik extract (decision ED-06):

| Item | Value |
|---|---|
| File | `data/raw/osm/southern-zone-2026-12-08.osm.pbf` (561 MB) |
| Origin | `https://download.geofabrik.de/asia/india/southern-zone-latest.osm.pbf`, Last-Modified 2026-12-08 23:58 GMT |
| MD5 | `f9a07499ef481a000342863b7cc4d3f3`, matching Geofabrik's published `.md5` |
| Licence | ODbL; attribution "© OpenStreetMap contributors" |
| Clip | GDAL `ogr2ogr` (OSM driver), pilot bounding box + 0.03° margin, to `data/raw/osm/places-2026-12-08/` |

**Commands:**

```bash
R=docs/internal/aluva-floods
crisisgraph-events places build --pbf data/raw/osm/southern-zone-2026-12-08.osm.pbf \
  --boundary data/boundaries/aluva-periyar-pilot.geojson --curated $R/places-curated.jsonl \
  --extract-dir data/raw/osm/places-2026-12-08 \
  --label "Geofabrik southern-zone 2026-12-08, md5 f9a07499" \
  --out $R/places.jsonl --areas $R/local-bodies.geojson
crisisgraph-events places check --places $R/places.jsonl \
  --boundary data/boundaries/aluva-periyar-pilot.geojson --claims $R/claims.jsonl
```

**How places are made:**

- *Generated by code* from the extract:
  - local bodies: `boundary=local_authority`, `admin_level=8` (municipalities, gram
    panchayats, the corporation) that intersect the boundary, with polygons and the
    share of their area inside the pilot;
  - taluks: `admin_level=6`;
  - tagged place nodes inside the boundary;
  - railway and Kochi Metro stations.

  Each record cites its OSM element and the extract.
- *Curated by hand* (`places-curated.jsonl`, written by a script kept beside it):
  - places the claims name that the generator does not produce: the state and districts,
    dams, the river gauge, the river, highways, the airport;
  - the seven landmarks the pipeline already resolves (`src/ingestion/spatial_resolver.rs`).

  Each record carries evidence. A curated record replaces a generated one with the same ID.
- **`approximate`** marks a place located only near itself: by a shop or junction named
  after it, or, for outside places, by the nearest tagged element. Fine for naming an area,
  not for placing a victim.
- **`unresolved`** marks a real place that cannot be located. It has no point and is
  reported, never guessed.

**Name matching** (decision ED-07): exact match on name or alias after normalisation:

- Unicode NFKC;
- zero-width characters removed;
- diacritics folded **on Latin letters only**;
- case folded;
- punctuation removed;
- a short transliteration list (Alwaye → Aluva, Elookkara → Elukkara).

There is no fuzzy matching. A name that matches nothing is unresolved; one that matches
several places is ambiguous. Both are reported to the caller.

**Checks:** unique IDs, known parents, no parent cycles, bound points inside the
boundary, outside points outside it, names shared by unrelated places (warning), and
every place a claim names exists in the gazetteer.

**Results (2026-12-10):**

- **163 places:** 126 generated (29 local bodies, 5 taluks, 80 place nodes, 12 stations)
  and 37 curated. 10 are approximate and 5 unresolved (the Chengalthodu stream and four
  places on its course).
- **Shared names:** six warnings, all genuine ambiguities, e.g. "Aluva station" is both the
  railway and the metro station.
- **Claims:** 18 lead claims had their provisional place slugs renamed to gazetteer IDs.
  Only the `places` field changed, checked by diff.
- **Area unit:** the 29 local bodies tile the 312.2 km² pilot exactly. Aluva municipality is
  6.1 km² of it (2%), so they, not Aluva's wards, are the scenario's area unit (decision
  ED-08). Aluva's 26 wards are not in OSM.
- **Defect found and fixed:** the first normaliser folded diacritics with NFKD plus
  dropping combining marks. Malayalam vowel signs are combining marks, so ആലുവ became
  "ആല വ" and no Malayalam name could ever match. It is now Latin-only, with a test.

## Stage 4a: binding places to the road graph

```bash
P=data/processed/aluva-periyar-pilot
crisisgraph-events places bind --places $R/places.jsonl --areas $R/local-bodies.geojson \
  --junctions $P/junctions.geojson --segments $P/road_segments.geojson \
  --raw-osm data/raw/osm/aluva-periyar-pilot.osm.json --out-dir $R/bindings
```

- **Junctions to local bodies:** point in polygon, using shapely's STRtree. A junction in
  two bodies is an error.
- **Point places to junctions:** the nearest junction, if it lies within 150 m for a
  landmark or camp, or 500 m for a locality. Otherwise the place stays unbound and is
  reported. Areas, rivers, dams and outside places are not bound to junctions: vehicles are
  not sent to them.
- **Roads to segments:** directed segments whose OSM way carries the road's `ref` (NH544,
  SH16).
- **Consistency check:** a landmark the pipeline already uses must bind to the same junction
  the pipeline uses.

**Results (2026-12-10):**

- **Junctions:** 21,252 of 21,256 have a local body. The other 4 lie just outside the pilot,
  in bodies that do not reach into it.
- **Point places:** all 105 bind within tolerance, with no failures.
- **Roads:** NH 544 maps to 323 segments and SH 16 to 258.
- **Pipeline landmarks:** all 7 bind to exactly the pipeline's junctions. The OSM railway
  station node binds to the same junction as the pipeline's station landmark.

Outputs: `bindings/junction-local-body.json` and `bindings/place-bindings.jsonl`.

## Stage 4b: flood extent (in progress)

**Goal:** which road segments were under water, and when, at the peak in Aluva (15 to 17 Aug
2018, per the CWC hydrograph claims).

**First source examined: NRSC/ISRO flood map 2018/13.** It shows flood inundation in part of
Kerala from Radarsat-2 and Sentinel-1A images taken at 18:30 on 21 Aug 2018, issued
22 Aug 2018, and was downloaded from ISRO's NDEM portal. Inspection (2026-12-10):

- *Format:* an ArcMap PDF. The map body is five raster strips at 75 ppi, JPEG-compressed;
  only labels and the legend are vector.
- *Resolution:* about 150 m per pixel, measured from the 30 km scale bar. The pilot's
  20 km circle is about 130 pixels across.
- *Content at Aluva:* only scattered flood pixels. The solid blue along the Periyar is the
  normal river, from the map's pre-flood layer. The pass came 4 to 5 days after Aluva's
  peak, when the water had largely receded. A published Sentinel-1 study of the flood says
  the same: the water had started receding before the 21 Aug image.

**Conclusion** (decision ED-09): this map cannot be the peak extent. Digitised, it would say
Aluva barely flooded, against NIUA's finding that every Aluva ward but one was flooded. It is
kept as a **recession-state** observation, useful for how long roads stay closed.

**Next, in order:**

1. Look for peak-date extent data already processed: the Dartmouth Flood Observatory's
   event 4663 files, and the inundation map from Michigan Tech and the University of Kerala.
2. Check the Sentinel-1 archive for passes over Aluva on 15 to 18 Aug 2018. If one exists,
   map water ourselves: threshold the radar backscatter, then subtract the normal water
   extent.
3. If no peak image exists, model the extent from terrain: height above the nearest
   drainage, from a 30 m DEM, with the cut-off calibrated to the record (NIUA's wards, the
   CWC peak levels). The result is labelled `modelled`, with the calibration as a written
   assumption.

## Tests

```bash
cd events && pytest -q && ruff check .    # 40 tests, all on synthetic fixtures
```

The tests never read the 2018 record or its source texts. They cover:

- grounding: layout, hyphenation, fragments, paraphrase rejection, the value in the quote;
- the review gate and approval;
- gazetteer lookup: exact only, Malayalam, nesting, cycles, the boundary;
- OSM place generation;
- binding, including the pipeline-landmark check.

## Known limitations

- Leads are not facts. Until the owner reviews them, nothing is `verified`, and the scenario
  compiler cannot run.
- Several localities exist in OSM only through facilities named after them (`approximate`).
- Aluva's wards are not available as polygons. NIUA's ward-level impact classes can only
  weight SOS inside the town once its ward map (Figure 8) is digitised.
- The flood extent is still open (stage 4b).
