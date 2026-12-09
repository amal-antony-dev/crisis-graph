"""crisisgraph-events: register sources and validate claims.

crisisgraph-events hash      --sources S [--root R]           record missing hashes
crisisgraph-events validate  --sources S --claims C [--root R] [--show-pages]
crisisgraph-events places    build|check   (gazetteer, stage 3; see --help)
"""

from __future__ import annotations

import argparse
import json
import sys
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
    args = ap.parse_args(argv)
    if args.cmd == "places":
        cmds = {"build": _places_build, "check": _places_check, "bind": _places_bind}
        return cmds[args.places_cmd](args)
    if args.cmd == "sheet":
        print(sheet(args.sources, args.claims, args.root))
        return 0
    return {"hash": _hash, "validate": _validate, "approve": _approve}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
