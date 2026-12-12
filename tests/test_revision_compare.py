"""Revision compare: pair sheets, line them up, report what really changed.

Every PDF here is generated on the fly with fictional data (job D042, mark
EX101, sheets E-1 ...). No real drawing is used.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pymupdf
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_ROOT = REPO_ROOT / "PDFVectorImporter"
if str(MOD_ROOT) not in sys.path:
    sys.path.insert(0, str(MOD_ROOT))

from pdfcadcore import revision_compare as rc  # noqa: E402
from pdfcadcore.primitive_extractor import extract_page  # noqa: E402

W, H = 1224.0, 792.0  # 17 x 11 in sheet


def _draw_sheet(page, *, sheet="E-1", member="W8x31", hole_x=200.0, dim="2'-6\"",
                add_line=False, drop_line=False, shift=(0.0, 0.0), k=1.0, title=True,
                view=(0.0, 0.0)):
    dx, dy = shift
    vx, vy = 0.0, 0.0  # extra offset of the beam view only (paper stays put)

    def P(x, y):
        return pymupdf.Point((x + vx) * k + dx, (y + vy) * k + dy)

    def line(a, b, w=0.8):
        page.draw_line(P(*a), P(*b), color=(0, 0, 0), width=w * k)

    def text(x, y, s, size=9):
        page.insert_text(P(x, y), s, fontsize=size * k, fontname="helv")

    page.draw_rect(pymupdf.Rect(P(20, 20), P(1204, 772)), color=(0, 0, 0), width=1.5 * k)
    if title:
        page.draw_rect(pymupdf.Rect(P(904, 652), P(1204, 772)), color=(0, 0, 0), width=1.0 * k)
        line((904, 690), (1204, 690))
        line((904, 725), (1204, 725))
        line((1050, 690), (1050, 772))
        text(912, 670, "JOB NO: D042", 9)
        text(912, 684, "FICTIONAL FABRICATOR - TEST SHEET", 7)
        text(912, 705, "DRAWN BY: XX", 8)
        text(912, 718, "SCALE: 1/2\" = 1'-0\"", 8)
        text(1058, 705, "TITLE: BEAM EX101", 8)
        text(912, 745, "SHEET NO.", 8)
        text(970, 750, sheet, 16)
        text(1058, 745, "DATE: 2026-12-07", 8)
    # Beam elevation with its member size and piece mark.
    vx, vy = view
    page.draw_rect(pymupdf.Rect(P(100, 300), P(700, 340)), color=(0, 0, 0), width=0.8 * k)
    text(360, 290, member, 10)
    text(110, 290, "EX101", 10)
    # One hole with a centre mark.
    page.draw_circle(P(hole_x, 320), 6 * k, color=(0, 0, 0), width=0.6 * k)
    line((hole_x - 10, 320), (hole_x + 10, 320), 0.3)
    line((hole_x, 310), (hole_x, 330), 0.3)
    # Overall dimension, text centred on the dimension line.
    line((100, 380), (700, 380), 0.4)
    line((100, 372), (100, 388), 0.4)
    line((700, 372), (700, 388), 0.4)
    width = pymupdf.get_text_length(dim, fontname="helv", fontsize=9)
    text(400 - width / 2, 376, dim, 9)
    vx, vy = 0.0, 0.0
    text(100, 470, "NOTES:", 9)
    text(100, 484, "1. ALL BOLTS 3/4\" DIA A325-N UNLESS NOTED.", 8)
    text(100, 497, "2. FICTIONAL TEST DATA, JOB D042.", 8)
    if add_line:
        line((150, 600), (450, 600))
    if not drop_line:
        line((150, 560), (450, 560))


def _pdf(path: Path, sheets, *, size=(W, H), rotate=0) -> Path:
    doc = pymupdf.open()
    for opts in sheets:
        page = doc.new_page(width=size[0], height=size[1])
        _draw_sheet(page, **opts)
        if rotate:
            page.set_rotation(rotate)
    doc.save(str(path))
    doc.close()
    return path


def _compare(tmp_path: Path, old_sheets, new_sheets, **kw):
    old = _pdf(tmp_path / "old.pdf", old_sheets, **kw.get("old_kw", {}))
    new = _pdf(tmp_path / "new.pdf", new_sheets, **kw.get("new_kw", {}))
    result = rc.compare_pdfs(str(old), str(new))
    json.dumps(result)  # must stay JSON-serialisable
    return result


def _kinds(pair):
    return sorted(c["kind"] for c in pair["changes"])


# ── the eight required scenarios ────────────────────────────────────────────

def test_member_size_text_change_is_one_text_change(tmp_path):
    result = _compare(tmp_path, [{"member": "W8x31"}], [{"member": "W8x35"}])
    (pair,) = result["pairs"]
    assert pair["paired_by"] == "sheet_number"
    assert pair["sheet"] == "E-1"
    assert _kinds(pair) == ["text_changed"]
    change = pair["changes"][0]
    assert (change["old"], change["new"]) == ("W8x31", "W8x35")
    x0, y0, x1, y1 = change["bbox"]
    assert 355 <= x0 <= 365 and 275 <= y0 <= 292 and x1 <= 400 and y1 <= 295
    assert len(pair["areas"]) == 1
    assert pair["areas"][0]["change_ids"] == [change["id"]]


def test_hole_moved_two_inches_is_reported_as_moves(tmp_path):
    result = _compare(tmp_path, [{"hole_x": 200.0}], [{"hole_x": 344.0}])
    (pair,) = result["pairs"]
    kinds = _kinds(pair)
    assert set(kinds) == {"geometry_moved"}, kinds
    items = sorted(c["item"] for c in pair["changes"])
    assert items == ["circle", "line", "line"]
    for change in pair["changes"]:
        assert change["move"] == [144.0, 0.0]
        assert "2.00 in" in change["detail"]
    # The circle and its centre mark move together: one change area.
    assert len(pair["areas"]) == 1


def test_line_added(tmp_path):
    result = _compare(tmp_path, [{}], [{"add_line": True}])
    (pair,) = result["pairs"]
    assert _kinds(pair) == ["geometry_added"]
    change = pair["changes"][0]
    assert change["item"] == "line"
    assert change["bbox"] == [150.0, 600.0, 450.0, 600.0]


def test_line_removed(tmp_path):
    result = _compare(tmp_path, [{}], [{"drop_line": True}])
    (pair,) = result["pairs"]
    assert _kinds(pair) == ["geometry_removed"]
    change = pair["changes"][0]
    assert change["item"] == "line"
    assert change["bbox"] == [150.0, 560.0, 450.0, 560.0]


def test_dimension_text_change_with_centred_text(tmp_path):
    result = _compare(tmp_path, [{"dim": "2'-6\""}], [{"dim": "2'-10\""}])
    (pair,) = result["pairs"]
    assert _kinds(pair) == ["text_changed"]
    change = pair["changes"][0]
    assert (change["old"], change["new"]) == ("2'-6\"", "2'-10\"")


def test_identical_sheet_shifted_10pt_reports_no_changes(tmp_path):
    result = _compare(tmp_path, [{}], [{"shift": (10.0, 10.0)}])
    (pair,) = result["pairs"]
    assert pair["changes"] == []
    assert pair["status"] == "unchanged"
    assert pair["alignment"]["dx"] == pytest.approx(10.0, abs=0.05)
    assert pair["alignment"]["dy"] == pytest.approx(10.0, abs=0.05)
    assert pair["alignment"]["scale"] == 1.0
    assert result["summary"]["changes"] == 0


def test_sheet_only_in_new_set(tmp_path):
    result = _compare(tmp_path, [{"sheet": "E-1"}, {"sheet": "E-2"}],
                      [{"sheet": "E-1"}, {"sheet": "E-2"}, {"sheet": "E-3"}])
    by_sheet = {p["sheet"]: p for p in result["pairs"]}
    assert set(by_sheet) == {"E-1", "E-2", "E-3"}
    assert by_sheet["E-3"]["paired_by"] == "only_in_new"
    assert by_sheet["E-3"]["status"] == "added_sheet"
    assert by_sheet["E-3"]["old_page"] is None and by_sheet["E-3"]["new_page"] == 3
    assert _kinds(by_sheet["E-3"]) == ["sheet_added"]
    for sid in ("E-1", "E-2"):
        assert by_sheet[sid]["paired_by"] == "sheet_number"
        assert by_sheet[sid]["changes"] == []


def test_sheet_order_swap_pairs_by_sheet_number(tmp_path):
    e1 = {"sheet": "E-1", "member": "W8x31", "hole_x": 200.0}
    e2 = {"sheet": "E-2", "member": "W10x12", "hole_x": 500.0}
    result = _compare(tmp_path, [e1, e2], [e2, e1])
    assert len(result["pairs"]) == 2
    for pair in result["pairs"]:
        assert pair["paired_by"] == "sheet_number"
        assert pair["changes"] == [], pair["changes"]
        assert "moved from page" in pair["pair_note"]
    by_sheet = {p["sheet"]: p for p in result["pairs"]}
    assert (by_sheet["E-1"]["old_page"], by_sheet["E-1"]["new_page"]) == (1, 2)
    assert (by_sheet["E-2"]["old_page"], by_sheet["E-2"]["new_page"]) == (2, 1)


# ── fallbacks, scale, review output ─────────────────────────────────────────

def test_without_sheet_numbers_pairs_by_page_and_says_so(tmp_path):
    result = _compare(tmp_path, [{"title": False}], [{"title": False, "member": "W8x35"}])
    (pair,) = result["pairs"]
    assert pair["paired_by"] == "page_index"
    assert "paired by page number" in pair["pair_note"]
    assert _kinds(pair) == ["text_changed"]


def test_re_plotted_at_half_size_reports_no_changes(tmp_path):
    result = _compare(tmp_path, [{}], [{"k": 0.5}], new_kw={"size": (W / 2, H / 2)})
    (pair,) = result["pairs"]
    assert pair["changes"] == [], pair["changes"][:5]
    assert pair["alignment"]["scale"] == pytest.approx(0.5, abs=1e-3)


def test_view_moved_on_fixed_paper_is_reported_as_moves(tmp_path):
    # The beam view moves 300 pt (more than the 3 in single-item limit) while
    # the border and title block stay put: the paper decides the alignment
    # and the view's line work and text are reported as moved, together.
    result = _compare(tmp_path, [{}], [{"view": (300.0, 40.0)}])
    (pair,) = result["pairs"]
    assert pair["alignment"]["dx"] == 0.0 and pair["alignment"]["dy"] == 0.0
    assert "border and title block" in pair["alignment"]["method"]
    kinds = set(_kinds(pair))
    assert kinds == {"geometry_moved", "text_moved"}, sorted(kinds)
    assert {tuple(c["move"]) for c in pair["changes"]} == {(300.0, 40.0)}
    texts = sorted(c["old"] for c in pair["changes"] if c["kind"] == "text_moved")
    assert texts == ["2'-6\"", "EX101", "W8x31"]


def test_same_text_nudged_is_unchanged_or_moved_never_changed(tmp_path):
    # Plotters nudge text by part of a character (kerning, stacked fractions,
    # runs split another way). Same characters must never be called a changed
    # value: a nudge under half a text height is no change, more is a move.
    def build(path, x_tag, x_frac, frac):
        doc = pymupdf.open()
        page = doc.new_page(width=W, height=H)
        _draw_sheet(page)
        page.insert_text((x_tag, 620), "EX102", fontsize=9, fontname="helv")
        page.insert_text((x_frac, 640), frac, fontsize=9, fontname="helv")
        doc.save(str(path))
        doc.close()
        return path

    old = build(tmp_path / "old.pdf", 600.0, 600.0, "10 1/2")
    new = build(tmp_path / "new.pdf", 601.5, 601.0, "101/2")
    (pair,) = rc.compare_pdfs(str(old), str(new))["pairs"]
    assert pair["changes"] == [], pair["changes"]

    new = build(tmp_path / "new2.pdf", 610.0, 600.0, "10 1/2")
    (pair,) = rc.compare_pdfs(str(old), str(new))["pairs"]
    assert _kinds(pair) == ["text_moved"], pair["changes"]
    assert pair["changes"][0]["old"] == "EX102"
    assert pair["changes"][0]["move"] == [10.0, 0.0]


def test_combined_edits_group_into_separate_areas(tmp_path):
    result = _compare(tmp_path, [{}], [{"member": "W8x35", "add_line": True}])
    (pair,) = result["pairs"]
    assert _kinds(pair) == ["geometry_added", "text_changed"]
    assert len(pair["areas"]) == 2
    assert result["summary"]["sheets_changed"] == 1
    assert result["summary"]["by_kind"] == {"geometry_added": 1, "text_changed": 1}


def _logo(color):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 20), False)
    pix.set_rect(pix.irect, color)
    pix.set_rect(pymupdf.IRect(5, 5, 15, 15), (0, 0, 0))
    return pix


def test_pictures_re_encoded_are_unchanged_and_replaced_are_reported(tmp_path):
    def build(path, how, color):
        doc = pymupdf.open()
        page = doc.new_page(width=W, height=H)
        _draw_sheet(page)
        rect = pymupdf.Rect(920, 600, 1000, 640)
        if how == "pixmap":
            page.insert_image(rect, pixmap=_logo(color))
        else:
            page.insert_image(rect, stream=_logo(color).tobytes("png"))
        doc.save(str(path))
        doc.close()
        return str(path)

    old = build(tmp_path / "old.pdf", "pixmap", (200, 30, 30))
    same = build(tmp_path / "same.pdf", "png", (200, 30, 30))
    other = build(tmp_path / "other.pdf", "pixmap", (30, 30, 200))
    assert rc.compare_pdfs(old, same)["pairs"][0]["changes"] == []
    (change,) = rc.compare_pdfs(old, other)["pairs"][0]["changes"]
    assert change["kind"] == "image_changed"
    assert change["bbox"] == [920.0, 600.0, 1000.0, 640.0]


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "pdf_revision_compare_cli", MOD_ROOT / "tools" / "pdf_revision_compare.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_writes_json_and_clouded_review_pdf(tmp_path, capsys):
    old = _pdf(tmp_path / "old.pdf", [{"sheet": "E-1"}, {"sheet": "E-2"}])
    new = _pdf(tmp_path / "new.pdf", [{"sheet": "E-1", "member": "W8x35"},
                                      {"sheet": "E-2"}, {"sheet": "E-3"}])
    out_json = tmp_path / "changes.json"
    out_pdf = tmp_path / "review.pdf"
    cli = _load_cli()
    code = cli.main([str(old), str(new), "--out-json", str(out_json), "--out-pdf", str(out_pdf)])
    assert code == 0
    printed = capsys.readouterr().out
    assert "W8x31 -> W8x35" in printed

    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["schema"] == rc.SCHEMA
    assert data["summary"]["sheets_changed"] == 2  # E-1 edited, E-3 new

    review = pymupdf.open(str(out_pdf))
    try:
        listing = review.page_count - 3
        assert listing >= 1
        first = review[0].get_text()
        assert "W8x31" in first and "W8x35" in first
        assert "NEW SHEET" in first
        names = {v["name"] for v in review.get_ocgs().values()}
        assert "REV CHANGES" in names
        # The E-1 sheet (first new page) carries a red cloud around the change.
        sheet = review[listing]
        red = [d for d in sheet.get_drawings()
               if d.get("color") and d["color"][0] > 0.8 and d["color"][1] < 0.1]
        assert red
        cloud = pymupdf.Rect(red[0]["rect"])
        change = data["pairs"][0]["changes"][0]["bbox"]
        assert cloud.contains(pymupdf.Rect(change))
    finally:
        review.close()


def test_review_shows_removed_line_as_dashed_ghost(tmp_path):
    old = _pdf(tmp_path / "old.pdf", [{}])
    new = _pdf(tmp_path / "new.pdf", [{"drop_line": True}])
    result = rc.compare_pdfs(str(old), str(new))
    (change,) = result["pairs"][0]["changes"]
    assert change["old_points"] == [[150.0, 560.0], [450.0, 560.0]]
    out = tmp_path / "review.pdf"
    listing = rc.write_review_pdf(str(new), result, str(out))
    review = pymupdf.open(str(out))
    try:
        ghosts = [d for d in review[listing].get_drawings()
                  if d.get("color") and d["color"][2] > 0.8 and d.get("dashes") not in (None, "[] 0")]
        assert ghosts
        ghost = pymupdf.Rect(ghosts[0]["rect"])
        assert (ghost.x0, ghost.x1) == pytest.approx((150.0, 450.0), abs=0.5)
        assert ghost.y0 == pytest.approx(560.0, abs=0.5)
    finally:
        review.close()


def test_cli_reports_unreadable_input(tmp_path, capsys):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    good = _pdf(tmp_path / "good.pdf", [{}])
    assert _load_cli().main([str(bad), str(good)]) == 2
    assert "ERROR" in capsys.readouterr().err


def test_rotated_sheet_cloud_and_label_land_on_the_change(tmp_path):
    old = _pdf(tmp_path / "old.pdf", [{}], rotate=90)
    new = _pdf(tmp_path / "new.pdf", [{"member": "W8x35"}], rotate=90)
    result = rc.compare_pdfs(str(old), str(new))
    (pair,) = result["pairs"]
    assert _kinds(pair) == ["text_changed"]
    out = tmp_path / "review.pdf"
    listing = rc.write_review_pdf(str(new), result, str(out))
    review = pymupdf.open(str(out))
    try:
        page = review[listing]
        data = extract_page(page, 1, scale=rc.PT_PER_MM, flip_y=False, detect_arcs=False)
        red = [p for p in data.primitives
               if p.stroke_color and p.stroke_color[0] > 0.8 and p.stroke_color[1] < 0.1]
        assert red
        box = red[0].bbox
        for p in red:
            box = (min(box[0], p.bbox[0]), min(box[1], p.bbox[1]),
                   max(box[2], p.bbox[2]), max(box[3], p.bbox[3]))
        cx0, cy0, cx1, cy1 = pair["changes"][0]["bbox"]
        assert box[0] <= cx0 and box[1] <= cy0 and box[2] >= cx1 and box[3] >= cy1
        labels = [t for t in data.text_items if t.text == "R1"]
        assert labels and abs(labels[0].rotation) < 1.0  # reads upright on screen
    finally:
        review.close()


# ── pure helpers ────────────────────────────────────────────────────────────

def _line(text, x0, y0, x1, y1, size=8.0):
    return rc._TextLine(text, (x0, y0, x1, y1), size)


def test_sheet_id_label_value_to_the_right_below_and_same_line():
    w, h = W, H
    right = [_line("SHEET NO.", 912, 738, 950, 747), _line("E-3", 970, 737, 995, 752, 16)]
    assert rc.read_sheet_id_from_lines(right, w, h).value == "E-3"
    below = [_line("DRAWING NUMBER", 1060, 700, 1130, 709), _line("S-101", 1062, 715, 1100, 730, 14)]
    assert rc.read_sheet_id_from_lines(below, w, h).value == "S-101"
    same = [_line("DWG NO: EX101-2", 1000, 740, 1100, 749)]
    assert rc.read_sheet_id_from_lines(same, w, h).value == "EX101-2"
    count = [_line("SHEET 2 OF 5", 1000, 740, 1080, 749)]
    assert rc.read_sheet_id_from_lines(count, w, h).value == "2"
    shaped = [_line("A2.1", 1100, 740, 1140, 760, 20), _line("12", 1000, 700, 1010, 709)]
    assert rc.read_sheet_id_from_lines(shaped, w, h).value == "A2.1"
    # Labels away from the title block zones are notes, not the sheet number.
    assert rc.read_sheet_id_from_lines([_line("SHEET NO. E-9", 100, 100, 180, 109)], w, h).value == ""
    # A revision mark is never a sheet number.
    assert rc.read_sheet_id_from_lines([_line("SHEET: REV-0", 1000, 740, 1100, 749)], w, h).value == ""
    assert rc.read_sheet_id_from_lines([_line("Rev-0", 1100, 740, 1140, 760, 20)], w, h).value == ""
    # A date is never a sheet number.
    assert rc.read_sheet_id_from_lines([_line("SHEET: 12/07/2026", 1000, 740, 1100, 749)], w, h).value == ""


def _ids(*values):
    return [rc.SheetId(value=v, key=rc.sheet_key(v), source="test") if v else rc.SheetId()
            for v in values]


def test_pairing_rules():
    pairs = rc.pair_sheets(_ids("E-1", "E-2"), _ids("E-2", "E-1", "E-3"))
    got = {(p["old_index"], p["new_index"], p["paired_by"]) for p in pairs}
    assert got == {(1, 0, "sheet_number"), (0, 1, "sheet_number"), (None, 2, "only_in_new")}
    pairs = rc.pair_sheets(_ids("E-1", "E-2"), _ids("E-1"))
    assert {(p["old_index"], p["new_index"], p["paired_by"]) for p in pairs} == {
        (0, 0, "sheet_number"), (1, None, "only_in_old")}
    # One-sheet files whose numbers differ are still the same drawing.
    (pair,) = rc.pair_sheets(_ids("E-1"), _ids("E-1A"))
    assert pair["paired_by"] == "page_index" and "do not match" in pair["pair_note"]
    # Duplicate numbers are not trusted; those pages fall back to the index.
    pairs = rc.pair_sheets(_ids("E-1", "E-2", "X", "X"), _ids("E-1", "E-2", "X", "X"))
    assert [p["paired_by"] for p in pairs] == [
        "sheet_number", "sheet_number", "page_index", "page_index"]
    assert "not unique" in pairs[2]["pair_note"]
    # Few numbers match: the matched sheet still pairs by number; the rest
    # pair by page (an unmatched number is more likely misread), with a note.
    pairs = rc.pair_sheets(_ids("E-1", "X1", "X2", "X3"), _ids("Y0", "Y1", "Y2", "E-1"))
    got = [(p["old_index"], p["new_index"], p["paired_by"]) for p in pairs]
    assert (0, 3, "sheet_number") in got
    assert sorted(g for g in got if g[2] == "page_index") == [
        (1, 1, "page_index"), (2, 2, "page_index"), (3, 0, "page_index")]
    assert not [g for g in got if g[2].startswith("only_in")]
    note = next(p["pair_note"] for p in pairs if p["old_index"] == 1)
    assert "sheet numbers differ (X1 / Y1)" in note
    assert "only 1 of 4 sheet numbers matched" in note


def test_bbox_to_model_matches_extract_page_mapping():
    assert rc.bbox_to_model((72.0, 72.0, 144.0, 108.0), 792.0, scale=1.0, flip_y=True) == \
        pytest.approx((25.4, 241.3, 50.8, 254.0))
    assert rc.bbox_to_model((72.0, 72.0, 144.0, 108.0), 792.0, scale=2.0, flip_y=False) == \
        pytest.approx((50.8, 50.8, 101.6, 76.2))
