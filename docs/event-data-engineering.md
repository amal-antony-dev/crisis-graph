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

**Search for a peak observation (2026-12-10). None exists in open data:**

- *Sentinel-1:* the ASF archive search API (no account needed) lists every acquisition
  over the pilot centre between 5 and 28 Aug 2018: 9 Aug 06:10 IST (before the flood),
  21 Aug 06:10 and 18:36 IST, then 27 Aug. **Nothing between 10 and 20 Aug.** The NRSC map
  uses the 21 Aug evening pass.
- *Dartmouth Flood Observatory, event 4663:* the event page returns HTTP 404, so its
  "in preparation" files are not available.
- *Michigan Tech and University of Kerala map:* a news page with an image only and no GIS
  data. It is based on Sentinel (the same 21 Aug passes) and covers Kuttanad, the Thrissur
  kole lands and the backwaters, not Ernakulam.
- *Others:* optical satellites (Sentinel-2, Landsat) were blinded by monsoon cloud;
  Radarsat-2 is commercial.

**Method chosen: a terrain model, calibrated to the record** (decision ED-10). Model the
peak extent from terrain as height above nearest drainage (HAND), using a 30 m DEM. Choose
the water threshold that best agrees with places the record says were flooded or stayed
dry at the peak. Label the result `modelled`, and keep the calibration and its score as a
written assumption.

**Elevation data:**

| Item | Value |
|---|---|
| DEM | Copernicus GLO-30 (a surface model: includes trees and buildings), tiles `N09_00_E076_00` and `N10_00_E076_00`, from the public AWS bucket `copernicus-dem-30m` |
| MD5 | `8420881ce0b6e33d3911d57177f70b52` and `fae823c674baa66f883e10d1df5ca9f7`, matching the S3 ETags |
| Processing | Mosaic (`gdalbuildvrt`); crop to 76.135–76.578 E, 9.888–10.328 N (the pilot plus about 11 km); reproject to UTM 43N (EPSG:32643) at 30 m, bilinear, nodata −9999 (`gdalwarp`). Grid: 1,625 × 1,629 cells |
| Tools | `pysheds` 0.5 (numpy pinned below 2.4, since pysheds still calls `np.in1d`), `rasterio`, GDAL |

**HAND, step by step (prototype, 2026-12-10):**

1. *Drainage from flow accumulation alone failed.* The largest catchment inside the window is
   207 km², while the Periyar drains about 5,000 km² at Aluva. Accumulation only counts cells
   inside the window, and on the flat delta the surface model's flow paths do not follow the
   real channels.
2. *Stream burning.* Rasterise OSM `waterway=river` lines and `water=river` polygons onto the
   grid (70,702 cells), and lower the DEM along them by 20 m, so routed flow follows the real
   channels. Irrigation canals (726 km) are excluded: they follow contours and are often
   raised, so they do not drain floodwater.
3. Fill pits and depressions, resolve flats, D8 flow directions on the burned surface.
4. HAND is each cell's height above the river cell it drains to, measured on the *unburned*
   DEM and clipped at 0.
5. Two defects found and fixed on the way:
   - the cropped DEM had no nodata value, so pysheds assumed 0 and treated every cell at sea
     level as missing (this area has backwaters at and below 0 m);
   - HAND measured on the raw DEM went down to −17 m in pits.

**Calibration against the record (prototype, GLO-30):** every target comes from a claim.

| Target | Claim | Test |
|---|---|---|
| NH 544 and SH 16 in Aluva inundated | C2018-0055 | some segments of each, inside Aluva municipality, are below the threshold |
| Aluva railway station not affected | C2018-0056 | HAND at the station is above the threshold |
| More than 50% of Aluva's buildings affected | C2018-0106 (added, grounded on page 16) | share of OSM buildings (804 in the municipality) below the threshold > 50% |
| UC College relief camp dry | C2018-0064 | above |
| CIAL and Aluva Manappuram flooded | C2018-0004 to 0007, 0060 | below |

Result: **no single threshold satisfies all targets on GLO-30.**

| Threshold (m above river) | Buildings flooded | NH 544 in Aluva | SH 16 in Aluva | Station dry |
|---|---|---|---|---|
| 8 | 49% | 100% | 0% | yes |
| 9 | 57% | 100% | 0% | no |
| 15 to 20 | 76 to 86% | 100% | 5 to 59% | no |

