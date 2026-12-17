"""One drawing item this host cannot build costs that item, never the page or file.

Owner rule: deliver, step down, report. A stroke whose wire is refused, a fill
whose face is refused, a source quadrilateral with unusable corners, or a compound
fill the Boolean builder refuses is drawn as plain lines in its own colour (or
left out when even that is impossible). Every other item and page still arrives,
and the item is listed in extra.geometry_items_degraded, counted as a warning,
explained in human_summary, and keeps its page out of certification.

Host faults outside these item sites still roll back the whole run; that contract
stays in test_transaction_failure_page_report_fc.py. Fixture data is fictional.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import test_clip_fill_degrade_fc as fixture
import test_regular_compound_source_fill_fc as compound

core = fixture.core
host = fixture.host


def line_row(seqno, *segments, color=(0.0, 0.0, 0.0)):
    """A stroke whose segments PyMuPDF gives in the two-point 'l' form."""
    return {"type": "s", "level": 0, "seqno": seqno, "rect": (0, 0, 200, 100), "color": color,
            "width": 1.0, "items": [("l", core.fitz.Point(*a), core.fitz.Point(*b)) for a, b in segments]}


def gap_row(seqno=5):
    # "20 60 m 180 60 l 20 70 m 180 70 l S": two parallel lines in one stroke.
    # The second segment does not start where the first ends.
    return line_row(seqno, ((20, 40), (180, 40)), ((20, 30), (180, 30)), color=(0.0, 0.0, 1.0))


def refuse_gap_wires(monkeypatch):
    """Refuse these source subpaths explicitly; a gap alone is valid geometry.

    The production builder now splits disconnected source segments before
    Part.Wire. Each one-edge wire is valid, so tests of the failure route must
    make the host actually refuse it rather than depend on the previous bug.
    """
    original = core.Part.Wire

    def wire(edges):
        if any(edge[1][0].x == 20 for edge in edges):
            raise RuntimeError("BRep_API: command not done")
        return original(edges)

    monkeypatch.setattr(core.Part, "Wire", wire)


# Half of the importer's endpoint tolerance (core.CLOSE_TOL = 1e-6).
NEAR_GAP = 5e-7


def near_gap_row(seqno=8):
    # An L-shaped stroke whose corner misses by NEAR_GAP. That is inside the
    # importer's endpoint tolerance, so the two segments stay ONE subpath, but
    # the host refuses to join them: real OCC (FreeCAD 1.1.4) refuses any gap
    # above its own 1e-7 tolerance with "BRep_API: command not done"; this fake
    # host refuses any gap at all. No monkeypatch is needed to reach the step-down.
    return line_row(seqno, ((20, 40), (180, 40)), ((180 + NEAR_GAP, 40), (180, 10)), color=(0.0, 0.0, 1.0))


def open_bow_tie_fill(seqno=7, fill=(0.9, 0.1, 0.1)):
    # "100 250 m 200 330 l 200 250 l 100 330 l h f" as PyMuPDF gives it: an
    # explicit line back to the start and closePath False. It crosses itself,
    # so the importer cannot prove its fill boundary. It does return to its
    # start, so PDF's implicit fill closure makes it a closed fill boundary.
    corners = [(100, 10), (160, 60), (160, 10), (100, 60), (100, 10)]
    return {"type": "f", "level": 0, "seqno": seqno, "rect": core.fitz.Rect(100, 10, 160, 60),
            "fill": fill, "fill_opacity": 1.0, "even_odd": False, "closePath": False,
            "items": [("l", core.fitz.Point(*a), core.fitz.Point(*b))
                      for a, b in zip(corners, corners[1:], strict=False)]}


def open_hooked_fill(seqno=7, fill=(0.9, 0.1, 0.1)):
    # A bow tie whose last line runs back to one of its own corners instead of
    # its start: no source proof applies, and it ends away from its start, so
    # its fill boundary is genuinely open here.
    corners = [(100, 10), (160, 60), (160, 10), (100, 60), (160, 60)]
    return {"type": "f", "level": 0, "seqno": seqno, "rect": core.fitz.Rect(100, 10, 160, 60),
            "fill": fill, "fill_opacity": 1.0, "even_odd": False, "closePath": False,
            "items": [("l", core.fitz.Point(*a), core.fitz.Point(*b))
                      for a, b in zip(corners, corners[1:], strict=False)]}


def plain_row(seqno=1):
    return line_row(seqno, ((10, 10), (60, 10)), ((60, 10), (60, 50)))


def triangle_fill(seqno=3, fill=(0.8, 0.1, 0.1)):
    a, b, c = (core.fitz.Point(*point) for point in [(100, 10), (160, 10), (130, 60)])
    return {"type": "f", "level": 0, "seqno": seqno, "rect": core.fitz.Rect(100, 10, 160, 60),
            "fill": fill, "fill_opacity": 1.0, "even_odd": False, "closePath": True,
            "items": [("l", a, b), ("l", b, c), ("l", c, a)]}


def run_import(monkeypatch, tmp_path, pages, **changes):
    """The real multi-page entry point over the fixture's facade pages."""
    from pdfcadcore import fitz_loader

    document = fixture.Document()
    monkeypatch.setattr(fitz_loader, "safe_open", lambda _path: fixture.Pdf(*[fixture.Page(rows) for rows in pages]))
    monkeypatch.setattr(core, "_ensure_doc", lambda: document)
    monkeypatch.setattr(core, "_pdf_file_sha256", lambda _path: "a" * 64)
    monkeypatch.setattr(core, "_autofit_import_view", lambda *_args: None)
    opts = core.ImportOptions(
        pages=list(range(1, len(pages) + 1)), import_mode="vector", import_text=False, ignore_images=True,
        raster_fallback=False, layer_mode="none", detect_arcs=False, make_faces=False, hatch_to_faces=False,
        model3d_mode="off", verbose=False, import_report_path=str(tmp_path / "D042_import_report.json"))
    for name, value in changes.items():
        setattr(opts, name, value)
    result = core.import_pdf(str(tmp_path / "D042.pdf"), opts)
    return document, opts, result


