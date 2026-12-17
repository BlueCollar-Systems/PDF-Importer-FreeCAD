import pytest

fitz = pytest.importorskip("pymupdf")
from PDFVectorImporter.src.PDFTilingPatterns import split_tiles, vector_regions


def sample(art=b"0 0 0 rg 2 0 4 12 re f", step=12):
    doc = fitz.open()
    page = doc.new_page(width=128, height=96)
    resource = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
    cell = doc.get_new_xref()
    doc.update_object(cell, f"""<< /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1
        /BBox [0 0 12 12] /XStep {step} /YStep 12 /Matrix [1 0 0 1 3 4] /Resources <<>> >>""")
    doc.update_stream(cell, art)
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


def check_ink(page, marker, rotation, stride=3):
    try:
        from PySide import QtCore, QtGui
    except ImportError:
        pytest.importorskip("PySide6")
        from PySide6 import QtCore, QtGui
    regions = list(vector_regions(marker["tile"], marker["sheet"]))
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
        for y in range(14, 96, stride):
            expected = pix.pixel(x, y)[0] < 128
            actual = any(shape.contains(QtCore.QPointF(x + 0.5, y + 0.5)) for shape in outlines)
            assert actual == expected, (rotation, x, y)


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize("art", [
    b"0 0 0 rg 2 0 4 12 re f",
    # A clip in definition space does not intersect the page target until repeated.
    b"q 2 0 4 12 re W n 0 g 0 0 12 12 re f Q",
    # Saved clipping paths change between paints. Only the first has a cutout.
    b"q 2 0 4 12 re 3 4 2 5 re W* n 0 g 0 0 12 12 re f Q 0 g 8 1 2 9 re f",
])
def test_repeated_native_ink_matches_original_with_hole_and_later_cover(rotation, art):
    with sample(art) as doc:
        page = doc[0]
        page.set_rotation(rotation)
        _, markers = split_tiles(page, page.get_drawings(extended=True), fitz)
        check_ink(page, markers[0], rotation)


@pytest.mark.parametrize("rotation,inner_clip", [(0, b""), (90, b""), (0, b"15 30 30 50 re W n ")])
def test_text_clipped_cover_cuts_only_the_letter_and_keeps_its_counter(rotation, inner_clip):
    from PDFVectorImporter.src.PDFClippedStrokes import page_drawings

    with sample() as doc:
        page = doc[0]
        page.insert_font(fontname="helv")
        doc.update_stream(page.get_contents()[0],
                          b"/Pattern cs /Test scn 0 0 112 80 re f "
                          b"q BT /helv 40 Tf 7 Tr 10 40 Td (D) Tj ET "
                          + inner_clip + b"1 g 0 0 128 96 re f Q")
        page.set_rotation(rotation)
        rows = page_drawings(page, fitz, pytest.fail)
        marker, fill = rows
        # The white fill itself must not reappear as the preceding tile's
        # rectangular clip on top of correctly trimmed hatch geometry.
        assert fill["bcs_compound_clip_fill"] and fill["even_odd"]
        if not inner_clip:
            assert not rows.clip_fill_issues
            assert any(item[0] == "c" for item in fill["items"])
        else:
            assert fill["rect"].x0 == 15
        assert 0 < fill["rect"].width < 30
        check_ink(page, marker, rotation, stride=1)


def test_missing_glyph_outline_never_authorizes_an_unclipped_cover(monkeypatch):
    from PDFVectorImporter.src import PDFTilingPatterns
    from PDFVectorImporter.src.PDFClippedStrokes import page_drawings

    def unavailable(*args):
        raise ValueError("font has no outline")

    monkeypatch.setattr(PDFTilingPatterns, "_text_clip_items", unavailable)
    with sample() as doc:
        page = doc[0]
        page.insert_font(fontname="helv")
        doc.update_stream(page.get_contents()[0],
                          b"/Pattern cs /Test scn 0 0 112 80 re f "
                          b"q BT /helv 40 Tf 7 Tr 10 40 Td (D) Tj ET 1 g 0 0 128 96 re f Q")
        rows = page_drawings(page, fitz, pytest.fail)
        marker, = rows
        assert marker["tile"]["covers"] == []
        issue, = rows.clip_fill_issues
        assert issue["dropped"] and issue["severity"] == "warning"


@pytest.mark.parametrize("shape", [b"10 10 m 90 10 l S", b"10 10 50 40 re S"])
def test_stroked_pattern_is_never_filled_as_a_solid_or_silently_erased(shape):
    with sample() as doc:
        page = doc[0]
        doc.update_stream(page.get_contents()[0], b"q /Pattern CS /Test SCN 6 w " + shape
                          + b" Q 0 g 1 1 5 5 re f")
        regular, markers = split_tiles(page, page.get_drawings(extended=True), fitz)
        assert len(markers) == 1
        assert "non-path clip" in markers[0]["tile"]["error"]
        assert any(row["type"] == "f" for row in regular)


def test_overlap_is_reported_instead_of_emitting_competing_faces():
    with sample(step=5) as doc:
        page = doc[0]
        _, markers = split_tiles(page, page.get_drawings(extended=True), fitz)
        assert "overlapping" in markers[0]["tile"]["error"]
