"""Visible editable strokes under later opaque rectangles on a flat vector page."""

from __future__ import annotations

from collections import defaultdict
import math

from pdfcadcore.drawing_clips import _axis_rectangle, _clip_contour

try:
    from .PDFClippedStrokes import _source_pens
except ImportError:
    from PDFClippedStrokes import _source_pens


def _opaque_paints(page, fitz, candidates, log):
    """Bind the renderer's unmasked, non-overprinting fills to source paint order."""
    api = fitz.mupdf
    fills = [(i, box) for i, (kind, box) in enumerate(log) if kind == "fill-path"]

    class Device(api.FzDevice2):
        def enter(self, *args):
            self.depth += 1

        def leave(self, *args):
            self.depth -= 1

        # A finished soft mask becomes a clip and stays active until pop_clip.
        clip_path = clip_stroke_path = clip_text = clip_stroke_text = (
            clip_image_mask
        ) = enter
        begin_mask = begin_group = begin_layer = enter
        pop_clip = end_group = end_layer = leave

        def begin_tile(self, *args):
            self.enter()
            return 0

        end_tile = leave

        def fill_path(self, ctx, path, rule, matrix, colorspace, color, alpha, params):
            index = self.index
            self.index += 1
            if self.depth or alpha != 1 or params.op or index >= len(fills):
                return
            seq, logged = fills[index]
            if seq not in candidates:
                return
            bounds = api.ll_fz_bound_path(path, None, matrix)
            actual = (bounds.x0, bounds.y0, bounds.x1, bounds.y1)
            if all(
                math.isclose(a, b, abs_tol=1e-4, rel_tol=1e-7)
                for a, b in zip(actual, logged, strict=True)
            ):
                self.opaque.add(seq)

    device = Device()
    device.depth = device.index = 0
    device.opaque = set()
    for event in (
        "clip_path",
        "clip_stroke_path",
        "clip_text",
        "clip_stroke_text",
        "clip_image_mask",
        "begin_mask",
        "pop_clip",
        "begin_group",
        "end_group",
        "begin_layer",
        "end_layer",
        "begin_tile",
        "end_tile",
        "fill_path",
    ):
        getattr(device, "use_virtual_" + event)()
    try:
        api.fz_run_page(
            page.this, device, api.FzMatrix(*page.derotation_matrix), api.FzCookie()
        )
    finally:
        api.fz_close_device(device)
    return device.opaque if device.index == len(fills) and device.depth == 0 else set()


def _bounds(points):
    xs, ys = zip(*points, strict=True)
    return min(xs), min(ys), max(xs), max(ys)


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _outside(poly, box):
    """Intersect the convex pen with the four disjoint strips outside the paint."""
    bounds = _bounds(poly)
    if not _overlap(bounds, box) or not _clip_contour(poly, box):
        return [poly]
    x, y, u, v = bounds
    l, t, r, b = box
    strips = [
        (x, y, min(u, l), v),
        (max(x, r), y, u, v),
        (max(x, l), y, min(u, r), min(v, t)),
        (max(x, l), max(y, b), min(u, r), v),
    ]
    parts = []
    for strip in strips:
        if strip[0] >= strip[2] or strip[1] >= strip[3]:
            continue
        part = _clip_contour(poly, strip)
        if part:
            # A rectangle touching only a corner/edge has no painted area.
            ox, oy = part[0]
            if any(
                (x - ox) * (yy - oy) != (y - oy) * (xx - ox)
                for (x, y), (xx, yy) in zip(part, part[1:], strict=False)
            ):
                parts.append(tuple(part))
    return parts