def page_groups(document):
    return sorted(obj.Name.rsplit("_", 1)[0] for obj in document.named("PDF_Page_"))


def keep_gapped_stroke_in_one_wire(monkeypatch):
    """These cases are the step-down that remains when a gap is not split.

    Main now starts a new subpath at every real gap, so the same two-point
    stroke imports as two wires. Forcing the predicate off keeps the older
    contract: one wire is refused, and the item is drawn as plain lines.
    """
    monkeypatch.setattr(core, "_disconnected_stroke_starts_new_subpath", lambda *_args, **_kwargs: False)


def outline_edges(obj):
    """The fake edges inside a step-down outline compound, as (x, y) point pairs."""
    return [[(point.x, point.y) for point in edge[1]] for edge in obj.Shape[1]]


# (1) disconnected source subpaths are valid; an explicit host refusal is separate

@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_sparse_vector_page_keeps_editable_strokes_with_default_raster_fallback(host, monkeypatch, count):
    assert core.ImportOptions().raster_fallback is True
    raster_calls = []

    def raster(*_args, **_kwargs):
        raster_calls.append(True)
        raise AssertionError("A sparse vector page must not become a full-page image")

    monkeypatch.setattr(core, "_import_page_as_raster", raster)
    rows = [gap_row(index + 1) for index in range(count)]
    document, opts, group = fixture.import_page(rows, fixture.options(
        raster_fallback=True, compound_batch_size=0))
    wires = document.named("Wire")
    assert len(wires) == count * 2
    assert all(obj in group.Group and obj.Shape.isValid() for obj in wires)
    assert not raster_calls and opts.raster_page_count == 0
    assert "geometry_items_degraded" not in opts._report_extra


def test_page_without_vectors_retains_explicit_scanned_page_fallback(host, monkeypatch):
    raster_calls = []

    def raster(*_args, **_kwargs):
        raster_calls.append(True)
        return {"created_entity_ids": ["OwnedPageImage"]}

    monkeypatch.setattr(core, "_import_page_as_raster", raster)
    document, opts, _group = fixture.import_page([], fixture.options(raster_fallback=True))
    assert raster_calls == [True] and opts.raster_page_count == 1
    assert not document.named("Wire")


