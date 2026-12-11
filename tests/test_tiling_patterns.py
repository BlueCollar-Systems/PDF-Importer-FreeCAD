import pytest

fitz = pytest.importorskip("pymupdf")
from PDFVectorImporter.src.PDFTilingPatterns import split_tiles, vector_regions


def sample():
    doc = fitz.open()
    page = doc.new_page(width=128, height=96)
    resource = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
    cell = doc.get_new_xref()
    doc.update_object(cell, """<< /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1
        /BBox [0 0 12 12] /XStep 12 /YStep 12 /Matrix [1 0 0 1 3 4] /Resources <<>> >>""")
    doc.update_stream(cell, b"0 0 0 rg 2 0 4 12 re f")
    doc.xref_set_key(resource, "Pattern", f"<< /Test {cell} 0 R >>")
    paint = doc.get_new_xref()
    doc.update_object(paint, "<<>>")
    doc.update_stream(paint, b"q 8 10 88 60 re 44 30 12 16 re W* n "
                      b"/Pattern cs /Test scn 0 0 112 80 re f Q "
                      b"1 1 1 rg 20 18 6 30 re f 0 G 3 85 m 105 85 l S")
    page.set_contents(paint)
    return doc


def test_tile_definition_is_separate_from_ordinary_paint():
    doc = sample()
    page = doc[0]
    original = page.get_drawings(extended=True)
    regular, markers = split_tiles(page, original, fitz)
    assert len(markers) == 1
    marker = markers[0]
    assert [p["type"] for p in marker["tile"]["paints"]] == ["f"]
    assert [p["type"] for p in regular if p.get("seqno") is not None] == ["f", "s"]
    assert len(marker["tile"]["covers"]) == 1


@pytest.mark.parametrize("rotation", [0, 90])
def test_repeated_native_ink_matches_original_with_hole_and_later_cover(rotation):
    try:
        from PySide import QtCore, QtGui
    except ImportError:
        pytest.importorskip("PySide6")
        from PySide6 import QtCore, QtGui
    doc = sample()
    page = doc[0]
    page.set_rotation(rotation)
    _, markers = split_tiles(page, page.get_drawings(extended=True), fitz)
    regions = list(vector_regions(markers[0]["tile"], page.rect * page.derotation_matrix))
    outlines = []
    for color, rings in regions:
        assert tuple(color) == (0, 0, 0)
        shape = QtGui.QPainterPath()
        for pts in rings:
            shape.moveTo(*pts[0])
            for pt in pts[1:]:
                shape.lineTo(*pt)
            shape.closeSubpath()
        outlines.append(shape)
    assert len(outlines) > 5
    # Pixel centers avoid antialias boundaries. Include the clipping hole, the
    # later white cover, the edges of the painted patch and multiple repeats.
    page.set_rotation(0)
    pix = page.get_pixmap(colorspace=fitz.csGRAY)
    for x in range(5, 112):
        for y in range(14, 90, 3):
            expected = pix.pixel(x, y)[0] < 128
            actual = any(shape.contains(QtCore.QPointF(x + 0.5, y + 0.5)) for shape in outlines)
            assert actual == expected, (rotation, x, y)
