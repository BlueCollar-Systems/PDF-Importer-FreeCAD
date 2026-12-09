"""A source-sized display for the pen of an editable blended cubic outline."""
import json
import math
from pathlib import Path

try:
    from .PDFImagePaintOrder import PROPERTY, restore_display
    from .PDFMaskedImageShadeProof import selected_display_list
    from .PDFNonTextComposite import _discard_picture, _property, placement
except ImportError:
    from PDFImagePaintOrder import PROPERTY, restore_display
    from PDFMaskedImageShadeProof import selected_display_list
    from PDFNonTextComposite import _discard_picture, _property, placement


SAMPLES_PER_POINT = 32
MAX_PIXELS = 4_000_000


class IncompletePenRollback(RuntimeError):
    """A host object survived removal after failed appearance construction."""


def closed_curve(row):
    """Recognize one continuous closed cubic contour with a painted solid pen."""
    items = row.get("items") or ()
    return (row.get("type") == "fs" and not row.get("layer") and not row.get("oc")
            and row.get("color") is not None and row.get("fill") is not None
            and row.get("fill_opacity") == row.get("stroke_opacity") == 1
            and row.get("dashes") == "[] 0" and (row.get("width") or 0) > 0
            and bool(items) and all(item[0] == "c" for item in items)
            and items[0][1] == items[-1][-1]
            and all(a[-1] == b[1] for a, b in zip(items, items[1:], strict=False)))


def blended_outlines(page, rows):
    orders = {r["seqno"] for r in rows if closed_curve(r)}
    if not orders or page.rotation or page.parent.get_ocgs():
        return set()
    groups, result = {}, set()
    for row in page.get_drawings(extended=True):
        level = row["level"]
        groups = {k: v for k, v in groups.items() if k < level}
        if row["type"] == "group":
            groups[level] = row
        elif row.get("seqno") in orders and closed_curve(row):
            modes = [g["blendmode"] for g in groups.values() if g["blendmode"] != "Normal"]
            if modes == ["Multiply"] and all(g["opacity"] == 1 for g in groups.values()):
                result.add(row["seqno"])
    return result


def _edge_sample(after, before, alpha, index):
    # MuPDF returns premultiplied RGBA. Compare both replays over the same
    # white paper, then remove the unwritten fraction of the backdrop.
    a = after[index + 3]
    b = before[index + 3]
    return bytes(max(0, min(alpha, (255 + after[index+c] - a)
                            - ((255 + before[index+c] - b) * (255-alpha) + 127)//255))
                 for c in range(3))


def stroke_pixels(page, fitz, seq, log, budget):
    stroke = seq + 1
    if not (0 <= seq < len(log)-1 and log[seq][0] == "fill-path"
            and log[stroke][0] == "stroke-path"):
        raise ValueError("Cannot identify the fill and its immediately following stroke")
    rect = fitz.Rect(log[stroke][1]) & page.rect
    if rect.is_empty or not all(math.isfinite(n) for n in rect):
        raise ValueError("Stroke has no finite visible bounds")
    if any(rect.intersects(box) for _, box in log[stroke+1:]):
        raise ValueError("Later paint overlaps the outline")
    limit = min(MAX_PIXELS, budget)
    scale = SAMPLES_PER_POINT
    lattice = (rect * fitz.Matrix(scale, scale)).irect
    # Long contours can still carry a useful physical pen. Budget their
    # lattice before allocating, and decline rather than deliver a coarse pen.
    while lattice.width * lattice.height > limit and scale > 8:
        scale //= 2
        lattice = (rect * fitz.Matrix(scale, scale)).irect
    width, height = lattice.width, lattice.height
    if not 0 < width*height <= limit:
        raise ValueError("Stroke appearance exceeds its pixel budget")
    bounds = [n / scale for n in lattice]
    render = dict(matrix=fitz.Matrix(scale, scale), clip=fitz.Rect(bounds), alpha=True,
                  colorspace=fitz.csRGB)
    isolated = selected_display_list(page, fitz, {stroke}, log).get_pixmap(**render)
    without = selected_display_list(page, fitz, set(range(len(log))) - {stroke}, log).get_pixmap(**render)
    source = page.get_pixmap(**render)
    if any(p.irect != lattice or p.n != 4 for p in (source, without, isolated)):
        raise ValueError("Source renderer and isolated pen have different lattices")
    after = source.samples
    before, coverage = without.samples, isolated.samples[3::4]
    if not any(coverage):
        raise ValueError("Isolated source stroke contains no ink")
    rgba = bytearray(len(after))
    for pixel, alpha in enumerate(coverage):
        if alpha:
            i = pixel * 4
            if alpha == 255 and after[i+3] == 255:
                rgba[i:i+4] = after[i:i+4]
            else:
                rgba[i:i+3] = _edge_sample(after, before, alpha, i)
                rgba[i+3] = alpha
    return (fitz.Pixmap(fitz.csRGB, width, height, bytes(rgba), True),
            dict(coverage_bounds_pdf=bounds, width=width, height=height,
                 dpi=scale*72, source_paint_order=stroke))


def add_display(page, fitz, seq, log, source_objects, *, doc, mapper, asset_dir,
                save_pixmap, source_sha, offset, budget):
    if not source_objects:
        raise ValueError("Editable source contour was not delivered")
    pix, recipe = stroke_pixels(page, fitz, seq, log, budget)
    geometry = placement(recipe, mapper)
    path = Path(asset_dir) / f"pen_{source_sha}_p{page.number+1}_{seq}_{recipe['dpi']}.png"
    digest = save_pixmap(pix, path)
    from FreeCAD import Placement, Rotation, Vector
    canonical = source_objects[-1]
    groups = [g for g in canonical.InList if "Group" in g.PropertiesList and canonical in g.Group]
    if len(groups) > 1:
        raise ValueError("Ambiguous editable stroke group")
    parent = groups[0] if groups else doc
    obj = doc.addObject("Image::ImagePlane", "PDF_CurvePenDisplay")
    name = obj.Name
    try:
        obj.Label = f"Curve pen appearance (page {page.number+1})"
        obj.ImageFile = str(path)
        obj.XSize = geometry["width_mm"]
        obj.YSize = geometry["height_mm"]
        obj.Placement = Placement(Vector(*geometry["center_mm"]), Rotation())
        _property(obj, "App::PropertyFileIncluded", "PDFRasterFile", str(path))
        _property(obj, "App::PropertyBool", "PDFDisplayOnlyGeometry", True)
        _property(obj, "App::PropertyLinkList", "PDFSourceCurves", source_objects)
        data = dict(schema="bcs.freecad.image-order-display/1", page=page.number+1,
                    source_sha256=source_sha, source_paint_order=seq+1, source_proof=recipe,
                    display_offset_z_mm=offset, image_png_sha256=digest,
                    representation_unchanged="editable_curve_with_source_pen_display")
        _property(obj, "App::PropertyString", PROPERTY, json.dumps(data, sort_keys=True))
        if parent is not doc:
            parent.addObject(obj)
        if obj.ViewObject is not None:
            restore_display(obj)
        return dict(data, native_object=obj.Name)
    except Exception:
        _discard_picture(doc, parent, obj)
        if doc.getObject(name) is not None:
            raise IncompletePenRollback("Could not roll back partial stroke appearance") from None
        raise