@pytest.mark.parametrize("outcome", ["dash", "empty", "rejected", "invalid", "text_fallback", "delivered"])
@pytest.mark.parametrize("hatch_mode", ["import", "group"])
def test_auto_sparse_pattern_requires_actual_geometry(host, monkeypatch, outcome, hatch_mode):
    from test_tiling_patterns import sample, split_tiles

    if outcome != "dash":
        pytest.importorskip("PySide6")
    art = {
        "dash": b"0 G [2 2] 0 d 1 w 0 1 m 8 7 l S",
        "empty": b"0 g 14 0 4 12 re f",  # entirely outside the cell
    }.get(outcome, b"0 g 2 0 4 12 re f")
    with sample(art) as pdf:
        page = pdf[0]
        pdf.update_stream(page.get_contents()[0], b"/Pattern cs /Test scn 0 0 112 80 re f")
        _, markers = split_tiles(page, page.get_drawings(extended=True), core.fitz)
        assert len(markers) == 1
        assert core._sparse_page_needs_raster(markers, 0) == (outcome == "dash")

    def polygon(points):
        if outcome in ("rejected", "text_fallback"):
            raise RuntimeError("host refused this polygon")
        return fixture.Wire([("l", (a, b)) for a, b in zip(points, points[1:], strict=False)])

    monkeypatch.setattr(core.Part, "makePolygon", polygon, raising=False)
    if outcome == "invalid":
        monkeypatch.setattr(fixture.Compound, "isValid", lambda self: False)
    if outcome == "text_fallback":
        monkeypatch.setattr(core, "_render_canonical_text_items", lambda **kw: {"source_item_count": 0})
    rastered = []
    monkeypatch.setattr(core, "_import_page_as_raster",
                        lambda *args, **kwargs: rastered.append(args[2]) or {"created_entity_ids": ["raster"]})
    opts = fixture.options(import_mode="auto", hatch_mode=hatch_mode, import_text=outcome == "text_fallback")
    document, opts, _group = fixture.import_page(markers, opts)
    patterns = document.named("PDF_TilingPattern")
    if outcome == "delivered":
        assert not rastered and opts.raster_page_count == 0
        assert opts.auto_resolved_mode == "vector"
        assert len(patterns) == 1 and patterns[0].Shape.isValid()
    else:
        assert rastered == [1] and opts.raster_page_count == 1
        assert opts.auto_resolved_mode == "raster" and not patterns
        assert "tiling pattern" in opts.raster_fallback_reasons[0]


def test_disconnected_source_strokes_keep_separate_editable_wires_without_degrading(host, monkeypatch):
    styles = []
    monkeypatch.setattr(core, "_apply_style", lambda obj, stroke, fill, width, dashes, opts, **_kw:
                        styles.append((obj.Name, stroke, fill, width)))
    document, opts, group = fixture.import_page([gap_row()], fixture.options(compound_batch_size=0))
    wires = document.named("Wire")
    assert len(wires) == 2 and all(obj in group.Group and obj.Shape.isValid() for obj in wires)
    assert [[(point.x, point.y) for point in obj.Shape.edges[0][1]] for obj in wires] == [
        [(20, 60), (180, 60)], [(20, 70), (180, 70)]]
    assert all((obj.Name, (0.0, 0.0, 1.0), None, 1.0) in styles for obj in wires)
    assert not document.named("StepDownOutline")
    assert "geometry_items_degraded" not in opts._report_extra
    assert host["warning"] == []


def test_an_unsplit_gap_refused_by_the_host_keeps_both_source_lines(host, monkeypatch):
    keep_gapped_stroke_in_one_wire(monkeypatch)
    document, opts, group = fixture.import_page([gap_row()], fixture.options(compound_batch_size=0))
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["kind"], entry["delivered"]) == ("stroke", "outline")
    assert "BRep_API: command not done" in entry["reason"]
    outlines = [document.getObject(name) for name in entry["created_entity_ids"]]
    assert len(outlines) == 1 and outlines[0] in group.Group
    assert outline_edges(outlines[0]) == [[(20, 60), (180, 60)], [(20, 70), (180, 70)]]
    assert not document.named("Wire")


def test_a_refused_stroke_is_drawn_as_plain_lines_and_every_page_arrives(host, monkeypatch, tmp_path):
    refuse_gap_wires(monkeypatch)
    styles = []
    monkeypatch.setattr(core, "_apply_style", lambda obj, stroke, fill, width, dashes, opts, **_kw:
                        styles.append((obj.Name, stroke, fill, width)))
    document, opts, result = run_import(
        monkeypatch, tmp_path, [[plain_row()], [plain_row(), gap_row()], [plain_row()]])
    assert result is True and opts.import_status == "success"
    assert page_groups(document) == ["PDF_Page_1", "PDF_Page_2", "PDF_Page_3"]
    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"], block["skipped"], block["pages"]) == (1, 1, 0, [2])
    entry, = block["items"]
    assert (entry["page_number"], entry["source_paint_order"], entry["kind"], entry["delivered"]) == (2, 5, "stroke", "outline")
    assert "Native drawing stroke construction failed" in entry["reason"]
    assert "BRep_API: command not done" in entry["reason"]                 # the native cause is kept
    outlines = [document.getObject(name) for name in entry["created_entity_ids"]]
    assert len(outlines) == 2 and all(obj is not None and obj.Name.startswith("StepDownOutline") for obj in outlines)
    assert [edge for obj in outlines for edge in outline_edges(obj)] == [
        [(20, 60), (180, 60)], [(20, 70), (180, 70)]]
    # In its own stroke colour and width.
    assert all((obj.Name, (0.0, 0.0, 1.0), None, 1.0) in styles for obj in outlines)
    # It sits in page 2's group, like every other item of that page.
    page2 = next(obj for obj in document.named("PDF_Page_2"))
    assert all(obj in page2.Group for obj in outlines)
    # One console line names it.
    lines = [text for text in host["warning"] if "drawing item" in text]
    assert len(lines) == 1 and "page 2" in lines[0] and "plain lines" in lines[0]


