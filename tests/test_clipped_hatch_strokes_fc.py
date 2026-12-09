"""Native hatch geometry must respect the clip that applied to that paint."""
import math

import pytest

fitz = pytest.importorskip("pymupdf")
from PDFVectorImporter.src.PDFClippedStrokes import page_drawings


def document(stream):
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, stream.encode("ascii"))
    page.set_contents(xref)
    return doc


def inventory(page):
    return page_drawings(page, fitz, pytest.fail)


def area(points):
    return abs(sum(x * yy - y * xx for (x, y), (xx, yy)
                   in zip(points, points[1:] + points[:1]))) / 2


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_transformed_pen_and_scope_survive_page_rotation(rotation):
    # Under scale and shear a PDF pen is not a circle in page coordinates.
    # Its true vertical extent here is four, regardless of horizontal scale.
    with document("q 10 10 10 20 re W n 2 0 .5 1 0 0 cm 4 w -20 20 m 40 20 l S Q "
                  "0 20 m 40 20 l S") as doc:
        page = doc[0]
        page.set_rotation(rotation)
        inside, outside = inventory(page)
        polygon = inside["bcs_clipped_stroke_polygon"]
        assert set(polygon) == {(10, 78), (10, 82), (20, 78), (20, 82)}
        assert area(polygon) == pytest.approx(40)
        assert page.rotation == rotation
        assert "bcs_clipped_stroke_polygon" not in outside
        assert tuple(outside["items"][0][1]) == (0, 80)


def test_corner_ink_survives_when_the_centerline_misses_the_clip():
    # x+y=19 misses the x>=10, y>=10 corner. The finite-width stroke touches it.
    with document("q 10 10 20 20 re W n 4 w -20 39 m 39 -20 l S "
                  "-20 25 m 25 -20 l S Q") as doc:
        rows = inventory(doc[0])
        assert len(rows) == 1
        points = rows[0]["bcs_clipped_stroke_polygon"]
        assert len(points) == 3
        assert area(points) == pytest.approx((2 * math.sqrt(2) - 1) ** 2 / 2)


def test_nested_rectangles_and_untouched_dash_curve_and_fill():
    with document("q 5 5 25 25 re W n q 10 0 30 20 re W n 2 w 0 15 m 40 15 l S Q "
                  "[3 1] 0 d 0 12 m 40 12 l S [] 0 d 0 11 m 5 50 20 50 40 11 c S "
                  "10 10 4 5 re f Q") as doc:
        clipped, dash, curve, fill = inventory(doc[0])
        assert clipped["bcs_stroke_clip_box"] == (10, 80, 30, 95)
        assert area(clipped["bcs_clipped_stroke_polygon"]) == pytest.approx(40)
        assert all("bcs_clipped_stroke_polygon" not in r for r in (dash, curve, fill))
        assert dash["dashes"] != "[] 0"
        assert curve["items"][0][0] == "c" and fill["type"] == "f"


def test_nonrectangular_clip_is_not_replaced_by_its_bounding_box():
    with document("q 10 10 m 40 10 l 20 40 l h W n 3 w 0 15 m 50 15 l S Q") as doc:
        row, = inventory(doc[0])
        assert "bcs_clipped_stroke_polygon" not in row
