"""A masked picture painted over an earlier opaque fill stays visible.

The native image plane is kept; a display-only overlay shows the pixels the
picture visibly contributes. Every page here is generated (fictional job D042).
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PDFVectorImporter" / "src"))

import test_clip_fill_degrade_fc as page_fixture  # noqa: E402

host = page_fixture.host


@pytest.fixture
def api():
    fitz = pytest.importorskip("pymupdf")
    from PDFMaskedImageDisplay import visible_contribution
    return fitz, visible_contribution


def _source(fitz, *, earlier=True, duplicate=False):
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    if earlier:
        page.draw_rect(fitz.Rect(5, 5, 95, 95), color=None, fill=(1, 1, 1))
    box = fitz.Rect(20, 20, 80, 80)
    # Opaque white on white must still cover a native boundary underneath.
    pixels = bytes(channel for y in range(6) for x in range(6)
                   for channel in ((255, 0, 0) if x in (2, 3) else (255, 255, 255)))
    rgb = fitz.Pixmap(fitz.csRGB, 6, 6, pixels, False)
    mask = fitz.Pixmap(fitz.csGRAY, 6, 6, bytes([224]*36), False)
    xref = page.insert_image(box, stream=rgb.tobytes("png"), mask=mask.tobytes("png"))
    if duplicate:
        page.insert_image(fitz.Rect(3, 3, 9, 9), xref=xref)
    page.draw_rect(fitz.Rect(40, 50, 70, 70), color=None, fill=(0, 0, 1))
    return doc, xref, box


def test_masked_image_display_preserves_white_and_excludes_later_opaque_paint(api):
    fitz, contribution = api
    doc, xref, box = _source(fitz)
    with doc:
        page = doc[0]
        unchanged = page.get_pixmap().samples
        pix, proof = contribution(page, fitz, xref, box, 72)
        assert proof["coverage_bounds_pdf"] == list(box)
        assert proof["source_image_order"] > max(proof["earlier_rectangle_orders"])
        assert pix.pixel(5, 5) == (255, 255, 255, 255)
        assert pix.pixel(25, 10)[0] == 255
        assert pix.pixel(25, 10)[1] < 100 and pix.pixel(25, 10)[3] == 255
        assert pix.pixel(30, 40) == (0, 0, 0, 0)
        assert page.get_pixmap().samples == unchanged


@pytest.mark.parametrize("earlier,duplicate", [(False, False), (True, True)])
def test_unproved_or_shared_image_keeps_original_representation(api, earlier, duplicate):
    fitz, contribution = api
    doc, xref, box = _source(fitz, earlier=earlier, duplicate=duplicate)
    with doc:
        assert contribution(doc[0], fitz, xref, box, 72) is None


def test_only_verified_shading_composite_is_added_above_stamp(monkeypatch):
    from types import SimpleNamespace
    import PDFMaskedImageShadeProof as proof

    # One antialiased green pixel belongs to the clipped check. The next is
    # overwritten by a later editable label and cannot be included.
    orders = (7, 11, 12)
    monkeypatch.setattr(proof, "_owned_paint", lambda *_: orders)
    raster = {
        (11, 12): bytes((54, 78, 32, 160, 54, 78, 32, 160)),
        orders: bytes((114, 138, 92, 255, 114, 138, 92, 255)),
        None: bytes((114, 138, 92, 255, 0, 0, 0, 255)),
    }
    def render(_page, _fitz, _grid, selected, _log):
        return SimpleNamespace(samples=raster[selected])

    monkeypatch.setattr(proof, "_render", render)
    page = SimpleNamespace(get_bboxlog=lambda: [])
    mask, shade_orders = proof.isolated_later_shading(
        page, object(), {}, [], (0, 0, 2, 1), 2, 1)
    assert mask == bytes((1, 0))
    assert shade_orders == (11, 12)


# --- Page path: one masked display never costs the page -------------------
#
# The importer queues each placed masked image plane, then decides its
# display-only overlay after the page's native paint exists. Fictional page
# (job D042); the image plane and the display helper are stand-ins.

class FictionalMuPdfError(Exception):
    """MuPDF's own errors derive from Exception, not RuntimeError."""


def _masked_page(monkeypatch, tmp_path, display):
    import PDFMaskedImageDisplay

    fixture = page_fixture
    core = fixture.core

    planes = []

    def place_one_masked_plane(_pdf, _page, _num, _h, opts, _scale, _parent, document, **_kwargs):
        plane = document.addObject("Image::ImagePlane", "PDF_Image_p1_i1")
        planes.append(plane.Name)
        opts._pending_masked_images.append((plane.Name, 7, (20.0, 20.0, 80.0, 80.0), 72))
        return 1

    monkeypatch.setattr(core, "_import_embedded_images_as_planes", place_one_masked_plane)
    monkeypatch.setattr(core, "_raster_asset_dir", lambda: tmp_path)
    monkeypatch.setattr(PDFMaskedImageDisplay, "add_display", display)
    return fixture, planes


def test_a_masked_display_the_proof_refuses_is_listed_and_the_page_survives(host, monkeypatch, tmp_path):
    def refuse(*_args, **_kwargs):
        raise FictionalMuPdfError("fictional render failure")

    fixture, planes = _masked_page(monkeypatch, tmp_path, refuse)
    document, opts, group = fixture.import_page([fixture.stroke(0, 150)], fixture.options(ignore_images=False))
    assert group is not None
    (plane,) = planes
    assert document.getObject(plane) is not None             # the native image plane stays
    assert document.named("Batch")                           # and every other item
    (entry,) = opts._report_extra["picture_items_degraded"]["items"]
    assert entry["kind"] == "masked_image_display" and entry["source_xref"] == 7
    assert entry["canonical_object"] == plane
    assert "fictional render failure" in entry["reason"]
    assert opts._final_source_paint_displays == []


def test_a_proved_masked_display_is_reported_with_the_page(host, monkeypatch, tmp_path):
    seen = []

    def show(_page, _fitz, candidate, *, doc, parent, objects, mapper, asset_dir, save_pixmap,
             source_sha256):
        seen.append((candidate, asset_dir, source_sha256))
        overlay = doc.addObject("Image::ImagePlane", "PDF_MaskedImageDisplay")
        return {"native_object": overlay.Name, "canonical_object": candidate[0]}

    fixture, planes = _masked_page(monkeypatch, tmp_path, show)
    document, opts, _group = fixture.import_page([fixture.stroke(0, 150)], fixture.options(ignore_images=False))
    (plane,) = planes
    assert seen == [((plane, 7, (20.0, 20.0, 80.0, 80.0), 72), tmp_path, "a" * 64)]
    (entry,) = opts._final_source_paint_displays
    assert document.named(entry["native_object"])
    assert "picture_items_degraded" not in opts._report_extra


def test_a_masked_display_failure_that_leaves_an_object_still_stops(host, monkeypatch, tmp_path):
    def half_built(_page, _fitz, _candidate, *, doc, **_kwargs):
        doc.addObject("Image::ImagePlane", "PDF_MaskedImageDisplay")
        raise FictionalMuPdfError("fictional failure after the overlay existed")

    fixture, _planes = _masked_page(monkeypatch, tmp_path, half_built)
    with pytest.raises(RuntimeError, match="left partial objects"):
        fixture.import_page([fixture.stroke(0, 150)], fixture.options(ignore_images=False))