def test_a_corner_that_misses_by_less_than_the_split_rule_steps_down_unpatched(host, monkeypatch, tmp_path):
    # The real split rule and the real step-down together, nothing patched:
    # the near miss is not split, the host refuses the wire, and the stroke is
    # drawn as plain lines while all three pages arrive.
    document, opts, result = run_import(
        monkeypatch, tmp_path, [[plain_row()], [plain_row(), near_gap_row()], [plain_row()]])
    assert result is True and opts.import_status == "success"
    assert page_groups(document) == ["PDF_Page_1", "PDF_Page_2", "PDF_Page_3"]
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["page_number"], entry["source_paint_order"], entry["kind"], entry["delivered"]) == (2, 8, "stroke", "outline")
    assert "BRep_API: command not done" in entry["reason"]
    outline, = [document.getObject(name) for name in entry["created_entity_ids"]]
    assert outline_edges(outline) == [[(20, 60), (180, 60)], [(180 + NEAR_GAP, 60), (180, 90)]]


def test_two_lines_in_one_stroke_leave_the_written_report_clean(host, monkeypatch, tmp_path):
    # Over the multi-page entry point: the split stroke is not a step-down, so
    # the written report has no geometry block and no fallback.
    document, opts, result = run_import(
        monkeypatch, tmp_path, [[plain_row()], [plain_row(), gap_row()], [plain_row()]])
    assert result is True and opts.import_status == "success"
    assert page_groups(document) == ["PDF_Page_1", "PDF_Page_2", "PDF_Page_3"]
    assert not document.named("StepDownOutline")
    report = json.loads((tmp_path / "D042_import_report.json").read_text(encoding="utf-8"))
    assert "geometry_items_degraded" not in report["extra"]
    assert report["fallback"]["used"] is False


# (2) a fill whose face the host refuses

@pytest.mark.parametrize("refusal", ["invalid_face", "stored_face"])
def test_a_refused_fill_face_is_drawn_as_its_outline_in_the_fill_colour(host, monkeypatch, refusal):
    checks = []

    class Face:
        def __init__(self, wire):
            self.edges = wire.edges

        def isNull(self):
            return False

        def isValid(self):
            checks.append(1)
            if refusal == "invalid_face":
                return False
            return len(checks) == 1          # valid when built, refused once stored

    monkeypatch.setattr(core.Part, "Face", Face, raising=False)
    styles = []
    monkeypatch.setattr(core, "_apply_style", lambda obj, stroke, fill, width, dashes, opts, **_kw:
                        styles.append((obj.Name, stroke, fill)))
    document, opts, group = fixture.import_page([triangle_fill(), plain_row(seqno=4)],
                                                fixture.options(hatch_to_faces=True))
    assert group is not None
    assert not document.named("Face")                                   # no invalid face is persisted
    if refusal == "stored_face":
        assert [name for name in document.removed if name.startswith("Face")]
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["kind"], entry["delivered"], entry["source_paint_order"]) == ("fill", "outline", 3)
    assert "face" in entry["reason"].lower() and "null or invalid" in entry["reason"]
    outline = document.getObject(entry["created_entity_ids"][0])
    assert outline in group.Group
    assert outline_edges(outline) == [[(100, 90), (160, 90)], [(160, 90), (130, 40)], [(130, 40), (100, 90)]]
    assert (outline.Name, (0.8, 0.1, 0.1), None) in styles             # fill colour as the line colour
    assert len(document.named("Batch")) == 1                            # the rest of the page


