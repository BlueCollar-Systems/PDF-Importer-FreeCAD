"""Opaque later paint removes only the covered portions of editable strokes."""

import pytest

fitz = pytest.importorskip("pymupdf")

from PDFVectorImporter.src.PDFClippedStrokes import page_drawings
from PDFVectorImporter.src.PDFVisibleStrokes import visible_strokes


def import_rows(stream, *, alpha=None, rotation=0):
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    page.insert_font(fontname="helv")
    if alpha is not None:
        resources = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
        doc.xref_set_key(resources, "ExtGState", f"<</G <</ca {alpha}>>>>")
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, stream.encode("ascii"))
    page.set_contents(content)
    page.set_rotation(rotation)
    try:
        rows = page_drawings(page, fitz, pytest.fail)
        return visible_strokes(page, rows, fitz)
    finally:
        doc.close()


HATCH = "q 10 10 80 80 re W n 2 w 0 50 m 100 50 l S Q "
MASK = "1 g 40 30 20 40 re f "
LABEL = "0 g BT /helv 6 Tf 43 48 Td (A) Tj ET "


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_visible_pen_partitions_match_only_later_opaque_paint(angle):
    rows, receipt = import_rows(MASK + HATCH + MASK, rotation=angle)
    parts = next(r["bcs_visible_pen_parts"] for r in rows if r["type"] == "s")
    assert sorted((min(x for x, y in p), max(x for x, y in p)) for p in parts) == [
        (10, 40),
        (60, 90),
    ]
    assert all({y for x, y in p} == {49, 51} for p in parts)
    assert len(receipt) == 1 and not receipt[0]["fully_covered"]


@pytest.mark.parametrize(
    "mask", ["q /G gs " + MASK + "Q ", "q 2 2 4 4 re W n " + MASK + "Q "]
)
def test_transparent_or_clipped_rectangle_cannot_erase_hatch(mask):
    rows, receipt = import_rows(HATCH + mask, alpha=0.5)
    assert not receipt
    assert any("bcs_clipped_stroke_polygon" in row for row in rows)


def test_covered_stroke_and_multiple_overlapping_covers():
    rows, receipt = import_rows(HATCH + "10 40 50 20 re f 59 40 31 20 re f")
    assert not any(r["type"] == "s" for r in rows)
    assert len(receipt) == 1 and receipt[0]["fully_covered"]


@pytest.mark.parametrize("mask", [MASK, "1 g 40 30 m 60 30 l 60 70 l 40 70 l h f "])
def test_label_background_interrupts_an_earlier_polyline_and_preserves_direction(mask):
    rows, receipt = import_rows(
        "1 w 95 40 m 95 50 l 5 50 l S " + mask + LABEL + "0 52 m 100 52 l S"
    )
    assert len(receipt) == 1
    strokes = [row for row in rows if row["type"] == "s"]
    assert [(tuple(i[1]), tuple(i[2])) for i in strokes[0]["items"]] == [
        ((95, 60), (95, 50)),
        ((95, 50), (60, 50)),
        ((40, 50), (5, 50)),
    ]
    assert len(strokes[1]["items"]) == 1


def test_dashes_resume_at_source_phase_after_an_opaque_cover():
    rows, _ = import_rows("[7 3] 2 d 5 50 m 95 50 l S " + MASK + LABEL)
    stroke = rows[0]
    intervals = [(i[1].x, i[2].x) for i in stroke["items"]]
    assert stroke["dashes"] == "[] 0"
    assert intervals == [
        (5, 10),
        (13, 20),
        (23, 30),
        (33, 40),
        (63, 70),
        (73, 80),
        (83, 90),
        (93, 95),
    ]


def test_nonrectangular_background_leaves_centerlines_intact():
    _, changes = import_rows(HATCH + "40 30 m 60 70 l 40 70 l 60 30 l h f")
    assert not changes


def test_anisotropic_pen_keeps_its_source_wire():
    _, changes = import_rows(
        "q 1 0 0 4 0 0 cm 2 w 0 12.5 m 100 12.5 l S Q " + MASK + LABEL
    )
    assert not changes
