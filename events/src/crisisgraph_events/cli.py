"""crisisgraph-events: register sources and validate claims.

crisisgraph-events hash      --sources S [--root R]           record missing hashes
crisisgraph-events validate  --sources S --claims C [--root R] [--show-pages]
crisisgraph-events places    build|check|bind   (gazetteer, stage 3; see --help)
crisisgraph-events flood     hand|calibrate|segments|reach|areas   (stage 4b; needs the `flood` extra)
crisisgraph-events scenario  plan   (hazard waves and SOS for the surge tool; synthetic)
crisisgraph-events graph     load|check|gold|eval   (knowledge layer in Neo4j; needs the `graph` extra)
crisisgraph-events ask       "question"   (answers from the kept run, read-only; needs the `graph` extra)
crisisgraph-events serve     [--port 8766] (the same, on 127.0.0.1 for the console's Ask panel)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC
from pathlib import Path

from . import binding as bd
from . import gazetteer as gz
from . import osm_places
from .models import ReviewMode
from .review import approve, sheet
from .validate import Report, load_sources, sha256_file, validate


def _hash(args: argparse.Namespace) -> int:
    report = Report()
    sources = load_sources(args.sources, report)
    if report.errors:
        print("\n".join(report.errors), file=sys.stderr)
        return 1
    rows = []
    for s in sources.values():
        row = s.model_dump(mode="json")
        for rel_key, hash_key in (("file_path", "sha256"), ("text_path", "text_sha256")):
            rel = row[rel_key]
            if rel and row[hash_key] is None:
                row[hash_key] = sha256_file(args.root / rel)
                print(f"hashed {s.source_id} {rel_key}")
        rows.append(row)
    args.sources.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    return 0


def _validate(args: argparse.Namespace) -> int:
    report = validate(args.sources, args.claims, args.root)
    for e in report.errors:
        print(f"ERROR   {e}")
    for w in report.warnings:
        print(f"WARN    {w}")
    if args.show_pages:
        for cid, g in sorted(report.grounding.items()):
            mark = "ok " if g.found else "BAD"
            print(f"{mark} {cid} pdf page {','.join(map(str, g.pages)) or '-'}")
    print("\nclaims:", ", ".join(f"{k} {v}" for k, v in sorted(report.counts.items())))
    print("result:", "pass" if report.ok else f"fail ({len(report.errors)} errors)")
    return 0 if report.ok else 1


def _approve(args: argparse.Namespace) -> int:
    ids = [i.strip() for i in args.ids.split(",") if i.strip()]
    problems = approve(args.sources, args.claims, args.root, ids, args.by, ReviewMode(args.mode))
    for p in problems:
        print(f"REFUSED {p}")
    if not problems:
        print(f"verified {len(ids)} claims ({args.mode} review by {args.by})")
    return 1 if problems else 0


def _places_build(args: argparse.Namespace) -> int:
    from shapely.geometry import Polygon

    ring = gz.load_boundary(args.boundary)
    boundary = Polygon(ring)
    m = args.margin_deg
    x1, y1, x2, y2 = boundary.bounds
    if not args.skip_clip:
        osm_places.clip(args.pbf, (x1 - m, y1 - m, x2 + m, y2 + m), args.extract_dir)
    ex = osm_places.load_extract(args.extract_dir, args.label)
    generated, areas = osm_places.build(ex, boundary, args.district)
    report = gz.GazetteerReport()
    curated = gz.load_places(args.curated, report)
    if report.errors:
        print("\n".join(report.errors), file=sys.stderr)
        return 1
    places = osm_places.merge(generated, curated)
    args.out.write_text(
        "".join(
            json.dumps(p.model_dump(mode="json", exclude_none=True), ensure_ascii=False) + "\n"
            for p in places
        ),
        encoding="utf-8",
    )
    args.areas.write_text(json.dumps(areas, ensure_ascii=False), encoding="utf-8")
    print(f"{len(generated)} generated, {len(curated)} curated, {len(places)} places")
    print(f"{len(areas['features'])} local body areas -> {args.areas}")
    return 0


def _places_check(args: argparse.Namespace) -> int:
    report = gz.GazetteerReport()
    places = gz.load_places(args.places, report)
    report.errors += gz.check(places, gz.load_boundary(args.boundary)).errors
    report.warnings += gz.check(places, gz.load_boundary(args.boundary)).warnings
    g = gz.Gazetteer(places)
    if args.claims:
        report.errors += gz.check_claim_places(g, args.claims)
    for e in report.errors:
        print(f"ERROR   {e}")
    for w in report.warnings:
        print(f"WARN    {w}")
    counts: dict[str, int] = {}
    for p in places:
        key = p.resolution.value + (" (approximate)" if p.approximate else "")
        counts[key] = counts.get(key, 0) + 1
    print("\nplaces:", len(places), "|", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    unresolved = [p.place_id for p in places if p.resolution is gz.Resolution.UNRESOLVED]
    if unresolved:
        print("unresolved:", ", ".join(unresolved))
    print("result:", "pass" if report.ok else f"fail ({len(report.errors)} errors)")
    return 0 if report.ok else 1


def _graph_layer(args: argparse.Namespace):
    from . import kg_layer as kg

    ff = args.floods
    run = None
    if args.run_results:
        results = json.loads(args.run_results.read_text(encoding="utf-8"))
        run = kg.run_record(results, str(args.run_results), args.code_commit)
    layer = kg.build_layer(
        dataset=args.dataset,
        places=kg.read_jsonl(ff / "places.jsonl"),
        local_bodies=json.loads((ff / "local-bodies.geojson").read_text(encoding="utf-8")),
        junction_areas=json.loads((ff / "bindings" / "junction-local-body.json").read_text(encoding="utf-8")),
        place_bindings=kg.read_jsonl(ff / "bindings" / "place-bindings.jsonl"),
        run=run,
    )
    return kg, layer


def _graph(args: argparse.Namespace) -> int:
    try:
        kg, layer = _graph_layer(args)
        driver = kg.connect(args.env)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    with driver:
        if args.graph_cmd == "load":
            kg.load(driver, layer)
            print("loaded:", ", ".join(f"{k} {v}" for k, v in layer.counts().items()))
        failures = kg.check(driver, layer)
    for f in failures:
        print(f"CHECK FAILED {f}", file=sys.stderr)
    print("check:", "pass" if not failures else f"fail ({len(failures)})")
    return 0 if not failures else 1


def _graph_gold(args: argparse.Namespace) -> int:
    import subprocess
    from datetime import datetime

    from . import kg_eval as ev
    from . import kg_layer as kg
    from . import kg_queries as kq

    results_file = json.loads(args.run_results.read_text(encoding="utf-8"))
    run_id = results_file["scenario"]["run_id"]
    with kg.connect(args.env) as driver:
        gold = ev.compute_gold(driver, kq.Scope(run_id, dataset=args.dataset))
    failures = ev.cross_check(gold, results_file)
    for f in failures:
        print(f"CROSS-CHECK FAILED {f}", file=sys.stderr)
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=False).stdout.strip()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "kg-questions.jsonl").write_text(ev.questions_jsonl(), encoding="utf-8")
    doc = {"run_id": run_id, "dataset": args.dataset, "git_commit": commit,
           "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
           "note": "gold answers; the retrieval flow never reads this file", "answers": gold}
    out = args.out_dir / f"kg-gold-{run_id}.json"
    out.write_text(json.dumps(doc, indent=1, default=str) + "\n", encoding="utf-8")
    print(f"{len(gold)} gold answers -> {out}; cross-check:", "pass" if not failures else "FAIL")
    return 0 if not failures else 1


def _ask(args: argparse.Namespace) -> int:
    from . import kg_ask as ka
    from . import kg_layer as kg
    from . import kg_queries as kq

    brain = ka.Brain.from_env(args.env)
    with kg.connect(args.env) as driver:
        state = ka.ask(args.question, ka.live_deps(driver, kq.Scope(args.run_id, dataset=args.dataset), brain))
    if args.json:
        print(json.dumps({**state, "model_calls": brain.calls}, indent=1, default=str))
    else:
        print(state.get("answer") or state.get("reason") or "")
        if state.get("records"):
            print("\nrecords:", ", ".join(state["records"]))
        used = ", ".join(f"{c['template']}({json.dumps(c['args'])})" for c in state.get("resolved") or [])
        print(f"\n[{state.get('outcome')}] {used}".rstrip())
    return 0 if state.get("outcome") != "error" else 1


def _graph_eval(args: argparse.Namespace) -> int:
    from datetime import datetime

    from . import kg_layer as kg
    from . import kg_queries as kq
    from . import kg_score as sc

    gold_doc = json.loads(args.gold.read_text(encoding="utf-8"))
    qids = args.only.split(",") if args.only else None
    tag = args.tag or datetime.now(UTC).strftime("%Y-%m-%d")
    out = args.out_dir / f"kg-eval-{gold_doc['run_id']}-{args.model}-{tag}{'-partial' if qids else ''}.json"
    header = {"run_id": gold_doc["run_id"], "model": args.model, "tag": tag, "gold_commit": gold_doc["git_commit"],
              "partial": bool(qids), "timeout_s": args.timeout}
    with kg.connect(args.env) as driver:
        doc = sc.run_eval(driver, kq.Scope(gold_doc["run_id"], dataset=gold_doc["dataset"]), gold_doc["answers"],
                          args.env, args.model, qids, not args.no_baseline, args.pause, out, header,
                          timeout_s=args.timeout, attempts=args.attempts)
    print(json.dumps(doc["summary"], indent=1))
    print(f"-> {out} ({'complete' if doc.get('complete') else 'INCOMPLETE: rerun to continue'})")
    return 0 if doc.get("complete") else 2


def _places_bind(args: argparse.Namespace) -> int:
    report = gz.GazetteerReport()
    places = gz.load_places(args.places, report)
    if report.errors:
        print("\n".join(report.errors), file=sys.stderr)
        return 1
    b = bd.bind(places, args.junctions, args.segments, args.areas, args.raw_osm)
    bd.write(b, args.out_dir)
    n_junctions = len(json.loads(args.junctions.read_text(encoding="utf-8"))["features"])
    print(f"junctions in a local body: {len(b.junction_body)} of {n_junctions}")
    print(f"point places bound to a junction: {len(b.place_junction)}")
    for pid, segs in b.road_segments.items():
        print(f"road {pid}: {len(segs)} segments")
    for u in b.unbound:
        print(f"UNBOUND {u}")
    for p in b.problems:
        print(f"ERROR   {p}")
    print("result:", "pass" if not b.problems else f"fail ({len(b.problems)} errors)")
    return 0 if not b.problems else 1


def _flood_hand(args: argparse.Namespace) -> int:
    from . import flood

    st = flood.build_hand(args.dem, args.osm_dir, args.out)
    print(f"cells: valid {st.valid}, to river {st.to_river}, to edge {st.to_edge}, "
          f"unreached {st.unreached}; median HAND {st.p50:.1f} m -> {args.out}")
    return 0 if st.unreached == 0 else 1


def _flood_calibrate(args: argparse.Namespace) -> int:
    from . import flood

    targets = flood.load_targets(args.targets)
    places = {p.place_id: p.model_dump(mode="json") for p in gz.load_places(args.places, gz.GazetteerReport())}
    roads = {}
    for line in (args.bindings / "place-bindings.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("segment_ids"):
            roads[row["place_id"]] = row["segment_ids"]
    inp = flood.prepare_calibration(targets, args.hand, places, args.areas, roads, args.segments,
                                    args.buildings)
    thresholds = [float(t) for t in range(args.min, args.max + 1)]
    print("thr  " + "  ".join(t.target_id for t in targets) + "  passes")
    for thr in thresholds:
        res = flood.evaluate(targets, inp, thr)
        cells = "  ".join(("pass" if res[t.target_id] else "FAIL").center(len(t.target_id)) for t in targets)
        print(f"{thr:4.0f}  {cells}  {sum(res.values())}/{len(targets)}")
    best = flood.valid_interval(targets, inp, thresholds)
    runs: list[list[float]] = []
    for b in best:
        if runs and b - runs[-1][-1] == 1.0:
            runs[-1].append(b)
        else:
            runs.append([b])
    n_best = sum(flood.evaluate(targets, inp, best[0]).values())
    print(f"most targets passed ({n_best}/{len(targets)}):",
          "; ".join(f"{r[0]:g} to {r[-1]:g} m" if len(r) > 1 else f"{r[0]:g} m" for r in runs))
    for r in runs:
        failed = [k for k, ok in flood.evaluate(targets, inp, r[0]).items() if not ok]
        print(f"  {r[0]:g} to {r[-1]:g} m fails: {', '.join(failed) or 'none'}")
    for place, v in inp.point_hand.items():
        print(f"HAND around {place}: {v:.1f} m")
    return 0


def _flood_segments(args: argparse.Namespace) -> int:
    from . import flood

    body = json.loads((args.bindings / "junction-local-body.json").read_text(encoding="utf-8"))
    rows = flood.segment_flood(args.hand, args.segments, args.threshold, body)
    flood.write_jsonl(rows, args.out)
    for cut in (0.0, 0.3, 1.0, 3.0):
        n = sum(r.max_depth_m > cut for r in rows)
        print(f"depth > {cut:.1f} m: {n} of {len(rows)} directed segments")
    return 0


def _flood_areas(args: argparse.Namespace) -> int:
    from . import areas

    levels = [float(x) for x in args.levels.split(",")]
    built = areas.build_areas(args.hand, levels, args.min_depth)
    areas.write([row for row, _ in built], args.out)
    for _, st in built:
        print(f"wave {st.wave}  level {st.level_m:g} m  {st.area_km2} km2  {st.polygons} polygons  "
              f"{st.holes} holes  {st.vertices} vertices  {st.bytes / 1e6:.2f} MB")
    print(f"wrote {args.out}")
    return 0


def _flood_reach(args: argparse.Namespace) -> int:
    from . import flood, reach

    rows = [json.loads(x) for x in args.segment_flood.read_text(encoding="utf-8").splitlines()]
    closed = {r["segment_id"] for r in rows if r["max_depth_m"] > args.close_depth}
    raster = flood.HandRaster(args.hand)
    wet = set()
    for f in json.loads(args.junctions.read_text(encoding="utf-8"))["features"]:
        lon, lat = f["geometry"]["coordinates"]
        v = raster.at(*raster.native(lon, lat))
        if not math.isnan(v) and v < args.threshold:
            wet.add(f["properties"]["junction_id"])
    hubs = json.loads(args.hubs.read_text(encoding="utf-8"))["hubs"]
    rep = reach.gate(reach.load_edges(args.segments), {h: v["junction"] for h, v in hubs.items()},
                     hubs, closed, wet)
    print(f"closed segments (depth > {args.close_depth} m): {len(closed)}")
    print(f"junctions: {rep.junctions}; under water: {rep.wet_junctions}")
    for h in rep.hubs:
        print(f"  {h.hub:20} {h.asset:9} vehicles {h.vehicles:2}  reaches {h.reaches:6} junctions"
              f"{'  (hub under water)' if h.hub_flooded else ''}")
    for a in reach.ASSETS:
        print(f"servable by {a}: {rep.servable[a]} junctions ({rep.servable_wet[a]} of them under water)")
    print(f"under-water junctions no road vehicle can serve (boat candidates): {rep.wet_road_cut}")
    return 0


def _scenario_plan(args: argparse.Namespace) -> int:
    from . import flood
    from . import scenario as sc

    rows = [json.loads(x) for x in args.segment_flood.read_text(encoding="utf-8").splitlines()]
    seg_min = {r["segment_id"]: r["min_hand_m"] for r in rows}
    outs = {r["from_junction_id"] for r in rows}
    ins = {r["to_junction_id"] for r in rows}
    raster = flood.HandRaster(args.hand)
    j_hand, j_xy = {}, {}
    for f in json.loads(args.junctions.read_text(encoding="utf-8"))["features"]:
        lon, lat = f["geometry"]["coordinates"]
        jid = f["properties"]["junction_id"]
        j_hand[jid] = raster.at(*raster.native(lon, lat))
        j_xy[jid] = (lat, lon)
    body = json.loads((args.bindings / "junction-local-body.json").read_text(encoding="utf-8"))
    places = {p.place_id: p for p in gz.load_places(args.places, gz.GazetteerReport())}
    named = []
    for line in (args.bindings / "place-bindings.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        p = places.get(row["place_id"])
        if row.get("junction_id") and p is not None and p.point is not None:
            named.append((p.name, p.point.lat, p.point.lon))
    p = sc.plan(junction_hand=j_hand, junction_xy=j_xy, junction_body=body, routable=outs & ins,
                segment_min_hand=seg_min, named_places=sorted(named), n_reports=args.reports,
                seed=args.seed, close_depth_m=args.close_depth)
    sc.write(p, args.out_dir)
    print(json.dumps(sc.summary(p), indent=2, ensure_ascii=False))
    print(f"-> {args.out_dir}/hazard-plan.jsonl, {args.out_dir}/sos-plan.jsonl")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crisisgraph-events")
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hash")
    h.add_argument("--sources", type=Path, required=True)
    h.add_argument("--root", type=Path, default=Path.cwd())
    v = sub.add_parser("validate")
    v.add_argument("--sources", type=Path, required=True)
    v.add_argument("--claims", type=Path, required=True)
    v.add_argument("--root", type=Path, default=Path.cwd())
    v.add_argument("--show-pages", action="store_true")
    for name in ("sheet", "approve"):
        x = sub.add_parser(name)
        x.add_argument("--sources", type=Path, required=True)
        x.add_argument("--claims", type=Path, required=True)
        x.add_argument("--root", type=Path, default=Path.cwd())
        if name == "approve":
            x.add_argument("--ids", required=True)
            x.add_argument("--by", required=True)
            x.add_argument("--mode", choices=[m.value for m in ReviewMode], required=True)
    pl = sub.add_parser("places").add_subparsers(dest="places_cmd", required=True)
    b = pl.add_parser("build", help="generate places from OSM and merge the curated ones")
    b.add_argument("--pbf", type=Path, required=True)
    b.add_argument("--boundary", type=Path, required=True)
    b.add_argument("--curated", type=Path, required=True)
    b.add_argument("--extract-dir", type=Path, required=True)
    b.add_argument("--label", required=True, help='e.g. "Geofabrik southern-zone 2026-12-08"')
    b.add_argument("--district", default="ernakulam")
    b.add_argument("--margin-deg", type=float, default=0.03)
    b.add_argument("--skip-clip", action="store_true", help="reuse the extract in --extract-dir")
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--areas", type=Path, required=True)
    c = pl.add_parser("check", help="integrity, boundary, and the places claims name")
    c.add_argument("--places", type=Path, required=True)
    c.add_argument("--boundary", type=Path, required=True)
    c.add_argument("--claims", type=Path)
    bb = pl.add_parser("bind", help="bind places to the imported road graph (stage 4)")
    bb.add_argument("--places", type=Path, required=True)
    bb.add_argument("--areas", type=Path, required=True)
    bb.add_argument("--junctions", type=Path, required=True)
    bb.add_argument("--segments", type=Path, required=True)
    bb.add_argument("--raw-osm", type=Path, required=True)
    bb.add_argument("--out-dir", type=Path, required=True)
    fl = sub.add_parser("flood").add_subparsers(dest="flood_cmd", required=True)
    fh = fl.add_parser("hand", help="HAND raster by least-cost priority flood (ED-12)")
    fh.add_argument("--dem", type=Path, required=True)
    fh.add_argument("--osm-dir", type=Path, required=True, help="rivers-utm.geojson, water-utm.geojson")
    fh.add_argument("--out", type=Path, required=True)
    fc = fl.add_parser("calibrate", help="test thresholds against the record's statements")
    fc.add_argument("--hand", type=Path, required=True)
    fc.add_argument("--targets", type=Path, required=True)
    fc.add_argument("--places", type=Path, required=True)
    fc.add_argument("--areas", type=Path, required=True)
    fc.add_argument("--bindings", type=Path, required=True, help="directory from `places bind`")
    fc.add_argument("--segments", type=Path, required=True)
    fc.add_argument("--buildings", type=Path, help="building footprints in the HAND raster's CRS")
    fc.add_argument("--min", type=int, default=2)
    fc.add_argument("--max", type=int, default=20)
    fs = fl.add_parser("segments", help="flood depth and wet share per directed segment")
    fs.add_argument("--hand", type=Path, required=True)
    fs.add_argument("--segments", type=Path, required=True)
    fs.add_argument("--threshold", type=float, required=True)
    fs.add_argument("--bindings", type=Path, required=True)
    fs.add_argument("--out", type=Path, required=True)
    fr = fl.add_parser("reach", help="what the road fleet can still reach (plan step A3)")
    fr.add_argument("--segment-flood", type=Path, required=True)
    fr.add_argument("--segments", type=Path, required=True)
    fr.add_argument("--junctions", type=Path, required=True)
    fr.add_argument("--hand", type=Path, required=True)
    fr.add_argument("--threshold", type=float, required=True)
    fr.add_argument("--close-depth", type=float, default=0.3)
    fr.add_argument("--hubs", type=Path, required=True)
    fa = fl.add_parser("areas", help="flood-area polygons per wave for the surge tool (M11)")
    fa.add_argument("--hand", type=Path, required=True)
    fa.add_argument("--levels", default="5,7,8", help="water level of each wave, metres of HAND")
    fa.add_argument("--min-depth", type=float, default=0.3, help="same as the scenario's road closure depth")
    fa.add_argument("--out", type=Path, required=True)
    sp = sub.add_parser("scenario").add_subparsers(dest="scenario_cmd", required=True)
    spp = sp.add_parser("plan", help="hazard waves and SOS plan for the surge tool (synthetic)")
    spp.add_argument("--segment-flood", type=Path, required=True)
    spp.add_argument("--junctions", type=Path, required=True)
    spp.add_argument("--hand", type=Path, required=True)
    spp.add_argument("--bindings", type=Path, required=True)
    spp.add_argument("--places", type=Path, required=True)
    spp.add_argument("--reports", type=int, default=400)
    spp.add_argument("--seed", type=int, default=2018)
    spp.add_argument("--close-depth", type=float, default=0.3)
    spp.add_argument("--out-dir", type=Path, required=True)
    gr = sub.add_parser("graph").add_subparsers(dest="graph_cmd", required=True)
    for name, help_ in (("load", "rebuild the knowledge layer in Neo4j, then check it"),
                        ("check", "check the knowledge layer against the input files")):
        g = gr.add_parser(name, help=help_)
        g.add_argument("--floods", type=Path, default=Path("docs/internal/aluva-floods"),
                       help="folder with places.jsonl, local-bodies.geojson and bindings/")
        g.add_argument("--dataset", default="aluva-periyar-pilot")
        g.add_argument("--run-results", type=Path, help="results JSON of the kept surge run")
        g.add_argument("--code-commit", help="commit of the code the run actually ran")
        g.add_argument("--env", type=Path, default=Path(".env"), help="NEO4J_* settings (never printed)")
    gg = gr.add_parser("gold", help="gold answers for the frozen evaluation questions")
    gg.add_argument("--run-results", type=Path, required=True)
    gg.add_argument("--dataset", default="aluva-periyar-pilot")
    gg.add_argument("--out-dir", type=Path, default=Path("events/eval"))
    gg.add_argument("--env", type=Path, default=Path(".env"))
    ak = sub.add_parser("ask", help="ask the knowledge graph about the kept run (read-only)")
    ak.add_argument("question")
    ak.add_argument("--run-id", default="aluva2018-r2")
    ak.add_argument("--dataset", default="aluva-periyar-pilot")
    ak.add_argument("--json", action="store_true", help="the full trace: route, calls, rows, checks")
    ak.add_argument("--env", type=Path, default=Path(".env"))
    sv = sub.add_parser("serve", help="the ask flow as a localhost service for the console")
    sv.add_argument("--port", type=int, default=8766)
    sv.add_argument("--run-id", default="aluva2018-r2")
    sv.add_argument("--dataset", default="aluva-periyar-pilot")
    sv.add_argument("--env", type=Path, default=Path(".env"))
    ge = gr.add_parser("eval", help="score the ask flow on the frozen questions, with a no-graph baseline")
    ge.add_argument("--model", choices=["gemini", "groq"], required=True, help="one model, no fallback")
    ge.add_argument("--gold", type=Path, default=Path("events/eval/kg-gold-aluva2018-r2.json"))
    ge.add_argument("--out-dir", type=Path, default=Path("events/eval"))
    ge.add_argument("--only", help="comma-separated question IDs (a partial run)")
    ge.add_argument("--no-baseline", action="store_true")
    ge.add_argument("--pause", type=float, default=3.0, help="seconds between questions (rate limits)")
    ge.add_argument("--timeout", type=float, default=60, help="seconds per model call (the console uses 20)")
    ge.add_argument("--attempts", type=int, default=5, help="tries per question when the model errors")
    ge.add_argument("--tag", help="names the result file (default: today); the same tag resumes a run")
    ge.add_argument("--env", type=Path, default=Path(".env"))
    args = ap.parse_args(argv)
    if args.cmd == "ask":
        return _ask(args)
    if args.cmd == "serve":
        from . import kg_serve

        kg_serve.serve(args.port, args.run_id, args.dataset, args.env)
        return 0
    if args.cmd == "graph":
        if args.graph_cmd == "eval":
            return _graph_eval(args)
        return _graph_gold(args) if args.graph_cmd == "gold" else _graph(args)
    if args.cmd == "scenario":
        return _scenario_plan(args)
    if args.cmd == "flood":
        cmds = {"hand": _flood_hand, "calibrate": _flood_calibrate, "segments": _flood_segments,
                "reach": _flood_reach, "areas": _flood_areas}
        return cmds[args.flood_cmd](args)
    if args.cmd == "places":
        cmds = {"build": _places_build, "check": _places_check, "bind": _places_bind}
        return cmds[args.places_cmd](args)
    if args.cmd == "sheet":
        print(sheet(args.sources, args.claims, args.root))
        return 0
    return {"hash": _hash, "validate": _validate, "approve": _approve}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
