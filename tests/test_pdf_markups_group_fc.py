"""The FreeCAD page path puts measured PDF markups in a PDF MARKUPS group.

Uses the fake FreeCAD surface of test_clip_fill_degrade_fc. The measurement
itself (markup_annotations) is covered by test_pdf_markups_layer; here it is
replaced by a stand-in that marks one stroke as painted by a fictional
Polygon (cloud) annotation, so only the host's grouping and report are tested.
Fixture data is fictional (job D042).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import test_clip_fill_degrade_fc as fixture  # puts the importer sources on sys.path

from pdfcadcore import markup_annotations as markups  # noqa: E402

core = fixture.core
host = fixture.host

CLOUD_XREF = 11
CLOUD_SEQNO = 7


class MarkedPage(fixture.Page):
    """A page whose /Annots holds one Polygon markup and one Link."""

    number = 0
    xref = 5

    def __init__(self, rows):
        super().__init__(rows)
        subtypes = {CLOUD_XREF: "/Polygon", 12: "/Link"}
        self.parent = SimpleNamespace(
            xref_get_key=lambda xref, key: ("name", subtypes[xref]))

    def annot_xrefs(self):
        return [(CLOUD_XREF, 7, "cloud"), (12, 1, "link")]


@pytest.fixture
def measured(monkeypatch):
    """The stroke with paint order CLOUD_SEQNO is what the cloud painted."""
    def tag(page, rows, *, extended=True):
        indices = tuple(i for i, row in enumerate(rows) if row.get("seqno") == CLOUD_SEQNO)
        for index in indices:
            rows[index][markups.MARKUP_KEY] = True
        return markups.MarkupMatch(markups.STATUS_PROVEN, ((CLOUD_XREF, "Polygon"),), indices)

    monkeypatch.setattr(markups, "tag_markup_rows", tag)


def import_marked(page_class, **changes):
    opts = fixture.options(**changes)
    document = fixture.Document()
    rows = [fixture.stroke(0, 150), fixture.stroke(CLOUD_SEQNO, 165)]
    group, _text = core._import_pdf_page_inner(
        fixture.Pdf(page_class(rows)), "D042.pdf", 1, opts, document)
    return document, opts, group


def stroke_xs(obj):
    """Start x of every stroke edge under ``obj`` (groups, compounds, wires)."""
    found = []
    for child in getattr(obj, "Group", ()) or ():
        found.extend(stroke_xs(child))
    shape = getattr(obj, "Shape", None)
    stack = [shape] if shape is not None else []
    while stack:
        item = stack.pop()
        if isinstance(item, fixture.Wire):
            found.extend(edge[1][0].x for edge in item.edges)
        elif isinstance(item, tuple) and item and item[0] == "compound":
            stack.extend(item[1])
        elif isinstance(item, tuple) and item and item[0] == "l":
            found.append(item[1][0].x)
    return found


def markup_groups(document):
    return [o for o in document.Objects if o.Label == markups.MARKUP_LAYER]


@pytest.mark.parametrize("layer_mode", ["auto", "color", "ocg"])
def test_the_markup_stroke_goes_in_one_pdf_markups_group(host, measured, layer_mode):
    document, opts, group = import_marked(MarkedPage, layer_mode=layer_mode)
    (markup_group,) = markup_groups(document)
    assert markup_group in group.Group
    assert stroke_xs(markup_group) == [165]
    assert sorted(stroke_xs(group)) == [150, 165]
    block = opts._report_extra["pdf_markups"]
    assert block == {
        "layer": "PDF MARKUPS", "grouped": True, "annotations": 1,
        "by_subtype": {"Polygon": 1}, "drawing_items": 1, "text_items": 0, "pictures": 0,
        "unproven_items": 0,
        "pages": [{"page": 1, "annotations": 1, "by_subtype": {"Polygon": 1},
                   "drawing_items": 1, "text_items": 0, "pictures": 0,
                   "unproven_items": 0, "status": "proven"}]}
    assert any("1 PDF markup(s)" in line for line in host["message"])


def test_page_only_keeps_no_sub_groups_and_still_counts_the_markup(host, measured):
    document, opts, group = import_marked(MarkedPage, layer_mode="none")
    assert markup_groups(document) == []
    assert sorted(stroke_xs(group)) == [150, 165]
    block = opts._report_extra["pdf_markups"]
    assert block["grouped"] is False and block["annotations"] == 1
    assert block["drawing_items"] == 1


def test_a_page_without_markup_annotations_gets_no_group_and_no_block(host):
    document, opts, group = import_marked(fixture.Page, layer_mode="auto")
    assert markup_groups(document) == []
    assert "pdf_markups" not in (opts._report_extra or {})
    assert sorted(stroke_xs(group)) == [150, 165]


def test_a_measurement_that_failed_is_reported_and_moves_nothing(host, monkeypatch):
    def unavailable(page, rows, *, extended=True):
        return markups.MarkupMatch(markups.STATUS_UNAVAILABLE, ((CLOUD_XREF, "Polygon"),),
                                   reason="RuntimeError: no twin")

    monkeypatch.setattr(markups, "tag_markup_rows", unavailable)
    document, opts, group = import_marked(MarkedPage, layer_mode="auto")
    assert markup_groups(document) == []
    (page,) = opts._report_extra["pdf_markups"]["pages"]
    assert page["status"] == "unavailable" and page["drawing_items"] == 0
    assert page["reasons"] == ["RuntimeError: no twin"]
    assert any("could not be measured" in line for line in host["warning"])


def test_hiding_pdf_markups_group_hides_only_markup_objects(host, measured):
    document, _opts, page_group = import_marked(MarkedPage, layer_mode="auto")
    (markup_group,) = markup_groups(document)

    # Give every object in the page tree a visibility flag (mirroring FreeCAD's
    # App/ViewObject Visibility) and hide only PDF MARKUPS.
    def walk(obj):
        yield obj
        for child in getattr(obj, "Group", ()) or ():
            yield from walk(child)

    for obj in walk(page_group):
        obj.Visibility = True

    def hide_group(grp):
        grp.Visibility = False
        for child in getattr(grp, "Group", ()) or ():
            hide_group(child)

    hide_group(markup_group)

    def visible_stroke_xs(obj):
        if not getattr(obj, "Visibility", True):
            return []
        found = []
        for child in getattr(obj, "Group", ()) or ():
            found.extend(visible_stroke_xs(child))
        shape = getattr(obj, "Shape", None)
        stack = [shape] if shape is not None else []
        while stack:
            item = stack.pop()
            if isinstance(item, fixture.Wire):
                found.extend(edge[1][0].x for edge in item.edges)
            elif isinstance(item, tuple) and item and item[0] == "compound":
                stack.extend(item[1])
            elif isinstance(item, tuple) and item and item[0] == "l":
                found.append(item[1][0].x)
        return found

    # Hiding PDF MARKUPS hides the markup stroke (165) and leaves base stroke (150) visible.
    assert visible_stroke_xs(page_group) == [150]
    assert visible_stroke_xs(markup_group) == []


def test_mixed_fraction_text_routes_stamp_slash_to_markups_and_base_digits_to_text(host, monkeypatch):
    # FreeCAD canonical text path: digits "7" and "16" on base drawing, "/" on
    # markup Stamp. Each span routes strictly to its owning group so hiding
    # PDF MARKUPS removes "/" and restores the exact base digits.
    page_group = fixture.HostObject("PDF_Page_1", "App::DocumentObjectGroup")
    text_group = fixture.HostObject("Text", "App::DocumentObjectGroup")
    markup_group = fixture.HostObject("PDF_MARKUPS", "App::DocumentObjectGroup")
    markup_group.Label = markups.MARKUP_LAYER
    page_group.addObject(text_group)
    page_group.addObject(markup_group)

    def make_span(text, x, y):
        return {
            "text": text,
            "font": "Helvetica",
            "size": 8.0,
            "color": 0,
            "origin": (x, y),
            "bbox": (x, y - 8.0, x + 6.0 * len(text), y),
        }

    tdict = {
        "blocks": [
            {
                "type": 0,
                "lines": [
                    {"dir": (1.0, 0.0), "spans": [make_span("7", 230.0, 214.0)]},
                    {"dir": (1.0, 0.0), "spans": [make_span("16", 228.0, 230.0)]},
                    {"dir": (1.0, 0.0), "spans": [make_span("/", 232.0, 222.0)]},
                ],
            }
        ]
    }
    page = fixture.Page([])
    opts = fixture.options(layer_mode="auto", import_text=True, text_mode="text")
    opts._markup_text = {
        "key": core._page_key(page),
        "spans": frozenset({(0, 2, 0)}),  # only the "/" span is on the Stamp
        "match": markups.MarkupMatch(markups.STATUS_PROVEN, ((CLOUD_XREF, "Stamp"),), (2,)),
    }
    document = fixture.Document()
    delivered_to = {}

    def fake_deliver(item, _requested, deliverers, _opts):
        # Inspect delivery_group closure captured by deliverers["text"].
        target = deliverers["text"].__closure__
        group = next(
            cell.cell_contents
            for cell in target
            if isinstance(cell.cell_contents, fixture.HostObject)
            and cell.cell_contents in (text_group, markup_group)
        )
        obj = fixture.HostObject(f"Txt_{item['source_item_id']}", "App::FeaturePython")
        obj.PDFSourceText = item["text"]
        obj.Visibility = True
        group.addObject(obj)
        delivered_to[item["text"]] = group.Label
        return {
            "source_item_id": item["source_item_id"],
            "outcome": "delivered",
            "final_type": "text",
            "created_entity_ids": [obj.Name],
        }

    monkeypatch.setattr(core, "_run_text_item_fallback_ladder", fake_deliver)
    import PDFUnpaintedText
    monkeypatch.setattr(PDFUnpaintedText, "original_unpainted_text_records", lambda _p, _i: {})

    info = core._render_canonical_text_items(
        pdf_doc=fixture.Pdf(page),
        page=page,
        pdf_path="D042.pdf",
        page_num=1,
        page_h=792.0,
        page_w=612.0,
        scale=1.0,
        fc_doc=document,
        parent_group=text_group,
        opts=opts,
        pdf_sha256="a" * 64,
        raw_tdict=tdict,
        markup_parent=lambda: markup_group,
    )
    assert info["markup_source_item_count"] == 1
    assert delivered_to == {"7": "Text", "16": "Text", "/": markups.MARKUP_LAYER}
    # Hiding PDF MARKUPS hides "/" while leaving "7" and "16" visible under Text.
    markup_group.Visibility = False
    for child in markup_group.Group:
        child.Visibility = False
    visible_texts = sorted(
        child.PDFSourceText
        for grp in page_group.Group
        if getattr(grp, "Visibility", True)
        for child in grp.Group
        if getattr(child, "Visibility", True)
    )
    assert visible_texts == ["16", "7"]
