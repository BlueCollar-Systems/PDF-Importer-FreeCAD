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