def _painted_dashes(row, visible, fitz):
    """Intersect the surviving line intervals with the source dash cycle."""
    # MuPDF returns dash lengths and phase already transformed to page units.
    spec, separator, offset = row["dashes"].partition("]")
    if not separator or not spec.startswith("["):
        return row
    try:
        pattern = [float(value) for value in spec[1:].split()]
        phase = float(offset)
    except ValueError:
        return row
    if (
        not pattern
        or any(not math.isfinite(v) or v <= 0 for v in pattern)
        or not math.isfinite(phase)
    ):
        return row
    if len(pattern) % 2:
        pattern *= 2
    period = sum(pattern)
    if not math.isfinite(period):
        return row
    phase %= period
    start, end = row["items"][0][1:]
    axis = 0 if start.y == end.y else 1
    sign = 1 if end[axis] > start[axis] else -1
    painted = []
    for _, a, b in visible:
        lo, hi = sign * (a[axis] - start[axis]), sign * (b[axis] - start[axis])
        # A very fine dashed CAD wire stays compact in its native representation.
        if (hi - lo) / period * len(pattern) + len(painted) > 8192:
            return row
        for cycle in range(
            math.floor((lo + phase) / period), math.ceil((hi + phase) / period)
        ):
            pos = cycle * period - phase
            for index, length in enumerate(pattern):
                left, right = max(pos, lo), min(pos + length, hi)
                if index % 2 == 0 and left < right:
                    p, q = fitz.Point(start), fitz.Point(start)
                    p[axis], q[axis] = (
                        start[axis] + sign * left,
                        start[axis] + sign * right,
                    )
                    painted.append(("l", p, q))
                pos += length
    return dict(row, items=painted, dashes="[] 0")


def _covered_segments(row, boxes, fitz, map_dashes):
    """Keep straight CAD centerlines up to the edges of opaque label backgrounds."""
    if (
        row.get("closePath")
        or (row.get("dashes") != "[] 0" and len(row["items"]) != 1)
        or tuple(row.get("lineCap") or ()) != (0, 0, 0)
        or any(item[0] != "l" or len(item) != 3 for item in row["items"])
    ):
        return row
    half = row["width"] / 2
    visible = []
    changed = False
    for op, start, end in row["items"]:
        axis = 0 if start.y == end.y else 1 if start.x == end.x else None
        if axis is None or start == end:
            visible.append((op, start, end))
            continue
        cross = start[1 - axis]
        lo, hi = sorted((start[axis], end[axis]))
        cuts = sorted(
            (max(lo, box[axis]), min(hi, box[axis + 2]))
            for box in boxes
            if box[1 - axis] < cross - half
            and cross + half < box[3 - axis]
            and box[axis] < hi
            and lo < box[axis + 2]
        )
        if not cuts:
            visible.append((op, start, end))
            continue
        changed = True
        ranges = []
        pos = lo
        for left, right in cuts:
            if pos < left:
                ranges.append((pos, left))
            pos = max(pos, right)
        if pos < hi:
            ranges.append((pos, hi))
        if start[axis] > end[axis]:
            ranges = [(b, a) for a, b in reversed(ranges)]
        for a, b in ranges:
            points = ((a, cross), (b, cross)) if axis == 0 else ((cross, a), (cross, b))
            visible.append((op, fitz.Point(*points[0]), fitz.Point(*points[1])))
    if not changed:
        return row
    if map_dashes and row["dashes"] != "[] 0":
        return _painted_dashes(row, visible, fitz)
    return dict(row, items=visible)


def _fill_box(row):
    if (
        row.get("type") not in ("f", "fs")
        or row.get("level") != 0
        or row.get("fill_opacity") != 1
    ):
        return None
    items = row["items"]
    if len(items) == 1 and items[0][0] == "re":
        return tuple(items[0][1])
    # A PDF producer can spell the rectangle with ordinary lines. Fill closes
    # the last edge implicitly. Four corners alone would also admit a bow tie.
    if len(items) not in (3, 4) or any(i[0] != "l" or len(i) != 3 for i in items):
        return None
    points = [tuple(items[0][1])]
    for _, a, b in items:
        if tuple(a) != points[-1]:
            return None
        points.append(tuple(b))
    if points[-1] == points[0]:
        points.pop()
    if any(
        a[0] != b[0] and a[1] != b[1]
        for a, b in zip(points, points[1:] + points[:1], strict=True)
    ):
        return None
    return _axis_rectangle(points)


