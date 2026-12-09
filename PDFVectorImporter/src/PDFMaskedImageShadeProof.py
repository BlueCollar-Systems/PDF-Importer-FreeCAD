"""Bounded MuPDF replay of source shading and its outline above a masked image."""
import math


_PAINT = {name: name.replace("_", "-") for name in (
    "fill_path", "stroke_path", "fill_text", "stroke_text", "ignore_text",
    "fill_image", "fill_shade", "fill_image_mask",
)}
_PAINT["fill_image_mask"] = "fill-imgmask"
_STATE = ("clip_path", "clip_stroke_path", "clip_image_mask", "pop_clip",
          "begin_group", "end_group", "render_flags", "set_default_colorspaces")
_UNSUPPORTED = ("clip_text", "clip_stroke_text", "begin_mask", "end_mask", "begin_tile", "end_tile")


def _filtered_device(api, target, selected):
    """Replay selected non-text paint with the page's real clipping and transforms."""
    def callback(name):
        def receive(self, context, *args):
            try:
                if name in _PAINT:
                    index = len(self.events)
                    self.events.append(_PAINT[name])
                    if index not in selected:
                        return
                elif name in _UNSUPPORTED:
                    self.unsupported = True
                    return 0 if name == "begin_tile" else None
                if name == "fill_text":
                    # The Python convenience wrapper takes a sequence of colour
                    # values. A native device callback already has the C pointer.
                    api._mupdf.ll_fz_fill_text(target.m_internal, *args)
                else:
                    getattr(api, "ll_fz_" + name)(target.m_internal, *args)
            except (AttributeError, TypeError, RuntimeError, ValueError):
                # Exceptions cannot safely escape a MuPDF device callback.
                self.unsupported = True
        return receive

    operations = (*_PAINT, *_STATE, *_UNSUPPORTED)
    device_type = type("SelectedImagePaint", (api.FzDevice2,),
                       {name: callback(name) for name in operations})
    device = device_type()
    device.events = []
    device.unsupported = False
    for name in operations:
        getattr(device, "use_virtual_" + name)()
    return device


def _contains(outer, inner):
    return all(math.isfinite(v) for v in (*outer, *inner)) and (
        outer[0] <= inner[0] < inner[2] <= outer[2]
        and outer[1] <= inner[1] < inner[3] <= outer[3])


def _same_bounds(left, right):
    return all(math.isclose(a, b, abs_tol=0.0001, rel_tol=0) for a, b in zip(left, right, strict=True))


def _owned_paint(log, inventory, image):
    bounds = image["bbox"]
    hits = [i for i, (kind, box) in enumerate(log)
            if kind == "fill-image" and _same_bounds(bounds, box)]
    if len(hits) != 1:
        return ()
    start, = hits
    if not any(kind in ("fill-text", "stroke-text", "fill-path", "stroke-path")
               and box[0] < bounds[2] and box[2] > bounds[0]
               and box[1] < bounds[3] and box[3] > bounds[1] for kind, box in log[:start]):
        return ()
    selected = [start]
    # MuPDF exposes a clipped shading as a synthetic inline image. Include its
    # source shading and outline only when the same footprint identifies one mark.
    marks = []
    for row in inventory:
        if row["xref"] == 0 and _contains(bounds, row["bbox"]) and row["width"] and row["height"]:
            x0, y0, x1, y1 = row["bbox"]
            # The shading image's device bounds round to whole pixels while its
            # separate source stroke can straddle the subpixel path boundary.
            dx, dy = 0.5 * (x1 - x0) / row["width"], 0.5 * (y1 - y0) / row["height"]
            marks.append((x0 - dx, y0 - dy, x1 + dx, y1 + dy))
    for index in range(start + 1, len(log) - 1):
        if log[index][0] == "fill-shade" and log[index + 1][0] == "stroke-path":
            matching = [box for box in marks if _contains(box, log[index + 1][1])]
            if len(matching) == 1:
                selected.extend((index, index + 1))
    return tuple(selected)


def _render(page, fitz, image, selected, log):
    x0, y0, x1, y1 = image["bbox"]
    width, height = image["width"], image["height"]
    sx, sy = width / (x1 - x0), height / (y1 - y0)
    api = fitz.mupdf
    matrix = api.FzMatrix(sx, 0, 0, sy, -x0 * sx, -y0 * sy)
    pixmap = fitz.Pixmap(fitz.csRGB, (0, 0, width, height), True)
    pixmap.clear_with()
    draw = api.fz_new_draw_device(matrix, pixmap.this)
    device = draw if selected is None else _filtered_device(api, draw, selected)
    try:
        api.fz_run_page(page.this, device, api.FzMatrix(), api.FzCookie())
    finally:
        api.fz_close_device(draw)
    if selected is not None and (device.unsupported or device.events != [kind for kind, _ in log]):
        return None
    return pixmap


def selected_display_list(page, fitz, selected, log):
    """Filter source events, then use the same colour pipeline as Page.get_pixmap."""
    api = fitz.mupdf
    bounds = api.FzRect(*page.rect)
    result = api.FzDisplayList(bounds)
    target = api.fz_new_list_device(result)
    device = _filtered_device(api, target, selected)
    try:
        api.fz_run_page(page.this, device, api.FzMatrix(), api.FzCookie())
    finally:
        api.fz_close_device(target)
    if device.unsupported or device.events != [kind for kind, _ in log]:
        raise ValueError("Source paint replay could not verify stroke ownership")
    return fitz.DisplayList(result)


def isolated_later_shading(page, fitz, image, inventory, lattice_bounds, width, height):
    """Replay the unique clipped inline shading and stroke associated with this stamp."""
    log = page.get_bboxlog()
    orders = _owned_paint(log, inventory, image)
    if len(orders) < 3:
        return None, ()
    grid = {"bbox": lattice_bounds, "width": width, "height": height}
    shading = _render(page, fitz, grid, orders[1:], log)
    combined = _render(page, fitz, grid, orders, log)
    if shading is None or combined is None:
        return None, ()
    final = _render(page, fitz, grid, None, log)
    # Compositing the shade over its source image accounts for partially
    # transparent antialiased boundaries. Compare through the same draw device
    # to avoid mixing its colour conversion with Page.get_pixmap's conversion.
    ink = shading.samples
    painted = memoryview(combined.samples).cast("I")
    visible = memoryview(final.samples).cast("I")
    opaque = combined.samples
    mask = bytes(ink[4*i+3] > 0 and opaque[4*i+3] == 255 and a == b
                 for i, (a, b) in enumerate(zip(painted, visible, strict=True)))
    return mask, orders[1:]
