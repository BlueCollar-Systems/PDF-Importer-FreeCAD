"""Recover vector ink from PDF tiling patterns using MuPDF's actual tile callbacks.

The ordinary drawing list contains one *definition-space* copy of the tile.
Its coordinates alone give neither the repetition lattice nor the painted area.
"""
from __future__ import annotations

import math

from pdfcadcore.drawing_clips import _path_bounds


def _has_patterns(page):
    doc = page.parent
    if not doc.is_pdf:
        return False
    refs = [page.xref] + [entry[0] for entry in page.get_xobjects()]
    seen = set()
    while refs:
        ref = refs.pop()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        if doc.xref_get_key(ref, "Resources/Pattern")[0] != "null":
            return True
        parent_type, parent = doc.xref_get_key(ref, "Parent")
        if parent_type == "xref":
            refs.append(int(parent.split()[0]))
    return False


def _text_clip_items(text, ctm, fitz):
    """Copy glyph outlines while the device callback owns the font and spans."""
    api = fitz.mupdf
    items = []

    class Outline(api.FzPathWalker2):
        def moveto(self, ctx, x, y):
            self.start = self.point = fitz.Point(x, y)

        def lineto(self, ctx, x, y):
            end = fitz.Point(x, y)
            items.append(("l", self.point, end))
            self.point = end

        def curveto(self, ctx, x1, y1, x2, y2, x3, y3):
            end = fitz.Point(x3, y3)
            items.append(("c", self.point, fitz.Point(x1, y1), fitz.Point(x2, y2), end))
            self.point = end

        def closepath(self, ctx):
            if self.point != self.start:
                self.lineto(ctx, *self.start)

    walker = Outline()
    for method in ("moveto", "lineto", "curveto", "closepath"):
        getattr(walker, "use_virtual_" + method)()
    raw = text.head
    while raw:
        span = api.FzTextSpan(raw)
        for index in range(raw.len):
            glyph = span.items(index)
            if glyph.gid < 0:  # extra Unicode mapping, no additional glyph
                continue
            matrix = span.trm()
            matrix.e, matrix.f = glyph.x, glyph.y
            path = api.fz_outline_glyph(span.font(), glyph.gid, api.fz_concat(matrix, api.FzMatrix(ctm)))
            if not path.m_internal:
                raise ValueError("missing text clip outline")
            # MuPDF uses the opaque argument to dispatch to this Python walker.
            path.fz_walk_path(walker, walker.m_internal)
        raw = raw.next
    return items