- The building target needs at least 9 m, and the station target at most 8.8 m.
- SH 16 in Aluva shows as dry until 15 m.
- Both failures are what a surface model predicts: at 30 m, roofs, tree canopy and the
  station structure raise the "ground" exactly where these statements apply.
- The next step was a bare-earth DEM. The owner chose FABDEM (ED-11); see below.

Point labels were also weaker than expected. "People came from Desom to the camp" does not
mean Desom's centre point flooded. The Muttom point is an elevated metro station, not the
flooded yard beside it. The calibration therefore relies on NIUA's statements about Aluva,
which are about the area itself.

**Bare-earth DEM: FABDEM (2026-12-10, ED-11):**

| Item | Value |
|---|---|
| DEM | FABDEM V1-2 (Hawker et al. 2022): Copernicus GLO-30 with forests and buildings removed. Licence CC BY-NC-SA 4.0; derived data must carry the same licence |
| Source | University of Bristol data repository, dataset `s5hqmjcdj8yo2ibzi9b4ew3sn` |
| Zips (deleted after extraction) | `N10E070-N20E080_FABDEM_V1-2.zip`, 1,331,304,762 bytes, MD5 `c336828a4d6bead5b6a5393e5fd7d9cb`; `N00E070-N10E080_FABDEM_V1-2.zip`, 90,504,296 bytes, MD5 `c3a4a87cca81d05877b539156ce5c558`. Both passed `unzip -t` |
| Tiles kept | `N10E076_FABDEM_V1-2.tif` (MD5 `c09696a9d08df57e341eb68f70f160da`) and `N09E076_FABDEM_V1-2.tif` (MD5 `3c0adb5938b19983d41ea08df7a9649f`), in `data/raw/dem/fabdem/` (42 MB) |
| Why two zips | The pilot is all in N10, but the HAND window reaches 9.89 N |
| Processing | As for GLO-30, on the **same grid**: `gdalwarp -t_srs EPSG:32643 -te 624271.786 1093234.349 673021.786 1142104.349 -tr 30 30 -r bilinear -dstnodata -9999`, so the two DEMs compare cell for cell |

**HAND v3: priority flood (ED-12):**

1. On FABDEM, pysheds conditioning left 979 pits and 2,156 flat cells. Every cell upstream
   of a pit had no HAND: 88% of cells within 1 km of CIAL. A trace from CIAL stopped at a
   pit after 58 cells, near Chengal Thodu. Repeating fill and resolve did not converge.
2. Replacement, now `crisisgraph_events.flood` (`flood hand`):
   - seeds: every river cell and every window-edge cell;
   - Priority-Flood + epsilon conditioning: depressions and flats are raised just enough
     that every non-seed cell has a strictly lower neighbour;
   - steepest descent (D8) on the conditioned surface. Each cell inherits the seed it
     ends at, resolved in ascending height order;
   - HAND = the original height minus the drain cell's height, clipped at 0. It is NaN
     when the drain is the window edge.
3. A first version inherited the drain along the least-cost path. A synthetic test caught
   a downstream bias (5.5 m instead of 5 m in a test valley), fixed by the D8 step
   (ED-12 amendment).
4. Results: every valid cell is reached; 2,156,631 cells drain to a river and 490,494 to
   the edge (the sea and far corners). Median HAND is 7.2 m; 0% of the pilot has no value.
   The run takes 17 s for 2.6 million cells. No stream burn is needed.

**Calibration, v3 (same targets as above):**

| Threshold | FABDEM: buildings / station dry / CIAL wet / SH 16 | FABDEM passes | GLO-30 passes |
|---|---|---|---|
| 6 m | 44% / yes / yes / 0% | 5/7 | 5/7 |
| **7 m** | 59% / yes / yes / 0% | **6/7** | 5/7 |
| **8 m** | 67% / yes / yes / 0% | **6/7** | 5/7 |
| **9 m** | 70% / yes / yes / 0% | **6/7** | 5/7 |
| 10 m | 73% / no / yes / 0% | 5/7 | 6/7 |
| 12 m | 77% / no / yes / 18% | 6/7 | 7/7 |