def visible_strokes(page, rows, fitz, *, map_dashes=True):
    candidates = {
        r["seqno"]: box
        for r in rows
        if not r.get("layer") and (box := _fill_box(r)) is not None
    }
    if not candidates or page.parent.get_ocgs():
        return rows, []
    log = page.get_bboxlog()
    opaque = _opaque_paints(page, fitz, candidates, log)
    if not opaque:
        return rows, []
    # Index in sheet-relative cells so a long schedule does not scan every
    # rectangle for every dimension. Out-of-page bounds share the edge cells.
    sheet = page.rect * page.derotation_matrix

    def cells(box):
        def index(value, origin, extent):
            return max(0, min(15, int((value - origin) * 16 / extent)))

        for x in range(
            index(box[0], sheet.x0, sheet.width),
            index(box[2], sheet.x0, sheet.width) + 1,
        ):
            for y in range(
                index(box[1], sheet.y0, sheet.height),
                index(box[3], sheet.y0, sheet.height) + 1,
            ):
                yield x, y

    grid = defaultdict(set)
    labels = set()
    for seq in opaque:
        for cell in cells(candidates[seq]):
            grid[cell].add(seq)
        if (
            seq + 1 < len(log)
            and log[seq + 1][0] == "fill-text"
            and _overlap(candidates[seq], log[seq + 1][1])
        ):
            labels.add(seq)
    # A sheared or anisotropic pen cannot be cut from the viewport's scalar
    # line width. Keep that CAD wire intact; clipped hatch faces already carry
    # the true transformed footprint from the source device.
    ordinary = {
        row["seqno"]
        for row in rows
        if row.get("type") == "s"
        and not row.get("bcs_clipped_stroke_polygon")
        and (labels or row.get("dashes") != "[] 0")
    }
    uniform = set()
    if ordinary:
        for seq, (a, b, c, d, _) in _source_pens(page, fitz, ordinary).items():
            if math.isclose(
                math.hypot(a, b), math.hypot(c, d), rel_tol=1e-7
            ) and math.isclose(a * c + b * d, 0.0, abs_tol=1e-10):
                uniform.add(seq)
    result, changes = [], []
    for row in rows:
        if row.get("type") != "s":
            result.append(row)
            continue
        polygon = row.get("bcs_clipped_stroke_polygon")
        if not polygon and row["seqno"] not in uniform:
            result.append(row)
            continue
        bounds = _bounds(polygon) if polygon else tuple(row["rect"])
        nearby = set().union(*(grid.get(cell, ()) for cell in cells(bounds)))
        dashed_line = row.get("dashes") != "[] 0" and len(row["items"]) == 1
        covers = sorted(
            seq
            for seq in nearby
            if seq > row["seqno"]
            and (polygon or dashed_line or seq in labels)
            and _overlap(bounds, candidates[seq])
        )
        if not covers:
            result.append(row)
            continue
        if polygon:
            parts = [polygon]
            for seq in covers:
                parts = [
                    piece for part in parts for piece in _outside(part, candidates[seq])
                ]
            updated = row
            if not parts:
                updated = None
            elif parts != [polygon]:
                updated = dict(row, bcs_visible_pen_parts=parts)
        else:
            updated = _covered_segments(
                row, [candidates[seq] for seq in covers], fitz, map_dashes
            )
            if not updated["items"]:
                updated = None
        if updated is not row:
            changes.append(
                {
                    "stroke": row["seqno"],
                    "later_rectangles": covers,
                    "fully_covered": updated is None,
                }
            )
        if updated is not None:
            result.append(updated)
    return result, changes
