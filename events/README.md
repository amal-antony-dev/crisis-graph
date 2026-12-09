# crisisgraph-events

Stages 0–2 of the event data pipeline: a registry of sources, claims taken from them, and
checks that every claim's quote really appears in its source.

The rule: a model may find a source or suggest a claim, but a claim is verified only when
code finds its verbatim quote (and its number) in the source text and a person approves it.
A model-written report can never be the source a claim is verified against.

```bash
uv venv && uv pip install -e '.[dev]'

crisisgraph-events hash     --sources sources.jsonl                 # record missing sha256
crisisgraph-events validate --sources sources.jsonl --claims claims.jsonl [--show-pages]
crisisgraph-events sheet    --sources sources.jsonl --claims claims.jsonl > review.md
crisisgraph-events approve  --sources sources.jsonl --claims claims.jsonl \
    --ids C2018-0001,C2018-0002 --by owner --mode batch|individual
```

Run the commands from the repository root: paths in `sources.jsonl` are relative to it.

What `validate` checks:

- schema (typed models, known units, times with an offset);
- source files unchanged since they were registered (sha256);
- every quote found in its source text, ignoring only layout (line breaks, spaces,
  hyphenation at line ends, case, thousands separators); a quote split by table layout is
  written as fragments joined by ` … `, which must appear in order and close together;
- the claim's number appears in its quote;
- unique IDs, known sources, mutual conflict links;
- the review gate: `verified` needs a found quote, a non-LLM source, a reviewer, a
  review mode and a scope. Scenario parameters may only cite claims reviewed one by one.

Stage 3 and 4 (places), from a Geofabrik `.osm.pbf` (needs GDAL's `ogr2ogr`):

```bash
crisisgraph-events places build --pbf P --boundary B --curated places-curated.jsonl \
    --extract-dir data/raw/osm/places-<date> --label "Geofabrik southern-zone <date>" \
    --out places.jsonl --areas local-bodies.geojson
crisisgraph-events places check --places places.jsonl --boundary B --claims claims.jsonl
crisisgraph-events places bind  --places places.jsonl --areas local-bodies.geojson \
    --junctions J --segments S --raw-osm R --out-dir bindings/
```

- Place names match **exactly** after normalisation (case, Latin diacritics, punctuation, a
  short transliteration list; Malayalam kept intact). No fuzzy match: no match is
  `unresolved`, two matches are ambiguous, and both are reported, never guessed.
- Every place has evidence; one located only by a facility named after it is `approximate`.
- Local bodies (municipalities, gram panchayats) are the area unit: they tile the pilot, and
  every junction gets one. Point places bind to their nearest junction within a tolerance.

Every claim has a `scope`: `aluva` (inside the pilot boundary), `periyar` (the river upstream
that drives the flood) or `kerala` (statewide context). Scenarios use only the first two;
`kerala` claims are context for the assistant and must be labelled as statewide.

The 2018 record itself is not in this package; it stays in `docs/internal/aluva-floods/`
until the canonical run is done.

```bash
pytest -q && ruff check .
```