@pytest.mark.parametrize("batch_size", [None, 0])
def test_an_open_fill_keeps_its_line_and_is_listed_as_not_painted(host, monkeypatch, batch_size):
    # PR #97: a fill whose boundary is not closed is no longer forced into a
    # face (that always failed); its line is delivered as itself. The fill is
    # still not painted, so it is listed like any other stepped-down item.
    # (A boundary that returns to its start is closed for its fill: see the
    # bow-tie tests below and test_fill_implicit_closure_fc.py.)
    styles = []
    monkeypatch.setattr(core, "_apply_style", lambda obj, stroke, fill, width, dashes, opts, **_kw:
                        styles.append((obj.Name, stroke, fill)))
    changes = {"hatch_to_faces": True}
    if batch_size is not None:
        changes["compound_batch_size"] = batch_size
    document, opts, group = fixture.import_page([open_hooked_fill(), plain_row(seqno=4)],
                                                fixture.options(**changes))
    assert group is not None
    assert not document.named("Face") and not document.named("StepDownOutline")
    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"], block["pages"]) == (1, 1, [1])
    entry, = block["items"]
    assert (entry["kind"], entry["delivered"], entry["source_paint_order"]) == ("fill", "outline", 7)
    assert "not closed" in entry["reason"] and "face" in entry["reason"]
    line = document.getObject(entry["created_entity_ids"][0])
    assert line is not None and line.Name.startswith("Wire") and line in group.Group
    assert len(line.Shape.edges) == 4
    assert (line.Name, None, (0.9, 0.1, 0.1)) in styles               # drawn in the fill colour
    warning, = [text for text in host["warning"] if "drawing item" in text]
    assert "fill, drawing order 7" in warning and "drawn as plain lines instead" in warning


def _refuse_self_crossing_face(monkeypatch):
    def face(_wire):
        raise RuntimeError("synthetic refusal of a self-crossing face")
    monkeypatch.setattr(core.Part, "Face", face, raising=False)


def test_a_self_crossing_fill_nothing_can_paint_keeps_its_line_and_is_listed(host, monkeypatch):
    # The bow tie returns to its start, so it is a closed fill boundary. OCC
    # refuses a self-crossing face; when the winding-rule route cannot build
    # it either (this fake host has no plane splitter), it steps down as ever.
    _refuse_self_crossing_face(monkeypatch)
    document, opts, group = fixture.import_page([open_bow_tie_fill(), plain_row(seqno=4)],
                                                fixture.options(hatch_to_faces=True, compound_batch_size=0))
    assert group is not None and not document.named("WindingRuleFill")
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["kind"], entry["delivered"], entry["source_paint_order"]) == ("fill", "outline", 7)
    assert "not paintable by its fill rule either" in entry["reason"]
    assert "winding_rule_fills" not in opts._report_extra


@pytest.mark.parametrize("kind", ["f", "fs"])
def test_a_self_crossing_fill_is_painted_by_its_fill_rule_and_keeps_its_own_stroke(host, monkeypatch, kind):
    _refuse_self_crossing_face(monkeypatch)
    import PDFWindingFill

    seen = {}

    def painted(edges, even_odd, part, vector, cancel, budget_s):
        seen.update(edges=list(edges), even_odd=even_odd, budget_s=budget_s)
        region = SimpleNamespace(isNull=lambda: False, isValid=lambda: True, Area=1500.0, Faces=[1, 2])
        return region, {"schema": "bcs.freecad.winding-rule-fill/1",
                        "policy": "paint_self_crossing_boundary_by_fill_rule", "fill_rule": "nonzero",
                        "boundary_edge_count": len(seen["edges"]), "arrangement_cell_count": 3,
                        "painted_cell_count": 2, "cell_winding_histogram": {"-1": 1, "0": 1, "1": 1},
                        "unsampled_sliver_cells": 0, "unsampled_sliver_area": 0.0,
                        "implicit_closing_segment": False, "native_area": 1500.0,
                        "delivery": "outline_faces"}, ""

    monkeypatch.setattr(PDFWindingFill, "try_painted_region", painted)
    styles = []
    monkeypatch.setattr(core, "_apply_style", lambda obj, stroke, fill, width, dashes, opts, **_kw:
                        styles.append((obj.Name, stroke, fill, width)))
    row = open_bow_tie_fill()
    if kind == "fs":
        row.update(type="fs", color=(0.0, 0.0, 1.0), width=1.0)
    document, opts, group = fixture.import_page([row, plain_row(seqno=4)],
                                                fixture.options(hatch_to_faces=True, compound_batch_size=0))
    assert opts._report_extra.get("geometry_items_degraded") is None
    fill_obj, = document.named("WindingRuleFill")
    assert fill_obj in group.Group or any(fill_obj in g.Group for g in group.Group if hasattr(g, "Group"))
    assert seen["even_odd"] is False and len(seen["edges"]) == 4
    assert seen["budget_s"] == core.WINDING_FILL_ITEM_SECONDS
    assert (fill_obj.Name, None, (0.9, 0.1, 0.1), None) in styles      # fill only
    record, = opts._report_extra["winding_rule_fills"]
    assert (record["page"], record["source_paint_order"], record["created_entity_id"]) == (1, 7, fill_obj.Name)
    blue = [obj for obj in document.named("Wire")
            if any(name == obj.Name and stroke == (0.0, 0.0, 1.0) for name, stroke, _f, _w in styles)]
    if kind == "fs":
        # The original four edges stay the stroke: no closing edge, no cell outline.
        stroke, = blue
        assert len(stroke.Shape.edges) == 4
        assert (stroke.Name, (0.0, 0.0, 1.0), None, 1.0) in styles
    else:
        assert not blue


