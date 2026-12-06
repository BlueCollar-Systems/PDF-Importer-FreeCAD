"""A fill the winding painter refuses: polygonal fill, or the old step-down.

OCC refuses a self-crossing face and the winding-rule painter keeps its work
limits (1000 boundary edges, the item and page time budgets). A closed source
curve it refuses is then drawn by its own fill rule as a display-only
polygonal fill (Codex's ``visual_closed_curve_fill``) and reported as a
step-down. When that cannot be built either, the item steps down to its
outline exactly as before. The real Qt/OCC build is exercised by the opt-in
host test in test_host_one_bad_item_fc.py; here a fake host checks the page
wiring. Fixture geometry is fictional.
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

import test_clip_fill_degrade_fc as fixture
from test_geometry_item_step_down_fc import _refuse_self_crossing_face, open_bow_tie_fill, plain_row

core = fixture.core
host = fixture.host

EDGE_LIMIT_REFUSAL = "winding fill budget exceeded: 1206 boundary edges (limit 1000)"
BLUE = (0.0, 0.0, 1.0)


def _painter_refuses_by_edge_limit(monkeypatch):
    import PDFWindingFill

    monkeypatch.setattr(PDFWindingFill, "try_painted_region",
                        lambda *_args, **_kwargs: (None, None, EDGE_LIMIT_REFUSAL))


def _visual_fill(monkeypatch, answer):
    """Replace the Qt/OCC build; ``answer`` is returned, or raised if an exception."""
    import PDFSourceFill

    calls = []

    def visual(commands, even_odd, part, transform, scale):
        calls.append(SimpleNamespace(commands=commands, even_odd=even_odd, part=part,
                                     corner=transform((100, 10)), scale=scale))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(PDFSourceFill, "visual_closed_curve_fill", visual)
    return calls


def _row(kind="f", close=False):
    row = open_bow_tie_fill()
    row["closePath"] = close
    if kind == "fs":
        row.update(type="fs", color=BLUE, width=1.0)
    return row


def _import(row):
    return fixture.import_page([row, plain_row(seqno=4)],
                               fixture.options(hatch_to_faces=True, compound_batch_size=0))


def _in_page(obj, group):
    return obj in group.Group or any(obj in g.Group for g in group.Group if hasattr(g, "Group"))


@pytest.mark.parametrize("answer", [None, RuntimeError("synthetic polygonal fill refusal")],
                         ids=["returns_none", "raises"])
def test_when_no_polygonal_fill_is_built_the_refused_fill_steps_down_as_before(host, monkeypatch, answer):
    _refuse_self_crossing_face(monkeypatch)
    _painter_refuses_by_edge_limit(monkeypatch)
    calls = _visual_fill(monkeypatch, answer)
    row = _row()
    document, opts, group = _import(row)
    call, = calls
    assert call.commands == core._source_line_cubic_commands(row["items"])
    assert call.even_odd is False and call.part is core.Part
    assert group is not None
    assert not document.named("PDF_Visual_Fill") and not document.named("WindingRuleFill")
    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"], block["skipped"]) == (1, 1, 0)
    assert "delivered_as_polygonal_fill" not in block
    entry, = block["items"]
    assert (entry["kind"], entry["delivered"], entry["source_paint_order"]) == ("fill", "outline", 7)
    assert "not paintable by its fill rule either: " + EDGE_LIMIT_REFUSAL in entry["reason"]
    assert "polygonal" not in entry["reason"]
    outline, = document.named("StepDownOutline")
    assert entry["created_entity_ids"] == [outline.Name]
    warning, = [text for text in host["warning"] if "drawing item" in text]
    assert "drawn as plain lines instead" in warning
    assert "winding_rule_fills" not in opts._report_extra
    assert len(document.named("Wire")) == 1                             # the next item on the page


def test_once_the_pages_self_crossing_fill_time_is_used_up_no_polygonal_fill_is_tried(host, monkeypatch):
    # The polygonal fill shares the page's self-crossing fill time: a heavy page
    # whose budget is spent steps the rest down instead of risking its timeout.
    _refuse_self_crossing_face(monkeypatch)
    _painter_refuses_by_edge_limit(monkeypatch)
    monkeypatch.setattr(core, "WINDING_FILL_PAGE_SECONDS", 0.0)
    calls = _visual_fill(monkeypatch, None)
    document, opts, _group = _import(_row())
    assert calls == []
    assert not document.named("PDF_Visual_Fill")
    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"]) == (1, 1)
    entry, = block["items"]
    assert "used up" in entry["reason"]


# close=True: an explicit close operator changes nothing here. The ordinary face
# and the winding painter were both tried first (Codex's e84b603 guard protected
# that order when the visual fill ran before them; as a fallback it is not needed).
@pytest.mark.parametrize("close", [False, True])
@pytest.mark.parametrize("kind", ["f", "fs"])
def test_a_fill_the_painter_refuses_is_a_reported_display_only_polygonal_fill(host, monkeypatch, kind, close):
    _refuse_self_crossing_face(monkeypatch)
    _painter_refuses_by_edge_limit(monkeypatch)
    shape = SimpleNamespace(isNull=lambda: False, isValid=lambda: True, Area=1234.5, Faces=[1, 2])
    calls = _visual_fill(monkeypatch, shape)
    # Extruding would call _make_model3d_obj; the polygonal fill must never get there.
    monkeypatch.setattr(core, "_model3d_should_extrude", lambda _opts, **kw: kw["fill"] is not None)
    monkeypatch.setattr(core, "_make_model3d_obj",
                        lambda *_args, **_kwargs: pytest.fail("a display-only polygonal fill was extruded"))
    styles = []
    monkeypatch.setattr(core, "_apply_style", lambda obj, stroke, fill, width, dashes, opts, **_kw:
                        styles.append((obj.Name, stroke, fill, width)))
    row = _row(kind, close)
    document, opts, group = _import(row)

    visual_obj, = document.named("PDF_Visual_Fill")
    assert visual_obj.Shape is shape and visual_obj.PDFDisplayOnlyGeometry is True
    assert _in_page(visual_obj, group)
    call, = calls
    commands = core._source_line_cubic_commands(row["items"])
    assert call.commands == commands and call.even_odd is False
    assert call.scale == pytest.approx(25.4 / 72.0)                     # PDF points to millimetres
    assert (call.corner.x, call.corner.y) == (100, 100 - 10)            # the page's own transform
    assert json.loads(visual_obj.PDFVisualFillJSON) == {
        "representation": "polygonal_winding_fill",
        "source_pdf_sha256": "a" * 64,
        "source_page": 1,
        "source_paint_order": 7,
        "source_commands_sha256": hashlib.sha256(
            json.dumps(commands, separators=(",", ":")).encode("utf-8")).hexdigest(),
        "fill_rule": "nonzero",
        "native_area": 1234.5,
    }
    assert (visual_obj.Name, None, (0.9, 0.1, 0.1), None) in styles     # fill colour only
    assert not document.named("StepDownOutline") and not document.named("WindingRuleFill")
    assert "winding_rule_fills" not in opts._report_extra

    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"], block["delivered_as_polygonal_fill"]) == (1, 0, 1)
    entry, = block["items"]
    assert (entry["kind"], entry["delivered"], entry["source_paint_order"], entry["created_entity_ids"]) == (
        "fill", "polygonal_fill", 7, [visual_obj.Name])
    assert EDGE_LIMIT_REFUSAL in entry["reason"]
    assert entry["reason"].endswith("original winding rule rendered with polygonal curves")
    warning, = [text for text in host["warning"] if "drawing item" in text]
    assert "fill, drawing order 7" in warning and "drawn as a polygonal winding fill" in warning

    blue = [obj for obj in document.named("Wire")
            if any(name == obj.Name and stroke == BLUE for name, stroke, _fill, _width in styles)]
    if kind == "fs":
        # The original four source edges stay the stroke, as for a winding-rule fill.
        stroke, = blue
        assert len(stroke.Shape.edges) == 4 and _in_page(stroke, group)
        assert (stroke.Name, BLUE, None, 1.0) in styles
    else:
        assert not blue


def test_a_polygonal_fill_is_removed_when_its_stroke_then_fails_and_the_item_steps_down(host, monkeypatch):
    _refuse_self_crossing_face(monkeypatch)
    _painter_refuses_by_edge_limit(monkeypatch)
    _visual_fill(monkeypatch, SimpleNamespace(isNull=lambda: False, isValid=lambda: True, Area=1234.5, Faces=[1]))
    original = core._make_shape_obj

    def shape_obj(edges, closed, make_face, fc_doc=None):
        if not make_face and edges[0][1][0].x == 100:                  # the bow tie's own stroke
            raise core.DrawingGeometryFailure("synthetic refusal of the stroke beside a polygonal fill")
        return original(edges, closed, make_face, fc_doc)

    monkeypatch.setattr(core, "_make_shape_obj", shape_obj)
    document, opts, group = _import(_row("fs"))
    assert group is not None and not document.named("PDF_Visual_Fill")
    assert any(name.startswith("PDF_Visual_Fill") for name in document.removed)
    assert all(not getattr(child, "Name", "").startswith("PDF_Visual_Fill")
               for parent in [group] + [g for g in group.Group if hasattr(g, "Group")]
               for child in parent.Group)
    block = opts._report_extra["geometry_items_degraded"]
    assert (block["total"], block["delivered_as_outline"]) == (1, 1)
    assert "delivered_as_polygonal_fill" not in block
    entry, = block["items"]
    assert entry["delivered"] == "outline" and "synthetic refusal of the stroke" in entry["reason"]
    assert entry["created_entity_ids"] == [o.Name for o in document.named("StepDownOutline")]


def test_a_paint_with_more_than_one_subpath_is_never_given_a_whole_paint_polygonal_fill(host, monkeypatch):
    _refuse_self_crossing_face(monkeypatch)
    _painter_refuses_by_edge_limit(monkeypatch)
    calls = _visual_fill(monkeypatch, SimpleNamespace(isNull=lambda: False, isValid=lambda: True, Area=1.0, Faces=[1]))
    row = _row()
    # A second, disconnected bow tie in the same paint: two subpaths. The
    # compound fill route is bypassed (no source contours) so both reach the
    # winding painter, as a subpath split the contour reader does not see would.
    import PDFSourceFill
    monkeypatch.setattr(PDFSourceFill, "source_contours", lambda *_args: None)
    corners = [(30, 10), (60, 40), (60, 10), (30, 40), (30, 10)]
    row["items"] = row["items"] + [("l", core.fitz.Point(*a), core.fitz.Point(*b))
                                   for a, b in zip(corners, corners[1:], strict=False)]
    document, opts, _group = _import(row)
    assert calls == [] and not document.named("PDF_Visual_Fill")
    entry, = opts._report_extra["geometry_items_degraded"]["items"]
    # Both subpaths reached the painter and were refused; both step down.
    assert entry["delivered"] == "outline" and entry["parts_failed"] == 2
    assert "not paintable by its fill rule either: " + EDGE_LIMIT_REFUSAL in entry["reason"]
    assert len(entry["created_entity_ids"]) == 2


def test_the_summary_and_the_operator_line_name_the_polygonal_fill():
    note = core._geometry_degrade_summary_note({
        "total": 2, "delivered_as_outline": 1, "delivered_as_polygonal_fill": 1,
        "partly_delivered": 0, "skipped": 0, "pages": [3]})
    assert "2 drawing items on page 3 could not be built as requested" in note
    assert "(1 drawn as plain lines, 1 drawn as polygonal fills, 0 not drawn)" in note
    quiet = core._geometry_degrade_summary_note({"total": 1, "delivered_as_outline": 1, "skipped": 0})
    assert "polygonal" not in quiet
    line = core._degraded_geometry_item_warning_line({
        "kind": "fill", "source_paint_order": 7, "page_number": 3, "delivered": "polygonal_fill",
        "reason": EDGE_LIMIT_REFUSAL})
    assert "drawn as a polygonal winding fill" in line


def test_a_polygonal_fill_is_shown_shaded_so_its_polygon_edges_never_read_as_a_stroke():
    from test_source_fill_boundary_fc import Object

    class View:
        DisplayMode = "Flat Lines"

    obj = Object("PDF_Visual_Fill", "Part::Feature")
    obj.ViewObject = View()
    obj.Shape = SimpleNamespace(Faces=[], Solids=[])
    obj.PDFVisualFillJSON = json.dumps({"representation": "polygonal_winding_fill"})
    core._apply_style(obj, None, (0.9, 0.1, 0.1), None, None, core.ImportOptions())
    assert obj.ViewObject.DisplayMode == "Shaded"