- NH 544 in Aluva has flooded segments at every threshold (all of them from 7 m). UC College
  stays dry at every threshold, and Manappuram floods from
  4 m.
- On FABDEM, 7 to 9 m satisfies every target except SH 16. The binding interval is
  [7, 9.7): the building share needs at least 7 m, and HAND at the station is 9.7 m.
- **Chosen threshold: 8 m**, the middle of that interval, chosen before looking at
  plausibility.
- **SH 16 fails, and the failure is recorded, not tuned away.** The 1.6 km of SH 16
  inside the municipality runs along the town's ridge (HAND 11.7 m or more). At 8 m the
  model floods 0.1 km of SH 16 in Choornikkara, just outside the municipality, and 0.3 km
  in Vazhakkulam. NIUA does not say where SH 16 flooded. Water on a ridge road would be
  pluvial or drain backflow, which HAND does not model.
- GLO-30 passes 7/7 only at exactly 12 m, by a single SH 16 segment, with 0.3 m of margin
  at the station: fragile (ED-12).

**Extent at 8 m (FABDEM, v3):**

- 215 of 312 km² of the pilot is below the threshold (69%);
- 30,789 of 48,626 directed segments (63%; 3,428 km) touch water somewhere along them.
  This is "touches water", not depth: a depth per segment comes later from threshold
  minus HAND.

**Plausibility, not calibration.** These are leads, not yet grounded, and their areas
differ from ours:

- IISc's HEC-RAS model inundates 520 of 791 km² downstream of Neeleswaram (66%; C2018-0001,
  0003);
- the Neeleswaram gauge peaked at 12.1 to 12.4 m (C2018-0033, 0044), against 5.91 m on
  14 Aug (C2018-0081) and a warning level of 9 m (C2018-0083). That is a rise of several
  metres, the same order as the 8 m threshold.

Grounding them would make the 66% a calibration target.

**Tie between threshold ranges (stated 2026-12-10).** The packaged calibration prints every
threshold with the top score: **7 to 9 m and 12 to 20 m both pass 6 of 7.** 7 to 9 m fails
SH 16; 12 to 20 m fails the station. Rule: on a tie, prefer the range whose failed
statement locates its subject least precisely. NIUA names the station exactly, but does
not say where SH 16 flooded. So the choice is 7 to 9 m, and 8 m within it.

**Commands (packaged, 2026-12-10):**

```bash
E=events/.venv/bin/crisisgraph-events; F=data/processed/aluva-periyar-pilot/flood; R=docs/internal/aluva-floods
$E flood hand --dem $F/fabdem-utm43n-30m.tif --osm-dir data/raw/osm/places-2026-12-08 --out $F/hand-fabdem.tif
$E flood calibrate --hand $F/hand-fabdem.tif --targets $R/flood-targets.json --places $R/places.jsonl \
   --areas $R/local-bodies.geojson --bindings $R/bindings --segments data/processed/aluva-periyar-pilot/road_segments.geojson \
   --buildings data/raw/osm/places-2026-12-08/buildings-aluva-utm.geojson
$E flood segments --hand $F/hand-fabdem.tif --segments data/processed/aluva-periyar-pilot/road_segments.geojson \
   --threshold 8 --bindings $R/bindings --out $F/segment-flood-8m.jsonl
$E flood reach --segment-flood $F/segment-flood-8m.jsonl --segments data/processed/aluva-periyar-pilot/road_segments.geojson \
   --junctions data/processed/aluva-periyar-pilot/junctions.geojson --hand $F/hand-fabdem.tif --threshold 8 \
   --close-depth 0.3 --hubs $R/hubs.json
```

- The targets file (`flood-targets.json`) lists 7 targets, each citing a claim.
- The UC College target is "the camp site stayed usable" (C2018-0064). Lead C2018-0091
  reports "minor flooding at UC College" on 19 Aug, recorded beside it.
- `hubs.json` mirrors the Rust fleet and shelters.

**Flood per segment at 8 m:** 30,841 of 48,626 directed segments have water over them;
30,045 by more than 0.3 m, 27,812 by more than 1 m, 19,549 by more than 3 m.