def test_a_self_crossing_fill_over_its_time_budget_steps_down_and_the_page_survives(host, monkeypatch):
    # Every reading of the winding fill's clock is 100 s later than the last,
    # so the boundary is over its 20 s budget before any host geometry is built.
    _refuse_self_crossing_face(monkeypatch)
    import PDFWindingFill

    ticks = iter(range(0, 10 ** 6, 100))
    monkeypatch.setattr(PDFWindingFill, "_clock", lambda: float(next(ticks)))
    document, opts, group = fixture.import_page([open_bow_tie_fill(), plain_row(seqno=4)],
                                                fixture.options(hatch_to_faces=True, compound_batch_size=0))
    assert group is not None and not document.named("WindingRuleFill")
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["kind"], entry["delivered"], entry["source_paint_order"]) == ("fill", "outline", 7)
    assert "winding fill budget exceeded" in entry["reason"] and "over 20 s" in entry["reason"]
    assert entry["created_entity_ids"] and document.named("StepDownOutline")
    assert "winding_rule_fills" not in opts._report_extra
    assert len(document.named("Wire")) == 1                             # the next item on the page


def test_when_the_page_budget_is_used_up_the_fill_steps_down_without_trying(host, monkeypatch):
    _refuse_self_crossing_face(monkeypatch)
    import PDFWindingFill

    def never(*_args, **_kwargs):
        raise AssertionError("the winding fill must not run without budget")

    monkeypatch.setattr(PDFWindingFill, "try_painted_region", never)
    monkeypatch.setattr(core, "WINDING_FILL_PAGE_SECONDS", 0.0)
    document, opts, group = fixture.import_page([open_bow_tie_fill(), plain_row(seqno=4)],
                                                fixture.options(hatch_to_faces=True, compound_batch_size=0))
    assert group is not None and not document.named("WindingRuleFill")
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert entry["delivered"] == "outline"
    assert "winding fill budget exceeded" in entry["reason"] and "used up" in entry["reason"]


def test_each_fill_gets_the_smaller_of_its_own_budget_and_what_the_page_has_left(host, monkeypatch):
    _refuse_self_crossing_face(monkeypatch)
    import PDFWindingFill

    budgets = []
    clock = [1000.0]

    def slow_refusal(edges, even_odd, part, vector, cancel, budget_s):
        budgets.append(budget_s)
        clock[0] += 25.0                       # each attempt costs 25 s of page time
        return None, None, "synthetic refusal"

    monkeypatch.setattr(PDFWindingFill, "try_painted_region", slow_refusal)
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    rows = [open_bow_tie_fill(seqno=seq) for seq in (7, 8, 9, 10)] + [plain_row(seqno=4)]
    document, opts, group = fixture.import_page(rows, fixture.options(hatch_to_faces=True, compound_batch_size=0))
    # 60 s per page: 20, 20, then 10 left (after 50 s spent), then nothing.
    assert budgets == [20.0, 20.0, 10.0]
    reasons = [item["reason"] for item in opts._report_extra["geometry_items_degraded"]["items"]]
    assert len(reasons) == 4 and "used up" in reasons[-1] and group is not None


def test_a_winding_rule_fill_is_shown_shaded_so_its_cell_edges_never_read_as_a_stroke():
    from test_source_fill_boundary_fc import Object

    class View:
        DisplayMode = "Flat Lines"

    obj = Object("WindingRuleFill", "Part::Feature")
    obj.ViewObject = View()
    obj.Shape = SimpleNamespace(Faces=[], Solids=[])
    obj.PDFWindingRuleFillJSON = json.dumps({"policy": "paint_self_crossing_boundary_by_fill_rule"})
    core._apply_style(obj, None, (0.9, 0.1, 0.1), None, None, core.ImportOptions())
    assert obj.ViewObject.DisplayMode == "Shaded"


