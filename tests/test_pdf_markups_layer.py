"""PDF markups (annotations) go on their own layer, found by measurement.

Every fixture is a small fictional sheet (job D042, mark EX101) built with
PyMuPDF. Each marked-up page is extracted twice: as shipped, and with markup
measuring switched off (what the extractor did before PDF MARKUPS). The two
must be byte for byte equal (pickled) apart from the markup primitives'
layer name. The same page content is also saved without annotations, so the
content primitives of the marked-up page can be compared with the plain page.
"""
from __future__ import annotations

import dataclasses
import pickle
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PDFVectorImporter"))

pymupdf = pytest.importorskip("pymupdf")

from pdfcadcore import markup_annotations as markups  # noqa: E402
from pdfcadcore.drawing_clips import drawing_markups, get_clip_aware_drawings  # noqa: E402
from pdfcadcore.primitive_extractor import extract_page  # noqa: E402
from pdfcadcore.primitives import reset_ids  # noqa: E402

LAYER = markups.MARKUP_LAYER
RED = (1, 0, 0)


def _content(page):
    """The sheet's own drawing: one text line, one line, one box."""
    page.insert_text((50, 60), "JOB D042 MARK EX101", fontsize=11, fontname="helv")
    page.draw_line((50, 100), (300, 100), color=(0, 0, 0), width=1)
    page.draw_rect(pymupdf.Rect(320, 80, 420, 140), color=(0, 0, 1), width=1)


def cloud(page):
    annot = page.add_polygon_annot([(100, 200), (250, 200), (250, 300), (100, 300), (100, 200)])
    annot.set_border(width=1, clouds=2)
    annot.set_colors(stroke=RED)
    annot.update()
    return annot


def free_text(page):
    return page.add_freetext_annot(pymupdf.Rect(100, 320, 320, 350), "EX101 FIELD VERIFY",
                                   fontsize=10, text_color=RED, border_width=1)


def ink(page):
    annot = page.add_ink_annot([[(60, 400), (120, 420), (180, 400), (240, 430)]])
    annot.set_colors(stroke=RED)
    annot.update()
    return annot


def stamp(page):
    return page.add_stamp_annot(pymupdf.Rect(350, 300, 550, 360), stamp=0)


def link(page):
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(50, 45, 200, 65),
                      "uri": "https://example.invalid/D042"})


def square(page):
    annot = page.add_rect_annot(pymupdf.Rect(400, 450, 520, 520))
    annot.set_colors(stroke=RED)
    annot.update()
    return annot


def _save(tmp_path, name, *adders, rotation=0, after=None):
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    if rotation:
        page.set_rotation(rotation)
    _content(page)
    for add in adders:
        add(page)
    if after is not None:
        after(doc, page)
    path = tmp_path / name
    doc.save(str(path))
    doc.close()
    return path


def _extract(path):
    reset_ids()  # primitive ids count up per process; every extraction starts at 1
    doc = pymupdf.open(str(path))
    try:
        return extract_page(doc[0], 1)
    finally:
        doc.close()