**Reachability gate (plan step A3), 2026-12-10.** Of 21,256 junctions, 12,839 are under
water. The access rules are the solver's.

| Closed when deeper than | Town Hall (6 amb, 4 trucks) | UC College (3, 8) | Manappuram (2, 2, 10 boats) | Taluk Hospital (8 amb) | Wet junctions only a boat can serve |
|---|---|---|---|---|---|
| 0.3 m | hub under water: 1 | 133 | hub under water: 1 | 369 | 12,824 of 12,839 |
| 1 m | 1 | 137 | 1 | 2,759 | 12,666 |
| 3 m | 3,606 | 526 | 1 | 3,606 | 11,797 |

The numbers are junctions reachable by ambulance from each hub. In short, at the 8 m peak
the road fleet is almost paralysed:

- two of the four hubs are under water (Town Hall about 1.4 m, Manappuram about 4.6 m);
- UC College is a dry island;
- nearly every flooded junction is reachable only by boat, with 10 boats in the fleet.

This matches the record's picture of 2018 (boat rescue, camps as islands), but it is an
owner decision for the run (see the scenario plan).

Prototype scripts: `docs/internal/aluva-floods/flood-prototypes/`. They move into the package
once the DEM is chosen.

## Stage 5: the synthetic 2018 run (in progress, 2026-12-10)

**Scenario plan** (`crisisgraph-events scenario plan`, module `scenario.py`, seed 2018). The
flood rises in three waves, as water levels on the HAND scale (an assumption):

- wave 1: 5 m, at t = 0;
- wave 2: 7 m, at 10 min;
- wave 3: 8 m (the calibrated peak), at 20 min.

A segment closes in the first wave where it is more than 0.3 m deep.

- Hazards (one per directed segment: a two-way street between two junctions counts twice):
  18,240 in wave 1, 8,654 in wave 2, 3,151 in wave 3. In road terms, wave 1 floods 9,264
  physical stretches on 5,541 OSM ways, about 1,100 km or 40% of the pilot's network
  (mostly residential lanes: 10,719 of the 18,240). At the peak, about 1,700 km is under
  water.
- 400 SOS: 160, 140 and 100 per wave, from junctions under water at that wave, starting
  90 s after the wave so its hazards are in first.
- Situation from depth when they call (an assumption):
  - ≥ 2 m: critical 40% or urgent 60%;
  - 0.5 to 2 m: urgent 80% or critical 20%;
  - < 0.5 m: stable 85% or urgent 15%;
  - then 10% of all calls are vague.

  Result: 220 urgent, 88 critical, 56 stable, 36 vague.
- 10% repeat callers and 10% neighbours. 347 of 400 name the nearest gazetteer place
  within 1.5 km.

**Surge tool:** `surge run --reports-file --hazards-file --hazard-hours`. The Rust side
renders the words (the same templates as the load tests, plus "near <place>" in each
language) and the simulated engine's ground truth. 3 new unit tests; clippy clean.

**Dry run** (`aluva2018-dry`: the first 50 wave-1 SOS and all 18,240 wave-1 segment hazards, about 1,100 km of road; then
cleaned up):

- **Hazard volume is fine.** 18,240 T7 commands, one at a time, took 67 s (about 280 per
  second), with none failed. No batch command is needed (plan B2, option a).
- **The pipeline ran end to end:** 50 reports, 43 incidents, 8 possible duplicates.
- **No vehicle was assigned and no boat mission was created.** All 43 tasks escalated
  `NO_SURFACE_ROUTE`.

**Why (diagnosed by replicating the planner, `RoutingGraph::multimodal`, in Python):**

1. The road fleet cannot reach the victims (the A3 gate), so every task goes to the boat
   check.
2. The boat planner was designed for **one flood corridor**: road (boat on a trailer) to a
   dry staging point, one water crossing, and optionally a dry pocket on foot. A plan
   with more than one water crossing is `FragmentedCut` and is rejected.
3. Its search penalises each flooded *segment*, so in a regional flood it weaves along dry
   roads to touch as few water segments as possible. From a dry hub the median plan
   crosses water 3 to 4 times (up to 9), with dry gaps of 1.3 to 1.7 km between crossings
   (up to 16 km). That is not carrying a boat over a short dry stretch.