# (3) a quadrilateral with a NaN corner

def test_a_nan_quad_is_left_out_and_listed_and_the_page_survives(host):
    quad = SimpleNamespace(ul=(0, 0), ur=(float("nan"), 1), lr=(2, 2), ll=(0, 2))
    row = {"type": "s", "seqno": 9, "items": [("qu", quad)], "color": (1.0, 0.0, 0.0), "width": 1.0,
           "closePath": False}
    document, opts, group = fixture.import_page([row, plain_row()])
    assert group is not None and len(document.named("Batch")) == 1
    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["skipped"], block["delivered_as_outline"]) == (1, 1, 0)
    entry, = block["items"]
    assert (entry["kind"], entry["delivered"], entry["created_entity_ids"]) == ("quad", "skipped", [])
    assert not document.named("StepDownOutline")


def test_when_even_plain_lines_are_refused_the_item_is_left_out_and_listed(host, monkeypatch):
    refuse_gap_wires(monkeypatch)
    def refuse(_shapes):
        raise RuntimeError("compound refused")

    monkeypatch.setattr(core.Part, "makeCompound", refuse)
    document, opts, group = fixture.import_page([plain_row(), gap_row()],
                                                fixture.options(compound_batch_size=0))
    assert group is not None and len(document.named("Wire")) == 1      # the good stroke
    assert not document.named("StepDownOutline")
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["kind"], entry["delivered"], entry["created_entity_ids"]) == ("stroke", "skipped", [])
    line, = [text for text in host["warning"] if "drawing item" in text]
    assert "nothing was drawn for it" in line


def test_non_finite_outline_points_are_detected():
    nan = float("nan")
    point = lambda x, y: SimpleNamespace(x=x, y=y, z=0.0)  # noqa: E731
    finite = SimpleNamespace(Vertexes=[SimpleNamespace(Point=point(0.0, 0.0)), SimpleNamespace(Point=point(1.0, 1.0))])
    broken = SimpleNamespace(Vertexes=[SimpleNamespace(Point=point(0.0, 0.0)), SimpleNamespace(Point=point(nan, 1.0))])
    assert core._edges_have_nonfinite_points([finite]) is False
    assert core._edges_have_nonfinite_points([finite, broken]) is True
    assert core._edges_have_nonfinite_points([("l", [])]) is False      # unreadable fake edges are not judged


# (4) a compound fill the Boolean builder refuses

def test_a_refused_compound_fill_leaves_no_fill_object_and_no_receipt(monkeypatch, tmp_path):
    contours = [compound.rectangle(10, 10, 20, 20), compound.rectangle(15, 15, 10, 10)]
    compound.page_host(monkeypatch, contours)
    error = compound.fill.SourceFillError("synthetic Boolean refusal")

    def refuse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(compound.fill, "build_compound_fill", refuse)
    opts = compound.fixture.options(hatch_to_faces=True, compound_batch_size=0, scale_to_mm=False)
    document = compound.fixture.Document()
    group, _ = compound.run_page_wrapper(monkeypatch, tmp_path, contours, opts, document)
    assert group is not None
    assert not document.named("SourceCompoundFill")
    assert "source_compound_fill_delivery" not in opts._report_extra
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert (entry["kind"], entry["delivered"]) == ("compound_fill", "outline")
    assert "synthetic Boolean refusal" in entry["reason"]
    assert entry["created_entity_ids"] and all(document.getObject(name) for name in entry["created_entity_ids"])