def _extract_unmeasured(path):
    """The extraction with markup measuring switched off entirely."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(markups, "tag_markup_rows",
                      lambda page, rows, extended=True: markups.MarkupMatch())
        patch.setattr(markups, "markup_text_spans",
                      lambda page, tdict, extract: (frozenset(), markups.MarkupMatch()))
        return _extract(path)


def _split(page_data):
    """(content primitives, markup primitives, content text, markup text)."""
    ids = set(page_data.markups["text_item_ids"])
    return ([p for p in page_data.primitives if p.layer_name != LAYER],
            [p for p in page_data.primitives if p.layer_name == LAYER],
            [t for t in page_data.text_items if t.id not in ids],
            [t for t in page_data.text_items if t.id in ids])


def _same_bytes(left, right):
    return pickle.dumps(left, protocol=4) == pickle.dumps(right, protocol=4)


@pytest.fixture
def twin_opens(monkeypatch):
    """How many times a document twin was opened."""
    calls = []
    real = markups._open_twin

    def counting(doc):
        calls.append(doc.name)
        return real(doc)

    monkeypatch.setattr(markups, "_open_twin", counting)
    return calls


@pytest.fixture
def plain(tmp_path):
    return _extract(_save(tmp_path, "D042_plain.pdf"))


def _text_placement(items):
    return [(t.text, t.insertion, t.bbox, t.font_size, t.rotation) for t in items]


def _assert_only_the_layer_changed(path):
    """Extract ``path`` both ways; return the measured page."""
    measured, unmeasured = _extract(path), _extract_unmeasured(path)
    assert len(measured.primitives) == len(unmeasured.primitives)
    for moved, before in zip(measured.primitives, unmeasured.primitives, strict=True):
        if moved.layer_name == LAYER:
            moved = dataclasses.replace(moved, layer_name=before.layer_name)
        assert _same_bytes(moved, before)
    assert _same_bytes(measured.text_items, unmeasured.text_items)
    return measured


def _assert_markups_moved(path, plain_page):
    page_data = _assert_only_the_layer_changed(path)
    content, marked, content_text, _ = _split(page_data)
    assert marked, "the markup painted no primitive"
    # The page's own drawing is exactly the plain page's.
    assert _same_bytes(content, plain_page.primitives)
    # Text items keep every value except the page's font list, which also
    # names the fonts the annotations use.
    assert _text_placement(content_text) == _text_placement(plain_page.text_items)
    assert page_data.markups["drawing_rows"].status == markups.STATUS_PROVEN
    assert page_data.markups["drawing_rows"].unproven == 0
    return page_data


# -- a page with no annotations is exactly what it was ----------------------

def test_page_without_annotations_is_byte_for_byte_unchanged(tmp_path, monkeypatch, twin_opens):
    path = _save(tmp_path, "D042_plain.pdf")
    measured = _extract(path)
    assert twin_opens == []
    assert measured.markups["drawing_rows"].status == markups.STATUS_NONE
    assert measured.markups["text"].status == markups.STATUS_NONE
    assert measured.markups["text_item_ids"] == ()
    assert all(p.layer_name != LAYER for p in measured.primitives)
    assert LAYER not in measured.layers

    # The same extraction with markup measuring switched off entirely.
    monkeypatch.setattr(markups, "tag_markup_rows",
                        lambda page, rows, extended=True: markups.MarkupMatch())
    monkeypatch.setattr(markups, "markup_text_spans",
                        lambda page, tdict, extract: (frozenset(), markups.MarkupMatch()))
    unmeasured = _extract(path)
    assert _same_bytes(measured.primitives, unmeasured.primitives)
    assert _same_bytes(measured.text_items, unmeasured.text_items)
    assert measured.layers == unmeasured.layers
    assert measured.width == unmeasured.width and measured.height == unmeasured.height


def test_untagged_rows_carry_no_markup_key(tmp_path):
    doc = pymupdf.open(str(_save(tmp_path, "D042_plain.pdf")))
    try:
        rows = get_clip_aware_drawings(doc[0])
    finally:
        doc.close()
    assert rows and not any(markups.MARKUP_KEY in row for row in rows)
    assert drawing_markups(rows).status == markups.STATUS_NONE


# -- each kind of markup moves; the page content does not --------------------

def test_polygon_cloud_goes_on_the_markups_layer(tmp_path, plain):
    page_data = _assert_markups_moved(_save(tmp_path, "D042_cloud.pdf", cloud), plain)
    assert all(p.stroke_color == (1.0, 0.0, 0.0) for p in _split(page_data)[1])


def test_free_text_box_and_its_text_go_on_the_markups_layer(tmp_path, plain):
    page_data = _assert_markups_moved(_save(tmp_path, "D042_free_text.pdf", free_text),
                                      plain)
    _, _, content_text, markup_text = _split(page_data)
    assert "EX101 FIELD VERIFY" in " ".join(t.text for t in markup_text)
    assert "JOB D042 MARK EX101" in " ".join(t.text for t in content_text)
    assert page_data.markups["text"].status == markups.STATUS_PROVEN


def test_ink_goes_on_the_markups_layer(tmp_path, plain):
    _assert_markups_moved(_save(tmp_path, "D042_ink.pdf", ink), plain)


def test_stamp_drawing_and_text_go_on_the_markups_layer(tmp_path, plain):
    page_data = _assert_markups_moved(_save(tmp_path, "D042_stamp.pdf", stamp), plain)
    _, _, _, markup_text = _split(page_data)
    assert "APPROVED" in " ".join(t.text for t in markup_text).upper()


def test_every_markup_on_one_page_moves_and_is_counted_by_type(tmp_path, plain):
    page_data = _assert_markups_moved(
        _save(tmp_path, "D042_all.pdf", cloud, free_text, ink, stamp, square), plain)
    assert page_data.markups["drawing_rows"].by_subtype == {
        "FreeText": 1, "Ink": 1, "Polygon": 1, "Square": 1, "Stamp": 1}
    assert LAYER in page_data.layers


def test_a_markup_on_an_optional_content_layer_still_goes_on_the_markups_layer(tmp_path, plain):
    def on_ocg(doc, page):
        annot = cloud(page)
        annot.set_oc(doc.add_ocg("EX101 NOTES", on=True))
        annot.update()

    page_data = _assert_markups_moved(_save(tmp_path, "D042_cloud_ocg.pdf", after=on_ocg),
                                      plain)
    assert "EX101 NOTES" not in page_data.layers


# -- not markups -------------------------------------------------------------

def test_a_link_is_not_a_markup_and_costs_no_twin(tmp_path, plain, twin_opens):
    page_data = _extract(_save(tmp_path, "D042_link.pdf", link))
    assert twin_opens == []
    assert page_data.markups["drawing_rows"].status == markups.STATUS_NONE
    assert _same_bytes(page_data.primitives, plain.primitives)
    assert _same_bytes(page_data.text_items, plain.text_items)


def test_a_link_beside_a_markup_is_left_out_of_the_paint_runs(tmp_path, plain):
    path = _save(tmp_path, "D042_link_cloud.pdf", link, cloud, link)
    doc = pymupdf.open(str(path))
    try:
        found, runs, reason = markups.page_annotations(doc[0])
    finally:
        doc.close()
    assert [subtype for _, subtype in found] == ["Polygon"]
    assert [(run.markup, len(run.xrefs)) for run in runs] == [(True, 1)]
    assert reason == ""
    _assert_markups_moved(path, plain)


def test_popups_do_not_split_a_run_of_markups(tmp_path):
    def with_popups(doc, page):
        for add in (cloud, ink):
            annot = add(page)
            annot.set_popup(pymupdf.Rect(450, 600, 560, 680))
            annot.update()

    doc = pymupdf.open(str(_save(tmp_path, "D042_popups.pdf", after=with_popups)))
    try:
        subtypes = [doc.xref_get_key(row[0], "Subtype")[1] for row in doc[0].annot_xrefs()]
        found, runs, _ = markups.page_annotations(doc[0])
    finally:
        doc.close()
    assert "/Popup" in subtypes
    assert sorted(subtype for _, subtype in found) == ["Ink", "Polygon"]
    assert [(run.markup, len(run.xrefs)) for run in runs] == [(True, 2)]


def test_a_form_field_painted_after_the_markups_stays_page_content(tmp_path, plain):
    def field(doc, page):
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = "EX101_NOTE"
        widget.field_value = "D042 SHOP"
        widget.rect = pymupdf.Rect(380, 600, 560, 630)
        widget.border_color = (0, 0, 1)
        widget.border_width = 1
        page.add_widget(widget)

    page_data = _assert_only_the_layer_changed(
        _save(tmp_path, "D042_field.pdf", cloud, after=field))
    content, marked, _, markup_text = _split(page_data)
    assert marked and all(p.stroke_color == (1.0, 0.0, 0.0) for p in marked)
    assert page_data.markups["drawing_rows"].status == markups.STATUS_PROVEN
    # The field's own paint stays with the page, after the plain content.
    assert _same_bytes(content[:len(plain.primitives)], plain.primitives)
    assert "D042 SHOP" not in " ".join(t.text for t in markup_text)


# -- watch-fors --------------------------------------------------------------

def test_a_markup_without_an_appearance_stream_is_measured_as_mupdf_paints_it(tmp_path, plain):
    def without_ap(doc, page):
        annot = square(page)
        doc.xref_set_key(annot.xref, "AP", "null")

    path = _save(tmp_path, "D042_no_ap.pdf", after=without_ap)
    check = pymupdf.open(str(path))
    try:
        assert check.xref_get_key(check[0].annot_xrefs()[0][0], "AP")[0] == "null"
    finally:
        check.close()
    _assert_markups_moved(path, plain)


@pytest.mark.parametrize("flag", ["PDF_ANNOT_IS_HIDDEN", "PDF_ANNOT_IS_NO_VIEW"])
def test_a_hidden_markup_paints_nothing_and_moves_nothing(tmp_path, plain, flag):
    def hidden(doc, page):
        annot = cloud(page)
        annot.set_flags(getattr(pymupdf, flag))
        annot.update()

    page_data = _extract(_save(tmp_path, "D042_hidden.pdf", after=hidden))
    match = page_data.markups["drawing_rows"]
    assert match.annotations and match.indices == ()
    assert match.status == markups.STATUS_PROVEN
    assert _same_bytes(page_data.primitives, plain.primitives)
    assert _same_bytes(page_data.text_items, plain.text_items)


@pytest.mark.parametrize("rotation", [90, 270])
def test_markups_on_a_rotated_page_move_and_content_does_not(tmp_path, rotation):
    plain_rotated = _extract(_save(tmp_path, "D042_plain_r.pdf", rotation=rotation))
    page_data = _assert_markups_moved(
        _save(tmp_path, "D042_rotated.pdf", cloud, free_text, stamp, rotation=rotation),
        plain_rotated)
    _, _, _, markup_text = _split(page_data)
    assert "EX101 FIELD VERIFY" in " ".join(t.text for t in markup_text)


def test_flattened_markups_are_page_content_and_stay_put(tmp_path, plain, twin_opens):
    page_data = _extract(_save(tmp_path, "D042_flattened.pdf", cloud, free_text, stamp,
                               after=lambda doc, page: doc.bake()))
    assert twin_opens == []
    assert all(p.layer_name != LAYER for p in page_data.primitives)
    assert page_data.markups["text_item_ids"] == ()
    # The baked markups are there, as content.
    assert len(page_data.primitives) > len(plain.primitives)
    assert "EX101 FIELD VERIFY" in " ".join(t.text for t in page_data.text_items)


def test_content_that_looks_like_a_markup_stays_content(tmp_path, plain):
    def red_cloud_in_content(doc, page):
        page.draw_polyline([(100, 200), (250, 200), (250, 300), (100, 300), (100, 200)],
                           color=RED, width=1)
        page.insert_text((100, 340), "EX101 FIELD VERIFY", fontsize=10, color=RED)

    page_data = _extract(_save(tmp_path, "D042_lookalike.pdf", after=red_cloud_in_content))
    assert page_data.markups["drawing_rows"].status == markups.STATUS_NONE
    assert all(p.layer_name != LAYER for p in page_data.primitives)
    assert page_data.markups["text_item_ids"] == ()


def test_a_twin_that_cannot_be_opened_leaves_the_page_as_it_was(tmp_path, plain, monkeypatch):
    def refuse(doc):
        raise RuntimeError("no twin")

    monkeypatch.setattr(markups, "_open_twin", refuse)
    page_data = _extract(_save(tmp_path, "D042_cloud.pdf", cloud))
    match = page_data.markups["drawing_rows"]
    assert match.status == markups.STATUS_UNAVAILABLE and "no twin" in match.reason
    assert all(p.layer_name != LAYER for p in page_data.primitives)
    assert page_data.markups["text_item_ids"] == ()


def test_an_in_memory_document_is_measured_from_its_bytes(tmp_path, plain):
    path = _save(tmp_path, "D042_cloud.pdf", cloud)
    from_file = _assert_markups_moved(path, plain)
    memory = pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    reset_ids()
    try:
        assert not memory.name
        page_data = extract_page(memory[0], 1)
    finally:
        memory.close()
    assert page_data.markups["drawing_rows"].status == markups.STATUS_PROVEN
    assert _same_bytes(page_data.primitives, from_file.primitives)
    assert _same_bytes(page_data.text_items, from_file.text_items)


# -- stacked-fraction ownership controls -------------------------------------

_FRAC_RECT = pymupdf.Rect(200, 196, 280, 250)
# Coordinates in display space (y down) for a vertically stacked 7/16 at 8pt Helvetica.
# 11pt (~1.38 em) vertical separation keeps "7", "/" and "16" as three distinct
# raw PDF spans while staying well inside the stacked-fraction merger window.
_FRAC_NUMER = (230.0, 210.0, "7")
_FRAC_SLASH = (231.0, 221.0, "/")
_FRAC_DENOM = (228.0, 232.0, "16")


def _draw_fraction_spans(page, spans, *, fontsize=8.0, color=(0, 0, 0)):
    for x, y, text in spans:
        page.insert_text((x, y), text, fontsize=fontsize, fontname="helv", color=color)


def _add_text_stamp(doc, page, rect, spans, *, fontsize=8.0, color=(0, 0, 0)):
    """Attach a /Stamp annotation whose normal appearance paints ``spans``."""
    annot = page.add_stamp_annot(rect, stamp=0)
    w, h = float(rect.width), float(rect.height)
    r, g, b = (float(c) for c in color)
    ops = [f"{r:.4f} {g:.4f} {b:.4f} rg"]
    for x, y, text in spans:
        # Form XObject space has origin at rect bottom-left, y pointing up.
        lx = float(x) - float(rect.x0)
        ly = float(rect.y1) - float(y)
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"BT /F1 {fontsize:.2f} Tf 1 0 0 1 {lx:.2f} {ly:.2f} Tm ({escaped}) Tj ET")
    xobj = doc.get_new_xref()
    doc.update_object(
        xobj,
        f"<< /Type /XObject /Subtype /Form /FormType 1 "
        f"/BBox [0 0 {w:.2f} {h:.2f}] "
        f"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> >>",
    )
    doc.update_stream(xobj, ("\n".join(ops) + "\n").encode("ascii"))
    doc.xref_set_key(annot.xref, "AP", f"<< /N {xobj} 0 R >>")
    return annot


def test_stacked_fraction_painted_by_stamp_keeps_markup_ownership(tmp_path, plain):
    def stamp_fraction(doc, page):
        _add_text_stamp(doc, page, _FRAC_RECT, [_FRAC_NUMER, _FRAC_SLASH, _FRAC_DENOM])

    path = _save(tmp_path, "D042_stamp_frac.pdf", after=stamp_fraction)
    page_data = _assert_only_the_layer_changed(path)
    _, _, content_text, markup_text = _split(page_data)
    assert page_data.markups["text"].status == markups.STATUS_PROVEN
    assert page_data.markups["text"].unproven == 0
    assert len(page_data.markups["text"].indices) == 3  # all 3 raw spans proved
    assert [t.text.strip() for t in markup_text] == ["7/16"]
    assert all(t.text.strip() != "7/16" for t in content_text)
    assert _text_placement(content_text) == _text_placement(plain.text_items)


def test_mixed_ownership_stacked_fraction_stays_separately_switchable(tmp_path):
    # Base drawing paints "7" and "16"; Stamp paints ONLY "/" in matching font,
    # size and color. Without ownership separation they would merge into "7/16";
    # with ownership separation they must NOT fuse, so hiding PDF MARKUPS
    # restores the exact base drawing.
    def base_digits(doc, page):
        _draw_fraction_spans(page, [_FRAC_NUMER, _FRAC_DENOM])

    def base_digits_plus_stamp_slash(doc, page):
        _draw_fraction_spans(page, [_FRAC_NUMER, _FRAC_DENOM])
        _add_text_stamp(doc, page, _FRAC_RECT, [_FRAC_SLASH])

    plain_digits = _extract(_save(tmp_path, "D042_base_digits.pdf", after=base_digits))
    mixed_path = _save(tmp_path, "D042_mixed_frac.pdf", after=base_digits_plus_stamp_slash)
    # Control: prove the geometry/bindings really are a mergeable stacked 7/16
    # when ownership is ignored.
    unmeasured = _extract_unmeasured(mixed_path)
    assert "7/16" in [t.text.strip() for t in unmeasured.text_items]

    page_data = _extract(mixed_path)
    _, _, content_text, markup_text = _split(page_data)
    assert page_data.markups["text"].status == markups.STATUS_PROVEN
    assert page_data.markups["text"].unproven == 0
    assert [t.text.strip() for t in markup_text] == ["/"]
    assert all(t.text.strip() != "7/16" for t in page_data.text_items)
    assert sorted(t.text.strip() for t in content_text if t.text.strip() in {"7", "16", "/"}) == ["16", "7"]
    assert _text_placement(content_text) == _text_placement(plain_digits.text_items)


def test_stacked_fraction_on_base_drawing_stays_on_base_layer(tmp_path):
    def base_fraction(doc, page):
        _draw_fraction_spans(page, [_FRAC_NUMER, _FRAC_SLASH, _FRAC_DENOM])

    def base_fraction_with_cloud(doc, page):
        _draw_fraction_spans(page, [_FRAC_NUMER, _FRAC_SLASH, _FRAC_DENOM])
        cloud(page)

    plain_frac = _extract(_save(tmp_path, "D042_base_frac_plain.pdf", after=base_fraction))
    page_data = _assert_markups_moved(
        _save(tmp_path, "D042_base_frac_cloud.pdf", after=base_fraction_with_cloud), plain_frac)
    _, _, content_text, markup_text = _split(page_data)
    assert "7/16" in [t.text.strip() for t in content_text]
    assert markup_text == []


def test_markup_stacked_fraction_overlay_does_not_collapse_into_base_fraction(tmp_path):
    # Base drawing has 7/16 AND a Stamp paints an identical 7/16 at the exact
    # same coordinates/font/color. Both must stay separate so hiding markups
    # leaves the base drawing's 7/16 intact.
    def base_fraction(doc, page):
        _draw_fraction_spans(page, [_FRAC_NUMER, _FRAC_SLASH, _FRAC_DENOM])

    def overlaid(doc, page):
        _draw_fraction_spans(page, [_FRAC_NUMER, _FRAC_SLASH, _FRAC_DENOM])
        _add_text_stamp(doc, page, _FRAC_RECT, [_FRAC_NUMER, _FRAC_SLASH, _FRAC_DENOM])

    plain_frac = _extract(_save(tmp_path, "D042_overlay_plain.pdf", after=base_fraction))
    page_data = _extract(_save(tmp_path, "D042_overlay_both.pdf", after=overlaid))
    _, _, content_text, markup_text = _split(page_data)
    assert page_data.markups["text"].status == markups.STATUS_PROVEN
    assert page_data.markups["text"].unproven == 0
    assert len(page_data.markups["text"].indices) == 3
    assert [t.text.strip() for t in markup_text] == ["7/16"]
    assert "7/16" in [t.text.strip() for t in content_text]
    assert _text_placement(content_text) == _text_placement(plain_frac.text_items)


# -- the matcher itself ------------------------------------------------------

def _row(seqno, name):
    return {"type": "s", "seqno": seqno, "name": name}


def _match(full, runs, twin):
    return markups._match_runs(full, runs, twin, markups._rows_same, markups._seqno_offset)


def test_matcher_attributes_only_the_equal_tail():
    full = [_row(0, "content"), _row(1, "content"), _row(2, "a"), _row(3, "b")]
    assert _match(full, [markups._Run(True, [9])], [[_row(0, "a"), _row(1, "b")]]) == ((2, 3), 0)


def test_matcher_stops_at_the_first_difference_and_counts_the_rest_unproven():
    full = [_row(0, "content"), _row(1, "joined"), _row(2, "b")]
    assert _match(full, [markups._Run(True, [9])], [[_row(0, "a"), _row(1, "b")]]) == ((2,), 1)


def test_matcher_requires_one_paint_order_offset_per_run():
    full = [_row(5, "a"), _row(9, "b")]
    assert _match(full, [markups._Run(True, [9])], [[_row(0, "a"), _row(1, "b")]]) == ((1,), 1)


def test_matcher_skips_a_trailing_non_markup_run_without_tagging_it():
    full = [_row(0, "content"), _row(1, "a"), _row(2, "field")]
    runs = [markups._Run(True, [8]), markups._Run(False, [9])]
    assert _match(full, runs, [[_row(0, "a")], [_row(0, "field")]]) == ((1,), 0)


def test_summary_is_plain_json_ready_counts():
    match = markups.MarkupMatch(markups.STATUS_PARTIAL, ((12, "Polygon"), (14, "FreeText")),
                                (7, 8, 9), 2, "joined")
    assert markups.summarize(match) == {
        "status": "partial", "annotations": 2, "by_subtype": {"FreeText": 1, "Polygon": 1},
        "items": 3, "unproven": 2, "reason": "joined"}
    assert markups.summarize(None) == {
        "status": "none", "annotations": 0, "by_subtype": {}, "items": 0, "unproven": 0}
