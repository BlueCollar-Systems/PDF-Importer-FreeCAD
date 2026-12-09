#!/usr/bin/env python3
"""Compare two revisions of a PDF drawing set and mark what changed.

    python pdf_revision_compare.py OLD.pdf NEW.pdf --out-json changes.json --out-pdf review.pdf

Sheets pair by the sheet number in the title block (page number as a stated
fallback). Each pair is lined up (whole-sheet shift / scale) and its real
content is compared: text, lines, arcs, circles, curves and pictures. The
JSON lists every change with its bbox in PDF points on the new sheet; the
review PDF is the new revision with red clouds around each change area and
listing pages in front.

Exit codes: 0 compared, 2 a PDF could not be opened or read.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_MOD_ROOT = Path(__file__).resolve().parents[1]
if str(_MOD_ROOT) not in sys.path:
    sys.path.insert(0, str(_MOD_ROOT))

from pdfcadcore.atomic_io import atomic_write_text  # noqa: E402
from pdfcadcore.fitz_loader import PdfOpenError, sample_process_mb  # noqa: E402
from pdfcadcore.revision_compare import (  # noqa: E402
    CompareConfig,
    compare_pdfs,
    write_review_pdf,
)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Compare two revisions of a PDF drawing set by content.")
    p.add_argument("old_pdf", help="earlier revision")
    p.add_argument("new_pdf", help="later revision")
    p.add_argument("--out-json", help="write every change as JSON here")
    p.add_argument("--out-pdf", help="write the new revision with red clouds here")
    p.add_argument("--tol", type=float, default=0.5,
                   help="position tolerance in PDF points after alignment (default 0.5)")
    p.add_argument("--move-max", type=float, default=216.0,
                   help="largest shift in points still reported as a move (default 216 = 3 in)")
    p.add_argument("--group-gap", type=float, default=18.0,
                   help="changes closer than this many points share one cloud (default 18)")
    p.add_argument("--no-align", action="store_true",
                   help="compare the sheets as they are, without a shift / scale fit")
    p.add_argument("--no-images", action="store_true", help="do not compare raster pictures")
    p.add_argument("--quiet", action="store_true", help="print only the totals")
    return p


def _print_result(result: dict, quiet: bool) -> None:
    s = result["summary"]
    confirm_n = int(s.get("sheets_needing_confirmation", 0) or 0)
    confirm_suffix = f", {confirm_n} needing pairing confirmation" if confirm_n else ""
    print(f"{s['sheet_pairs']} sheet pairs, {s['sheets_changed']} changed, "
          f"{s['change_areas']} change areas, {s['changes']} changes{confirm_suffix} in {s['seconds']:.1f} s")
    if s["by_kind"]:
        print("  " + ", ".join(f"{k} {v}" for k, v in s["by_kind"].items()))
    for w in result.get("warnings", []):
        print(f"  WARNING: {w}")
    if quiet:
        return
    for e in result["pairs"]:
        confirm_tag = " [CONFIRM PAIRING]" if e.get("needs_confirmation") else ""
        print(f"- sheet {e['sheet']}: old page {e['old_page'] or '-'} -> new page "
              f"{e['new_page'] or '-'} ({e['paired_by']}) {e['status']}{confirm_tag}"
              + (f", {len(e.get('areas', []))} areas" if e.get("areas") else ""))
        if e.get("pair_note"):
            print(f"    note: {e['pair_note']}")
        al = e.get("alignment")
        if al and (al["dx"] or al["dy"] or al["scale"] != 1.0):
            print(f"    aligned by {al['method']}: scale {al['scale']}, shift "
                  f"({al['dx']}, {al['dy']}) pt, {al['matched_fraction'] * 100:.0f}% matched")
        for w in e.get("warnings", []):
            print(f"    WARNING: {w}")
        for area in e.get("areas", [])[:30]:
            print(f"    {area['label']} {area['bbox']}: {area['summary']}")
        if len(e.get("areas", [])) > 30:
            print(f"    ... {len(e['areas']) - 30} more areas in the JSON")


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    cfg = CompareConfig(tol_pt=args.tol, move_max_pt=args.move_max, group_gap_pt=args.group_gap,
                        align=not args.no_align, compare_images=not args.no_images)
    t0 = time.perf_counter()
    try:
        result = compare_pdfs(args.old_pdf, args.new_pdf, cfg,
                              progress=None if args.quiet else (lambda m: print("  ..." + m)))
    except PdfOpenError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    result["summary"]["process_mb"] = sample_process_mb()
    if args.out_json:
        atomic_write_text(args.out_json, json.dumps(result, indent=1, ensure_ascii=False) + "\n")
    listing_pages = 0
    if args.out_pdf:
        listing_pages = write_review_pdf(args.new_pdf, result, args.out_pdf)
    _print_result(result, args.quiet)
    if args.out_json:
        print(f"JSON: {args.out_json}")
    if args.out_pdf:
        print(f"Review PDF: {args.out_pdf} ({listing_pages} listing pages in front)")
    print(f"Done in {time.perf_counter() - t0:.1f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