def _tile_ranges(page, fitz):
    api = fitz.mupdf

    class Tiles(api.FzDevice2):
        def count(self, *args):
            self.order += 1

        stroke_path = fill_text = stroke_text = ignore_text = count
        fill_shade = fill_image = fill_image_mask = count

        def fill_path(self, *args):
            if self.tiles and not self.depth:
                missing = [s for s in self.scopes if s is not True]
                if missing:
                    self.fill_clips[self.order] = missing
            self.order += 1

        def push_scope(self, *args):
            self.scopes.append(True)

        def pop_scope(self, *args):
            self.scopes.pop()

        clip_path = begin_group = push_scope
        pop_clip = end_group = pop_scope

        def unknown_clip(self, *args):
            if self.depth:
                self.tiles[-1]["error"] = "mask or non-path clip inside pattern"
            self.scopes.append(dict(type="clip", level=len(self.scopes), items=[]))

        clip_stroke_text = clip_stroke_path = clip_image_mask = begin_mask = unknown_clip

        def clip_text(self, ctx, text, ctm, scissor):
            self.unknown_clip()
            if self.depth or not self.tiles:
                return
            try:
                items = _text_clip_items(text, ctm, fitz)
                if _path_bounds(items):
                    self.scopes[-1].update(items=items, even_odd=False)
            except Exception:
                # Keep the empty, unverified clip. Never substitute a sibling
                # path or the unmasked fill when a font lacks vector outlines.
                return

        def begin_tile(self, ctx, area, view, xstep, ystep, ctm, *identifiers):
            if self.depth == 0:
                self.tiles.append(dict(
                    start=self.order, scope_depth=len(self.scopes),
                    area=(area.x0, area.y0, area.x1, area.y1),
                    view=(view.x0, view.y0, view.x1, view.y1), step=(xstep, ystep),
                    matrix=tuple(getattr(ctm, key) for key in "abcdef"),
                ))
                if any(s is not True for s in self.scopes):
                    self.tiles[-1]["error"] = "pattern uses a mask or non-path clip"
                elif (abs(xstep) < view.x1 - view.x0 or abs(ystep) < view.y1 - view.y0):
                    self.tiles[-1]["error"] = "overlapping pattern cells"
                elif (ctm.a * ctm.d == ctm.b * ctm.c or not all(
                        math.isfinite(v) for key in ("matrix", "step", "view", "area")
                        for v in self.tiles[-1][key])):
                    self.tiles[-1]["error"] = "invalid pattern transform"
            else:
                self.tiles[-1]["error"] = "nested tiling patterns"
            self.depth += 1
            return 0  # Always observe the definition, even for a reused pattern.

        def end_tile(self, *args):
            self.depth -= 1
            if self.depth == 0:
                self.tiles[-1]["end"] = self.order

    device = Tiles()
    device.tiles, device.order, device.depth, device.scopes = [], 0, 0, []
    device.fill_clips = {}
    for name in ("fill_path stroke_path fill_text stroke_text ignore_text fill_shade "
                 "fill_image fill_image_mask begin_tile end_tile clip_path pop_clip "
                 "clip_text clip_stroke_text clip_stroke_path clip_image_mask begin_mask "
                 "begin_group end_group").split():
        getattr(device, "use_virtual_" + name)()
    try:
        api.fz_run_page(page.this, device, api.FzMatrix(*page.derotation_matrix), api.FzCookie())
    finally:
        api.fz_close_device(device)
    if device.depth or device.scopes or device.order != len(page.get_bboxlog()):
        raise ValueError("source paint order could not be verified")
    return device.tiles, device.fill_clips


def _restore_fill_clips(stack, missing, regular, fitz):
    """Reinsert omitted clip levels and repair descendant scissor bounds."""
    first = missing[0]["level"]
    scopes = {r["level"]: r for r in stack}
    scopes.update((r["level"], r) for r in missing)
    restored = []
    for level, row in sorted(scopes.items()):
        if level >= first:
            # The extracted scissor can still be intersected with a stale
            # sibling. Each active path is intersected separately downstream.
            if row["type"] == "clip" and row["items"]:
                bounds = _path_bounds(row["items"])
                row = dict(row, scissor=fitz.Rect(bounds) if bounds else None)
            regular.append(row)
        restored.append(row)
    return restored


