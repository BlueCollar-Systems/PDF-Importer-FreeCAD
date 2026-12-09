"""The curve pen follows PDF page units, opacity and the original backdrop."""
import pytest

from PDFVectorImporter.src import PDFCurvePenDisplay as pen

fitz = pytest.importorskip("pymupdf")


def drawing(*, later="", multiply=True):
    doc = fitz.open()
    page = doc.new_page(width=60, height=60)
    page.insert_text((12, 30), "X", fontsize=12)
    resources = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
    doc.xref_set_key(resources, "ExtGState", "<</M <</BM /Multiply>>>>")
    stream = (page.read_contents() + b"\n0 G 2 w 30 0 m 30 60 l S\nq "
              + (b"/M gs " if multiply else b"")
              + b"1 0 0 RG 1 1 0 rg 2 w 10 30 m 10 10 50 10 50 30 c "
              + b"50 50 10 50 10 30 c B Q\n" + later.encode())
    content = doc.get_new_xref()
    doc.update_object(content, "<<>>")
    doc.update_stream(content, stream)
    page.set_contents(content)
    return doc


def test_pen_is_transparent_away_from_stroke_and_retains_black_crossing():
    with drawing() as doc:
        page = doc[0]
        seq, = pen.blended_outlines(page, page.get_drawings())
        pix, proof = pen.stroke_pixels(page, fitz, seq, page.get_bboxlog(), pen.MAX_PIXELS)
        saved = fitz.Pixmap(pix.tobytes("png"))
        x, y, _, _ = proof["coverage_bounds_pdf"]
        scale = proof["dpi"] / 72

        def at(px, py):
            return saved.pixel(int((px-x)*scale), int((py-y)*scale))

        # Check the PDF renderer's actual converted black (DeviceGray and RGB
        # can have different black points in an ICC-enabled build).
        source = page.get_pixmap(matrix=fitz.Matrix(scale, scale))
        dark = at(30, 15)
        assert dark == (*source.pixel(int(30*scale), int(15*scale)), 255)
        assert max(dark[:3]) < 48
        assert at(33, 15.25) == (255, 0, 0, 255)
        assert at(30, 30) == (0, 0, 0, 0)
        # The pen is 2 PDF points wide at the horizontal tangent.
        count = sum(at(30, 13+i/scale)[3] >= 128 for i in range(int(4*scale)))
        assert abs(count / scale - 2) <= 1/scale


def test_later_ink_cannot_be_overpainted_and_memory_is_bounded():
    with drawing(later="0 g 20 10 10 40 re f") as doc:
        page = doc[0]
        seq, = pen.blended_outlines(page, page.get_drawings())
        with pytest.raises(ValueError, match="Later paint"):
            pen.stroke_pixels(page, fitz, seq, page.get_bboxlog(), pen.MAX_PIXELS)
    with drawing() as doc:
        page = doc[0]
        seq, = pen.blended_outlines(page, page.get_drawings())
        with pytest.raises(ValueError, match="budget"):
            pen.stroke_pixels(page, fitz, seq, page.get_bboxlog(), 32)


def test_unblended_or_rotated_source_keeps_ordinary_native_geometry():
    with drawing(multiply=False) as doc:
        assert not pen.blended_outlines(doc[0], doc[0].get_drawings())
    with drawing() as doc:
        page = doc[0]
        page.set_rotation(90)
        assert not pen.blended_outlines(page, page.get_drawings())