4. The boats are based at the Manappuram depot, which is under about 4.6 m of water at the
   peak, so every plan starts with a crossing. With the boats moved to a dry hub, the
   current planner serves 4 or 5 of 40 victims.
5. Even a three-phase planner (road, then water only, then at most 500 m on foot, with
   boats ignoring one-way rules) serves only 7 to 21 of 40. In the road graph, water
   exists only where a road is flooded. Patches that are one sheet of water across the
   fields (where 2018's boats actually went) look disconnected.

**Finding:** CrisisGraph's boat-then-road missions model a cut corridor, not a regional
inundation. Reaching victims in a 2018-scale flood needs water connectivity from the flood
surface (an area hazard), not from flooded roads. The owner chose to fix it (ED-13, below).

**The fix, M11 (ED-13): flood areas for boats.** The water surface of each wave becomes a
`:FloodArea` (T7a), and boat legs are planned across the water body on a 50 m grid. Segment
hazards stay the only authority for roads.

**Flood areas** (`crisisgraph-events flood areas`, module `areas.py`): the HAND cells more
than 0.3 m under each wave's level, polygonised, simplified at 15 m, with specks and holes
under 0.5 ha removed.

| Wave | Level | Area | Polygons | Holes | Vertices | Size |
|---|---|---|---|---|---|---|
| 1 | 5 m | 784 km² | 127 | 318 | 52,633 | 1.14 MB |
| 2 | 7 m | 942 km² | 60 | 307 | 50,897 | 1.10 MB |
| 3 | 8 m | 1,003 km² | 56 | 314 | 50,038 | 1.08 MB |

The areas cover the whole HAND window, which is larger than the pilot circle; the water
map keeps only the grid over the pilot's junctions.

**Dry run 2** (`aluva2018-dry2`: the same 50 wave-1 SOS and segment hazards, plus the wave-1
flood area; then cleaned up):

- The area applied in 0.1 s. Each role rebuilt its water map in about 0.1 s: 104,257 wet
  cells in 55 water bodies.
- **40 of 43 incidents became boat missions** (none before): 37 terminal, 3 island (a
  landing and a walk).
- All 10 boats launched in place from the flooded Manappuram depot; none needed a road.
  14 boat legs were assigned within the 600 s drain window; 4 completed, and 8 road
  evacuations completed from the staging points.
- Water legs one way: median 27 min, from 0.4 to 83 min. Staging points concentrated on
  the shore west of UC College: 14 at one junction (10.123 N, 76.316 E).
- **The boats are the bottleneck**, as expected: 29 boat legs passed the 10-minute
  waiting threshold (`OVERDUE`) with all 10 boats busy.

**Two findings:**

1. **Water bodies the boats cannot reach.** 8 tasks first escalated `NO_SURFACE_ROUTE`
   ("no staging point on the shore of the victims' water"). Their victims were in a water
   body other than the depot's, and the depot has no road out. 5 were converted later,
   once boats had moved to dry staging points from which they could be towed. 3 were still
   waiting at the end. This is correct fail-closed behaviour: the system does not invent
   a boat. In a real flood, boats are brought in by truck from outside the area.
2. **The road leg ignored the group's size.** 3 road evacuations for 5 or 6 people kept
   the ambulance the caller asked for (4 seats) and escalated `NO_ELIGIBLE_VEHICLE`. The
   group plans (T8) that fix this for road pickups did not cover the road leg of a
   mission (an M6b gap). **Fixed** (owner, 2026-12-10): the road leg now follows the same
   rule, so those groups get one truck, and a group larger than one vehicle gets several
   road legs that one trigger sends together.

**Dry run 3** (`aluva2018-dry3`, same inputs, after the fix; then cleaned up): again 40 of
43 incidents became boat missions. Every group of 5 or 6 planned at that size left with a
truck or, with a medical need, two ambulances (3 incidents: 4 + 1, 4 + 1, 4 + 2). One road-leg escalation for
group size was left, and it has a different cause: a repeat caller (D-2) raised the
headcount from 4 to 5 *after* the mission was planned. Road pickups are topped up when
that happens; mission road legs are not yet. 2 of 50 reports in this run.

**Canonical run** (`aluva2018`, 2026-12-11, kept; results in `docs/results/aluva2018.json`;
extraction simulated, demo fleet of 10 boats and 33 road vehicles):

- 3 waves of flood areas and 30,045 segment hazards (66, 37 and 13 s); 400 SOS over 30 min,
  all accepted and triaged; 355 incidents after repeat callers were attached; 0 blocked
  double bookings.
- **298 of 355 incidents became boat missions** (264 terminal, 34 island). 57 were
  completed by the end of the 30-minute drain (54 boat missions, 3 road pickups).
- Time to assignment: p50 822 s, p95 2,555 s. The fleet saturates as planned: all 10 boats
  busy, 255 boat legs past the waiting threshold, while 31 road vehicles stood idle.
- Shelters: UC College 102 of 600, Taluk Hospital 110 of 120, Town Hall 6 of 250; the
  flooded Manappuram depot received no one.
- Sanity checks: NH 544 closed (386 trunk segments); Town Hall and UC College usable as
  drop-offs; Manappuram under water. The most affected local bodies were Kalamassery (64
  incidents), Kadungalloor (35), Nedumbassery (27), Keezhmadu (25), Alangad and
  Chengamanad (23 each).

**Findings:**

1. **Head-of-line blocking in the matcher.** The matcher looks at the first 200 queued
   tasks (`MATCHER_BATCH_CAP`). Boat legs waiting for a free boat filled that window, so
   54 later road pickups were never even looked at: not converted, not assigned, not
   escalated, while road vehicles were idle. Conversions fell from about 15 a minute to 1
   or 2. Tasks that no vehicle can *ever* carry were kept out of the window; tasks whose
   vehicles were merely *busy* were not. **Fixed** (2026-12-11): the cap now applies per
   vehicle type, because tasks of different types never compete for the same vehicle.
2. **Headcount rising after the plan** (see dry run 3): 7 road legs escalated
   `NO_ELIGIBLE_VEHICLE`, all on incidents whose repeat callers raised the headcount to 5
   or 6 after conversion. **Fixed** (2026-12-11): every road leg stores its `persons`,
   and the matcher's top-up adds a road leg to the same staging point for the people not
   covered, waiting on the same trigger.

**Canonical run 2** (`aluva2018-r2`, 2026-12-14, **kept**; the knowledge graph is built
on this run; results in `docs/results/aluva2018-r2.json`; same scenario and seed, after
both fixes):

| | Run 1 (`aluva2018`) | Run 2 (`aluva2018-r2`) |
|---|---|---|
| Incidents (after repeat callers) | 355 | 354 |
| Boat missions | 298 (264 terminal, 34 island) | **351** (302 terminal, 49 island) |
| Road pickups never looked at | 54 | **0** |
| Road legs escalated for group size | 7 | **0** (23 road legs added for rising headcounts) |
| Completed within the 30-min drain | 57 | 60 |
| Time to assignment p50 / p95 | 822 / 2,555 s | 895 / 2,703 s |
| Boat legs past the waiting threshold | 255 | 259 |

- Every task was handled: 351 incidents became boat missions, 3 were served by road. The 24
  `NO_SURFACE_ROUTE` escalations were all converted later, once boats had moved.
- Waits are slightly longer than in run 1 because 53 more victims now wait for one of the
  10 boats instead of waiting unseen. The bottleneck is the boat fleet, which is the
  expected and honest result for a 2018-scale flood with a 10-boat demo fleet.
- Taluk Hospital filled up (120 of 120); UC College took 119 of 600.

## Stage 6: the knowledge layer (2026-12-14)

Plan: `docs/internal/knowledge-graph-plan-2026-12-14.md` (owner-approved: same Neo4j
database, `IN_AREA` links on junctions, Cypher templates only, CLI and console panel).

- `crisisgraph-events graph load --run-results docs/results/aluva2018-r2.json
  --code-commit b0b4744` loads 163 places, 29 local bodies, 21,252 junction links, 105
  place bindings and the run record in about one second, then checks the result. Details
  in `docs/geospatial-data-engineering.md`, "Knowledge layer".
- The run record keeps two commits: `de6ec7c` from the results file, and `b0b4744`, the
  code the binary actually ran (the matcher fixes were built before they were
  committed).
- Check on the real data: all 354 incidents of the run resolve to a local body. First
  query: Kalamassery had the most SOS (69, 64 incidents, 2 completed), then Kadungalloor
  (42, 35, 14).
- **Templates** (`kg_queries.py`): `area_summary`, `wait_times`, `shelter_load`,
  `boat_missions`, `escalations`, `duplicates`, `incident`, `closed_roads`, plus
  `resolve_place` (exact name or alias, a whole word of a name, then spelling variants for
  names of six letters or more; a local body wins for area questions; several matches mean
  ask back). Each runs in a read transaction with a 10 s timeout and returns its rows
  with a definition of every figure. All counts, sums and the shelter fill time are
  computed in Cypher; only the two percentiles are taken in code from the query's own
  list of waits.
- On the run, all eight answer in under half a second. Examples: Taluk Hospital started
  with 4 beds taken, the run reserved 116 and it filled at 12:59:13, 58 minutes in; every
  road segment at Town Hall (6) and the Manappuram depot (2) was closed, and neither
  received anyone. NH 544: 206 of its 323 directed segments closed from the first wave.
- 8 tests on a hand-built run (every expected number worked out by hand), including a
  write attempt refused by the read transaction; mutation-checked on the fill rule.
- **Evaluation set** (`events/eval/`, tracked; synthetic data only): `kg-questions.jsonl`
  holds the 32 frozen questions (owner, 2026-12-14: A8 dropped, English only) with the
  template calls that answer each; `kg-gold-aluva2018-r2.json` holds the gold facts,
  produced by `crisisgraph-events graph gold`. The retrieval flow never reads the gold
  file. The incidents in F1, F2 and H1 are picked by a fixed rule (the first matching
  incident ID). A cross-check against the Rust surge tool's own results (SOS total, boat
  missions, incidents, repeat callers) passes.
