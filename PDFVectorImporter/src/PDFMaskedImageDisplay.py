"""Source-registered display of a masked image painted over an earlier fill."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

try:
    from .PDFNonTextComposite import placement, display_top, _property, _discard_picture
    from .PDFImagePaintOrder import PROPERTY, restore_display
    from .PDFMaskedImageShadeProof import isolated_later_shading
except ImportError:
    from PDFNonTextComposite import placement, display_top, _property, _discard_picture
    from PDFImagePaintOrder import PROPERTY, restore_display
    from PDFMaskedImageShadeProof import isolated_later_shading


def visible_contribution(page, fitz, xref, bbox, dpi):
    """Return final pixels changed by this unique image, preserving later paint."""
    if xref <= 0 or page.rotation or tuple(page.rect)[:2] != (0., 0.):
        return None
    images = page.get_image_info(xrefs=True)
    owners = [row for row in images if row["xref"] == xref]
    if len(owners) != 1 or not owners[0].get("has-mask"):
        return None
    image = owners[0]
    if not 0 < image["width"] * image["height"] <= 4_000_000:
        return None
    rect = fitz.Rect(bbox)
    if tuple(rect) != tuple(image["bbox"]) or not rect.is_valid or rect.is_empty:
        return None
    # Share no effect with another masked image. A later effect could otherwise
    # receive two independent display owners.
    if any(row["xref"] != xref and row.get("has-mask") and rect.intersects(row["bbox"])
           for row in images):
        return None
    orders = [i for i, (kind, bounds) in enumerate(page.get_bboxlog())
              if kind == "fill-image" and tuple(bounds) == tuple(rect)]
    if len(orders) != 1:
        return None
    preceding = [r["seqno"] for r in page.get_drawings()
                 if r["seqno"] < orders[0] and r.get("fill") is not None
                 and r.get("fill_opacity") == 1. and rect.intersects(r["rect"])
                 and len(r["items"]) == 1 and r["items"][0][0] == "re"]
    if not preceding:
        return None
    zoom = dpi/72.
    if not math.isfinite(zoom) or zoom <= 0:
        return None
    matrix = fitz.Matrix(zoom, zoom)
    lattice = (rect * matrix).irect
    if not 0 < lattice.width * lattice.height <= 4_000_000:
        return None
    # A clone can renumber every xref. Reidentify by source pixel digest,
    # dimensions, mask and affine, and prove the clone renders identically.
    with fitz.open() as clone:
        clone.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        trial = clone[0]
        candidates = [r for r in trial.get_image_info(xrefs=True) if r["xref"] > 0
                      and all(r.get(k) == image.get(k)
                              for k in ("digest", "width", "height", "transform", "bbox", "has-mask"))]
        if len(candidates) != 1:
            return None
        original = page.get_pixmap(matrix=matrix, clip=rect, alpha=False)
        copy = trial.get_pixmap(matrix=matrix, clip=rect, alpha=False)
        if original.irect != lattice or copy.irect != lattice or original.samples != copy.samples:
            return None
        temporary_xref = candidates[0]["xref"]
        mask_kind, mask_ref = clone.xref_get_key(temporary_xref, "SMask")
        if mask_kind != "xref":
            return None
        flat = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, image["width"], image["height"]), False)
        probes = []
        for value in (0, 255):
            flat.clear_with(value)
            trial.replace_image(temporary_xref, pixmap=flat)
            clone.xref_set_key(temporary_xref, "SMask", mask_ref)
            probe = trial.get_pixmap(matrix=matrix, clip=rect, alpha=False)
            if probe.irect != lattice or probe.n != 3:
                return None
            probes.append(probe.samples)
        trial.delete_image(temporary_xref)
        without = trial.get_pixmap(matrix=matrix, clip=rect, alpha=False)
        if without.irect != lattice or original.n != 3 or without.n != 3:
            return None
        painted, omitted = original.samples, without.samples
    bounds = [v/zoom for v in lattice]
    shaded, shade_orders = isolated_later_shading(
        page, fitz, image, images, bounds, lattice.width, lattice.height)
    shade_pixels = 0
    rgba = bytearray(lattice.width*lattice.height*4)
    changed = 0
    for offset in range(0, len(painted), 3):
        rgb = painted[offset:offset+3]
        dst = offset//3*4
        shade_owned = shaded is not None and shaded[offset//3]
        if shade_owned:
            shade_pixels += 1
        if (shade_owned or rgb != omitted[offset:offset+3]
                or probes[0][offset:offset+3] != probes[1][offset:offset+3]):
            rgba[dst:dst+4] = rgb + b"\xff"
            changed += 1
    if not changed:
        return None
    pixmap = fitz.Pixmap(fitz.csRGB, lattice.width, lattice.height, bytes(rgba), True)
    return pixmap, dict(source_xref=xref, source_image_order=orders[0],
                        earlier_rectangle_orders=preceding, source_image_bbox_pdf=list(rect),
                        later_shading_orders=list(shade_orders), verified_shading_pixels=shade_pixels,
                        coverage_bounds_pdf=bounds, dpi=dpi, changed_pixels=changed,
                        width=lattice.width, height=lattice.height,
                        black_probe_sha256=hashlib.sha256(probes[0]).hexdigest(),
                        white_probe_sha256=hashlib.sha256(probes[1]).hexdigest(),
                        source_rgb_sha256=hashlib.sha256(painted).hexdigest(),
                        without_image_rgb_sha256=hashlib.sha256(omitted).hexdigest())


def add_display(page, fitz, candidate, *, doc, parent, objects, mapper, asset_dir,
                save_pixmap, source_sha256):
    base_name, xref, bounds, dpi = candidate
    base = doc.getObject(base_name)
    if base is None or base.TypeId != "Image::ImagePlane":
        raise ValueError("Masked-image display lacks its original native plane")
    result = visible_contribution(page, fitz, xref, bounds, dpi)
    if result is None:
        return None
    pixels, recipe = result
    geometry = placement(recipe, mapper)
    path = Path(asset_dir) / ("masked_%s_p%d_x%d_%ddpi.png" %
                              (source_sha256[:16], page.number+1, xref, dpi))
    sha = save_pixmap(pixels, path)
    offset = display_top(objects) + .1
    from FreeCAD import Placement, Rotation, Vector
    groups = [group for group in base.InList if "Group" in group.PropertiesList and base in group.Group]
    if len(groups) == 1:
        parent = groups[0]
    obj = doc.addObject("Image::ImagePlane", "PDF_MaskedImageDisplay")
    try:
        obj.Label = "Masked image display, page %d" % (page.number+1)
        obj.ImageFile = str(path)
        obj.XSize = geometry["width_mm"]
        obj.YSize = geometry["height_mm"]
        obj.Placement = Placement(Vector(*geometry["center_mm"]), Rotation())
        _property(obj, "App::PropertyFileIncluded", "PDFRasterFile", str(path))
        _property(obj, "App::PropertyBool", "PDFDisplayOnlyGeometry", True)
        _property(obj, "App::PropertyLink", "PDFSourceImage", base)
        data = dict(schema="bcs.freecad.image-order-display/1", source_sha256=source_sha256,
                    page=page.number+1, source_paint_order=recipe["source_image_order"],
                    display_offset_z_mm=offset, image_png_sha256=sha,
                    representation_unchanged="native_image_with_visible_contribution_display",
                    canonical_object=base_name, source_proof=recipe)
        _property(obj, "App::PropertyString", PROPERTY, json.dumps(data, sort_keys=True))
        if parent is not doc:
            parent.addObject(obj)
        if obj.ViewObject is not None:
            restore_display(obj)
        return dict(data, native_object=obj.Name)
    except Exception:
        _discard_picture(doc, parent, obj)
        raise