def split_tiles(page, rows, fitz):
    """Separate definition art from ordinary paths before applying page clipping."""
    if not _has_patterns(page):
        return rows, []
    tiles, fill_clips = _tile_ranges(page, fitz)
    if not tiles:
        return rows, []
    sheet = page.rect * page.derotation_matrix
    stack, regular, markers = [], [], []
    for tile in tiles:
        tile["paints"] = []
        tile["covers"] = []
    completed = []
    index = 0
    for row in rows:
        level = row.get("level", 0)
        stack = [r for r in stack if r["level"] < level]
        if row["type"] in ("clip", "group"):
            stack.append(row)
        seq = row.get("seqno")
        if seq is not None:
            # get_drawings increments the level for text/mask clips but emits
            # no row. A previous, already popped path can occupy that level.
            # Restore the actual scope for both subtraction and the fill itself.
            if seq in fill_clips:
                stack = _restore_fill_clips(stack, fill_clips[seq], regular, fitz)
            while index < len(tiles) and seq >= tiles[index]["end"]:
                if tiles[index].get("scope"):
                    completed.append(tiles[index])
                index += 1
            if index < len(tiles) and tiles[index]["start"] <= seq:
                tile = tiles[index]
                # Scopes active at begin_tile belong to the sheet. Later clips
                # move with each copy of the cell and can change between paints.
                depth = tile["scope_depth"]
                outer, local = stack[:depth], stack[depth:]
                if not tile["paints"]:
                    tile["scope"] = outer
                if len(stack) != level or depth > level or outer != tile["scope"]:
                    tile["error"] = "unverified clipping scope in pattern"
                tile["paints"].append(dict(row, cell_scope=local))
                continue
            if (row.get("fill") is not None and row.get("fill_opacity") == 1 and not row.get("layer")
                    and len(stack) == level and all(s["items"] for s in fill_clips.get(seq, ()))):
                for tile in completed:
                    region = next((s["scissor"] for s in reversed(tile["scope"]) if s.get("scissor")), sheet)
                    if region.intersects(row["rect"]):
                        tile["covers"].append((row, tuple(stack)))
        regular.append(row)
    for tile in tiles:
        paints = tile["paints"]
        scopes = tile.get("scope", [])
        if (sum(len(r["type"]) for r in paints) != tile["end"] - tile["start"] or
                not paints or any(r["type"] not in ("s", "f", "fs") for r in paints)):
            tile["error"] = "pattern contains non-path paint"
        elif any("s" in p["type"] and (p.get("stroke_opacity") != 1 or p.get("dashes") != "[] 0")
                 for p in paints):
            tile.setdefault("error", "translucent or dashed pattern pen")
        markers.append(dict(type="tiling", seqno=tile["start"], tile=tile, items=[], sheet=sheet,
                            layer=paints[0].get("layer") if paints else None,
                            rect=next((r["scissor"] for r in reversed(scopes) if r.get("scissor")), sheet)))
    return regular, markers


def _qt():
    try:
        from PySide import QtCore, QtGui
    except ImportError:
        from PySide6 import QtCore, QtGui
    return QtCore, QtGui


def _path(row, qt, gui):
    path = gui.QPainterPath()
    path.setFillRule(qt.Qt.OddEvenFill if row.get("even_odd") else qt.Qt.WindingFill)
    last = None
    for op, *args in row["items"]:
        if op in ("re", "qu"):
            if op == "re":
                r = args[0]
                pts = [r.tl, r.bl, r.br, r.tr]  # positive PDF orientation, y points down
                if len(args) > 1 and args[1] < 0:
                    pts.reverse()
            else:
                q = args[0]
                pts = [q.ul, q.ll, q.lr, q.ur]
            path.moveTo(*pts[0])
            for pt in pts[1:]:
                path.lineTo(*pt)
            path.closeSubpath()
            last = None
        elif op in ("l", "c"):
            if last != args[0]:
                path.moveTo(*args[0])
            if op == "l":
                path.lineTo(*args[1])
            else:
                path.cubicTo(*args[1], *args[2], *args[3])
            last = args[-1]
        else:
            raise ValueError("unsupported pattern path operator " + str(op))
    if row.get("closePath"):
        path.closeSubpath()
    return path


