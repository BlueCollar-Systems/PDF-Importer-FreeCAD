"""Real FreeCADCmd: PDF markups land in a PDF MARKUPS group and are counted.

Opt-in: set BCS_FREECADCMD to FreeCADCmd.exe. The probe is FreeCADCmd's ONLY
argument; every path travels by environment variable.

The fixture is a fictional sheet (job D042, mark EX101): a text line, a line
and a box as page content, plus a red polygon cloud and a free-text callout
added as annotations. With every grouping choice except "Page only" (none)
the cloud and the callout text sit in one PDF MARKUPS group under the page
group; with "Page only" they stay where they always were. The geometry is the
same in both: only the group changes. A sheet without annotations gets no
group and no report block.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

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
    opts.layer_mode = os.environ["BCS_PROBE_LAYER_MODE"]
    opts.import_report_path = os.environ["BCS_PROBE_REPORT"]
    core.import_pdf(os.environ["BCS_PROBE_PDF"], opts)
    result["import_status"] = getattr(opts, "import_status", None)

    def is_group(o):
        return o.isDerivedFrom("App::DocumentObjectGroup")

    def members(group):
        out = []
        for child in group.Group:
            out.append(child)
            if is_group(child):
                out.extend(members(child))
        return out

    markup_groups = [o for o in doc.Objects if is_group(o) and o.Label == "PDF MARKUPS"]
    in_markups = {m.Name for g in markup_groups for m in members(g)}
    result["markup_groups"] = [
        {"name": g.Name, "parents": [p.Name for p in g.InList],
         "members": len([m for m in members(g) if not is_group(m)])}
        for g in markup_groups]

    def text_of(o):
        # Glyph-drawn text keeps its words in PDFSourceText, not in a Draft text property.
        for name in ("String", "Text", "LabelText", "PDFSourceText"):
            value = getattr(o, name, None)
            if value:
                return " ".join(value) if isinstance(value, (list, tuple)) else str(value)
        return ""

    result["text_items"] = sorted(
        [text_of(o), o.Name in in_markups]
        for o in doc.Objects if "PDFSourceItemId" in o.PropertiesList and not is_group(o))
    shapes = [o for o in doc.Objects if not is_group(o) and hasattr(o, "Shape")
              and not o.Shape.isNull()]
    result["edges"] = sum(len(o.Shape.Edges) for o in shapes)
    result["edge_length"] = round(sum(e.Length for o in shapes for e in o.Shape.Edges), 6)
    result["markup_edges"] = sum(len(o.Shape.Edges) for o in shapes if o.Name in in_markups)
    # PDFStrokeRGB is the source colour every drawing object keeps (no GUI needed).
    result["markup_stroke_colors"] = sorted({
        str(getattr(o, "PDFStrokeRGB", "")) for o in shapes if o.Name in in_markups} - {""})

    # Exercise hiding ONLY the PDF MARKUPS group itself (never iterating children)
    # and inspect which objects remain effectively visible in the document tree.
    if os.environ.get("BCS_PROBE_HIDE_MARKUPS") == "1" and markup_groups:
        for grp in markup_groups:
            if hasattr(grp, "Visibility"):
                grp.Visibility = False
            vo = getattr(grp, "ViewObject", None)
            if vo is not None and hasattr(vo, "Visibility"):
                vo.Visibility = False
        doc.recompute()

        def effectively_visible(obj, seen=None):
            if hasattr(obj, "Visibility") and not bool(obj.Visibility):
                return False
            seen = set() if seen is None else seen
            if obj.Name in seen:
                return True
            seen.add(obj.Name)
            parent_groups = [p for p in getattr(obj, "InList", ()) if is_group(p)]
            if not parent_groups:
                return True
            return any(effectively_visible(p, seen.copy()) for p in parent_groups)

        result["hidden_markup_groups"] = [
            {"name": g.Name, "visibility": bool(getattr(g, "Visibility", True))}
            for g in markup_groups
        ]
        result["visible_edges_after_hide"] = sum(
            len(o.Shape.Edges) for o in shapes if effectively_visible(o)
        )
        result["visible_texts_after_hide"] = sorted(
            text_of(o) for o in doc.Objects
            if "PDFSourceItemId" in o.PropertiesList and not is_group(o)
            and effectively_visible(o)
        )
        result["markup_children_effectively_visible"] = [
            o.Name for o in doc.Objects
            if o.Name in in_markups and not is_group(o) and effectively_visible(o)
        ]
    result["ok"] = True
except BaseException:
    result["error"] = traceback.format_exc()[-3000:]
with open(os.environ["BCS_PROBE_OUT"], "w", encoding="utf-8") as handle:
    json.dump(result, handle, indent=1, default=str)
'''


def _make_pdf(path: Path, with_markups: bool) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=612, height=396)
    page.insert_text((50, 50), "JOB D042 MARK EX101", fontsize=12, fontname="helv")
    page.draw_line((50, 80), (300, 80), color=(0, 0, 0), width=1)
    page.draw_rect(pymupdf.Rect(320, 70, 400, 120), color=(0, 0, 1), width=1)
    if with_markups:
        annot = page.add_polygon_annot([(100, 150), (250, 150), (250, 250), (100, 250),
                                        (100, 150)])
        annot.set_border(width=1, clouds=2)
        annot.set_colors(stroke=(1, 0, 0))
        annot.update()
        page.add_freetext_annot(pymupdf.Rect(300, 260, 520, 290), "EX101 FIELD VERIFY",
                                fontsize=10, text_color=(1, 0, 0))
    doc.save(str(path))
    doc.close()


def _run(freecadcmd, tmp_path: Path, user_home, pdf: Path, layer_mode: str, *, hide_markups: bool = False):
    folder = tmp_path / (f"{layer_mode}_hide" if hide_markups else layer_mode)
    folder.mkdir(parents=True, exist_ok=True)
    probe = folder / "markups_probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    out, report, work = folder / "result.json", folder / "report.json", folder / "bc_temp"
    work.mkdir()
    env = dict(os.environ, BCS_PROBE_REPO=str(REPO_ROOT), BCS_PROBE_PDF=str(pdf),
               BCS_PROBE_OUT=str(out), BCS_PROBE_REPORT=str(report),
               BCS_PROBE_LAYER_MODE=layer_mode, BC_PDF_TEMP_DIR=str(work),
               FREECAD_USER_HOME=str(user_home),
               BCS_PROBE_HIDE_MARKUPS="1" if hide_markups else "0")
    completed = subprocess.run([freecadcmd, str(probe)], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=600)
    assert out.is_file(), "probe wrote nothing (rc=%s)\n%s\n%s" % (
        completed.returncode, completed.stdout[-2000:], completed.stderr[-2000:])
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result.get("ok"), result.get("error")
    assert Path(result["core_file"]).resolve().is_relative_to(REPO_ROOT)
    assert result["import_status"] == "success"
    return result, json.loads(report.read_text(encoding="utf-8"))


@pytest.fixture
def marked_pdf(tmp_path):
    pdf = tmp_path / "D042_marked.pdf"
    _make_pdf(pdf, True)
    return pdf


@pytest.mark.parametrize("layer_mode", ["auto", "color"])
def test_markups_go_in_one_pdf_markups_group_and_are_counted(
        tmp_path, freecadcmd, freecad_user_home, marked_pdf, layer_mode):
    result, report = _run(freecadcmd, tmp_path, freecad_user_home, marked_pdf, layer_mode)
    (group,) = result["markup_groups"]
    assert group["parents"] == ["PDF_Page_1"] and group["members"] > 0
    assert result["markup_edges"] > 0
    assert result["markup_stroke_colors"] == ["1,0,0"]
    texts = {text: in_group for text, in_group in result["text_items"]}
    assert any("EX101 FIELD VERIFY" in text and in_group for text, in_group in texts.items())
    assert not any("JOB D042" in text and in_group for text, in_group in texts.items())
    block = report["extra"]["pdf_markups"]
    assert block["layer"] == "PDF MARKUPS" and block["grouped"] is True
    assert block["annotations"] == 2
    assert block["by_subtype"] == {"FreeText": 1, "Polygon": 1}
    assert block["drawing_items"] > 0 and block["text_items"] >= 1
    assert block["unproven_items"] == 0
    assert [page["status"] for page in block["pages"]] == ["proven"]


def test_page_only_keeps_markups_in_place_with_the_same_geometry(
        tmp_path, freecadcmd, freecad_user_home, marked_pdf):
    grouped, _ = _run(freecadcmd, tmp_path, freecad_user_home, marked_pdf, "auto")
    flat, report = _run(freecadcmd, tmp_path, freecad_user_home, marked_pdf, "none")
    assert flat["markup_groups"] == []
    block = report["extra"]["pdf_markups"]
    assert block["grouped"] is False and block["annotations"] == 2
    # Same edges, same lengths, same text: only the group differs.
    assert (flat["edges"], flat["edge_length"]) == (grouped["edges"], grouped["edge_length"])
    assert sorted(text for text, _ in flat["text_items"]) == sorted(
        text for text, _ in grouped["text_items"])


def test_a_sheet_without_markups_gets_no_group_and_no_report_block(
        tmp_path, freecadcmd, freecad_user_home):
    pdf = tmp_path / "D042_plain.pdf"
    _make_pdf(pdf, False)
    result, report = _run(freecadcmd, tmp_path, freecad_user_home, pdf, "auto")
    assert result["markup_groups"] == []
    assert "pdf_markups" not in report["extra"]


def _add_fraction_stamp(doc, page, spans):
    import pymupdf

    rect = pymupdf.Rect(200, 200, 280, 240)
    annot = page.add_stamp_annot(rect, stamp=0)
    ops = ["0 0 0 rg"]
    for x, y, text in spans:
        lx = float(x) - float(rect.x0)
        ly = float(rect.y1) - float(y)
        ops.append(f"BT /F1 8.00 Tf 1 0 0 1 {lx:.2f} {ly:.2f} Tm ({text}) Tj ET")
    xobj = doc.get_new_xref()
    doc.update_object(
        xobj,
        "<< /Type /XObject /Subtype /Form /FormType 1 /BBox [0 0 80.00 40.00] "
        "/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> >>",
    )
    doc.update_stream(xobj, ("\n".join(ops) + "\n").encode("ascii"))
    doc.xref_set_key(annot.xref, "AP", f"<< /N {xobj} 0 R >>")


def test_hiding_pdf_markups_restores_base_drawing_including_mixed_fraction(
        tmp_path, freecadcmd, freecad_user_home):
    import pymupdf

    # Base drawing has "7" and "16"; Stamp adds "/" in the same font/color/size.
    base_pdf = tmp_path / "D042_mixed_base.pdf"
    mixed_pdf = tmp_path / "D042_mixed_marked.pdf"
    for path, with_stamp in ((base_pdf, False), (mixed_pdf, True)):
        doc = pymupdf.open()
        page = doc.new_page(width=612, height=396)
        page.insert_text((50, 50), "JOB D042 MARK EX101", fontsize=12, fontname="helv")
        page.draw_line((50, 80), (300, 80), color=(0, 0, 0), width=1)
        page.insert_text((230, 214), "7", fontsize=8, fontname="helv")
        page.insert_text((228, 230), "16", fontsize=8, fontname="helv")
        if with_stamp:
            _add_fraction_stamp(doc, page, [(232, 222, "/")])
        doc.save(str(path))
        doc.close()

    base_res, _ = _run(freecadcmd, tmp_path / "base", freecad_user_home, base_pdf, "auto")
    hidden_res, report = _run(
        freecadcmd, tmp_path / "mixed", freecad_user_home, mixed_pdf, "auto", hide_markups=True
    )
    assert hidden_res["hidden_markup_groups"] == [{"name": hidden_res["markup_groups"][0]["name"], "visibility": False}]
    assert hidden_res["markup_children_effectively_visible"] == []
    assert hidden_res["visible_edges_after_hide"] == base_res["edges"]
    assert hidden_res["visible_texts_after_hide"] == sorted(t for t, _ in base_res["text_items"])
    assert report["extra"]["pdf_markups"]["text_items"] == 1
    assert report["extra"]["pdf_markups"]["unproven_items"] == 0
