"""Preserve the visible area of straight PDF hatch strokes at rectangular clips."""
from __future__ import annotations

import math

from pdfcadcore.drawing_clips import (
    _axis_rectangle, _clip_contour, _quad_corners, _rect, get_clip_aware_drawings,
    resolve_covered_clip_fills,
)
from pdfcadcore.page_paint_bounds import page_visible_drawings


def _clip_box(row):
    items = row.get("items", ())
    if len(items) != 1 or len(items[0]) < 2:
        return None
    op = items[0]
    if op[0] == "re":
        return _rect(op[1])
    if op[0] == "qu":
        corners = _quad_corners(op[1])
        edges = zip(corners, corners[1:] + corners[:1], strict=True)
        if all(a[0] == b[0] or a[1] == b[1] for a, b in edges):
            return _axis_rectangle(corners)
    return None


def _candidates(rows, page_box):
    scopes = []
    pens = {}
    for row in rows:
        depth = row.get("level", 0)
        if type(depth) is not int or depth < 0:
            return {}
        scopes = [scope for scope in scopes if scope[0] < depth]
        kind = row.get("type")
        if kind in ("group", "clip"):
            scopes.append((depth, kind, _clip_box(row) if kind == "clip" else None))
            continue
        if kind != "s" or depth != len(scopes) or not scopes:
            continue
        boxes = [box for _, role, box in scopes if role == "clip"]
        items = row.get("items", ())
        if (not boxes or None in boxes or row.get("closePath") or
                tuple(row.get("lineCap") or ()) != (0, 0, 0) or row.get("dashes") != "[] 0" or
                len(items) != 1 or len(items[0]) != 3 or items[0][0] != "l"):
            continue
        boxes.append(page_box)
        bounds = (max(b[0] for b in boxes), max(b[1] for b in boxes),
                  min(b[2] for b in boxes), min(b[3] for b in boxes))
        seq = row.get("seqno")
        if type(seq) is int:
            pens[seq] = bounds
    return pens


def _source_pens(page, fitz, candidates):
    """Bind source pen width and linear CTM to the renderer's stroke order and bounds.

    get_drawings() supplies one scaled width even for a sheared stroke. In that
    case its true footprint on the page is a parallelogram.
    """
    api = fitz.mupdf
    strokes = [(seq, bbox) for seq, (kind, bbox, *_) in enumerate(page.get_bboxlog())
               if kind == "stroke-path"]

    class StrokePens(api.FzDevice2):
        def stroke_path(self, ctx, path, style, matrix, colorspace, color, alpha, params):
            index = self.index
            self.index += 1
            if index >= len(strokes):
                return
            seq, expected = strokes[index]
            if seq not in candidates:
                return
            try:
                actual = api.ll_fz_bound_path(path, style, matrix)
                values = (actual.x0, actual.y0, actual.x1, actual.y1)
                pairs = zip(values, expected, strict=True)
                if all(math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-4) for a, b in pairs):
                    self.pens[seq] = (matrix.a, matrix.b, matrix.c, matrix.d, style.linewidth)
            except (AttributeError, TypeError, ValueError, RuntimeError):
                return

    dev = StrokePens()
    dev.index = 0
    dev.pens = {}
    dev.use_virtual_stroke_path()
    try:
        matrix = api.FzMatrix(*page.derotation_matrix)
        api.fz_run_page(page.this, dev, matrix, api.FzCookie())
    finally:
        api.fz_close_device(dev)
    return dev.pens if dev.index == len(strokes) else {}


def _cut(row, box, pen):
    a, b, c, d, width = pen
    det = a * d - b * c
    if (not all(math.isfinite(v) for v in pen) or not det or width <= 0 or
            not math.isclose(row["width"], width * math.sqrt(abs(det)), rel_tol=1e-5, abs_tol=1e-7)):
        return row
    # An axis-aligned centerline can already have been shortened at the page
    # boundary. Reconstruct the transformed pen from the original endpoints.
    endpoints = row.get("page_line_clip_proof", {}).get("source_points", row["items"][0][1:])
    (x, y), (xx, yy) = endpoints
    # Express the normal in pen coordinates, then transform it back to page coordinates.
    dx, dy = xx - x, yy - y
    u, v = (d * dx - c * dy) / det, (a * dy - b * dx) / det
    length = math.hypot(u, v)
    if not length or not math.isfinite(length):
        return row
    half = width / (2 * length)
    nx, ny = (-a * v + c * u) * half, (-b * v + d * u) * half
    polygon = [(x + nx, y + ny), (xx + nx, yy + ny),
               (xx - nx, yy - ny), (x - nx, y - ny)]
    if all(box[0] <= px <= box[2] and box[1] <= py <= box[3] for px, py in polygon):
        return row
    if box[0] >= box[2] or box[1] >= box[3]:
        return None
    cut = _clip_contour(polygon, box)
    if len(cut) < 3:
        return None
    # The intersection is convex. Translate before summing to keep tiny real corner slivers.
    ox, oy = cut[0]
    area2 = sum((ax - ox) * (by - oy) - (ay - oy) * (bx - ox)
                for (ax, ay), (bx, by) in zip(cut, cut[1:] + cut[:1], strict=True))
    if area2 == 0:
        return None
    return dict(row, bcs_clipped_stroke_polygon=tuple(cut), bcs_stroke_clip_box=box)


def page_drawings(page, fitz, warn):
    try:
        rows = page.get_drawings(extended=True)
    except TypeError as exc:
        if "unexpected keyword argument 'extended'" not in str(exc):
            raise
        return get_clip_aware_drawings(page)
    try:
        from .PDFTilingPatterns import split_tiles
    except ImportError:
        from PDFTilingPatterns import split_tiles
    markers = []
    try:
        rows, markers = split_tiles(page, rows, fitz)
    except (AttributeError, TypeError, RuntimeError, ValueError) as exc:
        warn(f"Could not resolve tiling patterns on page {page.number + 1}: {exc}")
    rows = page_visible_drawings(page, rows)
    try:
        candidates = _candidates(rows, tuple(page.rect * page.derotation_matrix))
    except (AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError) as exc:
        warn(f"Could not read rectangular stroke clips on page {page.number + 1}: {exc}")
        candidates = {}
    if candidates:
        try:
            pens = _source_pens(page, fitz, candidates)
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            pens = {}
            warn(f"Could not verify the source stroke transforms for page {page.number + 1}: {exc}")
        clipped = []
        for row in rows:
            seq = row.get("seqno")
            if row.get("type") == "s" and seq in pens:
                try:
                    row = _cut(row, candidates[seq], pens[seq])
                except (ArithmeticError, IndexError, KeyError, TypeError, ValueError) as exc:
                    warn(f"Could not resolve clipped stroke {seq} on page {page.number + 1}: {exc}")
            if row is not None:
                clipped.append(row)
        rows = clipped
    result = resolve_covered_clip_fills(rows, rows_from_page=True)
    if markers:
        result.extend(markers)
        result.sort(key=lambda row: row.get("seqno", -1))
    return result
