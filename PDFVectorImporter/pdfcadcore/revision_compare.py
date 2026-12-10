# -*- coding: utf-8 -*-
# revision_compare.py — content-level compare of two drawing-set revisions
# BlueCollar Systems — BUILT. NOT BOUGHT.
"""
Compare two revisions of a PDF drawing set by their extracted content.

A picture overlay can only say "these pixels differ". The importers already
extract the real lines, arcs and text, so this module says what changed:
``W8x31 -> W8x35 on sheet E-3``, ``line added``, ``hole moved 2.00 in``.

Steps, per document pair:

1. **Pair the sheets** by the sheet number read from the title block. When a
   number cannot be read (or is not unique) the pair falls back to the page
   index and says so in ``paired_by`` / ``pair_note``.
2. **Line each pair up**: a whole-sheet shift and uniform scale (a re-plotted
   or re-sized sheet) found from the border, the title block text and the
   page size, scored by how much content it lines up.
3. **Diff the content** with the shared extractor (``extract_page``): text
   changed / added / removed / moved, and lines, arcs, circles, polylines and
   closed shapes added / removed / moved / changed. Line work that is merely
   split or joined differently between the revisions counts as unchanged.
4. **Group** nearby changes into change areas with a bounding box.

The result is plain JSON-serialisable data. Every ``bbox`` is in PDF points
on the NEW sheet, origin at the top-left corner of the visible page, x to the
right and y down (the page as a viewer shows it, PyMuPDF ``page.rect``
space). :func:`bbox_to_model` maps a bbox into the model space a host built
with :func:`extract_page`, so a host can draw a "REV CHANGES" layer from it.
"""
from __future__ import annotations

import gc
import hashlib
import math
import os
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA = "bluecollar.revision_compare/1"
PT_PER_MM = 72.0 / 25.4
PT_PER_IN = 72.0

Point = Tuple[float, float]
BBox = Tuple[float, float, float, float]


# ─────────────────────────────────────────────────────────────────────────────
# Settings
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class CompareConfig:
    """Tolerances in PDF points on the new sheet (72 pt = 1 in of paper)."""

    #: Two items closer than this after alignment are the same item.
    tol_pt: float = 0.5
    #: Largest displacement still reported as a move (3 in of paper).
    move_max_pt: float = 216.0
    #: A longer move counts when this many items share it (a moved view)...
    group_move_min_items: int = 5
    #: ...up to this far (20 in of paper).
    group_move_max_pt: float = 1440.0
    #: Changes closer than this share one change area.
    group_gap_pt: float = 18.0
    #: Padding added around each change area's bbox.
    area_pad_pt: float = 6.0
    #: Look for a whole-sheet shift / scale before comparing.
    align: bool = True
    min_scale: float = 0.2
    max_scale: float = 5.0
    #: Promote circular polylines to arcs / circles (shared extractor rule).
    detect_arcs: bool = True
    #: Compare raster pictures by placement and stream bytes.
    compare_images: bool = True
    #: Above this many vector items per sheet the geometry diff is skipped
    #: (text is still compared) and a warning says so.
    max_geometry_items: int = 250000
    #: Sample spacing when testing whether line work is still drawn.
    coverage_step_pt: float = 1.0
    max_samples_per_item: int = 4000

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SheetId:
    """A sheet number read from a title block."""

    value: str = ""
    key: str = ""
    source: str = ""
    priority: int = 99

    def to_dict(self) -> Dict[str, Any]:
        return {"value": self.value, "source": self.source}


# ─────────────────────────────────────────────────────────────────────────────
# Small geometry helpers
# ─────────────────────────────────────────────────────────────────────────────

def _r(value: float, nd: int = 2) -> float:
    return round(float(value), nd)


def _rb(box: BBox) -> List[float]:
    return [_r(box[0]), _r(box[1]), _r(box[2]), _r(box[3])]


def _bbox_of(points: Iterable[Point]) -> BBox:
    xs: List[float] = []
    ys: List[float] = []
    for x, y in points:
        xs.append(x)
        ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys))


def _union(a: Optional[BBox], b: Optional[BBox]) -> Optional[BBox]:
    if a is None:
        return b
    if b is None:
        return a
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _pad(box: BBox, pad: float) -> BBox:
    return (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad)


def _boxes_touch(a: BBox, b: BBox, gap: float) -> bool:
    return not (a[2] + gap < b[0] or b[2] + gap < a[0]
                or a[3] + gap < b[1] or b[3] + gap < a[1])


def _center(box: BBox) -> Point:
    return ((box[0] + box[2]) * 0.5, (box[1] + box[3]) * 0.5)


def _d2(a: Point, b: Point) -> float:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy


def _seg_d2(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx = bx - ax
    vy = by - ay
    wx = px - ax
    wy = py - ay
    vv = vx * vx + vy * vy
    if vv <= 1e-18:
        return wx * wx + wy * wy
    t = (wx * vx + wy * vy) / vv
    if t <= 0.0:
        return wx * wx + wy * wy
    if t >= 1.0:
        ex = px - bx
        ey = py - by
        return ex * ex + ey * ey
    cx = ax + t * vx - px
    cy = ay + t * vy - py
    return cx * cx + cy * cy


def _edges(points: Sequence[Point]) -> Iterable[Tuple[Point, Point]]:
    """Consecutive vertex pairs of a path."""
    for k in range(len(points) - 1):
        yield points[k], points[k + 1]


def _path_length(points: Sequence[Point]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in _edges(points))


class _Xf:
    """Similarity without rotation: ``p' = s * p + (tx, ty)``."""

    __slots__ = ("s", "tx", "ty")

    def __init__(self, s: float = 1.0, tx: float = 0.0, ty: float = 0.0) -> None:
        self.s = float(s)
        self.tx = float(tx)
        self.ty = float(ty)

    def pt(self, p: Point) -> Point:
        return (self.s * p[0] + self.tx, self.s * p[1] + self.ty)

    def box(self, b: BBox) -> BBox:
        x0, y0 = self.pt((b[0], b[1]))
        x1, y1 = self.pt((b[2], b[3]))
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    def is_identity(self) -> bool:
        return abs(self.s - 1.0) < 1e-9 and abs(self.tx) < 1e-9 and abs(self.ty) < 1e-9


class _Grid:
    """Uniform hash grid of object ids."""

    __slots__ = ("cell", "cells")

    def __init__(self, cell: float) -> None:
        self.cell = max(float(cell), 1e-3)
        self.cells: Dict[Tuple[int, int], List[int]] = defaultdict(list)

    def _k(self, v: float) -> int:
        return int(math.floor(v / self.cell))

    def add_point(self, p: Point, oid: int) -> None:
        self.cells[(self._k(p[0]), self._k(p[1]))].append(oid)

    def keys_for_box(self, box: BBox) -> Iterable[Tuple[int, int]]:
        kx0, kx1 = self._k(box[0]), self._k(box[2])
        ky0, ky1 = self._k(box[1]), self._k(box[3])
        for kx in range(kx0, kx1 + 1):
            for ky in range(ky0, ky1 + 1):
                yield (kx, ky)

    def add_box(self, box: BBox, oid: int) -> None:
        for key in self.keys_for_box(box):
            self.cells[key].append(oid)

    def query(self, box: BBox) -> List[int]:
        out: List[int] = []
        get = self.cells.get
        for key in self.keys_for_box(box):
            hit = get(key)
            if hit:
                out.extend(hit)
        return out


def _seg_cell_boxes(a: Point, b: Point, step: float, pad: float) -> Iterable[BBox]:
    """Boxes covering segment ``a``-``b`` in pieces no longer than ``step``."""
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    n = max(1, int(math.ceil(length / max(step, 1e-6))))
    px, py = a
    for i in range(1, n + 1):
        t = i / n
        qx = a[0] + (b[0] - a[0]) * t
        qy = a[1] + (b[1] - a[1]) * t
        yield (min(px, qx) - pad, min(py, qy) - pad, max(px, qx) + pad, max(py, qy) + pad)
        px, py = qx, qy


# ─────────────────────────────────────────────────────────────────────────────
# Page coordinates
# ─────────────────────────────────────────────────────────────────────────────

def _display_transform(page) -> Tuple[float, float, float, float, float, float]:
    """Source-to-display affine, identical to the one ``extract_page`` uses."""
    from .primitive_extractor import _page_rotation_transform

    return _page_rotation_transform(page.rect, getattr(page, "rotation_matrix", None))


def _apply6(m: Sequence[float], x: float, y: float) -> Point:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _display_box(m: Sequence[float], box: Sequence[float]) -> BBox:
    pts = [_apply6(m, box[0], box[1]), _apply6(m, box[2], box[1]),
           _apply6(m, box[2], box[3]), _apply6(m, box[0], box[3])]
    return _bbox_of(pts)


def bbox_to_model(bbox: Sequence[float], page_height_pt: float,
                  scale: float = 1.0, flip_y: bool = True) -> BBox:
    """Map a result bbox into the model space of ``extract_page``.

    ``extract_page(page, n, scale=scale, flip_y=flip_y)`` places a display
    point ``(x, y)`` at ``(x, H - y) * 25.4/72 * scale`` (y flipped) or
    ``(x, y) * 25.4/72 * scale``. Hosts use this to put the REV CHANGES layer
    exactly over the imported sheet.
    """
    f = float(scale) / PT_PER_MM
    x0, y0, x1, y1 = (float(v) for v in bbox)
    if flip_y:
        h = float(page_height_pt)
        y0, y1 = h - y1, h - y0
    return (x0 * f, y0 * f, x1 * f, y1 * f)


# ─────────────────────────────────────────────────────────────────────────────
# Sheet numbers from the title block
# ─────────────────────────────────────────────────────────────────────────────

# Generic drafting labels for a sheet / drawing number, most specific first.
_SHEET_LABELS: Tuple[Tuple[int, "re.Pattern[str]"], ...] = (
    (0, re.compile(r"(?:DWG|DRAWING|DRWG|DRG)\.?\s*(?:NO\b\.?|NUMBER\b|NUM\b|#)\s*[:#.]?", re.I)),
    (1, re.compile(r"(?:SHEET|SHT)\.?\s*(?:NO\b\.?|NUMBER\b|NUM\b|#)\s*[:#.]?", re.I)),
    (2, re.compile(r"(?:SHEET|SHT)\b\.?\s*:?", re.I)),
)
_OF_COUNT = re.compile(r"^\s*([A-Z0-9][A-Z0-9.\-]*)\s+OF\s+\d+\s*$", re.I)
_DATE = re.compile(r"^\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}$")
_REV_TOKEN = re.compile(r"^(?:REV|REVISION|R)\b\.?\s*[-.#:]?\s*[0-9A-Z]{0,2}$|^REV[-.]?\d", re.I)
_SHEET_SHAPE = re.compile(r"^[A-Z]{1,3}[-.]?\d{1,4}(?:[.\-]\d{1,3})?[A-Z]?$")
_NOT_IDS = {"OF", "AND", "THE", "SEE", "NTS", "N.T.S.", "TBD", "VARIES", "AS NOTED",
            "SCALE", "DATE", "REV", "NONE", "NO", "BY", "TITLE", "SIZE"}


class _TextLine:
    __slots__ = ("text", "box", "size")

    def __init__(self, text: str, box: BBox, size: float) -> None:
        self.text = text
        self.box = box
        self.size = size


def sheet_key(value: str) -> str:
    """Normalised form used to pair sheet numbers (case, spaces, dashes)."""
    text = (value or "").upper()
    text = text.replace("–", "-").replace("—", "-").replace("−", "-")
    return re.sub(r"\s+", "", text)


def _valid_sheet_value(value: str) -> bool:
    v = (value or "").strip().strip(":#").strip()
    if not v or len(v) > 20 or len(v.split()) > 3:
        return False
    if v.upper() in _NOT_IDS or _DATE.match(v) or _REV_TOKEN.match(v):
        return False
    if re.search(r"\d", v):
        return True
    return bool(re.fullmatch(r"[A-Z]{2,5}", v))


def _clean_value(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().strip(":#").strip())


def _title_zone(box: BBox, w: float, h: float) -> Optional[int]:
    """0 = lower right corner, 1 = bottom band or right strip, None = elsewhere."""
    cx, cy = _center(box)
    fx = cx / max(w, 1e-6)
    fy = cy / max(h, 1e-6)
    if fx >= 0.45 and fy >= 0.55:
        return 0
    if fy >= 0.70 or fx >= 0.70:
        return 1
    return None


def read_sheet_id_from_lines(lines: Sequence[_TextLine], page_w: float, page_h: float) -> SheetId:
    """Pick the sheet number out of text lines (display coordinates).

    Looks for a sheet / drawing number label in the title-block zones and
    takes the value after it, to its right or just below it. Without a label
    the largest sheet-number-shaped token in the lower right corner is used.
    """
    best: Optional[SheetId] = None

    def offer(value: str, priority: int, source: str) -> None:
        nonlocal best
        value = _clean_value(value)
        m = _OF_COUNT.match(value)
        if m:
            value, priority = m.group(1), priority + 3
        if not _valid_sheet_value(value):
            return
        cand = SheetId(value=value, key=sheet_key(value), source=source, priority=priority)
        if best is None or cand.priority < best.priority:
            best = cand

    zoned = [(ln, _title_zone(ln.box, page_w, page_h)) for ln in lines]
    for ln, zone in zoned:
        if zone is None:
            continue
        for prio, rx in _SHEET_LABELS:
            m = rx.match(ln.text.strip())
            if not m:
                continue
            label_prio = prio + zone
            rest = ln.text.strip()[m.end():].strip()
            if rest:
                offer(rest, label_prio, "title-block label, same line")
                break
            # Value to the right on the same row, or just below the label.
            size = max(ln.size, 4.0)
            lx0, ly0, lx1, ly1 = ln.box
            lcy = (ly0 + ly1) * 0.5
            near: List[Tuple[float, _TextLine, str]] = []
            for other, _z in zoned:
                if other is ln:
                    continue
                ox0, oy0, ox1, oy1 = other.box
                ocy = (oy0 + oy1) * 0.5
                if abs(ocy - lcy) <= 0.6 * max(ly1 - ly0, oy1 - oy0, size) and ox0 >= lx1 - 1.0:
                    gap = ox0 - lx1
                    if gap <= 14.0 * size:
                        near.append((gap, other, "right of"))
                elif oy0 >= ly1 - 1.0 and oy0 - ly1 <= 5.0 * max(size, 8.0):
                    if ox1 >= lx0 - 3.0 * size and ox0 <= lx1 + 10.0 * size:
                        near.append((oy0 - ly1 + 0.25 * abs(ox0 - lx0), other, "below"))
            for _gap, other, where in sorted(near, key=lambda item: item[0]):
                if _valid_sheet_value(_clean_value(other.text)) or _OF_COUNT.match(other.text):
                    offer(other.text, label_prio, "title-block label, value " + where)
                    break
            break

    if best is None:
        cands = [ln for ln, zone in zoned
                 if zone == 0 and _SHEET_SHAPE.match(_clean_value(ln.text).upper())]
        if cands:
            big = max(cands, key=lambda ln: (ln.size, ln.box[2], ln.box[3]))
            offer(big.text, 6, "largest sheet-number-shaped text in the title block")
    return best or SheetId()


def _light_text_lines(page) -> List[_TextLine]:
    """Cheap text lines for sheet-number pairing (no font programs, no images)."""
    try:
        import pymupdf as _fz  # type: ignore
    except ImportError:  # pragma: no cover - legacy hosts
        import fitz as _fz  # type: ignore
    flags = getattr(_fz, "TEXTFLAGS_TEXT", 0)
    try:
        data = page.get_text("dict", flags=flags)
    except (RuntimeError, TypeError, ValueError):
        return []
    m = _display_transform(page)
    out: List[_TextLine] = []
    for block in data.get("blocks", ()):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", ()):
            spans = line.get("spans", ())
            text = "".join(str(s.get("text", "")) for s in spans)
            text = re.sub(r"\s+", " ", text).strip()
            if not text:
                continue
            dx, dy = line.get("dir", (1.0, 0.0))
            ddx, ddy = _apply6((m[0], m[1], m[2], m[3], 0.0, 0.0), dx, dy)
            if abs(ddy) > 0.2 or ddx <= 0:
                continue  # vertical / upside-down text is not read for sheet numbers
            size = max((float(s.get("size", 0.0) or 0.0) for s in spans), default=0.0)
            out.append(_TextLine(text, _display_box(m, line.get("bbox", (0, 0, 0, 0))), size))
    return out


def read_sheet_id(page) -> SheetId:
    """Read the sheet number printed in a page's title block (may be empty)."""
    rect = page.rect
    return read_sheet_id_from_lines(_light_text_lines(page), float(rect.width), float(rect.height))


# ─────────────────────────────────────────────────────────────────────────────
# Sheet pairing
# ─────────────────────────────────────────────────────────────────────────────

def pair_sheets(old_ids: Sequence[SheetId], new_ids: Sequence[SheetId]) -> List[Dict[str, Any]]:
    """Pair pages by sheet number; fall back to the page index and say so.

    Returns dicts with 0-based ``old_index`` / ``new_index`` (None when the
    sheet exists on one side only), ``paired_by`` and ``pair_note``.
    """
    def usable(ids: Sequence[SheetId]) -> Dict[str, int]:
        counts: Dict[str, int] = defaultdict(int)
        for sid in ids:
            if sid.key:
                counts[sid.key] += 1
        return {sid.key: i for i, sid in enumerate(ids) if sid.key and counts[sid.key] == 1}

    old_map = usable(old_ids)
    new_map = usable(new_ids)
    common = [k for k in old_map if k in new_map]
    n_old, n_new = len(old_ids), len(new_ids)
    smaller = max(1, min(n_old, n_new))

    pairs: List[Dict[str, Any]] = []
    # When few numbers match, an unmatched number is more likely misread than
    # a sheet that exists on one side only: those pages pair by page instead.
    weak = len(common) * 2 < smaller
    if not common:
        # Sheet numbers do not explain the sets: pair everything by index.
        if not old_map or not new_map:
            why = "no usable sheet number was read on " + (
                "either revision" if not old_map and not new_map
                else ("the old revision" if not old_map else "the new revision"))
        else:
            why = "the sheet numbers read on the two revisions do not match"
        for i in range(max(n_old, n_new)):
            oi = i if i < n_old else None
            ni = i if i < n_new else None
            if oi is not None and ni is not None:
                pairs.append({"old_index": oi, "new_index": ni, "paired_by": "page_index",
                              "needs_confirmation": True,
                              "pair_note": f"paired by page number: {why}"})
            elif ni is not None:
                pairs.append({"old_index": None, "new_index": ni, "paired_by": "only_in_new",
                              "needs_confirmation": True,
                              "pair_note": f"no page {i + 1} in the old set ({why})"})
            else:
                pairs.append({"old_index": oi, "new_index": None, "paired_by": "only_in_old",
                              "needs_confirmation": True,
                              "pair_note": f"no page {i + 1} in the new set ({why})"})
        return pairs

    used_old = set()
    used_new = set()
    for key in common:
        oi, ni = old_map[key], new_map[key]
        used_old.add(oi)
        used_new.add(ni)
        note = "" if oi == ni else f"sheet moved from page {oi + 1} to page {ni + 1}"
        pairs.append({"old_index": oi, "new_index": ni, "paired_by": "sheet_number",
                      "needs_confirmation": False,
                      "pair_note": note})

    rest_old = [i for i in range(n_old) if i not in used_old]
    rest_new = [i for i in range(n_new) if i not in used_new]
    # A page whose readable, unique number is not printed anywhere in the
    # other set is a sheet that exists on one side only.
    old_keys = {sid.key for sid in old_ids if sid.key}
    new_keys = {sid.key for sid in new_ids if sid.key}
    only_new = [i for i in rest_new if new_ids[i].key in new_map and new_ids[i].key not in old_keys]
    only_old = [i for i in rest_old if old_ids[i].key in old_map and old_ids[i].key not in new_keys]
    if weak or (n_old == 1 and n_new == 1 and only_new and only_old):
        # Few numbers matched (likely misread), or one-sheet files: same
        # drawing, renumbered or misread. Pair the rest by page.
        only_new, only_old = [], []
    loose_old = [i for i in rest_old if i not in only_old]
    loose_new = [i for i in rest_new if i not in only_new]
    # Pages without a usable number pair by index among themselves.
    for oi in list(loose_old):
        if oi in loose_new:
            ni = oi
        elif loose_new:
            ni = loose_new[0]
        else:
            continue
        loose_old.remove(oi)
        loose_new.remove(ni)
        why = []
        if not old_ids[oi].key or old_ids[oi].key not in old_map:
            why.append(f"old page {oi + 1}: " + ("no sheet number read" if not old_ids[oi].key
                                                 else f"sheet number {old_ids[oi].value} not unique"))
        if not new_ids[ni].key or new_ids[ni].key not in new_map:
            why.append(f"new page {ni + 1}: " + ("no sheet number read" if not new_ids[ni].key
                                                 else f"sheet number {new_ids[ni].value} not unique"))
        if not why:
            why.append(f"sheet numbers differ ({old_ids[oi].value} / {new_ids[ni].value})")
        if weak:
            why.append(f"only {len(common)} of {smaller} sheet numbers matched between the revisions")
        pairs.append({"old_index": oi, "new_index": ni, "paired_by": "page_index",
                      "needs_confirmation": True,
                      "pair_note": "paired by page number: " + "; ".join(why)})
    unmatched_old_pages = [oi + 1 for oi in loose_old]
    unmatched_new_pages = [ni + 1 for ni in loose_new]
    for ni in only_new:
        if unmatched_old_pages:
            pages_str = ", ".join(str(p) for p in unmatched_old_pages[:5])
            if len(unmatched_old_pages) > 5:
                pages_str += f" (+{len(unmatched_old_pages) - 5} more)"
            pairs.append({
                "old_index": None, "new_index": ni, "paired_by": "only_in_new",
                "needs_confirmation": True,
                "pair_note": (
                    f"sheet {new_ids[ni].value} has no matching number in the old set, "
                    f"but unmatched old page(s) {pages_str} had no unique sheet number "
                    "and could be its counterpart"
                ),
            })
        else:
            pairs.append({"old_index": None, "new_index": ni, "paired_by": "only_in_new",
                          "needs_confirmation": False,
                          "pair_note": "sheet is only in the new set"})
    for ni in loose_new:
        reason = ("no sheet number read" if not new_ids[ni].key
                  else (f"sheet number {new_ids[ni].value} not unique" if new_ids[ni].key not in new_map
                        else f"only {len(common)} of {smaller} sheet numbers matched between the revisions"))
        pairs.append({"old_index": None, "new_index": ni, "paired_by": "only_in_new",
                      "needs_confirmation": True,
                      "pair_note": f"unpaired new page {ni + 1}: {reason}"})
    for oi in only_old:
        if unmatched_new_pages:
            pages_str = ", ".join(str(p) for p in unmatched_new_pages[:5])
            if len(unmatched_new_pages) > 5:
                pages_str += f" (+{len(unmatched_new_pages) - 5} more)"
            pairs.append({
                "old_index": oi, "new_index": None, "paired_by": "only_in_old",
                "needs_confirmation": True,
                "pair_note": (
                    f"sheet {old_ids[oi].value} has no matching number in the new set, "
                    f"but unmatched new page(s) {pages_str} had no unique sheet number "
                    "and could be its counterpart"
                ),
            })
        else:
            pairs.append({"old_index": oi, "new_index": None, "paired_by": "only_in_old",
                          "needs_confirmation": False,
                          "pair_note": "sheet is only in the old set"})
    for oi in loose_old:
        reason = ("no sheet number read" if not old_ids[oi].key
                  else (f"sheet number {old_ids[oi].value} not unique" if old_ids[oi].key not in old_map
                        else f"only {len(common)} of {smaller} sheet numbers matched between the revisions"))
        pairs.append({"old_index": oi, "new_index": None, "paired_by": "only_in_old",
                      "needs_confirmation": True,
                      "pair_note": f"unpaired old page {oi + 1}: {reason}"})
    pairs.sort(key=lambda p: (p["new_index"] if p["new_index"] is not None else 10 ** 6,
                              p["old_index"] if p["old_index"] is not None else 10 ** 6))
    return pairs


# ─────────────────────────────────────────────────────────────────────────────
# Comparable items
# ─────────────────────────────────────────────────────────────────────────────

class _Geo:
    __slots__ = ("kind", "pts", "box", "center", "radius", "length", "closed")

    def __init__(self, kind, pts, box, center, radius, length, closed):
        self.kind = kind
        self.pts = pts
        self.box = box
        self.center = center
        self.radius = radius
        self.length = length
        self.closed = closed

    def moved(self, xf: _Xf) -> "_Geo":
        return _Geo(self.kind, [xf.pt(p) for p in self.pts], xf.box(self.box),
                    xf.pt(self.center), self.radius * xf.s, self.length * xf.s, self.closed)

    def mid(self) -> Point:
        return self.center if self.kind in ("circle", "arc") else _center(self.box)


class _Phrase:
    __slots__ = ("text", "key", "nospace", "org", "box", "rot", "size", "u0", "u1", "v")

    def __init__(self, text, org, box, rot, size, u0, u1, v):
        self.text = text
        self.key = re.sub(r"\s+", " ", text).strip()
        self.nospace = re.sub(r"\s+", "", text)
        self.org = org
        self.box = box
        self.rot = rot
        self.size = size
        self.u0 = u0
        self.u1 = u1
        self.v = v

    def moved(self, xf: _Xf) -> "_Phrase":
        org = xf.pt(self.org)
        ux, uy = math.cos(math.radians(self.rot)), math.sin(math.radians(self.rot))
        u0 = org[0] * ux + org[1] * uy
        return _Phrase(self.text, org, xf.box(self.box), self.rot, self.size * xf.s,
                       u0, u0 + (self.u1 - self.u0) * xf.s, -org[0] * uy + org[1] * ux)


def _is_white(color) -> bool:
    return color is not None and all(float(c) >= 0.98 for c in color[:3])


def _is_rect(pts: Sequence[Point], tol: float) -> bool:
    corners = list(pts[:-1]) if len(pts) == 5 and _d2(pts[0], pts[-1]) <= tol * tol else list(pts)
    if len(corners) != 4:
        return False
    for a, b in _edges(corners + corners[:1]):
        if abs(a[0] - b[0]) > tol and abs(a[1] - b[1]) > tol:
            return False
    return True


def _geo_items(page_data, tol: float) -> List[_Geo]:
    items: List[_Geo] = []
    for prim in page_data.primitives:
        pts = [(float(x), float(y)) for x, y in (prim.points or [])]
        if not pts:
            continue
        # Paper-white fill with no stroke only masks what is under it.
        if prim.stroke_color is None and (prim.fill_color is None or _is_white(prim.fill_color)):
            continue
        box = prim.bbox if prim.bbox else _bbox_of(pts)
        box = tuple(float(v) for v in box)  # type: ignore[assignment]
        if prim.type == "circle" and prim.center is not None and prim.radius:
            c = (float(prim.center[0]), float(prim.center[1]))
            rad = float(prim.radius)
            items.append(_Geo("circle", pts, (c[0] - rad, c[1] - rad, c[0] + rad, c[1] + rad),
                              c, rad, 2 * math.pi * rad, True))
            continue
        if prim.type == "arc" and prim.center is not None and prim.radius:
            c = (float(prim.center[0]), float(prim.center[1]))
            items.append(_Geo("arc", pts, box, c, float(prim.radius), _path_length(pts), False))
            continue
        closed = bool(prim.closed)
        if len(pts) == 2:
            kind = "line"
        elif closed and _is_rect(pts, tol):
            kind = "rect"
        elif closed:
            kind = "shape"
        else:
            kind = "polyline"
        items.append(_Geo(kind, pts, box, _center(box), 0.0, _path_length(pts), closed))
    return items


def _phrases(page_data) -> List[_Phrase]:
    """Merge extracted text spans into phrases (one run of words on a baseline)."""
    spans = []
    for item in page_data.text_items:
        text = str(item.text or "")
        if not text.strip():
            continue
        rot = float(item.rotation or 0.0)
        rot = (rot + 180.0) % 360.0 - 180.0
        ux, uy = math.cos(math.radians(rot)), math.sin(math.radians(rot))
        org = (float(item.insertion[0]), float(item.insertion[1]))
        size = float(item.font_size or 0.0) or 1.0
        box = item.bbox
        adv = float(item.advance_width or 0.0)
        if box is None:
            box = (org[0], org[1] - size, org[0] + max(adv, 0.5 * size * len(text)), org[1])
        box = tuple(float(v) for v in box)
        if adv <= 0.0:
            adv = abs((box[2] - box[0]) * ux) + abs((box[3] - box[1]) * uy)
        u0 = org[0] * ux + org[1] * uy
        v = -org[0] * uy + org[1] * ux
        spans.append((round(rot), u0, u0 + adv, v, text, org, box, rot, size))
    spans.sort(key=lambda s: (s[0], s[1]))

    rows: Dict[Tuple[int, int], List[List[Any]]] = defaultdict(list)
    merged: List[List[Any]] = []
    for rkey, u0, u1, v, text, org, box, rot, size in spans:
        vkey = int(v // 2.0)
        best = None
        best_gap = None
        for k in (vkey - 1, vkey, vkey + 1):
            for ph in rows.get((rkey, k), ()):
                if abs(ph[3] - v) > 0.3 * min(size, ph[8]) + 0.3:
                    continue
                if max(size, ph[8]) / max(0.1, min(size, ph[8])) > 1.6:
                    continue
                gap = u0 - ph[2]
                if -0.35 * size <= gap <= 0.6 * max(size, ph[8]):
                    if best_gap is None or abs(gap) < best_gap:
                        best, best_gap = ph, abs(gap)
        if best is not None:
            gap = u0 - best[2]
            sep = " " if (gap > 0.15 * size and not text[:1].isspace()
                          and not best[4][-1:].isspace()) else ""
            best[4] = best[4] + sep + text
            best[2] = max(best[2], u1)
            best[6] = _union(best[6], box)
            best[8] = max(best[8], size)
        else:
            ph = [rkey, u0, u1, v, text, org, box, rot, size]
            rows[(rkey, vkey)].append(ph)
            merged.append(ph)
    return [_Phrase(m[4], m[5], m[6], m[7], m[8], m[1], m[2], m[3]) for m in merged
            if m[4].strip()]


# ─────────────────────────────────────────────────────────────────────────────
# Alignment
# ─────────────────────────────────────────────────────────────────────────────

def _frame(items: Sequence[_Geo], w: float, h: float, tol: float) -> Optional[BBox]:
    """Border extent from long horizontal / vertical strokes."""
    box = None
    for it in items:
        if it.kind not in ("line", "rect", "polyline", "shape"):
            continue
        for a, b in _edges(it.pts):
            if abs(a[1] - b[1]) <= tol and abs(a[0] - b[0]) >= 0.5 * w:
                box = _union(box, _bbox_of((a, b)))
            elif abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) >= 0.5 * h:
                box = _union(box, _bbox_of((a, b)))
    if box is None or box[2] - box[0] < 0.4 * w or box[3] - box[1] < 0.4 * h:
        return None
    return box


def _fit_similarity(pairs: Sequence[Tuple[Point, Point]]) -> Optional[_Xf]:
    n = len(pairs)
    if n == 0:
        return None
    px = sum(p[0] for p, _ in pairs) / n
    py = sum(p[1] for p, _ in pairs) / n
    qx = sum(q[0] for _, q in pairs) / n
    qy = sum(q[1] for _, q in pairs) / n
    num = 0.0
    den = 0.0
    for p, q in pairs:
        num += (p[0] - px) * (q[0] - qx) + (p[1] - py) * (q[1] - qy)
        den += (p[0] - px) ** 2 + (p[1] - py) ** 2
    s = num / den if den > 1e-6 and n >= 2 else 1.0
    if abs(s - 1.0) < 2e-4:
        s = 1.0
    return _Xf(s, qx - s * px, qy - s * py)


def _robust_fit(pairs: List[Tuple[Point, Point]], tol: float) -> Optional[_Xf]:
    keep = list(pairs)
    xf = None
    for _ in range(4):
        xf = _fit_similarity(keep)
        if xf is None:
            return None
        res = [math.sqrt(_d2(xf.pt(p), q)) for p, q in keep]
        cut = max(3.0 * tol, 2.5 * sorted(res)[len(res) // 2])
        nxt = [keep[k] for k in range(len(keep)) if res[k] <= cut]
        if len(nxt) == len(keep) or len(nxt) < 2:
            break
        keep = nxt
    return xf


def _median(values: List[float]) -> float:
    values = sorted(values)
    n = len(values)
    if n == 0:
        return 0.0
    mid = n // 2
    return values[mid] if n % 2 else 0.5 * (values[mid - 1] + values[mid])


class _AnchorIndex:
    """New-sheet anchors used to score a candidate alignment."""

    def __init__(self, geo: Sequence[_Geo], phrases: Sequence[_Phrase], cell: float) -> None:
        self.grid = _Grid(cell)
        self.tags: List[Tuple[str, Point, float]] = []
        for it in geo:
            self._add(("g", it.kind), it.mid(), max(it.box[2] - it.box[0], it.box[3] - it.box[1]))
        for ph in phrases:
            self._add(("t", ph.key), ph.org, ph.size)

    def _add(self, tag, p, size) -> None:
        self.grid.add_point(p, len(self.tags))
        self.tags.append((tag, p, size))

    def hit(self, tag, p: Point, size: float, tol: float) -> Optional[Point]:
        best = None
        best_d = tol * tol
        for oid in self.grid.query((p[0] - tol, p[1] - tol, p[0] + tol, p[1] + tol)):
            otag, op, osize = self.tags[oid]
            if otag != tag or abs(osize - size) > 2.0 * tol + 0.02 * size:
                continue
            d = _d2(op, p)
            if d <= best_d:
                best, best_d = op, d
        return best


def _sample(seq: Sequence[Any], limit: int) -> List[Any]:
    if len(seq) <= limit:
        return list(seq)
    step = len(seq) / float(limit)
    return [seq[int(i * step)] for i in range(limit)]


def _score(xf: _Xf, old_geo, old_ph, index: _AnchorIndex, tol: float,
           collect: Optional[List[Tuple[Point, Point]]] = None) -> float:
    total = 0
    hits = 0
    for it in old_geo:
        total += 1
        size = max(it.box[2] - it.box[0], it.box[3] - it.box[1]) * xf.s
        q = index.hit(("g", it.kind), xf.pt(it.mid()), size, tol)
        if q is not None:
            hits += 1
            if collect is not None:
                collect.append((it.mid(), q))
    for ph in old_ph:
        total += 1
        q = index.hit(("t", ph.key), xf.pt(ph.org), ph.size * xf.s, tol)
        if q is not None:
            hits += 1
            if collect is not None:
                collect.append((ph.org, q))
    return hits / total if total else 1.0


def _align(old_geo, old_ph, new_geo, new_ph, old_size, new_size, cfg: CompareConfig):
    """Find the whole-sheet shift / scale that lines the old sheet up on the new."""
    tol = cfg.tol_pt
    score_tol = 2.0 * tol
    cands: List[Tuple[str, _Xf]] = [("identity", _Xf())]
    if not cfg.align:
        return cands[0][0], cands[0][1], 1.0

    ow, oh = old_size
    nw, nh = new_size
    if abs(ow - nw) > tol or abs(oh - nh) > tol:
        s = 0.5 * (nw / ow + nh / oh)
        cands.append(("page size", _Xf(s, 0.0, 0.0)))
        cands.append(("page size, centred", _Xf(s, 0.5 * (nw - s * ow), 0.5 * (nh - s * oh))))

    of = _frame(old_geo, ow, oh, tol)
    nf = _frame(new_geo, nw, nh, tol)
    if of and nf:
        sx = (nf[2] - nf[0]) / max(of[2] - of[0], 1e-6)
        sy = (nf[3] - nf[1]) / max(of[3] - of[1], 1e-6)
        s = 0.5 * (sx + sy) if abs(sx - sy) <= 0.01 * max(sx, sy) else 1.0
        if abs(s - 1.0) < 2e-4:
            s = 1.0
        cands.append(("border", _Xf(s, nf[0] - s * of[0], nf[1] - s * of[1])))
        cands.append(("border shift", _Xf(1.0, _center(nf)[0] - _center(of)[0],
                                          _center(nf)[1] - _center(of)[1])))

    # Text that appears exactly once on each sheet (title block labels,
    # sheet title, notes headings) anchors the fit.
    old_by: Dict[str, List[_Phrase]] = defaultdict(list)
    new_by: Dict[str, List[_Phrase]] = defaultdict(list)
    for ph in old_ph:
        old_by[ph.key].append(ph)
    for ph in new_ph:
        new_by[ph.key].append(ph)
    unique = [(old_by[k][0].org, new_by[k][0].org) for k in old_by
              if len(k) >= 2 and len(old_by[k]) == 1 and len(new_by.get(k, ())) == 1]
    if unique:
        cands.append(("title block text shift",
                      _Xf(1.0, _median([q[0] - p[0] for p, q in unique]),
                          _median([q[1] - p[1] for p, q in unique]))))
        if len(unique) >= 3:
            fit = _robust_fit(unique, tol)
            if fit is not None:
                cands.append(("title block text fit", fit))
    # Vote over repeated text too, so a heavily edited sheet still aligns.
    votes: Dict[Tuple[int, int], List[Tuple[float, float]]] = defaultdict(list)
    for k, olds in old_by.items():
        news = new_by.get(k)
        if not news or len(olds) > 4 or len(news) > 4:
            continue
        for a in olds:
            for b in news:
                dx, dy = b.org[0] - a.org[0], b.org[1] - a.org[1]
                votes[(int(round(dx)), int(round(dy)))].append((dx, dy))
    if votes:
        top = max(votes.values(), key=len)
        if len(top) >= 2:
            cands.append(("text vote shift", _Xf(1.0, _median([d[0] for d in top]),
                                                 _median([d[1] for d in top]))))

    index = _AnchorIndex(new_geo, new_ph, max(4.0 * score_tol, 2.0))
    s_geo = _sample(old_geo, 600)
    s_ph = _sample(old_ph, 400)
    # The paper (border and title block) decides first: a drawing view that
    # moved on the sheet is a change to report, not the alignment.
    f_geo = _sample([g for g in old_geo if _is_furniture(g.box, ow, oh, g, tol)], 600)
    f_ph = _sample([p for p in old_ph if _is_furniture(p.box, ow, oh, None, tol)], 400)
    use_furniture = len(f_geo) + len(f_ph) >= 12

    def rank(xf: _Xf) -> Tuple[float, float]:
        whole = _score(xf, s_geo, s_ph, index, score_tol)
        paper = _score(xf, f_geo, f_ph, index, score_tol) if use_furniture else whole
        return (round(paper, 3), whole)

    best_name, best_xf, best_rank = "identity", cands[0][1], (-1.0, -1.0)
    for name, xf in cands:
        if not (cfg.min_scale <= xf.s <= cfg.max_scale):
            continue
        rk = rank(xf)
        if rk > best_rank:
            best_name, best_xf, best_rank = name, xf, rk
    # Refine on what the winner lined up (removes sub-tolerance bias).
    if not best_xf.is_identity():
        pairs: List[Tuple[Point, Point]] = []
        if use_furniture:
            _score(best_xf, f_geo, f_ph, index, score_tol, collect=pairs)
        else:
            _score(best_xf, s_geo, s_ph, index, score_tol, collect=pairs)
        fit = _robust_fit(pairs, tol) if len(pairs) >= 3 else None
        if fit is not None and cfg.min_scale <= fit.s <= cfg.max_scale:
            rk = rank(fit)
            if rk >= best_rank:
                best_xf, best_rank = fit, rk
    if use_furniture:
        best_name += " (border and title block)"
    return best_name, best_xf, max(best_rank[1], 0.0)


def _is_furniture(box: BBox, w: float, h: float, geo: Optional[_Geo], tol: float) -> bool:
    """Border and title block: the parts of a sheet fixed to the paper."""
    cx, cy = _center(box)
    if cx >= 0.80 * w or cy >= 0.85 * h:
        return True
    if geo is not None and geo.kind in ("line", "rect", "polyline", "shape"):
        for a, b in _edges(geo.pts):
            if abs(a[1] - b[1]) <= tol and abs(a[0] - b[0]) >= 0.5 * w:
                return True
            if abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) >= 0.5 * h:
                return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Geometry diff
# ─────────────────────────────────────────────────────────────────────────────

def _pts_match(p: Sequence[Point], q: Sequence[Point], tol2: float, closed: bool,
               off: Point = (0.0, 0.0)) -> bool:
    n = len(p)
    if n != len(q):
        return False
    ox, oy = off

    def same(i: int, j: int) -> bool:
        dx = p[i][0] + ox - q[j][0]
        dy = p[i][1] + oy - q[j][1]
        return dx * dx + dy * dy <= tol2

    if all(same(i, i) for i in range(n)):
        return True
    if all(same(i, n - 1 - i) for i in range(n)):
        return True
    if closed and 3 <= n <= 66:
        # Same closed outline started at another vertex. A repeated closing
        # vertex is left out of the cycle.
        repeated = _d2(p[0], p[-1]) <= tol2 and _d2(q[0], q[-1]) <= tol2
        m = n - 1 if repeated else n
        for k in range(m):
            if all(same(i, (i + k) % m) for i in range(m)):
                return True
            if all(same(i, (k - i) % m) for i in range(m)):
                return True
    return False


def _same_geo(a: _Geo, b: _Geo, tol: float, off: Point = (0.0, 0.0)) -> bool:
    if a.kind != b.kind:
        return False
    tol2 = tol * tol
    if a.kind in ("circle", "arc"):
        if abs(a.radius - b.radius) > tol:
            return False
        if _d2((a.center[0] + off[0], a.center[1] + off[1]), b.center) > tol2:
            return False
        if a.kind == "circle":
            return True
        ends_a = [(a.pts[0][0] + off[0], a.pts[0][1] + off[1]),
                  (a.pts[-1][0] + off[0], a.pts[-1][1] + off[1])]
        ends_b = [b.pts[0], b.pts[-1]]
        return ((_d2(ends_a[0], ends_b[0]) <= tol2 and _d2(ends_a[1], ends_b[1]) <= tol2)
                or (_d2(ends_a[0], ends_b[1]) <= tol2 and _d2(ends_a[1], ends_b[0]) <= tol2))
    return _pts_match(a.pts, b.pts, tol2, a.closed, off)


class _SegIndex:
    """Segments of selected items, for "is this ink still drawn" queries."""

    def __init__(self, items: Sequence[_Geo], wanted: Optional[_Grid], cell: float, pad: float) -> None:
        self.grid = _Grid(cell)
        self.segs: List[Tuple[float, float, float, float]] = []
        for it in items:
            if wanted is not None:
                box = _pad(it.box, pad)
                kx = int(math.floor(box[2] / wanted.cell)) - int(math.floor(box[0] / wanted.cell)) + 1
                ky = int(math.floor(box[3] / wanted.cell)) - int(math.floor(box[1] / wanted.cell)) + 1
                touch = False
                if kx * ky <= 9:
                    # Small item: its bbox cells decide.
                    if not any(key in wanted.cells for key in wanted.keys_for_box(box)):
                        continue
                    touch = True
                for a, b in _edges(it.pts):
                    if touch:
                        break
                    for box in _seg_cell_boxes(a, b, wanted.cell * 0.5, pad):
                        if any(key in wanted.cells for key in wanted.keys_for_box(box)):
                            touch = True
                            break
                    if touch:
                        break
                if not touch and len(it.pts) == 1:
                    p = it.pts[0]
                    touch = any(key in wanted.cells for key in
                                wanted.keys_for_box((p[0] - pad, p[1] - pad, p[0] + pad, p[1] + pad)))
                if not touch:
                    continue
            pts = it.pts if len(it.pts) > 1 else [it.pts[0], it.pts[0]]
            for a, b in _edges(pts):
                sid = len(self.segs)
                self.segs.append((a[0], a[1], b[0], b[1]))
                for box in _seg_cell_boxes(a, b, cell * 0.5, 0.0):
                    for key in self.grid.keys_for_box(box):
                        lst = self.grid.cells[key]
                        if not lst or lst[-1] != sid:
                            lst.append(sid)

    def covered(self, p: Point, tol: float) -> bool:
        tol2 = tol * tol
        seen = set()
        for sid in self.grid.query((p[0] - tol, p[1] - tol, p[0] + tol, p[1] + tol)):
            if sid in seen:
                continue
            seen.add(sid)
            ax, ay, bx, by = self.segs[sid]
            if _seg_d2(p[0], p[1], ax, ay, bx, by) <= tol2:
                return True
        return False


def _samples(it: _Geo, step: float, limit: int) -> List[Point]:
    pts = it.pts
    if len(pts) == 1:
        return [pts[0]]
    total = max(it.length, 1e-9)
    step = max(step, total / max(limit, 1))
    out: List[Point] = [pts[0]]
    for a, b in _edges(pts):
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        n = int(seg // step)
        for i in range(1, n + 1):
            t = i * step / seg
            if t < 1.0:
                out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
        out.append(b)
    return out


def _coverage(it: _Geo, index: _SegIndex, tol: float, cfg: CompareConfig) -> float:
    pts = _samples(it, cfg.coverage_step_pt, cfg.max_samples_per_item)
    hit = sum(1 for p in pts if index.covered(p, tol))
    return hit / float(len(pts))


def _wanted_cells(items: Sequence[_Geo], cell: float, pad: float) -> _Grid:
    grid = _Grid(cell)
    for it in items:
        pts = it.pts if len(it.pts) > 1 else [it.pts[0], it.pts[0]]
        for a, b in _edges(pts):
            for box in _seg_cell_boxes(a, b, cell * 0.5, pad):
                for key in grid.keys_for_box(box):
                    grid.cells[key] = grid.cells.get(key) or [0]
    return grid


def _consensus_moves(cands: List[Tuple[int, int, float, float]],
                     partner: Callable[[int, float, float, set], Optional[Tuple[int, float, float]]],
                     tol: float, cfg: CompareConfig, proven: Optional[List[Point]] = None
                     ) -> List[Tuple[int, int, float, float]]:
    """One-to-one moves, most widely shared displacement first.

    ``cands`` are (left, right, dx, dy) look-alike pairs within reach. Each
    displacement shared by two or more left items is tested against every
    left item through ``partner`` (is there a look-alike right item at
    ``left + d``?), so repeated identical shapes still find their own
    partner. A displacement up to ``move_max_pt`` is a move even for one
    item; a longer one needs ``group_move_min_items`` items (a whole view
    moved on the sheet) or a match in ``proven``. Accepted long
    displacements are appended to ``proven``.
    """
    q = max(2.0 * tol, 0.5)
    near2 = cfg.move_max_pt ** 2
    support: Dict[Tuple[int, int], set] = defaultdict(set)
    acc: Dict[Tuple[int, int], List[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for i, _j, dx, dy in cands:
        key = (int(round(dx / q)), int(round(dy / q)))
        support[key].add(i)
        a = acc[key]
        a[0] += dx
        a[1] += dy
        a[2] += 1.0
    lefts = sorted({c[0] for c in cands})
    used_l: set = set()
    used_r: set = set()
    out: List[Tuple[int, int, float, float]] = []

    def known(dx: float, dy: float) -> bool:
        return proven is not None and any(
            abs(p[0] - dx) <= 2 * q and abs(p[1] - dy) <= 2 * q for p in proven)

    shared = [k for k in support if len(support[k]) >= 2]
    shared.sort(key=lambda k: (-len(support[k]), k))
    for key in shared[:64]:
        a = acc[key]
        dx, dy = a[0] / a[2], a[1] / a[2]
        got = []
        taken = set(used_r)
        for i in lefts:
            if i in used_l:
                continue
            hit = partner(i, dx, dy, taken)
            if hit is not None:
                taken.add(hit[0])
                got.append((i, hit[0], hit[1], hit[2]))
        if not got:
            continue
        if dx * dx + dy * dy > near2:
            if len(got) < cfg.group_move_min_items and not known(dx, dy):
                continue
            if proven is not None and not known(dx, dy):
                proven.append((dx, dy))
        for i, j, ddx, ddy in got:
            used_l.add(i)
            used_r.add(j)
            out.append((i, j, ddx, ddy))
    # Single items: nearest look-alike within the plain move limit.
    for i, j, dx, dy in sorted(cands, key=lambda c: c[2] * c[2] + c[3] * c[3]):
        if i in used_l or j in used_r or dx * dx + dy * dy > near2:
            continue
        hit = partner(i, dx, dy, used_r)
        if hit is None or hit[0] != j:
            continue
        used_l.add(i)
        used_r.add(j)
        out.append((i, j, hit[1], hit[2]))
    return out


def _describe_geo(it: _Geo) -> str:
    w = it.box[2] - it.box[0]
    h = it.box[3] - it.box[1]
    if it.kind == "line":
        return f"line {it.length:.1f} pt"
    if it.kind == "rect":
        return f"rectangle {w:.1f} x {h:.1f} pt"
    if it.kind == "circle":
        return f"circle dia {2.0 * it.radius:.1f} pt"
    if it.kind == "arc":
        return f"arc r {it.radius:.1f} pt"
    if it.kind == "polyline":
        return f"polyline {len(it.pts)} points, {it.length:.1f} pt"
    return f"closed shape {w:.1f} x {h:.1f} pt"


def _pts_json(pts: Sequence[Point], limit: int = 400) -> List[List[float]]:
    """Removed ink, on the new sheet, so a host can draw it as a ghost."""
    if len(pts) > limit:
        step = (len(pts) - 1) / float(limit - 1)
        pts = [pts[int(round(k * step))] for k in range(limit)]
    return [[_r(x), _r(y)] for x, y in pts]


def _move_words(dx: float, dy: float) -> str:
    dist = math.hypot(dx, dy)
    parts = []
    if abs(dx) >= 0.05:
        parts.append(f"{abs(dx):.1f} pt " + ("right" if dx > 0 else "left"))
    if abs(dy) >= 0.05:
        parts.append(f"{abs(dy):.1f} pt " + ("down" if dy > 0 else "up"))
    return f"moved {dist:.1f} pt ({dist / PT_PER_IN:.2f} in on the sheet): " + ", ".join(parts)


def _diff_geometry(old: List[_Geo], new: List[_Geo], cfg: CompareConfig,
                   proven: Optional[List[Point]] = None) -> List[Dict[str, Any]]:
    tol = cfg.tol_pt
    cell = max(4.0 * tol, 2.0)
    grid = _Grid(cell)
    for j, it in enumerate(new):
        grid.add_point(it.mid(), j)
    matched_new = [False] * len(new)
    left_old: List[int] = []
    for i, it in enumerate(old):
        c = it.mid()
        hit = None
        for j in grid.query((c[0] - tol, c[1] - tol, c[0] + tol, c[1] + tol)):
            if not matched_new[j] and _same_geo(it, new[j], tol):
                hit = j
                break
        if hit is None:
            left_old.append(i)
        else:
            matched_new[hit] = True
    left_new = [j for j, m in enumerate(matched_new) if not m]
    if not left_old and not left_new:
        return []

    # Line work split, joined or re-ordered differently is still the same ink.
    cov_tol = 1.5 * tol
    coarse = 32.0
    old_cov: Dict[int, float] = {}
    new_cov: Dict[int, float] = {}
    if left_old:
        idx = _SegIndex(new, _wanted_cells([old[i] for i in left_old], coarse, cov_tol), 8.0, cov_tol)
        for i in left_old:
            old_cov[i] = _coverage(old[i], idx, cov_tol, cfg)
        del idx
    if left_new:
        idx = _SegIndex(old, _wanted_cells([new[j] for j in left_new], coarse, cov_tol), 8.0, cov_tol)
        for j in left_new:
            new_cov[j] = _coverage(new[j], idx, cov_tol, cfg)
        del idx
    rem = [i for i in left_old if old_cov[i] < 0.999]
    add = [j for j in left_new if new_cov[j] < 0.999]

    # Same shape, displaced as a whole: a move, not remove + add.
    cands: List[Tuple[int, int, float, float]] = []
    if rem and add:
        reach = max(cfg.move_max_pt, cfg.group_move_max_pt)
        q = max(4.0 * tol, 1.0)

        def sig(g: _Geo, dw: int = 0, dh: int = 0) -> Tuple[str, int, int, int]:
            return (g.kind, len(g.pts), int(round((g.box[2] - g.box[0]) / q)) + dw,
                    int(round((g.box[3] - g.box[1]) / q)) + dh)

        # Bounded candidate list: memory stays flat on heavily edited sheets.
        per_item = max(12, min(200, 150000 // max(1, len(rem))))
        by_sig: Dict[Tuple[str, int, int, int], List[int]] = defaultdict(list)
        for j in add:
            by_sig[sig(new[j])].append(j)
        for i in rem:
            a = old[i]
            ca = a.mid()
            local = []
            for dw in (-1, 0, 1):
                for dh in (-1, 0, 1):
                    for j in by_sig.get(sig(a, dw, dh), ()):
                        b = new[j]
                        if abs((b.box[2] - b.box[0]) - (a.box[2] - a.box[0])) > 2 * tol:
                            continue
                        if abs((b.box[3] - b.box[1]) - (a.box[3] - a.box[1])) > 2 * tol:
                            continue
                        cb = b.mid()
                        dx, dy = cb[0] - ca[0], cb[1] - ca[1]
                        d2 = dx * dx + dy * dy
                        if d2 <= tol * tol or d2 > reach * reach:
                            continue
                        local.append((d2, j, dx, dy))
            local.sort()
            for _d2, j, dx, dy in local[:per_item]:
                cands.append((i, j, dx, dy))
    moves: List[Tuple[int, int, float, float]] = []
    if cands:
        agrid = _Grid(cell)
        for j in add:
            agrid.add_point(new[j].mid(), j)

        def geo_partner(i: int, dx: float, dy: float, taken: set) -> Optional[Tuple[int, float, float]]:
            a = old[i]
            ca = a.mid()
            t = (ca[0] + dx, ca[1] + dy)
            r = 2.0 * tol
            for j in agrid.query((t[0] - r, t[1] - r, t[0] + r, t[1] + r)):
                b = new[j]
                if j in taken or b.kind != a.kind or len(b.pts) != len(a.pts):
                    continue
                cb = b.mid()
                off = (cb[0] - ca[0], cb[1] - ca[1])
                if _same_geo(a, b, tol, off=off):
                    return j, off[0], off[1]
            return None

        moves = _consensus_moves(cands, geo_partner, tol, cfg, proven)
    moved_old = {m[0] for m in moves}
    moved_new = {m[1] for m in moves}

    changes: List[Dict[str, Any]] = []
    for i, j, dx, dy in moves:
        a, b = old[i], new[j]
        ca, cb = a.mid(), b.mid()
        changes.append({
            "kind": "geometry_moved", "item": a.kind,
            "old": f"{_describe_geo(a)} at ({ca[0]:.1f}, {ca[1]:.1f})",
            "new": f"{_describe_geo(b)} at ({cb[0]:.1f}, {cb[1]:.1f})",
            "detail": _move_words(dx, dy),
            "move": [_r(dx), _r(dy)],
            "bbox": _rb(_union(a.box, b.box)), "old_bbox": _rb(a.box), "new_bbox": _rb(b.box),
        })
    for i in rem:
        if i in moved_old:
            continue
        a = old[i]
        cov = old_cov[i]
        if cov >= 0.5:
            changes.append({
                "kind": "geometry_changed", "item": a.kind, "old": _describe_geo(a), "new": None,
                "detail": f"only {cov * 100:.0f}% of it is still drawn (shortened, split or reshaped)",
                "bbox": _rb(a.box), "old_bbox": _rb(a.box), "old_points": _pts_json(a.pts),
            })
        else:
            changes.append({"kind": "geometry_removed", "item": a.kind, "old": _describe_geo(a),
                            "new": None, "bbox": _rb(a.box), "old_bbox": _rb(a.box),
                            "old_points": _pts_json(a.pts)})
    for j in add:
        if j in moved_new:
            continue
        b = new[j]
        cov = new_cov[j]
        if cov >= 0.5:
            changes.append({
                "kind": "geometry_changed", "item": b.kind, "old": None, "new": _describe_geo(b),
                "detail": f"{cov * 100:.0f}% of it was already drawn (lengthened, joined or reshaped)",
                "bbox": _rb(b.box), "new_bbox": _rb(b.box),
            })
        else:
            changes.append({"kind": "geometry_added", "item": b.kind, "old": None,
                            "new": _describe_geo(b), "bbox": _rb(b.box), "new_bbox": _rb(b.box)})
    return changes


# ─────────────────────────────────────────────────────────────────────────────
# Text diff
# ─────────────────────────────────────────────────────────────────────────────

def _rot_close(a: float, b: float, limit: float = 3.0) -> bool:
    d = abs((a - b + 180.0) % 360.0 - 180.0)
    return d <= limit


def _diff_text(old: List[_Phrase], new: List[_Phrase], cfg: CompareConfig,
               proven: Optional[List[Point]] = None) -> List[Dict[str, Any]]:
    tol = cfg.tol_pt
    used_o = [False] * len(old)
    used_n = [False] * len(new)

    # 1. Same text in the same place.
    by_key: Dict[str, List[int]] = defaultdict(list)
    for j, ph in enumerate(new):
        by_key[ph.key].append(j)
    for i, ph in enumerate(old):
        best, best_d = None, (2.0 * tol) ** 2
        for j in by_key.get(ph.key, ()):
            if used_n[j]:
                continue
            d = _d2(ph.org, new[j].org)
            if d <= best_d:
                best, best_d = j, d
        if best is not None:
            used_o[i] = True
            used_n[best] = True

    # 2. Same characters, split into runs differently.
    def resplit(src: List[_Phrase], used_src: List[bool], dst: List[_Phrase], used_dst: List[bool]) -> None:
        grid = _Grid(24.0)
        for j, ph in enumerate(dst):
            if not used_dst[j]:
                grid.add_box(ph.box, j)
        for i, ph in enumerate(src):
            if used_src[i]:
                continue
            zone = _pad(ph.box, tol + 0.2 * ph.size)
            parts = []
            for j in set(grid.query(zone)):
                q = dst[j]
                if used_dst[j] or not _rot_close(ph.rot, q.rot):
                    continue
                if q.box[0] >= zone[0] and q.box[1] >= zone[1] and q.box[2] <= zone[2] and q.box[3] <= zone[3]:
                    parts.append(j)
            if len(parts) < 2:
                continue
            parts.sort(key=lambda j: (dst[j].u0, dst[j].v))
            if "".join(dst[j].nospace for j in parts) == ph.nospace:
                used_src[i] = True
                for j in parts:
                    used_dst[j] = True

    resplit(old, used_o, new, used_n)
    resplit(new, used_n, old, used_o)

    # 2b. Same characters at almost the same spot. Stacked fractions, kerning
    # and spacing jitter shift the origin by part of a character with no edit,
    # so overlapping copies within half a text height are unchanged.
    by_ns: Dict[str, List[int]] = defaultdict(list)
    for j, ph in enumerate(new):
        by_ns[ph.nospace].append(j)
    for i, a in enumerate(old):
        if used_o[i]:
            continue
        lim = max(2.0 * tol, 0.5 * a.size)
        best, best_d = None, lim * lim
        ca = _center(a.box)
        for j in by_ns.get(a.nospace, ()):
            b = new[j]
            if used_n[j] or not _rot_close(a.rot, b.rot) or not _boxes_touch(a.box, b.box, 0.0):
                continue
            d = _d2(ca, _center(b.box))
            if d <= best_d:
                best, best_d = j, d
        if best is not None:
            used_o[i] = True
            used_n[best] = True

    changes: List[Dict[str, Any]] = []

    # 3. Different text in the same place: a changed value.
    cands = []
    grid = _Grid(48.0)
    for j, ph in enumerate(new):
        if not used_n[j]:
            grid.add_box(ph.box, j)
    for i, a in enumerate(old):
        if used_o[i]:
            continue
        for j in set(grid.query(_pad(a.box, a.size))):
            b = new[j]
            if used_n[j] or not _rot_close(a.rot, b.rot):
                continue
            if a.nospace == b.nospace:
                continue  # same characters: a move, never a changed value
            if not (0.7 <= b.size / max(a.size, 1e-6) <= 1.43):
                continue
            if abs(a.v - b.v) > max(2.0 * tol, 0.35 * max(a.size, b.size)):
                continue
            overlap = min(a.u1, b.u1) - max(a.u0, b.u0)
            if overlap < -0.5 * max(a.size, b.size):
                continue
            cands.append((_d2(_center(a.box), _center(b.box)), i, j))
    for _d, i, j in sorted(cands):
        if used_o[i] or used_n[j]:
            continue
        used_o[i] = True
        used_n[j] = True
        a, b = old[i], new[j]
        changes.append({"kind": "text_changed", "item": "text", "old": a.key, "new": b.key,
                        "bbox": _rb(_union(a.box, b.box)), "old_bbox": _rb(a.box),
                        "new_bbox": _rb(b.box)})

    # 4. Same text somewhere nearby (or moved with its whole view): a move.
    reach2 = max(cfg.move_max_pt, cfg.group_move_max_pt) ** 2
    per_item = max(12, min(200, 150000 // max(1, used_o.count(False))))
    move_cands = []
    for i, a in enumerate(old):
        if used_o[i]:
            continue
        local = []
        for j in by_ns.get(a.nospace, ()):
            b = new[j]
            if used_n[j] or not _rot_close(a.rot, b.rot):
                continue
            dx, dy = b.org[0] - a.org[0], b.org[1] - a.org[1]
            if dx * dx + dy * dy <= reach2:
                local.append((dx * dx + dy * dy, j, dx, dy))
        local.sort()
        move_cands.extend((i, j, dx, dy) for _d2, j, dx, dy in local[:per_item])

    def text_partner(i: int, dx: float, dy: float, taken: set) -> Optional[Tuple[int, float, float]]:
        a = old[i]
        t = (a.org[0] + dx, a.org[1] + dy)
        for j in by_ns.get(a.nospace, ()):
            b = new[j]
            if j in taken or used_n[j] or not _rot_close(a.rot, b.rot):
                continue
            if _d2(b.org, t) <= (2.0 * tol) ** 2:
                return j, b.org[0] - a.org[0], b.org[1] - a.org[1]
        return None

    for i, j, dx, dy in _consensus_moves(move_cands, text_partner, tol, cfg, list(proven or [])):
        used_o[i] = True
        used_n[j] = True
        a, b = old[i], new[j]
        changes.append({"kind": "text_moved", "item": "text", "old": a.key, "new": b.key,
                        "detail": _move_words(dx, dy), "move": [_r(dx), _r(dy)],
                        "bbox": _rb(_union(a.box, b.box)), "old_bbox": _rb(a.box),
                        "new_bbox": _rb(b.box)})

    for i, a in enumerate(old):
        if not used_o[i]:
            changes.append({"kind": "text_removed", "item": "text", "old": a.key, "new": None,
                            "bbox": _rb(a.box), "old_bbox": _rb(a.box)})
    for j, b in enumerate(new):
        if not used_n[j]:
            changes.append({"kind": "text_added", "item": "text", "old": None, "new": b.key,
                            "bbox": _rb(b.box), "new_bbox": _rb(b.box)})
    return changes


# ─────────────────────────────────────────────────────────────────────────────
# Raster pictures
# ─────────────────────────────────────────────────────────────────────────────

class _Img:
    __slots__ = ("box", "digest", "w", "h", "xref", "doc")

    def __init__(self, box, digest, w, h, xref, doc):
        self.box = box
        self.digest = digest
        self.w = w
        self.h = h
        self.xref = xref
        self.doc = doc


def _images(page, digests: Dict[int, str]) -> List[_Img]:
    try:
        infos = page.get_image_info(xrefs=True)
    except (RuntimeError, TypeError, ValueError, AttributeError):
        return []
    m = _display_transform(page)
    doc = page.parent
    out = []
    for info in infos:
        xref = int(info.get("xref", 0) or 0)
        digest = ""
        if xref > 0 and doc is not None:
            if xref not in digests:
                try:
                    digests[xref] = hashlib.sha1(doc.xref_stream_raw(xref) or b"").hexdigest()
                except (RuntimeError, TypeError, ValueError):
                    digests[xref] = ""
            digest = digests[xref]
        w, h = int(info.get("width", 0) or 0), int(info.get("height", 0) or 0)
        if not digest:
            digest = "inline:{}x{}:{}".format(w, h, info.get("cs-name", ""))
        out.append(_Img(_display_box(m, info.get("bbox", (0, 0, 0, 0))), digest, w, h, xref, doc))
    return out


#: Decode at most this many pixels to tell a re-encoded picture from a new one.
_MAX_DECODE_PIXELS = 4_000_000


def _pixel_digest(img: _Img, cache: Dict[Tuple[int, int], str]) -> str:
    key = (id(img.doc), img.xref)
    if key in cache:
        return cache[key]
    digest = ""
    if img.xref > 0 and img.doc is not None and 0 < img.w * img.h <= _MAX_DECODE_PIXELS:
        try:
            import pymupdf as _fz  # type: ignore

            pix = _fz.Pixmap(img.doc, img.xref)
            digest = hashlib.sha1(pix.samples).hexdigest() + f":{pix.n}"
            del pix
        except Exception:  # noqa: BLE001 - undecodable picture: treat as different
            digest = ""
    cache[key] = digest
    return digest


def _diff_images(old: List[_Img], new: List[_Img], xf: _Xf, cfg: CompareConfig) -> List[Dict[str, Any]]:
    tol = max(2.0, 2.0 * cfg.tol_pt)

    def same_place(a: BBox, b: BBox) -> bool:
        return all(abs(a[k] - b[k]) <= tol for k in range(4))

    old_t = [(xf.box(im.box), im) for im in old]
    used_n = [False] * len(new)
    left = []
    for ob, oim in old_t:
        hit = None
        for j, nim in enumerate(new):
            if not used_n[j] and nim.digest == oim.digest and same_place(ob, nim.box):
                hit = j
                break
        if hit is None:
            left.append((ob, oim))
        else:
            used_n[hit] = True
    changes = []
    cache: Dict[Tuple[int, int], str] = {}
    for ob, oim in left:
        hit = None
        for j, nim in enumerate(new):
            if not used_n[j] and same_place(ob, nim.box):
                hit = j
                break
        if hit is not None:
            used_n[hit] = True
            nim = new[hit]
            if (oim.w, oim.h) == (nim.w, nim.h):
                po = _pixel_digest(oim, cache)
                if po and po == _pixel_digest(nim, cache):
                    continue  # same pixels, only re-encoded
            changes.append({"kind": "image_changed", "item": "image", "old": "picture",
                            "new": "different picture in the same place",
                            "detail": "picture content is not compared inside; the whole picture differs",
                            "bbox": _rb(nim.box), "old_bbox": _rb(ob), "new_bbox": _rb(nim.box)})
        else:
            changes.append({"kind": "image_removed", "item": "image", "old": "picture", "new": None,
                            "bbox": _rb(ob), "old_bbox": _rb(ob)})
    for j, nim in enumerate(new):
        if not used_n[j]:
            changes.append({"kind": "image_added", "item": "image", "old": None, "new": "picture",
                            "bbox": _rb(nim.box), "new_bbox": _rb(nim.box)})
    return changes


# ─────────────────────────────────────────────────────────────────────────────
# Change areas
# ─────────────────────────────────────────────────────────────────────────────

_KIND_ORDER = ("text_changed", "text_added", "text_removed", "text_moved", "geometry_moved",
               "geometry_changed", "geometry_added", "geometry_removed", "image_changed",
               "image_added", "image_removed", "sheet_added", "sheet_removed")


def _group(changes: List[Dict[str, Any]], cfg: CompareConfig, page_box: BBox) -> List[Dict[str, Any]]:
    n = len(changes)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    gap = cfg.group_gap_pt
    boxes = [tuple(c["bbox"]) for c in changes]
    grid = _Grid(max(4.0 * gap, 36.0))
    for k, b in enumerate(boxes):
        grid.add_box(_pad(b, gap * 0.5), k)
    for cell_ids in grid.cells.values():
        if len(cell_ids) < 2:
            continue
        ids = sorted(cell_ids, key=lambda k: boxes[k][0])
        for a_pos, a in enumerate(ids):
            ba = boxes[a]
            for b in ids[a_pos + 1:]:
                bb = boxes[b]
                if bb[0] > ba[2] + gap:
                    break
                if _boxes_touch(ba, bb, gap):
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        parent[rb] = ra

    members: Dict[int, List[int]] = defaultdict(list)
    for k in range(n):
        members[find(k)].append(k)
    areas = []
    for ks in members.values():
        box = None
        for k in ks:
            box = _union(box, boxes[k])
        box = _pad(box, cfg.area_pad_pt)
        x0 = min(max(box[0], page_box[0]), page_box[2])
        y0 = min(max(box[1], page_box[1]), page_box[3])
        x1 = max(min(box[2], page_box[2]), x0)
        y1 = max(min(box[3], page_box[3]), y0)
        areas.append(((x0, y0, x1, y1), ks))
    # Reading order: top to bottom, then left to right.
    areas.sort(key=lambda a: (round(a[0][1] / 36.0), a[0][0]))
    out = []
    for num, (box, ks) in enumerate(areas, start=1):
        ks.sort(key=lambda k: (_KIND_ORDER.index(changes[k]["kind"])
                               if changes[k]["kind"] in _KIND_ORDER else 99, boxes[k][1], boxes[k][0]))
        for k in ks:
            changes[k]["area"] = num
        out.append({"area": num, "label": f"R{num}", "bbox": _rb(box),
                    "change_ids": [changes[k]["id"] for k in ks],
                    "summary": _area_summary([changes[k] for k in ks])})
    return out


def _area_summary(chs: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    counts: Dict[Tuple[str, str], int] = defaultdict(int)
    for c in chs:
        kind = c["kind"]
        if kind == "text_changed":
            parts.append(f"{c['old']} -> {c['new']}")
        elif kind in ("text_added", "text_removed"):
            parts.append(("+ " if kind == "text_added" else "- ") + str(c["new"] or c["old"]))
        elif kind == "text_moved":
            parts.append(f"'{c['old']}' moved")
        else:
            counts[(kind, c.get("item", ""))] += 1
    verbs = {"geometry_added": "added", "geometry_removed": "removed", "geometry_moved": "moved",
             "geometry_changed": "changed", "image_added": "added", "image_removed": "removed",
             "image_changed": "changed", "sheet_added": "added", "sheet_removed": "removed"}
    for (kind, item), cnt in sorted(counts.items()):
        noun = item + ("s" if cnt > 1 else "")
        parts.append(f"{cnt} {noun} {verbs.get(kind, kind)}")
    text = "; ".join(parts)
    return text if len(text) <= 240 else text[:237] + "..."


# ─────────────────────────────────────────────────────────────────────────────
# Page pair / document compare
# ─────────────────────────────────────────────────────────────────────────────

def _extract(page, page_number: int, cfg: CompareConfig):
    from .primitive_extractor import extract_page

    # 1 model unit = 1 PDF point, y down: the coordinates a viewer shows.
    return extract_page(page, page_number, scale=PT_PER_MM, flip_y=False,
                        detect_arcs=cfg.detect_arcs, arc_fit_tol_mm=0.05 * PT_PER_MM)


def compare_page_pair(old_page, new_page, cfg: Optional[CompareConfig] = None,
                      old_digests: Optional[Dict[int, str]] = None,
                      new_digests: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    """Compare one old page with one new page. Bboxes are on the new page."""
    cfg = cfg or CompareConfig()
    t0 = time.perf_counter()
    warnings: List[str] = []
    old_pd = _extract(old_page, old_page.number + 1, cfg)
    old_geo = _geo_items(old_pd, cfg.tol_pt)
    old_ph = _phrases(old_pd)
    old_size = (float(old_page.rect.width), float(old_page.rect.height))
    del old_pd
    new_pd = _extract(new_page, new_page.number + 1, cfg)
    new_geo = _geo_items(new_pd, cfg.tol_pt)
    new_ph = _phrases(new_pd)
    new_size = (float(new_page.rect.width), float(new_page.rect.height))
    del new_pd
    t_extract = time.perf_counter() - t0

    method, xf, score = _align(old_geo, old_ph, new_geo, new_ph, old_size, new_size, cfg)
    if score < 0.5 and (old_geo or old_ph):
        warnings.append(f"the sheets line up poorly ({score * 100:.0f}% of content matched after "
                        "alignment); many changes may be one sheet redrawn or re-plotted")
    if abs(xf.s - 1.0) > 1e-3:
        warnings.append(f"the old sheet was scaled by {xf.s:.4f} to line up with the new sheet")

    old_geo_t = [g.moved(xf) for g in old_geo] if not xf.is_identity() else old_geo
    old_ph_t = [p.moved(xf) for p in old_ph] if not xf.is_identity() else old_ph
    del old_geo, old_ph

    changes: List[Dict[str, Any]] = []
    proven: List[Point] = []  # long moves the line work proved (moved views)
    if max(len(old_geo_t), len(new_geo)) > cfg.max_geometry_items:
        warnings.append(f"too many vector items to compare line work "
                        f"({max(len(old_geo_t), len(new_geo))}); only text was compared")
    else:
        changes.extend(_diff_geometry(old_geo_t, new_geo, cfg, proven))
    changes[:0] = _diff_text(old_ph_t, new_ph, cfg, proven)
    n_old_img = n_new_img = 0
    if cfg.compare_images:
        old_img = _images(old_page, old_digests if old_digests is not None else {})
        new_img = _images(new_page, new_digests if new_digests is not None else {})
        n_old_img, n_new_img = len(old_img), len(new_img)
        changes.extend(_diff_images(old_img, new_img, xf, cfg))
    if (n_old_img or n_new_img) and len(new_geo) < 50 and len(new_ph) < 10:
        warnings.append("the sheet is mostly a picture (scan); only whole-picture changes can be seen")

    for k, c in enumerate(changes, start=1):
        c["id"] = k
    page_box = (0.0, 0.0, new_size[0], new_size[1])
    areas = _group(changes, cfg, page_box) if changes else []
    changes.sort(key=lambda c: (c.get("area", 0), _KIND_ORDER.index(c["kind"])
                                if c["kind"] in _KIND_ORDER else 99))
    counts: Dict[str, int] = defaultdict(int)
    for c in changes:
        counts[c["kind"]] += 1
    return {
        "status": "changed" if changes else "unchanged",
        "alignment": {"method": method, "scale": round(xf.s, 6), "dx": _r(xf.tx), "dy": _r(xf.ty),
                      "matched_fraction": _r(score, 3)},
        "page_size_pt": [_r(new_size[0]), _r(new_size[1])],
        "old_page_size_pt": [_r(old_size[0]), _r(old_size[1])],
        "counts": dict(counts),
        "items_compared": {"old_geometry": len(old_geo_t), "new_geometry": len(new_geo),
                           "old_text": len(old_ph_t), "new_text": len(new_ph),
                           "old_images": n_old_img, "new_images": n_new_img},
        "changes": changes,
        "areas": areas,
        "warnings": warnings,
        "seconds": {"extract": _r(t_extract, 3), "total": _r(time.perf_counter() - t0, 3)},
    }


def _sheet_label(sid: Optional[SheetId], index: Optional[int]) -> str:
    if sid is not None and sid.value:
        return sid.value
    return f"page {index + 1}" if index is not None else "?"


def _needs_pairing_confirmation(entry: Dict[str, Any]) -> bool:
    return bool(entry.get("needs_confirmation") or entry.get("paired_by") == "page_index")


def _pairing_warning(entry: Dict[str, Any]) -> Optional[str]:
    """Plain-English warning when sheet pairing fell back and needs confirmation."""
    if not _needs_pairing_confirmation(entry):
        return None
    note = str(entry.get("pair_note") or "").strip()
    if entry.get("paired_by") == "page_index":
        detail = note or "paired by page position instead of a unique sheet number"
        return (
            f"Confirm sheet pairing before trusting change clouds: old page {entry.get('old_page')} "
            f"and new page {entry.get('new_page')} were {detail}. "
            "Verify these two pages are the same drawing before acting on reported changes."
        )
    if entry.get("paired_by") == "only_in_new":
        detail = note or "no unique sheet number was available to pair this page"
        return (
            f"Confirm sheet pairing before trusting added-sheet cloud: new page {entry.get('new_page')} "
            f"was treated as only in the new set ({detail}). "
            "Verify this sheet was actually added rather than reordered or renumbered."
        )
    if entry.get("paired_by") == "only_in_old":
        detail = note or "no unique sheet number was available to pair this page"
        return (
            f"Confirm sheet pairing: old page {entry.get('old_page')} was treated as only in the old set "
            f"({detail}). Verify this sheet was actually removed rather than reordered or renumbered."
        )
    return f"Confirm sheet pairing before trusting change clouds: {note or 'sheet pairing is unconfirmed'}."


def compare_documents(old_doc, new_doc, cfg: Optional[CompareConfig] = None,
                      old_name: str = "", new_name: str = "",
                      progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Compare two opened PyMuPDF documents (old revision, new revision)."""
    cfg = cfg or CompareConfig()
    t0 = time.perf_counter()
    old_ids = [read_sheet_id(old_doc[i]) for i in range(old_doc.page_count)]
    new_ids = [read_sheet_id(new_doc[i]) for i in range(new_doc.page_count)]
    plan = pair_sheets(old_ids, new_ids)
    old_digests: Dict[int, str] = {}
    new_digests: Dict[int, str] = {}
    pairs_out = []
    for p in plan:
        oi, ni = p["old_index"], p["new_index"]
        osid = old_ids[oi] if oi is not None else None
        nsid = new_ids[ni] if ni is not None else None
        needs_confirm = bool(p.get("needs_confirmation", p["paired_by"] == "page_index"))
        entry: Dict[str, Any] = {
            "sheet": _sheet_label(nsid if nsid is not None else osid, ni if ni is not None else oi),
            "old_page": oi + 1 if oi is not None else None,
            "new_page": ni + 1 if ni is not None else None,
            "old_sheet_id": osid.to_dict() if osid is not None else None,
            "new_sheet_id": nsid.to_dict() if nsid is not None else None,
            "paired_by": p["paired_by"],
            "needs_confirmation": needs_confirm,
            "pair_note": p["pair_note"],
        }
        if progress:
            progress(f"sheet {entry['sheet']}: old page {entry['old_page']} / new page {entry['new_page']}")
        if oi is not None and ni is not None:
            entry.update(compare_page_pair(old_doc[oi], new_doc[ni], cfg, old_digests, new_digests))
        elif ni is not None:
            rect = new_doc[ni].rect
            box = [0.0, 0.0, _r(rect.width), _r(rect.height)]
            entry.update({
                "status": "added_sheet", "page_size_pt": box[2:],
                "counts": {"sheet_added": 1},
                "changes": [{"id": 1, "kind": "sheet_added", "item": "sheet", "old": None,
                             "new": entry["sheet"], "bbox": box, "area": 1}],
                "areas": [{"area": 1, "label": "R1", "bbox": box, "change_ids": [1],
                           "summary": "sheet only in the new set"}],
                "warnings": [],
            })
        else:
            rect = old_doc[oi].rect
            entry.update({
                "status": "removed_sheet", "page_size_pt": [_r(rect.width), _r(rect.height)],
                "counts": {"sheet_removed": 1},
                "changes": [{"id": 1, "kind": "sheet_removed", "item": "sheet",
                             "old": entry["sheet"], "new": None, "bbox": None, "area": None}],
                "areas": [],
                "warnings": [],
            })
        pair_warn = _pairing_warning(entry)
        if pair_warn:
            entry["warnings"] = [pair_warn] + list(entry.get("warnings", []))
        pairs_out.append(entry)
        gc.collect()

    by_kind: Dict[str, int] = defaultdict(int)
    for e in pairs_out:
        for k, v in e.get("counts", {}).items():
            by_kind[k] += v
    from .fitz_loader import damaged_pdf_warning

    warnings = []
    for label, doc in (("old", old_doc), ("new", new_doc)):
        w = damaged_pdf_warning(doc)
        if w:
            warnings.append(f"{label} file: {w}")
    uncertain_pairs = [e for e in pairs_out if _needs_pairing_confirmation(e)]
    if uncertain_pairs:
        labels = [
            f"{e['sheet']} (old p.{e['old_page'] or '-'} / new p.{e['new_page'] or '-'})"
            for e in uncertain_pairs[:8]
        ]
        extra = f" (+{len(uncertain_pairs) - 8} more)" if len(uncertain_pairs) > 8 else ""
        noun = "sheet pair needs" if len(uncertain_pairs) == 1 else "sheet pairs need"
        warnings.append(
            f"Confirm sheet pairing before trusting change clouds: {len(uncertain_pairs)} {noun} "
            "confirmation because sheet numbers were missing, duplicated, or did not match: "
            + ", ".join(labels) + extra
        )
    return {
        "schema": SCHEMA,
        "old": {"name": old_name, "pages": old_doc.page_count},
        "new": {"name": new_name, "pages": new_doc.page_count},
        "coordinates": ("PDF points on the new sheet; origin top-left of the visible page, "
                        "x right, y down (PyMuPDF page.rect space)"),
        "settings": cfg.to_dict(),
        "summary": {
            "sheet_pairs": len(pairs_out),
            "sheets_changed": sum(1 for e in pairs_out if e["status"] != "unchanged"),
            "sheets_paired_by_number": sum(1 for e in pairs_out if e["paired_by"] == "sheet_number"),
            "sheets_paired_by_index": sum(1 for e in pairs_out if e["paired_by"] == "page_index"),
            "sheets_needing_confirmation": len(uncertain_pairs),
            "change_areas": sum(len(e.get("areas", [])) for e in pairs_out),
            "changes": sum(len(e.get("changes", [])) for e in pairs_out),
            "by_kind": dict(sorted(by_kind.items())),
            "seconds": _r(time.perf_counter() - t0, 3),
        },
        "warnings": warnings,
        "pairs": pairs_out,
    }


def compare_pdfs(old_path: str, new_path: str, cfg: Optional[CompareConfig] = None,
                 progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Open two PDF files and compare them (see :func:`compare_documents`)."""
    from .fitz_loader import safe_open

    old_doc = safe_open(old_path)
    try:
        new_doc = safe_open(new_path)
        try:
            return compare_documents(old_doc, new_doc, cfg,
                                     old_name=os.path.basename(old_path),
                                     new_name=os.path.basename(new_path), progress=progress)
        finally:
            new_doc.close()
    finally:
        old_doc.close()


# ─────────────────────────────────────────────────────────────────────────────
# Review PDF: the new revision with clouds, plus listing pages in front
# ─────────────────────────────────────────────────────────────────────────────

_RED = (0.86, 0.0, 0.0)
_GHOST = (0.0, 0.35, 0.9)
_WARN_FILL = (1.0, 0.95, 0.76)
_WARN_BORDER = (0.78, 0.28, 0.0)
_WARN_TEXT = (0.62, 0.14, 0.0)
_WARN_DETAIL = (0.18, 0.10, 0.0)


def _latin1(text: str) -> str:
    return "".join(ch if ord(ch) < 256 else "?" for ch in str(text))


def _wrap_to_width(text: str, fontname: str, fontsize: float, max_width: float,
                   max_lines: int = 2) -> List[str]:
    """Word-wrap text to fit ``max_width`` points, clamping to ``max_lines``."""
    import pymupdf as _fz  # type: ignore

    clean = _latin1(re.sub(r"\s+", " ", str(text or "")).strip())
    if not clean:
        return []
    words = clean.split(" ")
    lines: List[str] = []
    cur = ""
    for word in words:
        cand = word if not cur else cur + " " + word
        if _fz.get_text_length(cand, fontname=fontname, fontsize=fontsize) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if len(lines) == max_lines:
        # Ensure the final line fits inside max_width; add ellipsis if truncated.
        used_words = sum(len(ln.split(" ")) for ln in lines)
        truncated = used_words < len(words)
        last = lines[-1] + ("..." if truncated else "")
        while len(last) > 4 and _fz.get_text_length(last, fontname=fontname, fontsize=fontsize) > max_width:
            last = last[:-4].rstrip() + "..."
        lines[-1] = last
    return lines


def _draw_confirmation_banner(page, entry: Dict[str, Any], ocg: int) -> None:
    """Draw a high-contrast pairing-confirmation banner across the top of a sheet."""
    import pymupdf as _fz  # type: ignore

    pw, ph = float(page.rect.width), float(page.rect.height)
    der = page.derotation_matrix
    margin = min(12.0, pw * 0.04, ph * 0.04)
    x0, x1 = margin, max(margin + 60.0, pw - margin)
    pad_x = 8.0
    pad_y = 6.0
    inner_w = max(40.0, (x1 - x0) - 2.0 * pad_x)

    if entry.get("areas"):
        headline = "UNCONFIRMED SHEET PAIRING - CONFIRM BEFORE TRUSTING CHANGE CLOUDS"
    else:
        headline = "UNCONFIRMED SHEET PAIRING - CONFIRM BEFORE TRUSTING THIS COMPARISON"

    head_size = 10.5
    while head_size > 6.5 and _fz.get_text_length(headline, fontname="hebo", fontsize=head_size) > inner_w:
        head_size -= 0.5
    head_lines = _wrap_to_width(headline, "hebo", head_size, inner_w, max_lines=2)

    if entry.get("paired_by") == "page_index":
        note = str(entry.get("pair_note") or "paired by page position").strip()
        detail = f"Old page {entry.get('old_page')} vs new page {entry.get('new_page')} - {note}"
    else:
        detail = str(entry.get("pair_note") or "sheet pairing could not be verified by a unique sheet number").strip()
    detail_size = min(8.5, head_size - 1.0) if head_size >= 8.0 else 6.5
    detail_lines = _wrap_to_width(detail, "helv", detail_size, inner_w, max_lines=2)

    head_lead = head_size + 2.5
    detail_lead = detail_size + 2.2
    banner_h = pad_y * 2.0 + len(head_lines) * head_lead + len(detail_lines) * detail_lead + 1.0
    y0 = margin
    y1 = min(ph - margin, y0 + banner_h)

    shape = page.new_shape()
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    shape.draw_polyline([_fz.Point(p) * der for p in corners])
    shape.finish(color=_WARN_BORDER, fill=_WARN_FILL, width=1.6, closePath=True, oc=ocg)
    shape.commit(overlay=True)

    ty = y0 + pad_y
    for line in head_lines:
        ty += head_size
        page.insert_text(_fz.Point(x0 + pad_x, ty) * der, line, fontsize=head_size,
                         fontname="hebo", color=_WARN_TEXT, rotate=page.rotation, oc=ocg)
        ty += 2.5
    ty += 1.0
    for line in detail_lines:
        ty += detail_size
        page.insert_text(_fz.Point(x0 + pad_x, ty) * der, line, fontsize=detail_size,
                         fontname="helv", color=_WARN_DETAIL, rotate=page.rotation, oc=ocg)
        ty += 2.2


def _cloud(shape, page, box: BBox, bump: float = 9.0) -> None:
    """Draw a revision cloud (outward scallops) around a display-space box."""
    import pymupdf as _fz  # type: ignore

    der = page.derotation_matrix
    x0, y0, x1, y1 = box
    if x1 - x0 < 2 * bump:
        x0, x1 = (x0 + x1) / 2 - bump, (x0 + x1) / 2 + bump
    if y1 - y0 < 2 * bump:
        y0, y1 = (y0 + y1) / 2 - bump, (y0 + y1) / 2 + bump
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    normals = [(0.0, -1.0), (1.0, 0.0), (0.0, 1.0), (-1.0, 0.0)]
    for k in range(4):
        a = corners[k]
        b = corners[(k + 1) % 4]
        nx, ny = normals[k]
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        n = max(1, int(round(length / (2 * bump))))
        for i in range(n):
            p = (a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n)
            q = (a[0] + (b[0] - a[0]) * (i + 1) / n, a[1] + (b[1] - a[1]) * (i + 1) / n)
            h = 0.6 * length / n
            c1 = (p[0] + nx * h, p[1] + ny * h)
            c2 = (q[0] + nx * h, q[1] + ny * h)
            shape.draw_bezier(_fz.Point(p) * der, _fz.Point(c1) * der,
                              _fz.Point(c2) * der, _fz.Point(q) * der)


def _inside(b: Sequence[float], pw: float, ph: float, edge: float = 12.0) -> BBox:
    """Keep a cloud's scallops on the paper."""
    x0 = min(max(b[0], edge), pw - 3 * edge)
    y0 = min(max(b[1], edge), ph - 3 * edge)
    return (x0, y0, max(min(b[2], pw - edge), x0 + edge), max(min(b[3], ph - edge), y0 + edge))


def _listing_lines(result: Dict[str, Any], max_lines_per_area: int = 40) -> List[Tuple[str, str]]:
    """(style, text) lines for the listing pages. Style: h1, h2, h3, body, note."""
    s = result["summary"]
    lines: List[Tuple[str, str]] = [
        ("h1", "REVISION COMPARE - CHANGE LIST"),
        ("body", f"Old: {result['old'].get('name', '')}  ({result['old']['pages']} pages)"),
        ("body", f"New: {result['new'].get('name', '')}  ({result['new']['pages']} pages)"),
        ("body", f"{s['sheet_pairs']} sheets compared, {s['sheets_changed']} with changes, "
                 f"{s['change_areas']} change areas, {s['changes']} changes"),
        ("note", f"Clouds R1, R2 ... on the sheets after this list mark each change area; dashed blue "
                 "line work is what the old revision had there. "
                 f"Tolerance {result['settings']['tol_pt']} pt. Content is compared, not pictures: "
                 "check the clouded areas against the drawing before cutting steel."),
    ]
    for w in result.get("warnings", []):
        lines.append(("warn", "WARNING: " + w))
    for e in result["pairs"]:
        head = f"Sheet {e['sheet']}  -  new page {e['new_page'] or '-'}, old page {e['old_page'] or '-'}"
        status = {"unchanged": "no changes", "changed": f"{len(e.get('areas', []))} change areas",
                  "added_sheet": "NEW SHEET (only in the new set)",
                  "removed_sheet": "SHEET REMOVED (only in the old set)"}.get(e["status"], e["status"])
        confirm_tag = "  [CONFIRM PAIRING]" if _needs_pairing_confirmation(e) else ""
        lines.append(("h2", f"{head}: {status}{confirm_tag}"))
        if e.get("pair_note"):
            lines.append(("note", e["pair_note"]))
        for w in e.get("warnings", []):
            lines.append(("warn", "WARNING: " + w))
        by_id = {c["id"]: c for c in e.get("changes", [])}
        for area in e.get("areas", []):
            lines.append(("h3", f"{area['label']}: {area['summary']}"))
            shown = 0
            geo_counts: Dict[str, int] = defaultdict(int)
            for cid in area["change_ids"]:
                c = by_id[cid]
                kind = c["kind"]
                if kind.startswith("geometry_") and kind != "geometry_moved":
                    geo_counts[f"{c['item']} {kind.split('_', 1)[1]}"] += 1
                    continue
                if shown >= max_lines_per_area:
                    geo_counts["more changes listed in the JSON"] += 1
                    continue
                shown += 1
                if kind == "text_changed":
                    lines.append(("body", f"   text changed: {c['old']}  ->  {c['new']}"))
                elif kind == "text_added":
                    lines.append(("body", f"   text added: {c['new']}"))
                elif kind == "text_removed":
                    lines.append(("body", f"   text removed: {c['old']}"))
                elif kind == "text_moved":
                    lines.append(("body", f"   text '{c['old']}' {c.get('detail', 'moved')}"))
                elif kind == "geometry_moved":
                    lines.append(("body", f"   {c['old']}: {c.get('detail', 'moved')}"))
                else:
                    lines.append(("body", f"   {kind.replace('_', ' ')}: {c.get('new') or c.get('old')}"))
            if geo_counts:
                lines.append(("body", "   line work: " + ", ".join(
                    f"{n} x {what}" for what, n in sorted(geo_counts.items()))))
    return lines


def write_review_pdf(new_path: str, result: Dict[str, Any], out_path: str,
                     layer_name: str = "REV CHANGES") -> int:
    """Write the new revision with red clouds around each change area.

    Listing pages with every change are inserted in front. The clouds and
    labels sit on an optional-content layer named ``layer_name`` so a viewer
    can hide them. Returns the number of listing pages added.
    """
    import pymupdf as _fz  # type: ignore

    from .atomic_io import atomic_write_bytes

    doc = _fz.open(new_path)
    try:
        ocg = doc.add_ocg(layer_name, on=True)
        for e in result["pairs"]:
            if not e.get("new_page"):
                continue
            needs_confirm = _needs_pairing_confirmation(e)
            areas = e.get("areas") or []
            if not areas and not needs_confirm:
                continue
            page = doc[e["new_page"] - 1]
            pw, ph = float(page.rect.width), float(page.rect.height)
            der = page.derotation_matrix
            if needs_confirm:
                _draw_confirmation_banner(page, e, ocg)
            if areas:
                ghosts = [c["old_points"] for c in e.get("changes", [])
                          if c.get("old_points") and len(c["old_points"]) >= 2]
                shape = page.new_shape()
                if ghosts:
                    # Removed line work, dashed blue, so the cloud is not empty.
                    for pts in ghosts:
                        shape.draw_polyline([_fz.Point(x, y) * der for x, y in pts])
                    shape.finish(color=_GHOST, width=0.7, dashes="[3 2] 0", closePath=False, oc=ocg)
                for area in areas:
                    _cloud(shape, page, _inside(area["bbox"], pw, ph))
                shape.finish(color=_RED, width=1.4, closePath=False, oc=ocg)
                shape.commit(overlay=True)
                for area in areas:
                    x0, y0 = _inside(area["bbox"], pw, ph)[:2]
                    label = area["label"]
                    label_w = _fz.get_text_length(label, fontname="hebo", fontsize=11)
                    ax = min(max(2.0, x0 - 2.0), max(2.0, pw - label_w - 4.0))
                    ay = max(11.0, y0 - 11.0)
                    page.insert_text(_fz.Point(ax, ay) * der, label, fontsize=11,
                                     fontname="hebo", color=_RED, rotate=page.rotation, oc=ocg)
                    if needs_confirm:
                        tag = "[UNCONFIRMED PAIR]"
                        tag_w = _fz.get_text_length(tag, fontname="hebo", fontsize=8)
                        tx = ax + label_w + 4.0
                        ty = ay
                        if tx + tag_w > pw - 4.0:
                            tx = max(2.0, min(ax, pw - tag_w - 4.0))
                            ty = min(ph - 4.0, ay + 10.0)
                        page.insert_text(_fz.Point(tx, ty) * der, tag, fontsize=8,
                                         fontname="hebo", color=_WARN_TEXT, rotate=page.rotation, oc=ocg)

        lines = _listing_lines(result)
        width, height, margin = 612.0, 792.0, 40.0
        style = {"h1": (14, "hebo", 20.0), "h2": (10, "hebo", 15.0), "h3": (9, "hebo", 12.0),
                 "body": (8, "helv", 10.0), "note": (7.5, "helv", 9.5), "warn": (8.5, "hebo", 11.0)}
        pages: List[Any] = []
        y = height
        wrap_chars = {"h1": 70, "h2": 100, "h3": 110, "body": 125, "note": 135, "warn": 110}
        for st, text in lines:
            size, font, lead = style[st]
            chunks = []
            text = _latin1(text)
            limit = wrap_chars[st]
            while len(text) > limit:
                cut = text.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                chunks.append(text[:cut])
                text = "      " + text[cut:].lstrip()
            chunks.append(text)
            for chunk in chunks:
                if y + lead > height - margin:
                    page = doc.new_page(pno=len(pages), width=width, height=height)
                    pages.append(page)
                    y = margin
                    page.insert_text((margin, height - 20.0),
                                     f"Revision compare listing {len(pages)}", fontsize=7,
                                     fontname="helv", color=(0.4, 0.4, 0.4))
                y += lead
                color = _RED if st == "h3" else (_WARN_TEXT if st == "warn" else (0, 0, 0))
                pages[-1].insert_text((margin, y), chunk, fontsize=size, fontname=font, color=color)
        atomic_write_bytes(out_path, doc.tobytes(garbage=1, deflate=True))
        return len(pages)
    finally:
        doc.close()