- Computing the gold found one more bug: the single-incident template looked for bed
  reservations on the shelter, as the shelter template had; it now reads `:Reservation`
  nodes, and its test checks the drop-off.
- Some gold facts carry their own caveat, and the scoring will check the answer states
  it: STABLE calls had a 1 s median wait, but only 2 of 49 got a vehicle; the slowest
  area, Kalady, had one assigned incident.
- **The flow** (`kg_ask.py`, `crisisgraph-events ask "…" [--json]`): a LangGraph
  `StateGraph` with five nodes: `route` (the model picks up to three template calls, or
  refuses, or asks back), `resolve` (place names to IDs by code; a local body for area
  arguments, a point for "near"), `run` (read transactions), `answer` (the model writes
  from the rows), `check` (code: every number in the answer must be in the rows, every
  cited record must exist; one retry with the problems listed, then the rows are returned
  as they are, marked unchecked). Code adds minutes beside every duration and India time
  beside every timestamp, so the model never converts anything.
- Models: `gemini-3.5-flash` (temperature 0, JSON output), Groq `openai/gpt-oss-120b` as
  the fallback. Only the synthetic run's rows are sent.
- 13 flow tests with a scripted model (no network): the retry and the fallback, an
  invented number, an unknown record, refusals that run nothing, unknown or ambiguous
  places, a template name the model made up.