def test_a_compound_fill_that_fails_after_its_objects_exist_removes_them(monkeypatch, tmp_path):
    contours = [compound.rectangle(10, 10, 20, 20), compound.rectangle(15, 15, 10, 10)]
    compound.page_host(monkeypatch, contours)
    monkeypatch.setattr(core, "_model3d_should_extrude", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(core, "_extrude_model3d_obj", lambda *_args: False)
    opts = compound.fixture.options(hatch_to_faces=True, compound_batch_size=0, scale_to_mm=False)
    document = compound.fixture.Document()
    group, _ = compound.run_page_wrapper(monkeypatch, tmp_path, contours, opts, document)
    assert not document.named("SourceCompoundFill") and not document.named("PDF_3D_Solid")
    removed = document.removed
    assert any(name.startswith("SourceCompoundFill") for name in removed)
    assert any(name.startswith("PDF_3D_Solid") for name in removed)
    assert all(not child.Name.startswith("SourceCompoundFill") for child in group.Group)
    assert "source_compound_fill_delivery" not in opts._report_extra
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    assert "extrusion failed" in entry["reason"] and entry["delivered"] == "outline"


# (5) the written report: warnings, plain sentence, fallback

def test_the_written_report_counts_explains_and_does_not_certify_the_step_down(host, monkeypatch, tmp_path):
    refuse_gap_wires(monkeypatch)
    _document, opts, _result = run_import(monkeypatch, tmp_path, [[plain_row()], [gap_row()]])
    report = json.loads((tmp_path / "D042_import_report.json").read_text(encoding="utf-8"))
    extra = report["extra"]
    assert extra["geometry_items_degraded"]["total"] == 1
    assert report["result"]["warnings"] >= 1
    assert report["fallback"]["used"] is True
    assert report["fallback"]["reason"] == "geometry_items_degraded"
    sentence = ("1 drawing item on page 2 could not be built as requested (1 drawn as plain lines, "
                "0 not drawn)")
    assert sentence in extra["human_summary"]
    assert sentence in extra["geometry_degrade_note"]
    assert extra["import_contract_ready"]["ready"] is False
    assert extra["import_contract_ready"]["checks"]["geometry_delivery"] is False
    assert extra["representation_contract_scope"]["uncertified_degraded_pages"] == [2]


def test_a_clean_report_has_no_geometry_block_and_no_extra_sentence(host, monkeypatch, tmp_path):
    _document, opts, _result = run_import(monkeypatch, tmp_path, [[plain_row()], [plain_row()]])
    report = json.loads((tmp_path / "D042_import_report.json").read_text(encoding="utf-8"))
    assert "geometry_items_degraded" not in report["extra"]
    assert "drawing item" not in report["extra"]["human_summary"]
    assert report["fallback"]["used"] is False
    assert "geometry_delivery" not in report["extra"]["import_contract_ready"]["checks"]


# (6) the import session never certifies the page

def test_the_session_lists_the_degraded_page(host, monkeypatch, tmp_path):
    refuse_gap_wires(monkeypatch)
    _document, opts, _result = run_import(monkeypatch, tmp_path, [[plain_row()], [gap_row()], [plain_row()]])
    session = opts._report_extra["import_session"]
    assert session["degraded_pages"] == [2]
    assert session["completed_pages"] == [1, 2, 3]


# Console lines are capped; the report keeps them all (up to its own limit).

def test_console_lines_are_capped_and_closed_by_one_overflow_line(host, monkeypatch):
    refuse_gap_wires(monkeypatch)
    rows = [gap_row(seqno=index) for index in range(core.GEOMETRY_ITEM_DEGRADE_CONSOLE_LIMIT + 3)]
    _document, opts, _group = fixture.import_page(rows)
    block = opts._report_extra["geometry_items_degraded"]
    assert block["total"] == len(rows) and len(block["items"]) == len(rows)
    lines = [text for text in host["warning"] if "drawing item" in text]
    assert len(lines) == core.GEOMETRY_ITEM_DEGRADE_CONSOLE_LIMIT
    assert "3 more drawing items" in core._geometry_degrade_console_overflow_line(opts)


def test_report_items_are_capped_but_all_are_counted():
    opts = core.ImportOptions()
    for index in range(core.GEOMETRY_ITEM_DEGRADE_REPORT_LIMIT + 2):
        core._record_degraded_geometry_item(opts, {"page_number": 1, "source_paint_order": index,
                                                   "kind": "stroke", "reason": "x", "delivered": "skipped",
                                                   "created_entity_ids": []})
    block = opts._report_extra["geometry_items_degraded"]
    assert block["total"] == core.GEOMETRY_ITEM_DEGRADE_REPORT_LIMIT + 2
    assert len(block["items"]) == core.GEOMETRY_ITEM_DEGRADE_REPORT_LIMIT and block["items_truncated"]


# A host fault outside the item sites is still a whole-run failure.

def test_a_host_fault_outside_the_item_sites_still_fails_the_run(host, monkeypatch, tmp_path):
    def broken_flush(*_args, **_kwargs):
        raise OSError("disk full while caching a picture")

    import PDFPaperDisplay
    monkeypatch.setattr(PDFPaperDisplay, "create_paper", broken_flush)
    monkeypatch.setattr(core, "_err", lambda *_args: None)
    with pytest.raises(OSError):
        run_import(monkeypatch, tmp_path, [[plain_row()], [gap_row()]])
