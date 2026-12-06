"""Real FreeCADCmd: disconnected strokes stay editable; refused items step down.

Opt-in: set BCS_FREECADCMD to FreeCADCmd.exe. The probe is FreeCADCmd's ONLY
argument; every path travels by environment variable, because FreeCAD opens a
.pdf argument itself after the script with default options.

Fixtures are fictional (job D042, mark EX101), built from raw content streams:
  * three sheets, sheet 2 holds "60 200 m 300 200 l 60 190 m 300 190 l S"
    (two disconnected lines that must be built as two native wires);
  * three sheets, sheet 2 holds an L-shaped stroke whose corner misses by
    1.9e-6 pt (6.7e-7 mm in the model): inside the importer's endpoint
    tolerance, so it stays one subpath, but above OCC's own 1e-7, so OCC
    refuses it as one wire and it steps down;
  * two sheets, sheet 2 holds a self-crossing filled outline (bow tie).
    PyMuPDF gives it as a path that ends at its start without a close flag;
    PDF fills it as closed. OCC refuses the self-crossing face, so it is
    painted by its fill rule instead: both triangles, nothing stepped down;
  * one sheet holding the same kind of bow tie whose two upright sides are
    150 small S-shaped cubics each. Flattened, its boundary has more edges
    than the winding painter's limit (1000), so the painter refuses it; it is
    drawn as a reported display-only polygonal fill by its own fill rule
    (Codex's visual fill) instead of losing the fill to an outline.
Before the step-down the last two imports ended with an empty document; after
it, until fills were painted by their fill rule, the bow tie arrived as an
outline with its fill listed as not painted.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]

GAP_STROKE = b"q 0 0 0 RG 1 w 60 200 m 300 200 l 60 190 m 300 190 l S Q"
# PDF numbers are single precision: at x = 6 the next value up is 6.0000019,
# and that is what 6.000002 becomes. Near x = 300 it would round back to 300.
NEAR_GAP_STROKE = b"q 0 0 0 RG 1 w 6 300 m 6 200 l 6.000002 200 m 300 200 l S Q"
BOW_TIE_FILL = b"q 1 0 0 rg 100 250 m 200 330 l 200 250 l 100 330 l h f Q"


def _wiggly_upright(x, y0, y1, pieces=150, swing=6.0, lead=10.0):
    """An upright side from (x, y0) to (x, y1): a straight lead at each end and,
    between them, ``pieces`` S-shaped cubics. Each S is point-symmetric about
    its own midpoint, so it encloses exactly the area its straight chord does.
    The leads keep every S well clear of the crossing diagonals."""
    span = (y1 - y0 - 2 * lead) / pieces
    out = [b"%g %g l" % (x, y0 + lead)]
    for index in range(pieces):
        y = y0 + lead + index * span
        out.append(b"%g %g %g %g %g %g c" % (x - swing, y + span / 3, x + swing, y + 2 * span / 3,
                                             x, y + span))
    out.append(b"%g %g l" % (x, y1))
    return b" ".join(out)


# Two triangles, each with a 200 pt upright base and a 200 pt height, meet
# where the diagonals cross: 40000 square points in all. Yellow fill, black
# stroke, nonzero rule, no close operator.
MANY_EDGE_BOW_TIE = (b"q 1 1 0 rg 0 0 0 RG 100 100 m " + _wiggly_upright(100, 100, 300)
                     + b" 500 100 l " + _wiggly_upright(500, 100, 300) + b" 100 100 l B Q")

PROBE = r'''
import json, os, sys, traceback
repo = os.environ["BCS_PROBE_REPO"]
for folder in (os.path.join(repo, "PDFVectorImporter", "src"),
               os.path.join(repo, "PDFVectorImporter"), repo):
    sys.path.insert(0, folder)
result = {"ok": False}
try:
    import FreeCAD
    import PDFImporterCore as core
    result["core_file"] = core.__file__
    doc = FreeCAD.newDocument("D042")
    opts = core.ImportOptions()
    opts.verbose = False
    opts.import_report_path = os.environ["BCS_PROBE_REPORT"]
    try:
        result["returned"] = core.import_pdf(os.environ["BCS_PROBE_PDF"], opts)
        result["raised"] = None
    except BaseException as exc:
        result["raised"] = "%s: %s" % (type(exc).__name__, exc)
    result["import_status"] = getattr(opts, "import_status", None)
    result["object_count"] = len(doc.Objects)
    result["page_groups"] = sorted(o.Name for o in doc.Objects if o.Name.startswith("PDF_Page_"))
    result["outlines"] = [
        {"name": o.Name, "edges": len(o.Shape.Edges), "valid": bool(o.Shape.isValid())}
        for o in doc.Objects if o.Name.startswith("StepDownOutline")]
    # Groups are skipped: on FreeCAD 1.x a group's Shape repeats its children,
    # so each line would be counted once more per group level it sits in.
    result["single_line_wires"] = [
        {"length": float(wire.Length), "valid": bool(wire.isValid())}
        for o in doc.Objects if not o.isDerivedFrom("App::DocumentObjectGroup")
        for wire in getattr(getattr(o, "Shape", None), "Wires", [])
        if len(wire.Edges) == 1 and not wire.isClosed()]
    result["shapes"] = {
        o.Name: {"edges": len(o.Shape.Edges), "valid": bool(o.Shape.isValid())}
        for o in doc.Objects
        if hasattr(o, "Shape") and not o.isDerivedFrom("App::DocumentObjectGroup")
        and not o.Shape.isNull()}
    result["visual_fills"] = {
        o.Name: {"area": o.Shape.Area, "valid": o.Shape.isValid(),
                 "display_only": o.PDFDisplayOnlyGeometry,
                 "source": json.loads(o.PDFVisualFillJSON)}
        for o in doc.Objects if "PDFVisualFillJSON" in o.PropertiesList}
    result["winding_fills"] = sorted(o.Name for o in doc.Objects if o.Name.startswith("WindingRuleFill"))
    result["ok"] = True
except BaseException:
    result["error"] = traceback.format_exc()[-3000:]
with open(os.environ["BCS_PROBE_OUT"], "w", encoding="utf-8") as handle:
    json.dump(result, handle, indent=1, default=str)
'''


def _make_pdf(path: Path, total: int, bad_page: int, raw: bytes) -> None:
    import fitz

    doc = fitz.open()
    for number in range(1, total + 1):
        page = doc.new_page(width=612, height=396)
        page.insert_text((50, 50), "JOB D042 MARK EX101 SHEET %d OF %d" % (number, total),
                         fontsize=12, fontname="helv")
        page.draw_line((50, 80), (300, 80), color=(0, 0, 0), width=1)
        page.draw_rect(fitz.Rect(320, 70, 400, 120), color=(0, 0, 1), width=1)
        if number == bad_page:
            page.clean_contents()
            xref = page.get_contents()[0]
            doc.update_stream(xref, doc.xref_stream(xref) + b"\n" + raw + b"\n")
    doc.save(str(path))
    doc.close()


def _run_probe(freecadcmd, tmp_path: Path, pdf: Path, user_home: Path):
    probe = tmp_path / "one_bad_item_probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    out = tmp_path / "probe_result.json"
    report = tmp_path / "probe_import_report.json"
    work = tmp_path / "bc_temp"
    work.mkdir()
    env = dict(os.environ, BCS_PROBE_REPO=str(REPO_ROOT), BCS_PROBE_PDF=str(pdf),
               BCS_PROBE_OUT=str(out), BCS_PROBE_REPORT=str(report),
               BC_PDF_TEMP_DIR=str(work),
               # private and short (tests/conftest.py): no report copy lands in
               # your profile, and a long --basetemp cannot break FreeCAD's paths
               FREECAD_USER_HOME=str(user_home))
    completed = subprocess.run([freecadcmd, str(probe)], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=600)
    assert out.is_file(), "probe wrote nothing (rc=%s)\n%s\n%s" % (
        completed.returncode, completed.stdout[-2000:], completed.stderr[-2000:])
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result.get("ok"), result.get("error")
    assert Path(result["core_file"]).resolve().is_relative_to(REPO_ROOT)
    saved = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
    return result, saved, completed.stdout + completed.stderr


def test_disconnected_stroke_subpaths_are_native_wires_without_step_down(
        tmp_path, freecadcmd, freecad_user_home):
    pdf = tmp_path / "D042_gap_3_sheets.pdf"
    _make_pdf(pdf, 3, 2, GAP_STROKE)
    result, report, log = _run_probe(freecadcmd, tmp_path, pdf, freecad_user_home)
    assert result["raised"] is None, log[-3000:]
    assert result["import_status"] == "success"
    assert result["page_groups"] == ["PDF_Page_1", "PDF_Page_2", "PDF_Page_3"]
    assert "geometry_items_degraded" not in report["extra"]
    assert result["outlines"] == []
    # Both original 240-PDF-point strokes survive as valid native one-edge
    # wires, including when the importer batches them inside a compound.
    gap_wires = [wire for wire in result["single_line_wires"]
                 if math.isclose(wire["length"], 240.0 * 25.4 / 72.0, rel_tol=1e-10, abs_tol=1e-10)]
    assert len(gap_wires) == 2 and all(wire["valid"] for wire in gap_wires)
    assert "drawing item" not in report["extra"]["human_summary"]


def test_a_stroke_occ_cannot_join_costs_that_stroke_not_the_three_sheets(
        tmp_path, freecadcmd, freecad_user_home):
    pdf = tmp_path / "D042_near_gap_3_sheets.pdf"
    _make_pdf(pdf, 3, 2, NEAR_GAP_STROKE)
    result, report, log = _run_probe(freecadcmd, tmp_path, pdf, freecad_user_home)
    assert result["raised"] is None, log[-3000:]
    assert result["import_status"] == "success"
    assert result["page_groups"] == ["PDF_Page_1", "PDF_Page_2", "PDF_Page_3"]
    block = report["extra"]["geometry_items_degraded"]
    assert (block["total"], block["pages"], block["delivered_as_outline"]) == (1, [2], 1)
    (entry,) = block["items"]
    assert entry["kind"] == "stroke" and "BRep_API: command not done" in entry["reason"]
    (outline,) = result["outlines"]
    assert outline["edges"] == 2 and outline["valid"] is True
    assert report["fallback"]["used"] is True
    assert "1 drawing item on page 2 could not be built as requested" in report["extra"]["human_summary"]


def test_a_fill_occ_cannot_face_is_painted_by_its_fill_rule_and_both_sheets_arrive(
        tmp_path, freecadcmd, freecad_user_home):
    pdf = tmp_path / "D042_bow_tie_2_sheets.pdf"
    _make_pdf(pdf, 2, 2, BOW_TIE_FILL)
    result, report, log = _run_probe(freecadcmd, tmp_path, pdf, freecad_user_home)
    assert result["raised"] is None, log[-3000:]
    assert result["page_groups"] == ["PDF_Page_1", "PDF_Page_2"]
    assert "geometry_items_degraded" not in report["extra"]
    (record,) = report["extra"]["winding_rule_fills"]
    assert (record["page"], record["fill_rule"], record["painted_cell_count"]) == (2, "nonzero", 2)
    # Two 80 x 50 pt triangles meeting at the crossing: 4000 square points.
    expected = 4000.0 * (25.4 / 72.0) ** 2
    assert abs(record["native_area"] - expected) <= 1e-6 * expected
    shape = result["shapes"][record["created_entity_id"]]
    assert shape["valid"] is True
    assert report["fallback"]["used"] is False


def test_a_curve_fill_over_the_winding_painters_limit_is_a_reported_polygonal_fill(
        tmp_path, freecadcmd, freecad_user_home):
    # Ported from Codex's crossing-cubic bow tie, made large enough that the
    # winding painter refuses it, so the visual fill is reached only as its
    # fallback. Before it the fill was lost: one StepDownOutline, no face.
    pdf = tmp_path / "D042_many_edge_bow_tie.pdf"
    _make_pdf(pdf, 1, 1, MANY_EDGE_BOW_TIE)
    result, report, log = _run_probe(freecadcmd, tmp_path, pdf, freecad_user_home)
    assert result["raised"] is None, log[-3000:]
    assert result["page_groups"] == ["PDF_Page_1"]
    assert result["outlines"] == [] and result["winding_fills"] == []
    assert "winding_rule_fills" not in report["extra"]
    (name, fill), = result["visual_fills"].items()
    assert fill["valid"] is True and fill["display_only"] is True
    assert fill["source"]["representation"] == "polygonal_winding_fill"
    assert fill["source"]["fill_rule"] == "nonzero" and fill["source"]["source_page"] == 1
    expected = 40000.0 * (25.4 / 72.0) ** 2
    assert math.isclose(fill["area"], expected, rel_tol=1e-6)
    assert math.isclose(fill["source"]["native_area"], fill["area"], rel_tol=1e-9)
    block = report["extra"]["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"], block["delivered_as_polygonal_fill"]) == (1, 0, 1)
    (entry,) = block["items"]
    assert (entry["kind"], entry["delivered"], entry["created_entity_ids"]) == ("fill", "polygonal_fill", [name])
    assert entry["source_paint_order"] == fill["source"]["source_paint_order"]
    assert "boundary edges (limit 1000)" in entry["reason"]
    # The original source edges stay the stroke, as for a winding-rule fill.
    strokes = [shape for other, shape in result["shapes"].items()
               if other != name and shape["edges"] > 1000]
    assert len(strokes) == 1 and strokes[0]["valid"] is True
    assert "1 drawn as polygonal fills" in report["extra"]["human_summary"]