- Spot checks on questions outside the frozen set (the set is not used for tuning):
  "How full did Taluk Hospital get?" is answered with 120 of 120 and the fill time; one
  question about boat missions "in Kunnukara" was routed to the distance template and
  answered as "near Kunnukara" (truthful, but not what was asked). The evaluation will
  measure how often routing misses like this happen.
- **Console panel** ("Ask the run", step 4b): `crisisgraph-events serve` (standard-library
  HTTP server on `127.0.0.1:8766`; the rows stay in the service, the console gets the
  answer, the queries used, the checks and the model trace). The Rust api role proxies
  `POST /api/v1/ask` behind any operator token and checks the length (500 characters).
  Each model call has a 20 s limit, so a slow Gemini falls back to Groq instead of
  blocking. Tested: 4 service tests, 1 Rust proxy test (no token, bad token, empty or
  long question, forwarding with the operator ID, service down → 503; removing the token
  check makes it fail), and a headless-browser run of the page.
- During that run Gemini answered 503 and 504 (high demand); Groq answered, and the
  trace on the page shows it. The evaluation must record which model answered each
  question.
- **Evaluation tooling** (step 5, `kg_score.py`, `crisisgraph-events graph eval --model
  gemini|groq`): scored by code, never by a model. Each question lists the facts a
  correct answer states, taken from the gold file (a duration in seconds or minutes, a
  time in UTC or IST, caveat words such as "estimate"); a question passes when the
  outcome is right and every fact is there. Routing (did the flow pick an expected
  template call) is reported beside it. One model per run, no fallback, so a score never
  mixes models. The baseline is the same model with no graph access.