def _cell_paints(tile, qt, gui):
    a, b, c, d, e, f = tile["matrix"]
    box = gui.QPainterPath()
    x0, y0, x1, y1 = tile["view"]
    box.addRect(qt.QRectF(x0, y0, x1-x0, y1-y0))
    box = gui.QTransform(a, b, c, d, e, f).map(box)
    paints = []
    for row in tile["paints"]:
        window = box
        for scope in row["cell_scope"]:
            if scope["type"] == "clip":
                window = window.intersected(_path(scope, qt, gui))
            elif scope.get("opacity", 1) != 1 or scope.get("blendmode", "Normal") != "Normal":
                raise ValueError("pattern transparency group")
        path = _path(row, qt, gui)
        if "f" in row["type"]:
            if row.get("fill_opacity") != 1:
                raise ValueError("translucent pattern fill")
            paints.append((row["fill"], path.intersected(window)))
        if "s" in row["type"]:
            if (not math.isclose(a*a+b*b, c*c+d*d, rel_tol=1e-5) or
                    abs(a*c+b*d) > 1e-5 * (a*a+b*b)):
                raise ValueError("nonuniform pattern pen transform")
            stroker = gui.QPainterPathStroker()
            stroker.setWidth(row["width"])
            caps = row["lineCap"]
            if len(set(caps)) != 1 or row["width"] <= 0:
                raise ValueError("mixed or hairline pattern pen")
            stroker.setCapStyle((qt.Qt.FlatCap, qt.Qt.RoundCap, qt.Qt.SquareCap)[caps[0]])
            stroker.setJoinStyle((qt.Qt.MiterJoin, qt.Qt.RoundJoin, qt.Qt.BevelJoin)[int(row["lineJoin"])])
            paints.append((row["color"], stroker.createStroke(path).intersected(window)))
    # Remove ink concealed by later colors in this cell. Coplanar CAD faces
    # may otherwise fight for the same pixel after reopening the document.
    combined = []
    for color, ink in paints:
        if combined and combined[-1][0] == color:
            combined[-1] = (color, combined[-1][1].united(ink))
        else:
            combined.append((color, ink))
    visible, cover = [], gui.QPainterPath()
    for color, ink in reversed(combined):
        part = ink.subtracted(cover) if not cover.isEmpty() else ink
        if not part.isEmpty():
            visible.append((color, part))
        cover = cover.united(ink)
    return visible


def _indices(lo, hi, first, last, step):
    if step == 0:
        raise ValueError("zero tile step")
    left, right = sorted(((lo-last)/step, (hi-first)/step))
    return range(math.ceil(left), math.floor(right)+1)


def vector_regions(tile, page_bounds):
    """Yield color and clipped contour sets (one tile at a time), in PDF points."""
    if tile.get("error"):
        raise ValueError(tile["error"])
    qt, gui = _qt()
    clip = gui.QPainterPath()
    clip.addRect(qt.QRectF(page_bounds.x0, page_bounds.y0, page_bounds.width, page_bounds.height))
    for scope in tile["scope"]:
        if scope["type"] == "clip":
            clip = clip.intersected(_path(scope, qt, gui))
        elif scope.get("opacity", 1) != 1 or scope.get("blendmode", "Normal") != "Normal":
            raise ValueError("pattern transparency group")
    for other, scope in tile["covers"]:
        if any(r["type"] == "group" and
               (r.get("opacity", 1) != 1 or r.get("blendmode", "Normal") != "Normal") for r in scope):
            continue
        cover = _path(other, qt, gui)
        for row in scope:
            if row["type"] == "clip":
                cover = cover.intersected(_path(row, qt, gui))
        clip = clip.subtracted(cover)
    a, b, c, d, _, _ = tile["matrix"]
    u, v = tile["step"]
    area, view = tile["area"], tile["view"]
    cols = _indices(area[0], area[2], view[0], view[2], u)
    rows = _indices(area[1], area[3], view[1], view[3], v)
    if len(rows)*len(cols)*sum(len(p["items"]) for p in tile["paints"]) > 1500000:
        raise ValueError("pattern exceeds the editable geometry budget")
    cell = _cell_paints(tile, qt, gui)
    for y in rows:
        for x in cols:
            for color, ink in cell:
                placed = ink.translated(a*x*u+c*y*v, b*x*u+d*y*v)
                if not placed.boundingRect().intersects(clip.boundingRect()):
                    continue
                loops = placed.intersected(clip).toSubpathPolygons()
                rings = []
                for loop in loops:
                    pts = [(p.x(), p.y()) for p in loop]
                    if pts and pts[0] == pts[-1]:
                        pts.pop()
                    if len(set(pts)) >= 3:
                        rings.append(pts)
                if rings:
                    yield color, rings