- The result file is written after every question and a rerun resumes it: the first full
  run on Groq hit the free tier's limit of 100 requests a day and, written only at the
  end, lost what it had. A quota that will not reset soon (a 429 asking to wait over
  2 minutes) now stops the run instead of retrying.
- A full run needs about 100 to 130 requests, more than Groq's daily cap; on Groq alone
  the flow and the baseline run on different days. Gemini answered 503, 504 or timed out
  on every check on 14 and 17 December.
- Gemini's free tier allows 20 requests a day (429 `RESOURCE_EXHAUSTED`,
  `generate_content_free_tier_requests`), not enough for one evaluation. A run on 17–18
  December used it up and lost its network for part of the night; every question
  errored, and the first runner saved those as scored failures. A question that fails
  on every try now stops the run unscored, and Gemini's daily-quota 429 stops it like
  Groq's. The run was discarded. `graph eval --timeout` (default 60 s) and
  `--attempts` (default 5) apply to evaluation runs only; the console keeps 20 s.
- **Row budget:** the escalations rows (50 tasks) made a 9,600-token request, and Groq's
  free tier refuses requests over 8,000 tokens (413). Nothing bounded what went to the
  model; now rows over 12,000 characters are trimmed from the end of the longest list,
  totals kept whole, and the rows say "first N of M rows shown". The budget was set from
  measured payloads: every question answered before the change was under 6,700
  characters, so only E1 is trimmed.
- **Run r1, Groq `gpt-oss-120b`, 2026-12-18** (`events/eval/kg-eval-aluva2018-r2-groq-r1.json`;
  Gemini's free tier, 20 requests a day, could not carry a run):

  | | Automatic score | By hand |
  |---|---|---|
  | All 32 questions | 25 passed | 27 correct, 1 correct without the area, 2 partial, 1 ambiguous, 1 wrong |
  | 5 that must be declined | 5 declined | |
  | Routed to an expected query | 26 of 27 | |
  | Facts stated | 69 of 80 | |
  | Answer time | p50 2.5 s, max 6.5 s | |

  No answer contained an invented number, an invented record or a route. Real misses:
  the Manappuram question was routed to the area query and asked back (C3); two answers
  left out a caveat or a count (B2, B3). Three automatic failures are correct answers the
  scorer cannot read ("six" in words, 259 + 9 + 1 for 269, the area not named); one
  question (A4, "still waiting") fits two real figures. The gold and the scorer were not
  changed after seeing the results; the hand review is stored in the result file.
- **Baseline** (2026-12-19, the same model and questions, no graph access): 0 of the 27
  answerable questions answered; 26 answers said the data was not available, one
  declined; no figures were invented. It declined 4 of the 5 refusal questions and said
  it lacked the data for the fifth. Its 2 "facts found" are place names echoed from the
  question. The graph is what turns these questions from unanswerable into answered and
  checked.
- Not done: a run on Gemini (the intended model) needs a paid tier; the C3 routing miss
  is left as measured.


```bash
cd events && pytest -q && ruff check .    # 141 tests; 10 use a throwaway TEST- dataset in Neo4j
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
- The flood extent is modelled (HAND, 8 m, FABDEM), not observed. HAND assumes the same
  rise everywhere above the local river. It ignores flow dynamics: backwater from the
  estuary, embankments, and rain or drain flooding on high ground (the SH 16 failure).
- FABDEM's buildings and forest removal is itself a model, with errors of a few metres in
  dense towns.
- The FABDEM-derived extent is CC BY-NC-SA 4.0.
