# -*- coding: utf-8 -*-
# PDFImporterCore.py — FreeCAD PDF Vector Import Engine
# BlueCollar Systems — BUILT. NOT BOUGHT.
# License: MIT (PyMuPDF itself is AGPL-3 / commercial)
"""
Converts PDF vector paths, text, and embedded images into native FreeCAD
Part geometry (wires, faces, arcs) with full color/layer grouping.

Converts PDF drawings into editable FreeCAD geometry with text and image support.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
from contextlib import contextmanager
import os
import re
import shutil
import struct
import sys
import tempfile
import time
import traceback
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_mod_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _mod_root not in sys.path:
    sys.path.insert(0, _mod_root)
try:
    from PDFVectorImporter.runtime_paths import activate_bundled_runtime_if_available
except ModuleNotFoundError as exc:
    # FreeCAD and legacy host harnesses also import this file as the top-level
    # `PDFImporterCore` module with the add-on root (not its parent) on sys.path.
    # Preserve that supported entry point without masking a missing dependency
    # raised from inside runtime_paths itself.
    if exc.name not in {"PDFVectorImporter", "PDFVectorImporter.runtime_paths"}:
        raise
    from runtime_paths import activate_bundled_runtime_if_available

try:
    from PDFReadableSourceText import (
        decode_readable_property_text,
        encode_readable_property_text,
    )
except ImportError as exc:
    if exc.name not in {
        "PDFReadableSourceText",
        "PDFVectorImporter.PDFReadableSourceText",
        "PDFVectorImporter.src.PDFReadableSourceText",
    }:
        raise
    from .PDFReadableSourceText import (  # type: ignore
        decode_readable_property_text,
        encode_readable_property_text,
    )

activate_bundled_runtime_if_available(_mod_root)
from pdfcadcore.fitz_loader import import_fitz as _import_fitz
from pdfcadcore.primitive_extractor import _composite_alpha, _span_alpha
from pdfcadcore.import_bounds import sheet_xy as _sheet_xy
from pdfcadcore.drawing_clips import (
    clip_fill_issues,
    drawing_markups,
    get_clip_aware_drawings,
    summarize_clip_fill_issues,
)
from pdfcadcore import markup_annotations as _markups
from pdfcadcore.glyph_code_recovery import (
    copy_recovered_text,
    glyph_code_delivery_block,
    glyph_code_issues,
    glyph_code_warning_count,
    merge_glyph_code_records,
    page_delivers_glyph_codes,
    record_glyph_code_limitation,
    recover_glyph_codes_in_place,
    summarize_glyph_code_issues,
)

fitz = _import_fitz()

# FreeCAD modules — lazy import for IDE friendliness outside FreeCAD
try:
    import FreeCAD
    import Draft
    import Part
    from FreeCAD import Placement, Rotation, Vector
except ImportError:
    FreeCAD = Draft = Part = None
    Vector = Placement = Rotation = None

# Whether this FreeCAD can place pictures (Image::ImagePlane). Worked out on
# first use, never at import: FreeCAD 1.x has no ImageGui module, so the old
# "import ImageGui" test turned picture import off for options-less imports.
_IMAGE_IMPORT_AVAILABLE: Optional[bool] = None


def _image_import_available(doc=None) -> bool:
    """True when ``Image::ImagePlane`` objects can be created in this FreeCAD.

    Checks ``doc`` (or the active document, or a hidden temporary document
    that is closed again) for the type; older FreeCAD falls back to ImageGui.
    """
    global _IMAGE_IMPORT_AVAILABLE
    if _IMAGE_IMPORT_AVAILABLE is not None:
        return _IMAGE_IMPORT_AVAILABLE
    available = None
    if FreeCAD is not None:
        probe = doc if doc is not None else getattr(FreeCAD, "ActiveDocument", None)
        temp_name = None
        try:
            if probe is None and hasattr(FreeCAD, "newDocument"):
                probe = FreeCAD.newDocument("PDFImageProbe", "PDFImageProbe", True)
                temp_name = probe.Name
            if probe is not None and hasattr(probe, "supportedTypes"):
                if "Image::ImagePlane" in probe.supportedTypes():
                    available = True
                else:
                    try:
                        import Image  # noqa: F401  # registers the type on older FreeCAD
                    except ImportError:
                        pass
                    else:
                        if "Image::ImagePlane" in probe.supportedTypes():
                            available = True
        except (AttributeError, RuntimeError, TypeError, ValueError):
            available = None
        finally:
            if temp_name:
                try:
                    FreeCAD.closeDocument(temp_name)
                except (AttributeError, RuntimeError, NameError):
                    pass
    if available is None:
        try:
            import ImageGui  # noqa: F401
            available = True
        except ImportError:
            available = False
    if FreeCAD is not None:
        _IMAGE_IMPORT_AVAILABLE = available
    return available

# ──────────────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────────────
MM_PER_PT = 25.4 / 72.0       # 1 PDF point = 0.352778 mm
ZERO_TOL  = 1e-9              # near-zero length tolerance
CLOSE_TOL = 1e-6              # endpoint-coincidence tolerance

# Auto-mode heuristics for pages that contain mostly vectorized glyph fills.
# These PDFs often look "vector" to PyMuPDF but are effectively not useful as
# editable CAD geometry (thousands of tiny filled path groups).
AUTO_GLYPH_DRAWING_THRESHOLD = 1500
AUTO_GLYPH_FILL_RATIO = 0.75          # was 0.85 — loosened to catch more flood types
AUTO_GLYPH_TINY_RECT_RATIO = 0.45
AUTO_GLYPH_TEXT_BLOCK_THRESHOLD = 50  # was 200 — text-sparse maps still trigger
AUTO_GLYPH_WORD_THRESHOLD = 400       # was 800 — lower text requirement
AUTO_GLYPH_STROKE_SPARSE_RATIO = 0.05
AUTO_GLYPH_TINY_RECT_AREA_PT2 = 36.0

# Fill-art flood detection — catches map PDFs, illustrated layouts, decorative
# art where most drawing groups are filled shapes rather than engineering strokes.
# Unlike glyph-flood (text-as-vectors), these pages have organic filled areas
# (tree canopies, planting beds, terrain fills) with almost no stroked lines.
AUTO_FILL_DRAWING_THRESHOLD = 400  # minimum groups to trigger fill-art check
AUTO_FILL_HEAVY_RATIO = 0.60       # fill-only ratio — 60%+ fills signals art/map
AUTO_FILL_STROKE_MAX = 0.22        # stroke ratio ceiling — if too many strokes
#                                    it's a hybrid worth processing as vectors
#
# PyMuPDF 1.27+ can coalesce many path ops into fewer drawing groups. That means
# some decorative art pages now present as ~10-50 groups (not hundreds), but are
# still pure fill geometry with almost no useful CAD strokes.
AUTO_FILL_PURE_RATIO = 0.95
AUTO_FILL_PURE_STROKE_MAX = 0.02
AUTO_FILL_PURE_MIN_GROUPS = 12
AUTO_FILL_PURE_MIN_ITEMS = 24
AUTO_FILL_PURE_LARGE_RECT_RATIO = 0.03

# Above this per-page instance count, individual raster rendering, hashing, and
# ImagePlane creation is disproportionately expensive on older hardware.  Keep
# up to 64 independently editable placements; compact denser inventories into
# one exact transparent images-only plane.
DENSE_EMBEDDED_IMAGE_INSTANCE_THRESHOLD = 64
AUTO_FILL_COMPLEX_RATIO = 0.98
AUTO_FILL_COMPLEX_STROKE_MAX = 0.01
AUTO_FILL_COMPLEX_MIN_ITEMS = 3000


def _drawing_work_item_count(drawings) -> int:
    """Count path operations, not only PyMuPDF drawing containers."""
    total = 0
    for drawing in drawings or ():
        items = drawing.get("items", ()) if isinstance(drawing, dict) else ()
        try:
            total += len(items or ())
        except TypeError:
            total += sum(1 for _item in items or ())
    return total


def _is_heavy_vector_page(drawings, threshold: int) -> bool:
    """Detect pages that are heavy by groups or by contained path operations."""
    try:
        limit = int(threshold)
    except (TypeError, ValueError):
        return False
    if limit <= 0:
        return False
    drawing_groups = list(drawings or ())
    return (
        len(drawing_groups) > limit
        or _drawing_work_item_count(drawing_groups) > limit
    )


class ImportComplexityBudgetExceeded(RuntimeError):
    """Raised before host-object creation when a page exceeds an explicit budget."""


class ImportCancelled(RuntimeError):
    """Raised when the interactive caller cancels the active page."""


def _page_complexity_profile(drawings, image_count: int, raw_text_dict) -> Dict[str, int]:
    """Return transparent work units for an opt-in dense-page safety gate."""

    text_characters = 0
    inline_images = 0
    blocks = raw_text_dict.get("blocks", ()) if isinstance(raw_text_dict, dict) else ()
    for block in blocks or ():
        if not isinstance(block, dict):
            continue
        if block.get("type") == 1:
            inline_images += 1
            continue
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()) or ():
            if not isinstance(line, dict):
                continue
            for span in line.get("spans", ()) or ():
                if isinstance(span, dict):
                    text_characters += len(str(span.get("text") or ""))
    drawing_operations = _drawing_work_item_count(drawings)
    image_instances = max(int(image_count or 0), inline_images)
    return {
        "drawing_operations": drawing_operations,
        "text_characters": text_characters,
        "image_instances": image_instances,
        "total_units": drawing_operations + text_characters + image_instances,
    }


def _enforce_page_complexity_budget(
    page_number: int,
    profile: Dict[str, int],
    limit: int,
) -> None:
    """Fail closed only when the caller explicitly configured a positive limit."""

    try:
        budget = int(limit)
    except (TypeError, ValueError):
        budget = 0
    units = int((profile or {}).get("total_units", 0) or 0)
    if budget > 0 and units > budget:
        raise ImportComplexityBudgetExceeded(
            f"PDF page {int(page_number)} complexity is {units} units, above the "
            f"configured limit of {budget}; import that page separately or raise "
            "max_page_complexity_units explicitly"
        )


# ──────────────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────────────
def _msg(s: str):
    if FreeCAD:
        FreeCAD.Console.PrintMessage(s + "\n")

def _warn(s: str):
    if FreeCAD:
        FreeCAD.Console.PrintWarning(s + "\n")

def _err(s: str):
    if FreeCAD:
        FreeCAD.Console.PrintError(s + "\n")


# ──────────────────────────────────────────────────────────────────────
# Vector helpers  (FreeCAD.Vector.multiply is IN-PLACE — never use it
# for math expressions.  Use the * operator which returns a NEW vector.)
# ──────────────────────────────────────────────────────────────────────
def _v(x: float, y: float, z: float = 0.0) -> "Vector":
    return Vector(x, y, z)


def _len2d(a: "Vector", b: "Vector") -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def _disconnected_stroke_starts_new_subpath(current_pt, start_pt) -> bool:
    """A self-contained segment that misses the open subpath starts a new one.

    PyMuPDF can put several two-point lines in one path with no moveto between
    them. A page-sized X is that case. Part.Wire rejects the gap, and that
    exception used to fail the page and roll every earlier page back with it.
    """
    if current_pt is None or start_pt is None:
        return False
    return _len2d(current_pt, start_pt) > CLOSE_TOL


# 0.01 mm is the same gap pdfcadcore uses. When a disconnected segment starts
# a new subpath, a ring that has already returned to its own start is closed
# so a hole is not left as an open outline.
SUBPATH_BREAK_MM = 0.01


def _subpath_break(current_end, segment_start, subpath_origin):
    """Return ``(flush, closed)`` when ``segment_start`` opens a new subpath.

    ``closed`` is true when the subpath being flushed already returns to its
    own start, which is how PDF circle pairs are stored.
    """
    if current_end is None or segment_start is None:
        return False, False
    try:
        gap = _len2d(current_end, segment_start)
    except (AttributeError, TypeError, ValueError):
        return False, False
    if gap <= SUBPATH_BREAK_MM:
        return False, False
    closed = False
    if subpath_origin is not None:
        try:
            closed = _len2d(current_end, subpath_origin) <= SUBPATH_BREAK_MM
        except (AttributeError, TypeError, ValueError):
            closed = False
    return True, closed


def _fill_subpath_returns_to_start(fill_rgb, sub_edges, current_end, subpath_origin) -> bool:
    """A filled subpath whose last point is its first is closed for the fill.

    PDF's f, F, f*, B and B* operators fill every subpath as if it were
    closed (ISO 32000-1, 8.5.3.3); only S/s and the stroke half of B/b
    depend on an explicit closepath. Exporters often end a curve-only
    boundary exactly at its start without ``h``. That subpath needs no
    closing edge, so filling it changes nothing about its stroke: no edge is
    added, and a stroke-only path is never considered here. A filled subpath
    that does not return to its start is not closed here either, because a
    closing edge would then be drawn as part of its stroke.
    """
    if fill_rgb is None or not sub_edges or current_end is None or subpath_origin is None:
        return False
    try:
        return _len2d(current_end, subpath_origin) <= CLOSE_TOL
    except (AttributeError, TypeError, ValueError):
        return False


def _pts_closed(pts: List["Vector"], tol: float = CLOSE_TOL) -> bool:
    return len(pts) > 2 and _len2d(pts[0], pts[-1]) <= tol


# ──────────────────────────────────────────────────────────────────────
# PyMuPDF 1.24+ / 1.26 compatibility  (objects may be Point, tuple, etc.)
# ──────────────────────────────────────────────────────────────────────
def _is_point(obj) -> bool:
    return hasattr(obj, "x") and hasattr(obj, "y")


def _is_rect(obj) -> bool:
    return all(hasattr(obj, a) for a in ("x0", "y0", "x1", "y1"))


def _xy(obj) -> Tuple[float, float]:
    """Extract (x, y) from a fitz.Point, tuple, or list."""
    if _is_point(obj):
        return float(obj.x), float(obj.y)
    if isinstance(obj, (tuple, list)) and len(obj) >= 2:
        return float(obj[0]), float(obj[1])
    return float(obj), 0.0


def _rect_coords(obj) -> Tuple[float, float, float, float]:
    """Return (x0, y0, w, h) from a fitz.Rect or 4-element sequence."""
    if _is_rect(obj):
        x0, y0 = float(obj.x0), float(obj.y0)
        return x0, y0, float(obj.x1) - x0, float(obj.y1) - y0
    if isinstance(obj, (tuple, list)) and len(obj) >= 4:
        x0, y0, x1, y1 = float(obj[0]), float(obj[1]), float(obj[2]), float(obj[3])
        return x0, y0, x1 - x0, y1 - y0
    return 0.0, 0.0, 0.0, 0.0


def _rect_area(obj) -> Optional[float]:
    """Return absolute rectangle area in PDF point units² or None."""
    try:
        _x, _y, w, h = _rect_coords(obj)
        return abs(float(w) * float(h))
    except (TypeError, ValueError):
        return None


def _vector_group_stats(drawings: List[dict], page_area: Optional[float] = None) -> Dict[str, float]:
    """Profile coarse vector composition for auto-mode heuristics."""
    total = len(drawings)
    # Full scans on 10k+ group pages dominated auto-mode time on multi-page shop PDFs.
    sample_stride = 1
    if total > 8000:
        sample_stride = max(1, total // 4000)
    if total <= 0:
        return {
            "fill_only_ratio": 0.0,
            "stroke_ratio": 0.0,
            "tiny_rect_ratio": 0.0,
            "fill_only_count": 0.0,
            "stroke_count": 0.0,
            "tiny_rect_count": 0.0,
            "total_item_count": 0.0,
            "avg_items_per_group": 0.0,
            "max_rect_ratio": 0.0,
        }

    fill_only = 0
    stroke_count = 0
    tiny_rect_count = 0
    total_item_count = 0
    max_rect_ratio = 0.0

    for idx, grp in enumerate(drawings):
        if sample_stride > 1 and (idx % sample_stride) != 0:
            continue
        fill = grp.get("fill")
        stroke = grp.get("color") or grp.get("stroke")
        if fill is not None and stroke is None:
            fill_only += 1
        if stroke is not None:
            stroke_count += 1
        total_item_count += len(grp.get("items", []) or [])
        area = _rect_area(grp.get("rect"))
        if area is not None and area <= AUTO_GLYPH_TINY_RECT_AREA_PT2:
            tiny_rect_count += 1
        if area is not None and page_area and page_area > 0:
            ratio = area / page_area
            if ratio > max_rect_ratio:
                max_rect_ratio = ratio

    sampled = float(max(1, (total + sample_stride - 1) // sample_stride))
    denom = sampled
    return {
        "fill_only_ratio": fill_only / denom,
        "stroke_ratio": stroke_count / denom,
        "tiny_rect_ratio": tiny_rect_count / denom,
        "fill_only_count": float(fill_only),
        "stroke_count": float(stroke_count),
        "tiny_rect_count": float(tiny_rect_count),
        "total_item_count": float(total_item_count),
        "avg_items_per_group": (float(total_item_count) / denom),
        "max_rect_ratio": max_rect_ratio,
    }


def _looks_like_vector_glyph_flood(n_drawings: int,
                                   n_text_blocks: int,
                                   n_words: int,
                                   stats: Dict[str, float]) -> bool:
    """Heuristic for pages where text/vector art overwhelms usable CAD lines.

    Targets PDFs where text characters are stored as filled vector paths
    (each glyph = one filled path group), producing thousands of objects
    that are geometrically useless for CAD but look like line work to PyMuPDF.
    """
    if n_drawings < AUTO_GLYPH_DRAWING_THRESHOLD:
        return False
    text_dense = (n_text_blocks >= AUTO_GLYPH_TEXT_BLOCK_THRESHOLD
                  or n_words >= AUTO_GLYPH_WORD_THRESHOLD)
    if not text_dense:
        return False
    return (stats.get("fill_only_ratio", 0.0) >= AUTO_GLYPH_FILL_RATIO
            and stats.get("tiny_rect_ratio", 0.0) >= AUTO_GLYPH_TINY_RECT_RATIO)


def _looks_like_fill_art_flood(n_drawings: int,
                               stats: Dict[str, float]) -> bool:
    """Detect map / illustrated-art PDFs dominated by filled decorative shapes.

    These pages differ from glyph floods: they are not text-as-vectors but
    rather artistic fills — garden beds, terrain contours, tree canopies,
    landscape features — where each shape is a complex filled path.  Importing
    as vectors produces an unusable tangle of faces; raster is far better.

    Signature: high fill-only ratio, very low stroke ratio, many groups.
    This check is intentionally independent of text density so it fires even
    on map pages with few text labels (e.g. a garden plan with only plant names).
    """
    fill_ratio = stats.get("fill_only_ratio", 0.0)
    stroke_ratio = stats.get("stroke_ratio", 0.0)
    total_items = stats.get("total_item_count", 0.0)
    max_rect_ratio = stats.get("max_rect_ratio", 0.0)

    # Average items per drawing — glyph/fill-art floods have 1-3 items each,
    # while real drawings (garden plans, floor plans) have many more.
    avg_items = total_items / float(max(n_drawings, 1))

    # Newer PDF producers may coalesce decorative map art into path groups
    # containing many operations. Extreme fill-only composition remains a
    # closed map/art signal even when the old low-items-per-group guard does
    # not apply.
    complex_pure_fill = (
        fill_ratio >= AUTO_FILL_COMPLEX_RATIO
        and stroke_ratio <= AUTO_FILL_COMPLEX_STROKE_MAX
        and total_items >= AUTO_FILL_COMPLEX_MIN_ITEMS
    )
    if complex_pure_fill:
        return True

    # New fast path for coalesced pure-fill PDFs (common with newer PyMuPDF):
    # if the page is almost entirely fill-only and has virtually no stroke
    # signals, treat it as decorative/map art even at low drawing-group counts.
    # Guard: only trigger when avg items per drawing is low (glyph-like).
    pure_fill = (fill_ratio >= AUTO_FILL_PURE_RATIO
                 and stroke_ratio <= AUTO_FILL_PURE_STROKE_MAX
                 and avg_items <= 5.0)
    if pure_fill and n_drawings >= AUTO_FILL_PURE_MIN_GROUPS:
        if total_items >= AUTO_FILL_PURE_MIN_ITEMS:
            return True
        if max_rect_ratio >= AUTO_FILL_PURE_LARGE_RECT_RATIO:
            return True

    # Legacy high-count fallback (kept for older parser behavior).
    if n_drawings < AUTO_FILL_DRAWING_THRESHOLD:
        return False
    return (fill_ratio >= AUTO_FILL_HEAVY_RATIO
            and stroke_ratio <= AUTO_FILL_STROKE_MAX
            and avg_items <= 5.0)


def _as_float(v) -> Optional[float]:
    """Coerce a value to float (handles fitz.Point, scalar, tuple)."""
    try:
        if hasattr(v, "x") and not isinstance(v, (int, float)):
            return float(v.x)
        return float(v)
    except (TypeError, ValueError, AttributeError):
        if isinstance(v, (tuple, list)) and v:
            try:
                return float(v[0])
            except (TypeError, ValueError):
                pass
    return None


def _as_float_list(seq) -> List[float]:
    out = []
    for x in (seq or []):
        fx = _as_float(x)
        if fx is not None:
            out.append(fx)
    return out


def _parse_dashes(val) -> Tuple[List[float], float]:
    """Parse a dash pattern from PyMuPDF which may be:
    - A string like '[ 6 6 ] 0'  (bracket-delimited, with trailing phase)
    - A list of floats [6.0, 6.0]
    - None or empty
    Returns a (dash_array, phase) tuple.  Empty list means solid."""
    if val is None:
        return [], 0.0
    if isinstance(val, str):
        # Extract numbers from between brackets: "[ 6 6 ] 0" -> [6.0, 6.0]
        bracket_match = re.search(r'\[([^\]]*)\]', val)
        if bracket_match:
            inner = bracket_match.group(1).strip()
            if not inner:
                return [], 0.0  # empty brackets = solid
            nums = []
            for part in inner.split():
                try:
                    nums.append(float(part))
                except ValueError:
                    pass
            # Extract phase after closing bracket
            phase = 0.0
            after = val[bracket_match.end():].strip()
            if after:
                try:
                    phase = float(after)
                except ValueError:
                    pass
            return nums, phase
        # No brackets -- try splitting as space-separated numbers
        nums = []
        for part in val.split():
            try:
                nums.append(float(part))
            except ValueError:
                pass
        return nums, 0.0
    # Handle nested tuple/list: ([dash_array], phase) from newer PyMuPDF
    if isinstance(val, (tuple, list)) and len(val) >= 1:
        if isinstance(val[0], (tuple, list)):
            phase = 0.0
            if len(val) >= 2:
                try:
                    phase = float(val[1])
                except (TypeError, ValueError):
                    pass
            return _as_float_list(val[0]), phase
    # Already a flat list/tuple
    return _as_float_list(val), 0.0


# ──────────────────────────────────────────────────────────────────────
# Color normalization
# ──────────────────────────────────────────────────────────────────────
def _clamp01(v) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def _norm_color(col) -> Tuple[float, float, float]:
    """Normalize any PyMuPDF color representation to (r, g, b) in [0..1]."""
    if col is None:
        return (0.0, 0.0, 0.0)
    try:
        if isinstance(col, int) and not isinstance(col, bool):
            if col < 0:
                return (0.0, 0.0, 0.0)
            packed = int(col) & 0xFFFFFF
            return (
                ((packed >> 16) & 0xFF) / 255.0,
                ((packed >> 8) & 0xFF) / 255.0,
                (packed & 0xFF) / 255.0,
            )
        if isinstance(col, float):
            g = _clamp01(col)
            return (g, g, g)
        vals = []
        for c in col:
            f = _as_float(c)
            vals.append(_clamp01(f) if f is not None else 0.0)
        if len(vals) == 0:
            return (0.0, 0.0, 0.0)
        if len(vals) == 1:
            return (vals[0], vals[0], vals[0])
        if len(vals) >= 4:
            # PyMuPDF can return CMYK tuples for some PDFs. Convert CMYK -> RGB
            # instead of incorrectly truncating to the first 3 channels.
            c, m, y, k = vals[0], vals[1], vals[2], vals[3]
            r = (1.0 - c) * (1.0 - k)
            g = (1.0 - m) * (1.0 - k)
            b = (1.0 - y) * (1.0 - k)
            return (_clamp01(r), _clamp01(g), _clamp01(b))
        while len(vals) < 3:
            vals.append(vals[-1])
        return (vals[0], vals[1], vals[2])
    except (TypeError, ValueError, AttributeError):
        return (0.0, 0.0, 0.0)


def _optional_color(col) -> Optional[Tuple[float, float, float]]:
    """Return normalized RGB only when the source PDF actually supplied a color."""
    if col is None:
        return None
    return _norm_color(col)


# ──────────────────────────────────────────────────────────────────────
# Options
# ──────────────────────────────────────────────────────────────────────
@dataclass
class ImportOptions:
    pages: Optional[List[int]] = None       # 1-based page numbers; None → [1]
    scale_to_mm: bool = True                # convert PDF points → mm
    user_scale: float = 1.0                 # additional multiplier
    flip_y: bool = True                     # PDF Y-down → CAD Y-up
    join_tol: float = 0.1                   # mm — snap endpoints
    min_seg_len: float = 0.0                # skip degenerate micro-edges
    curve_step_mm: float = 0.5              # Bezier linearization chord
    make_faces: bool = True                 # close filled paths → Part::Face
    import_text: bool = True
    text_mode: str = "3d_text"            # "text" | "labels" | "3d_text" | "glyphs" | "geometry" | "raster" | "none"
    # Retained for configuration compatibility. Exact per-span placement is
    # mandatory for requested Labels and cannot be disabled by this value.
    strict_text_fidelity: bool = True
    group_by_color: bool = True
    assign_linewidth: bool = True
    map_dashes: bool = True
    verbose: bool = True
    create_top_group: bool = True
    hatch_to_faces: bool = True
    hatch_mode: str = "import"              # "import" | "skip" | "group"
    ignore_images: bool = False
    raster_fallback: bool = True             # render page as image if no vectors
    raster_dpi: int = 300                    # DPI for raster fallback rendering (BCS-ARCH-001)
    raster_dpi_user_set: bool = False        # True when user explicitly chose the DPI
    # Import mode: "auto" | "vector" | "raster" | "hybrid"  (BCS-ARCH-001)
    #   auto    — detect scanned/image-heavy and vector-glyph-flood pages
    #   vectors — vector geometry only (original behavior)
    #   raster  — render full page as image, skip vectors
    #   hybrid  — raster background + vector geometry on top
    import_mode: str = "auto"
    # Optional 3D model generation.  "auto" only runs when text evidence
    # indicates an honest third dimension; "extrude" forces closed-shape
    # extrusion with page-background guards.
    model3d_mode: str = "off"              # "off" | "auto" | "extrude"
    model3d_depth_mm: float = 3.175        # default 1/8 in plate thickness
    max_bezier_segments: int = 128
    # Arc reconstruction
    detect_arcs: bool = True
    arc_fit_tol_mm: float = 0.08
    min_arc_angle_deg: float = 5.0
    arc_sampling_pts: int = 7
    # Layering
    layer_mode: str = "auto"                # "auto" | "ocg" | "color" | "none"
    # Object-count management (prevents Windows GDI handle exhaustion)
    compound_batch_size: int = 200          # batch N shapes into one Part::Compound
    #   0 = no batching (original behavior, risky on large PDFs)
    # Heavy-page safe mode — auto-engaged when drawing groups exceed threshold
    heavy_page_threshold: int = 3000        # above this: larger batches, throttled
    #   progress updates, deferred arc fitting on polyline runs
    #   0 = never auto-engage heavy mode
    # Optional fail-closed preflight limit. Units are reported transparently as
    # drawing operations + text characters + image instances. Zero preserves
    # the normal interactive importer behavior.
    max_page_complexity_units: int = 0
    # Multi-page page placement:
    #   spread  - 20% page gap (default)
    #   compact - configurable smaller gap
    #   touch   - edge-to-edge
    #   overlay - same origin
    page_arrangement: str = "spread"
    page_gap_ratio: float = 0.20
    # Populated when import_mode == "auto" (BCS-ARCH-001 Rule 9).
    auto_resolved_mode: Optional[str] = None
    auto_reason: Optional[str] = None
    raster_page_count: int = 0
    raster_fallback_reasons: List[str] = field(default_factory=list)
    # Per-image ImagePlanes placed this run (hybrid dedupe report honesty).
    image_plane_count: int = 0
    import_report_path: Optional[str] = None
    # ShapeString telemetry. A renderer failure is reported as a failed attempt;
    # it does not authorize changing the requested representation.
    shapestring_skips: Dict[str, int] = field(default_factory=dict)
    # Representation substitutions are permitted only after item-specific
    # impossibility is proven. Every authorized fallback carries stable source
    # ids plus the proof used to authorize it.
    text_mode_fallbacks: List[Dict[str, Any]] = field(default_factory=list)
    # DELIVERED entity counts by bucket (native_3d_text, native_label, ...)
    # so actual_text_entity_types reflects what was created, not what was
    # requested (TEXTMODE-1 report honesty).
    text_delivered_counts: Dict[str, int] = field(default_factory=dict)
    # Per-item requested-representation attempt ledger.  Entries carry stable
    # source ids plus exact created/removed host object ids and cleanup state.
    text_delivery_attempts: List[Dict[str, Any]] = field(default_factory=list)
    # PyMuPDF extracts in unrotated crop-box coordinates.  The active page's
    # rotation matrix maps those coordinates to the displayed page exactly once.
    _page_rotation_matrix: Optional[Tuple[float, float, float, float, float, float]] = None
    # Scale detection telemetry for import_report cross-check (Round 5).
    resolved_scale: Optional[Dict[str, Any]] = None
    scale_hints: Dict[str, Any] = field(default_factory=dict)
    phase_timings_ms: Dict[str, float] = field(default_factory=dict)
    # Runtime-only transport controls. They are deliberately excluded from the
    # persistent session's model-content identity.
    progress_callback: Optional[Callable[[Dict[str, Any]], object]] = field(
        default=None, repr=False, compare=False
    )
    resume_session_name: Optional[str] = None
    import_status: str = "not_started"
    work_plan: Optional[Dict[str, Any]] = None


def _emit_progress(
    opts: ImportOptions,
    *,
    page_number: int,
    stage: str,
    label: str,
    page_percent: int,
    completed_units: int,
    total_units: int,
) -> Dict[str, Any]:
    """Publish one UI-neutral progress event and raise on explicit cancellation."""
    event = {
        "schema": "bcs.freecad_import_progress/1.0",
        "page_number": int(page_number),
        "page_index": int(getattr(opts, "_active_page_index", 0) or 0),
        "total_pages": int(getattr(opts, "_active_page_total", 0) or 0),
        "stage": str(stage),
        "label": str(label),
        "page_percent": max(0, min(100, int(page_percent))),
        "completed_units": max(0, int(completed_units)),
        "total_units": max(0, int(total_units)),
    }
    callback = getattr(opts, "progress_callback", None)
    if callback is not None and callback(event) is False:
        raise ImportCancelled("PDF import cancelled by user")
    return event


def _default_import_report_path(pdf_path: str) -> str:
    """Give each import a private report directory shared by its sidecars.

    The old TEMP/<pdf-name> path could be overwritten by another CAD host
    importing the same drawing before this import's acceptance reader ran.
    mkdtemp reserves the directory atomically, including between processes.
    Explicit operator report paths continue to be selected by the caller.
    """
    base = os.path.splitext(os.path.basename(pdf_path))[0]
    directory = tempfile.mkdtemp(prefix="bcs-freecad-import-")
    return os.path.join(directory, f"{base}_import_report.json")


IMPORT_REPORT_FOLDER_NAME = "PDF Import Reports"
IMPORT_REPORT_KEEP = 50


def _publish_report_copy(path: str, pdf_path: str = "") -> str:
    """Copy one import report to a fixed folder a person can find again.

    The private mkdtemp original stays where it is (hosts cannot collide);
    the copy goes to <FreeCAD user data>/PDF Import Reports/
    <pdf>_<yyyymmdd-hhmmss>_import_report.json and only the newest
    IMPORT_REPORT_KEEP reports are kept. Returns the copy's path, or "" when
    there is no user data folder or the copy failed (only a warning).
    """
    try:
        user_dir = FreeCAD.getUserAppDataDir() if FreeCAD else ""
    except Exception:
        user_dir = ""
    if not user_dir or not path or not os.path.isfile(path):
        return ""
    try:
        folder = os.path.join(str(user_dir), IMPORT_REPORT_FOLDER_NAME)
        os.makedirs(folder, exist_ok=True)
        base = os.path.splitext(os.path.basename(pdf_path or path))[0] or "pdf"
        base = re.sub(r"[^A-Za-z0-9._ -]+", "_", base).strip(" .")[:80] or "pdf"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = os.path.join(folder, "%s_%s_import_report.json" % (base, stamp))
        suffix = 1
        while os.path.exists(target):
            suffix += 1
            target = os.path.join(folder, "%s_%s-%d_import_report.json" % (base, stamp, suffix))
        shutil.copyfile(path, target)
        reports = sorted(
            (entry for entry in os.scandir(folder)
             if entry.is_file() and entry.name.endswith("_import_report.json")),
            key=lambda entry: entry.stat().st_mtime,
            reverse=True,
        )
        for stale in reports[IMPORT_REPORT_KEEP:]:
            try:
                os.remove(stale.path)
            except OSError:
                pass
        return target
    except (OSError, TypeError, ValueError) as exc:
        _warn("Import report copy to %s was not made: %s" % (IMPORT_REPORT_FOLDER_NAME, exc))
        return ""


def _remember_import_report(opts: "ImportOptions", path: str, pdf_path: str) -> str:
    """Publish the report copy and remember the path a person should open."""
    published = _publish_report_copy(path, pdf_path)
    shown = published or str(path or "")
    try:
        opts._last_import_report_path = shown
    except AttributeError:
        pass
    return shown


def _attach_failure_location(failure: BaseException, report_path: str, page) -> None:
    """Let the UI name the page and the report without parsing messages."""
    try:
        failure.bcs_report_path = str(report_path or "")
        failure.bcs_failed_page = page
    except AttributeError:
        pass


def _pdf_file_sha256(pdf_path: str) -> str:
    digest = hashlib.sha256()
    with open(pdf_path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _report_fallback_state(opts: ImportOptions):
    # Raster is a first-class requested representation.  Selecting it explicitly
    # is not evidence that the importer failed to deliver another representation.
    if opts.import_mode == "raster":
        return False, None
    fallback_used = (
        opts.raster_page_count > 0
        or opts.auto_resolved_mode == "raster"
    )
    if opts.raster_page_count > 0:
        pages = opts.raster_page_count
        reasons = []
        for reason in getattr(opts, "raster_fallback_reasons", []) or []:
            reason = str(reason).strip()
            if reason and reason not in reasons:
                reasons.append(reason)
        if len(reasons) == 1:
            fallback_reason = reasons[0]
        elif len(reasons) > 1:
            label = f"raster_fallback_{pages}_page{'s' if pages != 1 else ''}"
            fallback_reason = f"{label}: {'; '.join(reasons[:4])}"
            if len(reasons) > 4:
                fallback_reason += f"; +{len(reasons) - 4} more"
        else:
            fallback_reason = f"raster_fallback_{pages}_page{'s' if pages != 1 else ''}"
    elif opts.auto_resolved_mode == "raster":
        fallback_reason = opts.auto_reason
    else:
        fallback_reason = None
    return fallback_used, fallback_reason


def _record_raster_page(opts: ImportOptions, reason: Optional[str] = None) -> None:
    opts.raster_page_count += 1
    reason = str(reason or "").strip()
    if reason:
        opts.raster_fallback_reasons.append(reason)


# Warning-level clipped-fill records kept in the import report. Info-level ones
# (resolved exactly, or never visible) run to thousands per sheet: counted only.
CLIP_FILL_REPORT_ISSUE_LIMIT = 200


def _new_clip_fill_delivery() -> Dict[str, Any]:
    return {
        "resolved_exactly": 0,
        "dropped_invisible": 0,
        "approximated": 0,
        "dropped": 0,
        "by_action": {},
        "pages_with_warnings": [],
        "issues": [],
        "issues_truncated": False,
    }


def _finite_json(value):
    """A record value as the report writer accepts it: NaN and infinity become None."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (list, tuple)):
        return [_finite_json(item) for item in value]
    return value


def _record_clip_fill_issues(opts: ImportOptions, page_num: int, issues, step: int = 1) -> None:
    """Add one page's clipped-fill issues to this run's delivery record.

    The record lives in ``_report_extra`` so it accumulates over pages and is
    removed with a cancelled or rolled-back page like every other page result.
    Host build drops are added on top of what the core resolver recorded;
    ``step=-1`` first takes back the core's record of that same fill, so a fill
    this host dropped is not also counted as resolved or approximated.
    """
    issues = list(issues or ())
    if not issues:
        return
    report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(report_extra, dict):
        report_extra = opts._report_extra = {}
    block = report_extra.setdefault("clip_fill_delivery", _new_clip_fill_delivery())
    page = int(page_num)
    for issue in issues:
        action = str(issue.get("action") or "unknown")
        block["by_action"][action] = int(block["by_action"].get(action, 0)) + step
        if block["by_action"][action] <= 0:
            del block["by_action"][action]
        dropped = bool(issue.get("dropped"))
        if issue.get("severity") != "warning":
            block["dropped_invisible" if dropped else "resolved_exactly"] += step
            continue
        block["dropped" if dropped else "approximated"] += step
        if step < 0:
            block["issues"] = [
                listed for listed in block["issues"]
                if (listed.get("page"), listed.get("seqno"), listed.get("stage"))
                != (page, issue.get("seqno"), None)
            ]
            continue
        if page not in block["pages_with_warnings"]:
            block["pages_with_warnings"].append(page)
        if len(block["issues"]) < CLIP_FILL_REPORT_ISSUE_LIMIT:
            # One NaN here would make the report writer refuse the whole report.
            block["issues"].append(
                {key: _finite_json(value) for key, value in dict(issue, page=page).items()})
        else:
            block["issues_truncated"] = True


def _record_page_markups(opts: ImportOptions, page, page_num: int, *, grouped: bool,
                         drawing_match, drawing_items: int, text_items: int,
                         drawings_in_page_raster: bool) -> None:
    """Count one page's PDF markups in the report's ``pdf_markups`` block.

    A page without markup annotations adds nothing, so a PDF without markups
    gets no block at all. The block lives in ``_report_extra`` so a cancelled
    or rolled-back page takes its counts with it.
    """
    try:
        markups = _markups.page_annotations(page)[0]
    except Exception as exc:  # noqa: BLE001 - counting must never cost the page
        _warn(f"Page {page_num}: PDF markups could not be counted: {exc}")
        return
    if not markups:
        return
    text_match = (getattr(opts, "_markup_text", None) or {}).get("match")
    pictures = getattr(opts, "_markup_pictures", None) or {}
    measured = [m for m in (drawing_match, text_match) if m is not None
                and m.status != _markups.STATUS_NONE]
    statuses = {m.status for m in measured}
    if not measured:
        # Nothing on this page was extracted as vectors or text (raster page).
        status = "in_page_raster" if drawings_in_page_raster else "not_measured"
    else:
        status = next((s for s in (_markups.STATUS_UNAVAILABLE, _markups.STATUS_PARTIAL)
                       if s in statuses), _markups.STATUS_PROVEN)
    unproven = sum(int(m.unproven) for m in measured)
    reasons = sorted({str(m.reason)[:300] for m in measured if m.reason})
    by_subtype = _markups.MarkupMatch(annotations=tuple(markups)).by_subtype
    record = {
        "page": int(page_num),
        "annotations": len(markups),
        "by_subtype": by_subtype,
        "drawing_items": int(drawing_items),
        "text_items": int(text_items),
        "pictures": int(pictures.get("placed", 0) if grouped else pictures.get("found", 0)),
        "unproven_items": unproven,
        "status": status,
    }
    if drawings_in_page_raster:
        record["drawings_in_page_raster"] = True
    if reasons:
        record["reasons"] = reasons
    report_extra = dict(getattr(opts, "_report_extra", None) or {})
    block = dict(report_extra.get("pdf_markups") or {
        "layer": _markups.MARKUP_LAYER, "grouped": bool(grouped), "annotations": 0,
        "by_subtype": {}, "drawing_items": 0, "text_items": 0, "pictures": 0,
        "unproven_items": 0, "pages": []})
    for key in ("annotations", "drawing_items", "text_items", "pictures", "unproven_items"):
        block[key] = int(block.get(key, 0)) + record[key]
    totals = dict(block.get("by_subtype") or {})
    for subtype, count in by_subtype.items():
        totals[subtype] = int(totals.get(subtype, 0)) + count
    block["by_subtype"] = dict(sorted(totals.items()))
    block["pages"] = list(block.get("pages") or []) + [record]
    report_extra["pdf_markups"] = block
    opts._report_extra = report_extra
    where = (f"layer {_markups.MARKUP_LAYER}" if grouped
             else "the page groups (Grouping: Page only)")
    _msg(f"Page {page_num}: {len(markups)} PDF markup(s): {drawing_items} drawing item(s), "
         f"{text_items} text item(s), {record['pictures']} picture(s) on {where}"
         + (" (their drawing is inside the page picture)" if drawings_in_page_raster else ""))
    if status in (_markups.STATUS_PARTIAL, _markups.STATUS_UNAVAILABLE):
        what = (f"{unproven} PDF markup item(s) could not be told apart from the drawing"
                if status == _markups.STATUS_PARTIAL
                else "some PDF markups could not be measured")
        _warn(f"Page {page_num}: {what} and stay with it"
              + (f" ({reasons[0]})" if reasons else ""))


def _record_optional_analysis_declined(
        opts: ImportOptions, page_num: int, analysis: str, declined) -> None:
    """Note an optional source proof that declined its input on one page.

    These proofs only refine display order. Declining one delivers every item
    of the page exactly as an import without that proof would, so it is a
    note, not a degraded item. It lives in ``_report_extra`` so a rolled-back
    or cancelled page takes its note with it.
    """
    declined = list(declined or ())
    if not declined:
        return
    report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(report_extra, dict):
        report_extra = opts._report_extra = {}
    block = report_extra.setdefault("optional_analysis_declined", [])
    for reason in declined:
        entry = {"page": int(page_num), "analysis": str(analysis)}
        entry.update({str(key): str(value) for key, value in dict(reason).items()})
        entry["delivery"] = "every page item imported; this display-order refinement not applied"
        block.append(entry)
        _warn(
            f"Page {page_num}: optional {analysis.replace('_', ' ')} check skipped "
            f"({entry.get('reason', 'declined')}); every item on the page is still imported."
        )


def _optional_analysis_note(extra: Dict[str, Any]) -> str:
    """One summary sentence for declined optional proofs; '' when none."""
    block = extra.get("optional_analysis_declined") or []
    pages = sorted({int(entry.get("page")) for entry in block
                    if isinstance(entry, dict) and entry.get("page") is not None})
    if not pages:
        return ""
    return (
        "Optional paint-order checks were skipped on page(s) %s because the PDF "
        "renderer's page SVG was unreadable; every item was still imported "
        "(see optional_analysis_declined)" % ", ".join(str(page) for page in pages)
    )


def _host_clip_fill_issue(path_group, error: BaseException, superseded=()) -> Dict[str, Any]:
    """Issue record for a compound clip fill this host could not build.

    It is built inside the per-fill ``except``: nothing here may raise, or the
    failure that was just contained becomes document-fatal again.
    """
    try:
        paint_rect = [float(v) for v in path_group.get("rect")]
    except Exception:
        paint_rect = []
    if not all(math.isfinite(v) for v in paint_rect):
        paint_rect = []
    try:
        fill = [float(v) for v in path_group.get("fill")]
    except Exception:
        fill = None
    try:
        fill_opacity = float(path_group.get("fill_opacity", 1.0))
    except Exception:
        fill_opacity = 1.0
    try:
        detail = "%s: %s" % (type(error).__name__, error)
    except Exception:
        detail = type(error).__name__
    issue = {
        "seqno": path_group.get("seqno"),
        "reason": "host-build-error",
        "action": "dropped-unsupported",
        "exact": False,
        "severity": "warning",
        "dropped": True,
        "detail": detail,
        "paint_rect": paint_rect,
        "fill": fill,
        "fill_opacity": fill_opacity,
        "stage": "host-build",
    }
    for core_issue in superseded:
        # How the core had delivered the fill this host then could not build.
        issue["core_action"] = core_issue.get("action")
    return issue


def _clip_fill_warning_line(opts: ImportOptions) -> str:
    """One operator sentence per import; '' when no visible fill was affected."""
    block = (getattr(opts, "_report_extra", None) or {}).get("clip_fill_delivery") or {}
    summary = summarize_clip_fill_issues(block.get("issues"))
    if not summary:
        return ""
    pages = ", ".join(str(page) for page in sorted(block.get("pages_with_warnings") or []))
    line = f"PDF import: {summary} on page(s) {pages}."
    if block.get("issues_truncated"):
        total = int(block.get("dropped", 0)) + int(block.get("approximated", 0))
        line += (
            f" {total} fills are affected in all; the import report lists the "
            f"first {CLIP_FILL_REPORT_ISSUE_LIMIT}."
        )
    return line + " See clip_fill_delivery in the import report."


def _recover_page_glyph_codes(page, tdict, opts) -> None:
    """Recover raw glyph codes in one text dictionary and keep the record.

    The dictionary must be a RAWDICT: the shared module binds a delivered
    character to the glyph that drew it by that character's own origin, and
    never infers a glyph id from the character itself.
    """
    recover_glyph_codes_in_place(page, tdict)
    _keep_glyph_code_records(page, opts)


def _keep_glyph_code_records(page, opts) -> None:
    if opts is None:
        return
    records = getattr(opts, "_glyph_code_records", None)
    if not isinstance(records, dict):
        records = opts._glyph_code_records = {}
    # One span is one row, whichever dictionary of this page examined it.
    merge_glyph_code_records(records, glyph_code_issues(page))


def _recovered_raw_text_dict(page, opts):
    """This page's per-character dictionary, recovered once and shared.

    ``_raster_source_coverage_bbox`` compares this host's item text against
    this same dictionary character for character, so both sides must be the
    same recovery of the same dictionary - not two recoveries that could
    disagree.
    """
    from pdfcadcore.primitive_extractor import _raw_text_with_source_quads

    key = (id(getattr(page, "parent", None)), int(getattr(page, "number", 0) or 0))
    cache = getattr(opts, "_glyph_raw_text_cache", None) if opts is not None else None
    if isinstance(cache, dict) and cache.get("key") == key:
        return cache["raw"]
    raw = _raw_text_with_source_quads(page)
    _recover_page_glyph_codes(page, raw, opts)
    if opts is not None:
        opts._glyph_raw_text_cache = {"key": key, "raw": raw}
    return raw


def _page_text_dict(page, opts: Optional["ImportOptions"] = None) -> Dict[str, Any]:
    """This host's page text dictionary, with proven glyph codes recovered.

    ``page.get_text("dict")`` carries no per-character origins, so nothing in
    it can say which glyph drew which character - and MuPDF's layout inserts
    characters no glyph drew. The recovery therefore runs on the core's
    per-character dictionary of the same page and the result is copied across
    span for span, which is also what keeps this host's text and the core's
    identical for the raster cross-check.

    A page that draws no unmapped character at all is answered from its font
    dictionaries and costs nothing extra.
    """
    tdict = page.get_text("dict") or {}
    # Which spans PDF markups painted is measured on the spans exactly as
    # MuPDF gave them, before recovery can rewrite any.
    _remember_markup_text(page, tdict, opts)
    try:
        if not page_delivers_glyph_codes(page):
            return tdict
        copy_recovered_text(_recovered_raw_text_dict(page, opts), tdict)
    except (AssertionError, RuntimeError, TypeError, ValueError, KeyError, IndexError) as exc:
        # The page's per-character dictionary could not be built, so this run
        # cannot bind a character to a glyph. The spans stay exactly as the PDF
        # delivered them and the report says it was this run that could not
        # look, not the sheet that failed to say.
        record_glyph_code_limitation(
            page, "recovered_text_not_transferable", "%s: %s" % (type(exc).__name__, exc)
        )
    _keep_glyph_code_records(page, opts)
    return tdict


def _page_key(page):
    return (id(getattr(page, "parent", None)), int(getattr(page, "number", 0) or 0))


def _remember_markup_text(page, tdict, opts) -> None:
    """Keep the (block, line, span) keys of this page's markup text spans."""
    if opts is None:
        return
    cached = getattr(opts, "_markup_text", None)
    if isinstance(cached, dict) and cached.get("key") == _page_key(page):
        return
    spans, match = _markups.markup_text_spans(
        page, tdict, lambda twin_page: twin_page.get_text("dict") or {})
    opts._markup_text = {"key": _page_key(page), "spans": spans, "match": match}


def _markup_text_spans(page, opts) -> frozenset:
    cached = getattr(opts, "_markup_text", None)
    if isinstance(cached, dict) and cached.get("key") == _page_key(page):
        return cached["spans"]
    return frozenset()


def _glyph_code_records(opts: "ImportOptions") -> List[Dict[str, Any]]:
    return list((getattr(opts, "_glyph_code_records", None) or {}).values())


def _emit_glyph_code_console_line(opts: "ImportOptions") -> None:
    """One line per import: what was recovered, and what stayed raw.

    A recovered span is a clean delivery and is stated, not warned about; a
    span whose characters could not be proven is a warning.
    """
    records = _glyph_code_records(opts)
    if not records:
        return
    line = _bounded_report_text(
        summarize_glyph_code_issues(
            records, "See text_glyph_codes in the import report."
        ),
        600,
    )
    if not line:
        return
    if any(record.get("status") != "recovered" for record in records):
        _warn(line)
    else:
        _msg(line)


def _new_text_degrade_block() -> Dict[str, Any]:
    return {
        "schema": "bcs.text_items_degraded/1.0",
        "total": 0,
        "dropped": 0,
        "delivered_at_lower_rung": 0,
        "pages": [],
        "items": [],
        "items_truncated": False,
    }


def _glyph_code_route_for_item(item: Dict[str, Any], opts) -> str:
    """The route that proved this item's characters, or '' if none did.

    ``source_text`` below is whatever the dictionary held, and on an affected
    sheet that is a string this run recovered rather than one the PDF carried.
    A row that says so cannot be read as the PDF's own bytes.
    """
    records = getattr(opts, "_glyph_code_records", None)
    if not isinstance(records, dict) or not records:
        return ""
    try:
        box = tuple(round(float(value), 2) for value in tuple(item.get("bbox") or ())[:4])
    except (TypeError, ValueError):
        return ""
    record = records.get((int(item.get("page_number") or 0), box))
    if not isinstance(record, dict) or record.get("status") != "recovered":
        return ""
    return str(record.get("route") or "")


def _degraded_text_item_report_entry(
    item: Dict[str, Any], record: Dict[str, Any], opts=None
) -> Dict[str, Any]:
    """One degraded item's report row: what was asked, tried, and drawn."""
    final_type = record.get("final_type")
    entry: Dict[str, Any] = {
        "source_item_id": str(record.get("source_item_id") or ""),
        "page_number": int(item.get("page_number") or 0),
        "source_text": _bounded_report_text(item.get("text")),
        "requested_type": str(record.get("requested_type") or ""),
        "attempted_types": [
            str(value) for value in (record.get("attempted_types") or [])
        ],
        "rung_outcomes": [dict(entry) for entry in (record.get("rung_outcomes") or [])],
        "proof_class": str(record.get("proof_class") or "unproven_failure"),
        "final_representation": final_type,
        "delivered": bool(final_type),
    }
    font_identity = item.get("font_identity")
    if isinstance(font_identity, dict) and font_identity:
        entry["font_identity"] = dict(font_identity)
    recovered_by = _glyph_code_route_for_item(item, opts) if opts is not None else ""
    if recovered_by:
        entry["text_recovered_by"] = recovered_by
    return entry


def _record_degraded_text_item(opts: ImportOptions, entry: Dict[str, Any]) -> None:
    """Add one degraded item to this run's degrade record.

    The record lives in ``_report_extra`` so it accumulates over pages and is
    removed with a cancelled or rolled-back page like every other page result.
    """
    report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(report_extra, dict):
        report_extra = opts._report_extra = {}
    block = report_extra.setdefault("text_items_degraded", _new_text_degrade_block())
    block["total"] = int(block.get("total", 0) or 0) + 1
    bucket = "delivered_at_lower_rung" if entry.get("delivered") else "dropped"
    block[bucket] = int(block.get(bucket, 0) or 0) + 1
    page = int(entry.get("page_number") or 0)
    if page and page not in block["pages"]:
        block["pages"].append(page)
    if len(block["items"]) < TEXT_ITEM_DEGRADE_REPORT_LIMIT:
        block["items"].append(entry)
    else:
        block["items_truncated"] = True


def _degraded_text_item_warning_line(
    entry: Dict[str, Any], opts: Optional[ImportOptions] = None
) -> str:
    """One bounded operator sentence per degraded text item.

    Returns ``""`` once ``TEXT_ITEM_DEGRADE_CONSOLE_LIMIT`` lines have been
    emitted for this import: a sheet whose dominant embedded font is unusable
    degrades every span, and the console is the one surface with no cap of its
    own. ``_text_degrade_console_overflow_line`` closes the list.
    """
    if opts is not None:
        block = (getattr(opts, "_report_extra", None) or {}).get(
            "text_items_degraded"
        )
        emitted = (
            int(block.get("total", 0) or 0) if isinstance(block, dict) else 0
        )
        if emitted > TEXT_ITEM_DEGRADE_CONSOLE_LIMIT:
            return ""
    attempts = ", ".join(
        "%s:%s" % (outcome.get("attempted_type"), outcome.get("reason"))
        for outcome in (entry.get("rung_outcomes") or [])
    )
    final_type = entry.get("final_representation")
    consequence = (
        "drawn as %s instead" % final_type
        if final_type
        else "nothing was drawn for it"
    )
    line = (
        "PDF import: text item %s %r on page %s could not be delivered as %s "
        "- %s. Attempts: %s."
        % (
            entry.get("source_item_id"),
            _bounded_report_text(entry.get("source_text"), 60),
            entry.get("page_number"),
            entry.get("requested_type"),
            consequence,
            attempts or "none",
        )
    )
    return _bounded_report_text(line, 400)


def _text_degrade_console_overflow_line(opts: ImportOptions) -> str:
    """The one console line that names the degraded items the cap left out."""
    block = (getattr(opts, "_report_extra", None) or {}).get("text_items_degraded")
    total = int(block.get("total", 0) or 0) if isinstance(block, dict) else 0
    if total <= TEXT_ITEM_DEGRADE_CONSOLE_LIMIT:
        return ""
    return (
        "PDF import: ... and %d more text item%s could not be delivered at the "
        "requested representation; see text_items_degraded in the import report."
        % (
            total - TEXT_ITEM_DEGRADE_CONSOLE_LIMIT,
            "" if total - TEXT_ITEM_DEGRADE_CONSOLE_LIMIT == 1 else "s",
        )
    )


def _text_degrade_summary_note(
    block: Any, session_degraded_pages: Optional[List[int]] = None
) -> str:
    """The degrade sentence the human summary carries; '' when nothing degraded.

    ``session_degraded_pages`` are pages an earlier invocation of the same
    import session left degraded. A resumed run did not degrade them itself,
    but it is reporting that session, so it says so too.
    """
    total = int(block.get("total", 0) or 0) if isinstance(block, dict) else 0
    pages = sorted({int(page) for page in (session_degraded_pages or [])})
    if total <= 0 and not pages:
        return ""
    parts = []
    if total > 0:
        dropped = int(block.get("dropped", 0) or 0)
        lowered = int(block.get("delivered_at_lower_rung", 0) or 0)
        parts.append(
            "%d text item%s could not be delivered at the requested "
            "representation (%d drawn at a lower representation, %d not drawn)"
            % (total, "" if total == 1 else "s", lowered, dropped)
        )
    if pages:
        parts.append(
            "an earlier run of this import session left text items degraded on "
            "page%s %s"
            % (
                "" if len(pages) == 1 else "s",
                ", ".join(str(page) for page in pages),
            )
        )
    return (
        "%s; this import is not certified - see text_items_degraded in the "
        "import report" % "; ".join(parts)
    )


# One drawing item (a stroke, a fill, a source quadrilateral) this host cannot
# build as requested costs that item, never the page or the file: it is drawn
# as plain lines in its own colour when it can be, left out when even that is
# impossible, and always listed in geometry_items_degraded.
GEOMETRY_ITEM_DEGRADE_REPORT_LIMIT = 200
GEOMETRY_ITEM_DEGRADE_CONSOLE_LIMIT = 20
_GEOMETRY_DEGRADE_BUCKETS = {
    "outline": "delivered_as_outline",
    "polygonal_fill": "delivered_as_polygonal_fill",
    "partial": "partly_delivered",
    "skipped": "skipped",
}


def _new_geometry_degrade_block() -> Dict[str, Any]:
    return {
        "schema": "bcs.geometry_items_degraded/1.0",
        "total": 0,
        "delivered_as_outline": 0,
        "partly_delivered": 0,
        "skipped": 0,
        "pages": [],
        "items": [],
        "items_truncated": False,
    }


def _geometry_failure_reason(error: BaseException) -> str:
    """Why one drawing item failed, with the native cause; never raises."""
    try:
        text = str(error) or type(error).__name__
    except Exception:
        text = type(error).__name__
    cause = getattr(error, "__cause__", None)
    if cause is not None:
        try:
            cause_text = "%s: %s" % (type(cause).__name__, cause)
        except Exception:
            cause_text = type(cause).__name__
        text = "%s (%s)" % (text, cause_text)
    return _bounded_report_text(text, 300)


def _record_degraded_geometry_item(opts: ImportOptions, entry: Dict[str, Any]) -> None:
    """Add one stepped-down drawing item to this run's degrade record.

    Like the text record it lives in ``_report_extra``, so it accumulates over
    pages and is removed with a cancelled or rolled-back page.
    """
    report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(report_extra, dict):
        report_extra = opts._report_extra = {}
    block = report_extra.setdefault(
        "geometry_items_degraded", _new_geometry_degrade_block()
    )
    block["total"] = int(block.get("total", 0) or 0) + 1
    bucket = _GEOMETRY_DEGRADE_BUCKETS.get(str(entry.get("delivered")), "skipped")
    block[bucket] = int(block.get(bucket, 0) or 0) + 1
    page = int(entry.get("page_number") or 0)
    if page and page not in block["pages"]:
        block["pages"].append(page)
    if len(block["items"]) < GEOMETRY_ITEM_DEGRADE_REPORT_LIMIT:
        block["items"].append(entry)
    else:
        block["items_truncated"] = True
    if block["total"] <= GEOMETRY_ITEM_DEGRADE_CONSOLE_LIMIT:
        _warn(_degraded_geometry_item_warning_line(entry))


def _degraded_geometry_item_warning_line(entry: Dict[str, Any]) -> str:
    """One bounded operator sentence per stepped-down drawing item."""
    consequence = {
        "outline": "drawn as plain lines instead",
        "polygonal_fill": "drawn as a polygonal winding fill",
        "partial": "only partly drawn as plain lines",
    }.get(str(entry.get("delivered")), "nothing was drawn for it")
    line = (
        "PDF import: a drawing item (%s, drawing order %s) on page %s could not "
        "be built as requested - %s. Reason: %s."
        % (
            entry.get("kind"),
            entry.get("source_paint_order"),
            entry.get("page_number"),
            consequence,
            str(entry.get("reason") or "unknown").rstrip("."),
        )
    )
    return _bounded_report_text(line, 400)


def _geometry_degrade_console_overflow_line(opts: ImportOptions) -> str:
    """The one console line that names the stepped-down items the cap left out."""
    block = (getattr(opts, "_report_extra", None) or {}).get("geometry_items_degraded")
    total = int(block.get("total", 0) or 0) if isinstance(block, dict) else 0
    extra = total - GEOMETRY_ITEM_DEGRADE_CONSOLE_LIMIT
    if extra <= 0:
        return ""
    return (
        "PDF import: ... and %d more drawing item%s could not be built as "
        "requested; see geometry_items_degraded in the import report."
        % (extra, "" if extra == 1 else "s")
    )


def _geometry_degrade_summary_note(block: Any) -> str:
    """The plain sentence the human summary carries; '' when nothing degraded."""
    total = int(block.get("total", 0) or 0) if isinstance(block, dict) else 0
    if total <= 0:
        return ""
    outlined = int(block.get("delivered_as_outline", 0) or 0)
    partial = int(block.get("partly_delivered", 0) or 0)
    skipped = int(block.get("skipped", 0) or 0)
    counts = ["%d drawn as plain lines" % outlined]
    polygonal = int(block.get("delivered_as_polygonal_fill", 0) or 0)
    if polygonal:
        counts.append("%d drawn as polygonal fills" % polygonal)
    if partial:
        counts.append("%d only partly drawn" % partial)
    counts.append("%d not drawn" % skipped)
    pages = sorted({int(page) for page in (block.get("pages") or [])})
    where = (
        " on page%s %s" % ("" if len(pages) == 1 else "s", ", ".join(str(p) for p in pages))
        if pages
        else ""
    )
    return (
        "%d drawing item%s%s could not be built as requested (%s); this import "
        "is not certified - see geometry_items_degraded in the import report"
        % (total, "" if total == 1 else "s", where, ", ".join(counts))
    )


def _geometry_degraded_pages(opts: ImportOptions) -> List[int]:
    """Pages a drawing item or a picture stepped down on (never certified)."""
    pages = set()
    for key in ("geometry_items_degraded", "picture_items_degraded"):
        block = (getattr(opts, "_report_extra", None) or {}).get(key)
        if isinstance(block, dict):
            pages.update(int(page) for page in (block.get("pages") or []))
    return sorted(pages)


# One picture this host cannot place (its pixels cannot be written or copied
# into FreeCAD's document cache) costs that picture, never the page or the
# file: it is left out, the editable lines under it stay, and it is listed in
# picture_items_degraded. Failures that leave the document unusable still
# roll back the run.
def _new_picture_degrade_block() -> Dict[str, Any]:
    return {
        "schema": "bcs.picture_items_degraded/1.0",
        "total": 0,
        "skipped": 0,
        "pages": [],
        "items": [],
        "items_truncated": False,
    }


def _record_degraded_picture_item(opts: ImportOptions, entry: Dict[str, Any]) -> None:
    """Add one picture that was not delivered to this run's degrade record."""
    report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(report_extra, dict):
        report_extra = opts._report_extra = {}
    block = report_extra.setdefault("picture_items_degraded", _new_picture_degrade_block())
    block["total"] = int(block.get("total", 0) or 0) + 1
    block["skipped"] = int(block.get("skipped", 0) or 0) + 1
    entry = {key: _finite_json(value) for key, value in dict(entry).items()}
    entry["reason"] = _bounded_report_text(entry.get("reason") or "picture not delivered", 400)
    page = int(entry.get("page_number") or 0)
    if page and page not in block["pages"]:
        block["pages"].append(page)
    if len(block["items"]) < GEOMETRY_ITEM_DEGRADE_REPORT_LIMIT:
        block["items"].append(entry)
    else:
        block["items_truncated"] = True
    if block["total"] <= GEOMETRY_ITEM_DEGRADE_CONSOLE_LIMIT:
        _warn(_bounded_report_text(
            "PDF import: a picture (%s, drawing order %s) on page %s could not be "
            "placed - it was left out%s. Reason: %s."
            % (entry.get("kind"), entry.get("source_paint_order"), entry.get("page_number"),
               "; the editable lines under it are kept" if entry.get("editable_geometry_kept") else "",
               str(entry.get("reason")).rstrip(".")),
            400,
        ))


def _picture_degrade_summary_note(block: Any) -> str:
    """The plain sentence the human summary carries; '' when every picture arrived."""
    total = int(block.get("total", 0) or 0) if isinstance(block, dict) else 0
    if total <= 0:
        return ""
    pages = sorted({int(page) for page in (block.get("pages") or [])})
    where = (
        " on page%s %s" % ("" if len(pages) == 1 else "s", ", ".join(str(p) for p in pages))
        if pages
        else ""
    )
    return (
        "%d picture%s%s could not be placed and %s left out; this import is not "
        "certified - see picture_items_degraded in the import report"
        % (total, "" if total == 1 else "s", where, "was" if total == 1 else "were")
    )


def _auto_raster_needs_text_overlay(
    effective_mode: str,
    source_text_blocks: int,
    opts: ImportOptions,
) -> bool:
    """Keep auto content strategy from overriding an explicit text choice."""
    return bool(
        str(getattr(opts, "import_mode", "") or "").strip().lower() == "auto"
        and str(effective_mode or "").strip().lower() == "raster"
        and int(source_text_blocks or 0) > 0
        and bool(getattr(opts, "import_text", False))
        and str(getattr(opts, "text_mode", "") or "").strip().lower()
        in {"text", "labels", "3d_text", "glyphs", "geometry"}
    )


def _merge_page_scale_into_opts(opts: ImportOptions, resolved) -> None:
    """Merge one page's scale detection into multi-page import_report fields."""
    if resolved is None or float(getattr(resolved, "confidence", 0) or 0) <= 0:
        return
    current = getattr(opts, "resolved_scale", None) or {}
    if not current or float(resolved.confidence) > float(current.get("confidence", 0)):
        opts.resolved_scale = {
            "factor": resolved.factor,
            "notation": resolved.notation,
            "source": resolved.source,
            "confidence": resolved.confidence,
            "fallback_reason": resolved.fallback_reason,
        }
    hints = dict(getattr(opts, "scale_hints", {}) or {})
    alts = {float(v) for v in hints.get("alternate_scale_factors") or []}
    if resolved.factor:
        alts.add(float(resolved.factor))
    hints["alternate_scale_factors"] = sorted(alts)
    opts.scale_hints = hints


def _cache_canonical_text_metadata(
    opts: ImportOptions,
    items: List[Dict[str, Any]],
    *,
    page_num: int,
    page_w: float,
    page_h: float,
):
    """Reuse already-extracted canonical spans for BOM and scale metadata.

    Pathological Type3 PDFs can spend minutes in each MuPDF text-page pass.
    The representation pipeline already owns the exact source dictionary, so
    rereading every page after import is both redundant and user-visible.
    """
    from pdfcadcore.generic_classifier import classify_text
    from pdfcadcore.primitives import NormalizedText, PageData
    from pdfcadcore.resolved_scale import resolve_page_scale

    bootstrap_items = list(getattr(opts, "_bootstrap_text_items", []) or [])
    opts._bootstrap_text_items = bootstrap_items
    bootstrap_preflight_pages = set(
        getattr(opts, "_bootstrap_preflight_pages", set()) or set()
    )
    normalized_items = []
    for index, item in enumerate(items):
        text = str(item.get("text", "") or "").strip()
        if not text:
            continue
        if int(page_num) not in bootstrap_preflight_pages:
            bootstrap_items.append({"text": text, "page": int(page_num)})

        origin = tuple(item.get("origin") or (0.0, 0.0))
        source_x = float(origin[0]) if len(origin) >= 1 else 0.0
        source_y = float(origin[1]) if len(origin) >= 2 else 0.0
        normalized_items.append(
            NormalizedText(
                id=index,
                text=text,
                normalized=" ".join(text.upper().split()),
                insertion=(source_x, float(page_h) - source_y),
                bbox=tuple(item.get("bbox") or ()) or None,
                page_number=int(page_num),
            )
        )

    page_data = PageData(
        page_number=int(page_num),
        width=float(page_w),
        height=float(page_h),
        text_items=normalized_items,
    )
    classify_text(page_data)
    resolved = resolve_page_scale(page_data)
    _merge_page_scale_into_opts(opts, resolved)
    cached_pages = set(getattr(opts, "_scale_cached_pages", set()) or set())
    cached_pages.add(int(page_num))
    opts._scale_cached_pages = cached_pages
    return resolved


def _pymupdf_version() -> str:
    return str(getattr(fitz, "__version__", "") or "")


def _freecad_version() -> str:
    try:
        ver = getattr(FreeCAD, "Version", None)
        if callable(ver):
            return str(ver() or "")
        return str(ver or "")
    except (AttributeError, RuntimeError, TypeError):
        return ""


def _importer_version() -> str:
    pkg_xml = os.path.join(_mod_root, "package.xml")
    try:
        with open(pkg_xml, "r", encoding="utf-8") as f:
            m = re.search(r"<version>(.*?)</version>", f.read())
        if m:
            return m.group(1).strip()
    except OSError:
        pass
    return ""


def _model3d_report_payload(opts: ImportOptions) -> Dict[str, Any]:
    mode = _normalize_model3d_mode(getattr(opts, "model3d_mode", "off"))
    intent = getattr(opts, "_model3d_intent", None)
    solids = int(getattr(opts, "_model3d_solids", 0) or 0)
    payload: Dict[str, Any] = {
        "supported": True,
        "enabled": mode != "off",
        "mode": mode,
        "depth_mm": round(_model3d_depth_units(opts), 4),
        "solids_created": solids,
    }
    if mode == "off":
        payload["skipped_reason"] = "option_off"
    elif mode == "auto" and not bool(getattr(opts, "_model3d_intent_feasible", False)):
        reason = None
        if isinstance(intent, dict):
            reason = intent.get("skipped_reason")
        payload["skipped_reason"] = reason or "no_3d_intent_evidence"
    elif solids == 0:
        payload["skipped_reason"] = "no_extrudable_closed_regions"
    return payload


def _merge_text_entity_info(
    aggregate: Optional[Dict[str, Any]],
    page_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge page text summaries without losing the exact source-item roster."""
    if not isinstance(page_info, dict) or not page_info:
        raise ValueError("page text entity information is missing")

    def validated_roster(info: Dict[str, Any]) -> Optional[tuple[int, List[str]]]:
        has_count = "source_item_count" in info
        has_ids = "source_item_ids" in info
        if has_count != has_ids:
            raise ValueError("text entity source roster is incomplete")
        if not has_count:
            return None
        source_item_count = info.get("source_item_count")
        source_item_ids = info.get("source_item_ids")
        if type(source_item_count) is not int or source_item_count < 0:
            raise ValueError("text entity source item count is invalid")
        if (
            not isinstance(source_item_ids, list)
            or any(
                not isinstance(source_item_id, str)
                or not source_item_id
                or source_item_id != source_item_id.strip()
                for source_item_id in source_item_ids
            )
            or len(source_item_ids) != len(set(source_item_ids))
        ):
            raise ValueError("text entity source item ids are invalid")
        return source_item_count, list(source_item_ids)

    page_roster = validated_roster(page_info)
    page_count = page_info.get("count", 0)
    if type(page_count) is not int or page_count < 0:
        raise ValueError("page text entity count is invalid")
    page_examples = page_info.get("examples", [])
    if not isinstance(page_examples, list):
        raise ValueError("page text entity examples must be a list")

    if aggregate is None:
        merged = dict(page_info)
        merged["count"] = page_count
        merged["examples"] = list(page_examples[:3])
        if page_roster is not None:
            merged["source_item_count"] = page_roster[0]
            merged["source_item_ids"] = list(page_roster[1])
        return merged

    aggregate_roster = validated_roster(aggregate)
    if (aggregate_roster is None) != (page_roster is None):
        raise ValueError("multi-page text entity source roster is incomplete")

    merged = dict(aggregate)
    aggregate_count = aggregate.get("count", 0)
    if type(aggregate_count) is not int or aggregate_count < 0:
        raise ValueError("aggregate text entity count is invalid")
    merged["count"] = aggregate_count + page_count
    merged_examples = list(aggregate.get("examples", []))
    if len(merged_examples) < 3:
        merged_examples.extend(page_examples[: 3 - len(merged_examples)])
    merged["examples"] = merged_examples
    merged["font_rendered"] = bool(
        aggregate.get("font_rendered") or page_info.get("font_rendered")
    )

    if aggregate_roster is not None and page_roster is not None:
        aggregate_ids = aggregate_roster[1]
        page_ids = page_roster[1]
        if set(aggregate_ids).intersection(page_ids):
            raise ValueError("multi-page text source item ids collide")
        merged["source_item_count"] = aggregate_roster[0] + page_roster[0]
        merged["source_item_ids"] = aggregate_ids + page_ids
    return merged


_UNPAINTED_TEXT_PROPERTIES = (
    ("source_zero_ink_controls", "PDFSourceZeroInkControlsJSON"),
    ("source_unpainted_text", "PDFSourceUnpaintedTextJSON"),
)


def _complete_verified_control_coverage(opts, extra, source_ids, source_count):
    """Recognize an entirely invisible roster without inventing text entities."""
    if (not source_ids or source_count != len(source_ids)
            or extra.get("text_source_spans") != source_count):
        return False
    seen = set()
    for key, _ in _UNPAINTED_TEXT_PROPERTIES:
        records = extra.get(key, [])
        verified = getattr(opts, "_verified_" + key, {})
        if (not isinstance(verified, dict) or not isinstance(records, list)
                or len(verified) != len(records)):
            return False
        for record in records:
            if not isinstance(record, dict):
                return False
            source_id = record.get("source_item_id")
            if (not isinstance(source_id, str) or source_id in seen
                    or record != verified.get(source_id)):
                return False
            seen.add(source_id)
    return seen == source_ids


def write_import_report(
    *,
    pdf_path: str,
    output_path: str,
    opts: ImportOptions,
    pages_imported: int,
    total_pages: int,
    primitive_count: int = 0,
    text_count: int = 0,
    layer_count: int = 0,
    elapsed_ms: float = 0.0,
    fallback_used: bool = False,
    fallback_reason: Optional[str] = None,
) -> str:
    """Emit bcs.import_report/1.1 JSON for one import run."""
    from pdfcadcore.fitz_loader import sample_process_mb
    from pdfcadcore.import_report import build_actual_text_entity_types, build_import_report

    phases = dict(getattr(opts, "phase_timings_ms", {}) or {})
    if elapsed_ms > 0 and "total_ms" not in phases:
        phases["total_ms"] = float(elapsed_ms)

    skips = dict(getattr(opts, "shapestring_skips", {}) or {})
    extra = {
        "auto_resolved_mode": opts.auto_resolved_mode,
        "auto_reason": opts.auto_reason,
        "raster_page_count": opts.raster_page_count,
        "raster_fallback_reasons": list(opts.raster_fallback_reasons),
        "model_3d_intent": getattr(opts, "_model3d_intent", None),
        "model_3d": _model3d_report_payload(opts),
        "host_object_count": int(primitive_count),
    }
    
    # Add text entity info to extra if available
    if hasattr(opts, '_report_extra') and opts._report_extra:
        extra.update(opts._report_extra)
    delivered_counts = {
        str(k): int(v)
        for k, v in (getattr(opts, "text_delivered_counts", {}) or {}).items()
        if int(v or 0) > 0
    }
    entity_info = extra.get("actual_text_entity_types")
    reported_source_item_ids: Optional[set[str]] = None
    reported_source_item_count: Optional[int] = None
    reported_source_roster_valid = True
    if isinstance(entity_info, dict):
        if "source_item_ids" in entity_info:
            raw_source_item_ids = entity_info.get("source_item_ids")
            if (
                isinstance(raw_source_item_ids, list)
                and all(
                    isinstance(source_item_id, str)
                    and bool(source_item_id)
                    and source_item_id == source_item_id.strip()
                    for source_item_id in raw_source_item_ids
                )
                and len(raw_source_item_ids) == len(set(raw_source_item_ids))
            ):
                reported_source_item_ids = set(raw_source_item_ids)
            else:
                reported_source_roster_valid = False
        if "source_item_count" in entity_info:
            raw_source_item_count = entity_info.get("source_item_count")
            if type(raw_source_item_count) is int and raw_source_item_count >= 0:
                reported_source_item_count = raw_source_item_count
            else:
                reported_source_roster_valid = False

        rebuilt_entity_info = build_actual_text_entity_types(
            host_app="freecad",
            text_mode=str(entity_info.get("entity_type") or opts.text_mode or "3d_text"),
            count=int(entity_info.get("count") or 0),
            font_rendered=bool(entity_info.get("font_rendered")),
            examples=list(entity_info.get("examples") or []),
            delivered_counts=delivered_counts or None,
        )
        if reported_source_item_count is not None:
            rebuilt_entity_info["source_item_count"] = reported_source_item_count
        if reported_source_item_ids is not None:
            rebuilt_entity_info["source_item_ids"] = sorted(reported_source_item_ids)
        extra["actual_text_entity_types"] = rebuilt_entity_info

    text_attempts = [
        dict(attempt)
        for attempt in (getattr(opts, "text_delivery_attempts", []) or [])
    ]
    if text_attempts:
        extra["text_delivery_attempts"] = text_attempts

    # Host font honesty: which host font every delivered native text item was
    # handed, and which of those the host does not draw with the source font.
    # A degraded item is not a delivery of the requested representation, so it
    # is listed in text_items_degraded (with its font identity) and never in
    # this map - a reader of host_font_map is asking what was delivered.
    from PDFHostFonts import summarize_host_fonts

    host_font_summary = summarize_host_fonts(
        attempt
        for attempt in text_attempts
        if attempt.get("representation_degraded") is not True
    )
    extra["host_font_map"] = host_font_summary["host_font_map"]
    extra["host_font_substitutions"] = host_font_summary["host_font_substitutions"]
    extra["host_font_unverified"] = host_font_summary["host_font_unverified"]
    host_font_warnings = len(host_font_summary["host_font_substitutions"])

    font_stage_failures = [
        dict(failure)
        for failure in (getattr(opts, "_font_stage_failures", []) or [])
    ]
    if font_stage_failures:
        extra["font_stage_failures"] = font_stage_failures

    # Surface only proof-gated representation substitutions. The dominant
    # event lands in fallback.text and the complete ledger stays in extra.
    text_fallback_events = []
    for raw_event in (getattr(opts, "text_mode_fallbacks", []) or []):
        event = dict(raw_event)
        source_item_ids = list(event.get("source_item_ids") or [])
        if int(event.get("count", 0) or 0) <= 0 or len(source_item_ids) != 1:
            continue
        source_item_id = str(source_item_ids[0] or "").strip()
        try:
            _validated_recorded_text_fallback_proof(
                str(event.get("requested") or "").strip().lower(),
                source_item_id,
                event.get("proof"),
            )
        except (TypeError, ValueError):
            continue
        text_fallback_events.append(event)
    text_fallback: Optional[Dict[str, Any]] = None
    if text_fallback_events:
        text_fallback = dict(
            max(text_fallback_events, key=lambda ev: int(ev.get("count", 0) or 0))
        )
        extra["text_mode_fallbacks"] = text_fallback_events

    def canonical_text_mode(value: Any) -> str:
        mode = str(value or "").strip().lower()
        return {
            "label": "labels",
            "text3d": "3d_text",
            "outlines": "glyphs",
        }.get(mode, mode)

    requested_mode = canonical_text_mode(opts.text_mode)
    entity_dict = extra.get("actual_text_entity_types")
    delivered_mode = ""
    delivered_count = 0
    if isinstance(entity_dict, dict):
        delivered_mode = canonical_text_mode(entity_dict.get("entity_type"))
        delivered_count = int(entity_dict.get("count") or 0)
    delivered_mode_by_bucket = {
        "native_label": "labels",
        "native_text": "text",
        "native_3d_text": "3d_text",
        "glyph_curve": "glyphs",
        "geometry_mesh": "geometry",
        "raster_patch": "raster",
        "outline_curve_or_mesh": "glyphs",
        "raw_geometry_edges": "geometry",
        "raster_text_patch": "raster",
        "dxf_text": "text",
        "raster_image": "raster",
        "fallback_geometry": "geometry",
    }
    delivered_modes = {
        delivered_mode_by_bucket[bucket]
        for bucket, count in delivered_counts.items()
        if bucket in delivered_mode_by_bucket and int(count or 0) > 0
    }
    if not delivered_modes and delivered_mode:
        # A legacy/custom report may provide only the aggregate type. Preserve
        # fail-closed behavior for an unexplained aggregate ``mixed`` value.
        delivered_modes.add(delivered_mode)
    proven_fallback_sources: Dict[str, set[str]] = {}
    unexpected_fallback_source_item_ids: set[str] = set()
    for event in text_fallback_events:
        event_source_item_ids = {
            str(source_item_id).strip()
            for source_item_id in (event.get("source_item_ids") or [])
            if str(source_item_id).strip()
        }
        if canonical_text_mode(event.get("requested")) != requested_mode:
            unexpected_fallback_source_item_ids.update(event_source_item_ids)
            continue
        proven_mode = canonical_text_mode(event.get("delivered"))
        if not proven_mode:
            continue
        proven_fallback_sources.setdefault(proven_mode, set()).update(
            event_source_item_ids
        )
    proven_fallback_modes = set(proven_fallback_sources)
    unproven_delivered_modes = delivered_modes - {
        requested_mode,
        *proven_fallback_modes,
    }

    unproven_source_item_ids: set[str] = set()
    mixed_delivery_ledger_complete = True
    verified_attempts = [
        attempt
        for attempt in text_attempts
        if str(attempt.get("outcome") or "").strip().lower() == "verified"
    ]
    verified_terminal_has_fallback = any(
        canonical_text_mode(attempt.get("final_type"))
        and canonical_text_mode(attempt.get("final_type")) != requested_mode
        for attempt in verified_attempts
    )
    needs_item_reconciliation = (
        delivered_mode == "mixed"
        or bool(delivered_modes - {requested_mode})
        or bool(text_fallback_events)
        or verified_terminal_has_fallback
    )
    if needs_item_reconciliation:
        terminal_attempts = [
            attempt
            for attempt in verified_attempts
            if canonical_text_mode(attempt.get("final_type"))
        ]
        terminal_modes: set[str] = set()
        terminal_modes_by_source: Dict[str, set[str]] = {}
        terminal_source_entry_count = 0
        for attempt in terminal_attempts:
            source_item_id = str(attempt.get("source_item_id") or "").strip()
            terminal_mode = canonical_text_mode(attempt.get("final_type"))
            terminal_modes.add(terminal_mode)
            if (
                not source_item_id
                or canonical_text_mode(attempt.get("requested_type"))
                != requested_mode
            ):
                mixed_delivery_ledger_complete = False
                continue
            try:
                _normalize_verified_text_item_result(
                    {"source_item_id": source_item_id},
                    requested_mode,
                    terminal_mode,
                    attempt,
                )
            except (TypeError, ValueError):
                mixed_delivery_ledger_complete = False
                continue
            terminal_source_entry_count += 1
            terminal_modes_by_source.setdefault(source_item_id, set()).add(terminal_mode)

        if (
            not terminal_attempts
            or len(terminal_attempts) != len(verified_attempts)
            or terminal_modes != delivered_modes
            or terminal_source_entry_count != len(terminal_modes_by_source)
            or any(len(modes) != 1 for modes in terminal_modes_by_source.values())
        ):
            mixed_delivery_ledger_complete = False
        terminal_source_item_ids = set(terminal_modes_by_source)
        if (
            not reported_source_roster_valid
            or reported_source_item_ids is None
            or reported_source_item_count is None
            or (
                terminal_source_item_ids != reported_source_item_ids
            )
        ):
            mixed_delivery_ledger_complete = False

        terminal_fallback_sources: Dict[str, set[str]] = {}
        for source_item_id, source_modes in terminal_modes_by_source.items():
            for source_mode in source_modes:
                if source_mode != requested_mode:
                    terminal_fallback_sources.setdefault(source_mode, set()).add(
                        source_item_id
                    )

        for fallback_mode in set(terminal_fallback_sources).union(
            proven_fallback_sources
        ):
            terminal_sources = terminal_fallback_sources.get(fallback_mode, set())
            proof_sources = proven_fallback_sources.get(fallback_mode, set())
            if terminal_sources != proof_sources:
                unproven_source_item_ids.update(terminal_sources.symmetric_difference(
                    proof_sources
                ))
        if unexpected_fallback_source_item_ids:
            unproven_source_item_ids.update(unexpected_fallback_source_item_ids)
        if reported_source_item_ids is not None:
            proof_source_item_ids = set().union(
                *proven_fallback_sources.values()
            ) if proven_fallback_sources else set()
            phantom_proof_sources = proof_source_item_ids - reported_source_item_ids
            if phantom_proof_sources:
                unproven_source_item_ids.update(phantom_proof_sources)

    contract_invalid = bool(unproven_delivered_modes)
    if needs_item_reconciliation:
        contract_invalid = (
            contract_invalid
            or bool(unproven_source_item_ids)
            or not mixed_delivery_ledger_complete
        )
    if (
        requested_mode
        and requested_mode != "none"
        and delivered_mode
        and delivered_count > 0
        and contract_invalid
    ):
        violation: Dict[str, Any] = {
            "requested_type": requested_mode,
            "delivered_type": delivered_mode,
            "delivered_count": delivered_count,
            "reason": "unproven_representation_substitution",
        }
        if delivered_mode == "mixed":
            violation.update(
                {
                    "unproven_delivered_types": sorted(unproven_delivered_modes),
                    "unproven_source_item_ids": sorted(unproven_source_item_ids),
                    "mixed_delivery_ledger_complete": mixed_delivery_ledger_complete,
                }
            )
        extra["representation_contract_violation"] = violation
    if skips:
        extra["shapestring_skips"] = skips
        extra["shapestring_skip_total"] = sum(int(v) for v in skips.values())
    resolved_scale = getattr(opts, "resolved_scale", None)
    scale_hints = getattr(opts, "scale_hints", None)
    if resolved_scale:
        extra["resolved_scale"] = resolved_scale
    if scale_hints:
        extra["scale_hints"] = scale_hints
    complexity_profiles = list(
        getattr(opts, "_page_complexity_profiles", []) or []
    )
    if complexity_profiles:
        extra["page_complexity_profiles"] = complexity_profiles
        extra["max_page_complexity_units"] = int(
            getattr(opts, "max_page_complexity_units", 0) or 0
        )
    # Always present, so "nothing needed care" is a statement and not an absence.
    clip_fill_delivery = extra.setdefault("clip_fill_delivery", _new_clip_fill_delivery())
    clip_fill_warnings = (
        int(clip_fill_delivery.get("dropped", 0) or 0)
        + int(clip_fill_delivery.get("approximated", 0) or 0)
    )

    # Text a font delivered as raw glyph codes: what was proven and by which
    # route, and what stayed exactly as the PDF delivered it. A recovered span
    # is a clean delivery; only an unproven one is a warning.
    glyph_code_block = glyph_code_delivery_block(_glyph_code_records(opts))
    glyph_code_warnings = 0
    if glyph_code_block["spans_examined"]:
        extra["text_glyph_codes"] = glyph_code_block
        glyph_code_warnings = glyph_code_warning_count(glyph_code_block)

    # One text item that could not be delivered costs that item, not the sheet
    # - but it is never silent and it never certifies. build_import_contract_ready
    # only reads text_representation_delivery, so the host states it here: this
    # is the single switch that keeps a degraded sheet out of certification.
    text_degrade_block = extra.get("text_items_degraded")
    text_degrade_warnings = (
        int(text_degrade_block.get("total", 0) or 0)
        if isinstance(text_degrade_block, dict)
        else 0
    )
    session_degrade_block = extra.get("session_text_items_degraded")
    session_degraded_pages = (
        sorted({int(page) for page in (session_degrade_block.get("pages") or [])})
        if isinstance(session_degrade_block, dict)
        else []
    )
    text_source_spans = int(extra.get("text_source_spans") or 0)
    uncertified_spans = max(text_degrade_warnings, len(session_degraded_pages))
    if uncertified_spans > text_source_spans:
        # build_import_contract_ready short-circuits to "ready" on a zero
        # source-span count, so the count can never be smaller than the
        # degrade this report carries - otherwise the switch below is vacuous
        # and a resumed session certifies a sheet it never delivered.
        text_source_spans = uncertified_spans
        extra["text_source_spans"] = text_source_spans
    if text_source_spans > 0:
        delivery = {
            "required": True,
            "verified": text_degrade_warnings == 0 and not session_degraded_pages,
            "requested_type": requested_mode,
            "source_spans": text_source_spans,
            "degraded_items": text_degrade_warnings,
        }
        if session_degraded_pages:
            delivery["session_degraded_pages"] = session_degraded_pages
        extra["text_representation_delivery"] = delivery
    text_degrade_note = _text_degrade_summary_note(
        text_degrade_block, session_degraded_pages
    )
    if text_degrade_note:
        # Its own channel: "which fonts were substituted" is a different
        # question from "which text items were not delivered".
        extra["text_degrade_note"] = text_degrade_note
    if text_degrade_warnings or session_degraded_pages:
        # The report's top-level "was a fallback used?" must not answer no for
        # a sheet most of whose text items were drawn as something else. The
        # proof-gated text_mode_fallbacks channel stays empty on purpose: it is
        # what keeps representation_contract_violation firing.
        fallback_used = True
        fallback_reason = fallback_reason or "text_items_degraded"

    # A drawing item this host could not build was drawn as plain lines or
    # left out (deliver, step down, report): counted, explained, never certified.
    geometry_degrade_block = extra.get("geometry_items_degraded")
    geometry_degrade_warnings = (
        int(geometry_degrade_block.get("total", 0) or 0)
        if isinstance(geometry_degrade_block, dict)
        else 0
    )
    geometry_degrade_note = _geometry_degrade_summary_note(geometry_degrade_block)
    if geometry_degrade_note:
        extra["geometry_degrade_note"] = geometry_degrade_note
    if geometry_degrade_warnings:
        fallback_used = True
        fallback_reason = fallback_reason or "geometry_items_degraded"
    picture_degrade_block = extra.get("picture_items_degraded")
    picture_degrade_warnings = (
        int(picture_degrade_block.get("total", 0) or 0)
        if isinstance(picture_degrade_block, dict)
        else 0
    )
    picture_degrade_note = _picture_degrade_summary_note(picture_degrade_block)
    if picture_degrade_note:
        extra["picture_degrade_note"] = picture_degrade_note
    if picture_degrade_warnings:
        fallback_used = True
        fallback_reason = fallback_reason or "picture_items_degraded"
    # A declined optional proof left nothing out: a note, not a warning.
    optional_analysis_note = _optional_analysis_note(extra)
    if optional_analysis_note:
        extra["optional_analysis_note"] = optional_analysis_note

    report = build_import_report(
        host_app="freecad",
        host_version=_freecad_version(),
        runtime_lang="python",
        runtime_version=(
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        ),
        importer_version=_importer_version(),
        pdf_path=pdf_path,
        mode=opts.import_mode,
        pages=int(pages_imported),
        primitive_count=primitive_count,
        text_count=text_count,
        image_count=int(getattr(opts, "image_plane_count", 0) or 0),
        layer_count=layer_count,
        elapsed_ms=elapsed_ms,
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        pdf_engine_version=_pymupdf_version(),
        import_text=bool(opts.import_text),
        text_mode=str(opts.text_mode or "3d_text"),
        text_source_spans=text_source_spans,
        text_fallback=text_fallback,
        peak_mb=sample_process_mb(),
        performance_phases=phases or None,
        # Visible clipped fills that were left out or are approximate, PDF
        # fonts that are not drawn with the source font itself, text items
        # that could not be delivered at the requested representation, text
        # spans whose raw glyph codes nothing proved, and one per page an
        # earlier run of this session left degraded - a resumed report must
        # not read as a clean run.
        warnings=(
            clip_fill_warnings
            + host_font_warnings
            + text_degrade_warnings
            + geometry_degrade_warnings
            + picture_degrade_warnings
            + glyph_code_warnings
            + len(session_degraded_pages)
        ),
        extra=extra,
    )

    if geometry_degrade_warnings or picture_degrade_warnings:
        # The shared contract gate only reads text delivery. A sheet with a
        # drawing item drawn as plain lines or left out, or a picture left out,
        # is not ready either.
        contract = report.extra.get("import_contract_ready")
        if isinstance(contract, dict):
            checks = contract.get("checks")
            if isinstance(checks, dict):
                if geometry_degrade_warnings:
                    checks["geometry_delivery"] = False
                if picture_degrade_warnings:
                    checks["picture_delivery"] = False
            contract["ready"] = False
            contract["note"] = "one or more import report contract checks need review"

    control_only_report = (
        text_count == 0 and reported_source_roster_valid
        and not text_degrade_warnings and not session_degraded_pages
        and _complete_verified_control_coverage(
            opts, extra, reported_source_item_ids, reported_source_item_count)
        and all(record["pdf_sha256"] == report.input.get("sha256")
                for key, _ in _UNPAINTED_TEXT_PROPERTIES for record in extra.get(key, []))
    )
    if control_only_report:
        # The canonical source count remains intact. Only the generic missing
        # entity warning is inapplicable when every item has an unchanged,
        # positively verified original-source no-ink receipt from this run.
        diagnostics = report.extra.get("diagnostics", {})
        diagnostics["signals"] = [signal for signal in diagnostics.get("signals", [])
                                  if signal != "source_text_seen_but_no_text_entities_created"]
        diagnostics["recommended_actions"] = [
            action for action in diagnostics.get("recommended_actions", [])
            if action != ("Treat missing delivered text entities as a failed import; inspect the "
                          "item attempt history without changing the requested representation.")
        ]

    if (host_font_summary["note"] or text_degrade_note or geometry_degrade_note
            or picture_degrade_note or optional_analysis_note or control_only_report):
        # The shared core overwrites extra["font_substitution_note"] from its
        # PDF audit inside build_import_report, so the host note is appended
        # here and the human summary is rebuilt to carry it.
        from pdfcadcore.import_report import build_human_summary

        if host_font_summary["note"]:
            core_font_note = str(
                report.extra.get("font_substitution_note") or ""
            ).strip().rstrip(".")
            report.extra["font_substitution_note"] = ". ".join(
                part
                for part in (core_font_note, host_font_summary["note"])
                if part
            )
        summary = build_human_summary(report)
        if text_degrade_note:
            # build_human_summary is in the hash-pinned shared core and only
            # knows font_substitution_note. "Which fonts were substituted" is
            # a different question from "which text items were not delivered",
            # so the degrade sentence is appended to the rebuilt paragraph
            # instead of being published through that field.
            summary = "%s %s." % (summary.rstrip(), text_degrade_note.rstrip("."))
        if geometry_degrade_note:
            # Same channel rule: a separate sentence, not a font note.
            summary = "%s %s." % (summary.rstrip(), geometry_degrade_note.rstrip("."))
        if picture_degrade_note:
            summary = "%s %s." % (summary.rstrip(), picture_degrade_note.rstrip("."))
        if optional_analysis_note:
            summary = "%s %s." % (summary.rstrip(), optional_analysis_note.rstrip("."))
        report.extra["human_summary"] = summary
        for host_font_warning in host_font_summary["console_warnings"]:
            _warn(host_font_warning)

    if text_fallback and isinstance(getattr(report, "fallback", None), dict):
        fallback_text = report.fallback.get("text")
        if isinstance(fallback_text, dict):
            fallback_text["source_item_ids"] = list(
                text_fallback.get("source_item_ids") or []
            )
            fallback_text["proof"] = dict(text_fallback.get("proof") or {})

    provenance_objects = list(getattr(opts, "_source_provenance_objects", []) or [])
    if provenance_objects:
        from pdfcadcore.source_provenance import (
            ensure_import_session_id,
            write_source_provenance_sidecar,
        )

        session_id = ensure_import_session_id(opts)
        sidecar_path = str(Path(output_path).with_name("source_provenance.json"))
        build_stamp = str((report.report_meta or {}).get("build_stamp") or "")
        write_source_provenance_sidecar(
            output_path=sidecar_path,
            import_session_id=session_id,
            pdf_path=pdf_path,
            objects=provenance_objects,
            host_app="freecad",
            importer_version=_importer_version(),
            build_stamp=build_stamp,
            page_count=int(total_pages or pages_imported or 0) or None,
        )
        extra_ref = report.extra
        extra_ref["source_provenance_path"] = Path(sidecar_path).name
        extra_ref["source_provenance"] = {
            "schema": "bcs.source_provenance/1.0",
            "import_session_id": session_id,
            "object_count": len(provenance_objects),
        }

    from pdfcadcore.parts_bootstrap import extract_bootstrap_rows, write_parts_bootstrap_sidecar

    bootstrap_path = str(Path(output_path).with_name("parts_bootstrap.json"))
    build_stamp = str((report.report_meta or {}).get("build_stamp") or "")
    bootstrap_text_items = list(getattr(opts, "_bootstrap_text_items", []) or [])
    if not bootstrap_text_items:
        for page_text in list(getattr(opts, "_model3d_text_evidence", []) or []):
            for line in str(page_text).splitlines():
                line = line.strip()
                if line:
                    bootstrap_text_items.append({"text": line, "page": 1})
    bootstrap_rows = extract_bootstrap_rows(bootstrap_text_items)
    import_build_stamp = {
        "host": "freecad",
        "semver": _importer_version(),
    }
    if build_stamp:
        import_build_stamp["build_stamp"] = build_stamp
    write_parts_bootstrap_sidecar(
        bootstrap_path,
        pdf_path,
        page_count=int(total_pages or pages_imported or 0) or None,
        rows=bootstrap_rows,
        import_build_stamp=import_build_stamp,
    )
    extra_ref = report.extra
    extra_ref["parts_bootstrap"] = {
        "schema": "bcs.parts_bootstrap/1.0",
        "sidecar_path": Path(bootstrap_path).name,
        "row_count": len(bootstrap_rows),
        "note": "BOM row extraction from drawing text" if bootstrap_rows else "no BOM rows detected",
    }

    report.write_json(output_path)
    try:
        import_build_stamp["report_sha256"] = hashlib.sha256(
            Path(output_path).read_bytes()
        ).hexdigest()
        write_parts_bootstrap_sidecar(
            bootstrap_path,
            pdf_path,
            page_count=int(total_pages or pages_imported or 0) or None,
            rows=bootstrap_rows,
            import_build_stamp=import_build_stamp,
        )
    except OSError:
        pass
    return output_path


# ──────────────────────────────────────────────────────────────────────
# Coordinate transform
# ──────────────────────────────────────────────────────────────────────
_IDENTITY_PAGE_MATRIX = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _page_matrix_values(opts: ImportOptions) -> Tuple[float, float, float, float, float, float]:
    raw = getattr(opts, "_page_rotation_matrix", None)
    # Called once per transformed point (1.1 million times on a 550k-path
    # sheet).  The six floats are memoized against the identity of the raw
    # matrix object, so a page that installs a new matrix is re-read and the
    # values are exactly what the conversion below produced.
    cached = getattr(opts, "_page_matrix_values_cache", None)
    if cached is not None and cached[0] is raw:
        return cached[1]
    values = _IDENTITY_PAGE_MATRIX
    if raw and len(raw) >= 6:
        try:
            values = tuple(float(value) for value in raw[:6])
        except (TypeError, ValueError):
            values = _IDENTITY_PAGE_MATRIX
    try:
        opts._page_matrix_values_cache = (raw, values)
    except AttributeError:
        pass
    return values


def _transform_pdf_direction(
    direction: Tuple[float, float], opts: Optional[ImportOptions] = None
) -> Tuple[float, float]:
    dx, dy = float(direction[0]), float(direction[1])
    if opts is not None:
        a, b, c, d, _e, _f = _page_matrix_values(opts)
        dx, dy = a * dx + c * dy, b * dx + d * dy
        if opts.flip_y:
            dy = -dy
    else:
        # Historical callers supply an unrotated PDF direction.  FreeCAD is
        # Y-up, so preserve the established PDF Y-down conversion.
        dy = -dy
    return dx, dy


def _to_fc(xy: Tuple[float, float], page_h: float,
           opts: ImportOptions, scale: float) -> "Vector":
    """Transform a PDF coordinate pair into a FreeCAD Vector."""
    pair = _sheet_xy(xy)
    if pair is None:
        x, y = float(xy[0]), float(xy[1]) if len(xy) > 1 else 0.0
    else:
        x, y = pair
    a, b, c, d, e, f = _page_matrix_values(opts)
    x, y = a * x + c * y + e, b * x + d * y + f
    if opts.flip_y:
        y = page_h - y
    return _v(x * scale, y * scale, 0)


# ──────────────────────────────────────────────────────────────────────
# Cubic Bezier evaluation  (SAFE — never mutates vectors)
# ──────────────────────────────────────────────────────────────────────
def _bezier_point(p0: "Vector", p1: "Vector", p2: "Vector",
                  p3: "Vector", t: float) -> "Vector":
    """De Casteljau evaluation of cubic Bézier at parameter t ∈ [0,1].

    FreeCAD.Vector.multiply() is **in-place** and returns None, so we
    must use the ``*`` and ``+`` operators which return new Vectors.
    """
    u = 1.0 - t
    # B(t) = (1-t)^3·P0 + 3(1-t)^2·t·P1 + 3(1-t)·t^2·P2 + t^3·P3
    return (p0 * (u * u * u)
            + p1 * (3.0 * u * u * t)
            + p2 * (3.0 * u * t * t)
            + p3 * (t * t * t))


# ──────────────────────────────────────────────────────────────────────
# Circle / arc fitting  (Kåsa algebraic fit)
# ──────────────────────────────────────────────────────────────────────
def _circle_fit(points: List["Vector"]) -> Tuple["Vector", float, float]:
    """Return (center, radius, rms_error) via Kåsa algebraic circle fit."""
    n = len(points)
    if n < 3:
        raise ValueError("Need ≥ 3 points")
    sx  = sum(p.x for p in points)
    sy  = sum(p.y for p in points)
    sx2 = sum(p.x * p.x for p in points)
    sy2 = sum(p.y * p.y for p in points)
    sxy = sum(p.x * p.y for p in points)
    sz  = sum(p.x * p.x + p.y * p.y for p in points)
    sxz = sum(p.x * (p.x * p.x + p.y * p.y) for p in points)
    syz = sum(p.y * (p.x * p.x + p.y * p.y) for p in points)

    A = [[sx, sy, n], [sx2, sxy, sx], [sxy, sy2, sy]]
    B = [sz, sxz, syz]

    def det3(m):
        return (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
              - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
              + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))

    D = det3(A)
    if abs(D) < 1e-12:
        raise ValueError("Singular matrix in circle fit")

    A1 = [[B[0], A[0][1], A[0][2]], [B[1], A[1][1], A[1][2]], [B[2], A[2][1], A[2][2]]]
    A2 = [[A[0][0], B[0], A[0][2]], [A[1][0], B[1], A[1][2]], [A[2][0], B[2], A[2][2]]]
    A3 = [[A[0][0], A[0][1], B[0]], [A[1][0], A[1][1], B[1]], [A[2][0], A[2][1], B[2]]]

    a = det3(A1) / D
    b = det3(A2) / D
    c = det3(A3) / D
    cx, cy = 0.5 * a, 0.5 * b
    r = math.sqrt(max(0, c + cx * cx + cy * cy))
    center = _v(cx, cy, 0)
    rms = math.sqrt(sum((_len2d(p, center) - r) ** 2 for p in points) / n)
    return center, r, rms


def _arc_from_cubic(p0, p1, p2, p3, opts: ImportOptions):
    """If cubic ≈ circular arc, return (start, mid, end) for Part.Arc."""
    if not opts.detect_arcs:
        return None
    m = max(3, opts.arc_sampling_pts)
    if m % 2 == 0:
        m += 1
    tvals = [i / (m - 1) for i in range(m)]
    pts = [_bezier_point(p0, p1, p2, p3, t) for t in tvals]
    try:
        center, r, rms = _circle_fit(pts)
    except ValueError:
        return None
    if rms > opts.arc_fit_tol_mm:
        return None

    # Guard against fits that only look good on average.
    max_err = max(abs(_len2d(p, center) - r) for p in pts)
    if max_err > max(opts.arc_fit_tol_mm * 1.8, r * 0.008):
        return None

    v0 = p0 - center
    v3 = p3 - center
    if v0.Length < ZERO_TOL or v3.Length < ZERO_TOL:
        return None
    a0 = math.atan2(v0.y, v0.x)
    a3 = math.atan2(v3.y, v3.x)
    d = a3 - a0
    while d <= -math.pi:
        d += 2 * math.pi
    while d > math.pi:
        d -= 2 * math.pi
    if abs(d) * 180.0 / math.pi < opts.min_arc_angle_deg:
        return None

    # Midpoint must align with the selected minor sweep.
    pmid = pts[len(pts) // 2]
    vm = pmid - center
    if vm.Length < ZERO_TOL:
        return None
    am = math.atan2(vm.y, vm.x)
    expected_mid = _normalize_angle(a0 + (d * 0.5))
    mid_diff = abs(_normalize_angle(am - expected_mid))
    if mid_diff > (math.pi / 4.0):
        return None

    # Tangents at cubic endpoints should be close to perpendicular to the
    # radius vector for a true circular arc.
    t0 = p1 - p0
    t3 = p3 - p2
    for tan, rad in ((t0, v0), (t3, v3)):
        if tan.Length <= ZERO_TOL or rad.Length <= ZERO_TOL:
            continue
        cosang = abs((tan.x * rad.x + tan.y * rad.y) / (tan.Length * rad.Length))
        if cosang > 0.35:
            return None

    return (p0, pmid, p3)


# ──────────────────────────────────────────────────────────────────────
# Edge / wire / face builders
# ──────────────────────────────────────────────────────────────────────
def _edge_line(p1: "Vector", p2: "Vector"):
    """Part.Edge from two points; returns None if degenerate."""
    try:
        if _len2d(p1, p2) <= ZERO_TOL:
            return None
        return Part.LineSegment(p1, p2).toShape()
    except (RuntimeError, ValueError, TypeError):
        return None


def _edge_arc(p1: "Vector", pmid: "Vector", p2: "Vector"):
    try:
        return Part.Arc(p1, pmid, p2).toShape()
    except (RuntimeError, ValueError, TypeError):
        return None


def _normalize_angle(angle: float) -> float:
    """Normalize angle to (-pi, pi]."""
    while angle <= -math.pi:
        angle += 2.0 * math.pi
    while angle > math.pi:
        angle -= 2.0 * math.pi
    return angle


def _polyline_run_is_smooth(verts: List["Vector"], max_turn_deg: float = 60.0) -> bool:
    """Return True when a run behaves like a smooth arc candidate.

    Rejects runs with hard corners or turn-direction reversals that commonly
    produce false giant arcs when circle-fitting mixed corner+line geometry.
    """
    if len(verts) < 5:
        return False

    max_turn = math.radians(max_turn_deg)
    prev_sign = 0
    valid_turns = 0

    for i in range(1, len(verts) - 1):
        a = verts[i] - verts[i - 1]
        b = verts[i + 1] - verts[i]
        ax, ay = a.x, a.y
        bx, by = b.x, b.y

        la = math.hypot(ax, ay)
        lb = math.hypot(bx, by)
        if la <= ZERO_TOL or lb <= ZERO_TOL:
            continue

        cross = ax * by - ay * bx
        dot = ax * bx + ay * by
        turn = abs(math.atan2(cross, dot))
        if turn > max_turn:
            return False

        sign = 1 if cross > 1e-9 else (-1 if cross < -1e-9 else 0)
        if sign != 0:
            if prev_sign != 0 and sign != prev_sign:
                return False
            prev_sign = sign

        valid_turns += 1

    return valid_turns >= 2


def _source_line_cubic_commands(items):
    """Read finite explicit source coordinates without rounding or changing them."""
    if not isinstance(items, (list, tuple)) or not items:
        return None
    def point(value):
        try:
            if isinstance(value, (tuple, list)):
                if len(value) != 2:
                    return None
                coordinates = value
            else:
                coordinates = (value.x, value.y)
            if any(type(n) not in (int, float) or not math.isfinite(n)
                   for n in coordinates):
                return None
            return tuple(coordinates)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None

    commands = []
    for item in items:
        if not isinstance(item, (tuple, list)) or not item:
            return None
        if not isinstance(item[0], str):
            return None
        expected = {"l": 3, "c": 5}.get(item[0])
        if expected is None or len(item) != expected:
            return None
        coordinates = tuple(point(p) for p in item[1:])
        if any(p is None for p in coordinates):
            return None
        commands.append((item[0], coordinates))
    return commands


def _source_fill_without_retraced_bridge(path_group):
    """Cancel an exact opposite fill bridge, including PDF's implicit closer.

    A->B, a closed boundary B...B, B->A has that boundary's even-odd fill.
    The final B->A may be an explicit command or PDF's implicit fill closure.
    Original inner commands, paint, and source dictionary remain unchanged.
    """
    items = path_group.get("items", [])
    if (path_group.get("type") != "f"
            or path_group.get("even_odd") is not True
            or path_group.get("fill") is None
            or path_group.get("color") is not None
            or path_group.get("stroke") is not None):
        return items, None
    commands = _source_line_cubic_commands(items)
    if commands is None or len(commands) < 3:
        return items, None

    first, last = commands[0], commands[-1]
    if first[0] != "l":
        return items, None
    a, b = first[1]
    if a == b:
        return items, None
    explicit = last[0] == "l" and last[1] == (b, a)
    stop = len(items) - 1 if explicit else len(items)
    current = b
    boundary = commands[1:stop]
    visited = {b}
    for index, (_kind, coordinates) in enumerate(boundary):
        if coordinates[0] != current:
            return items, None
        current = coordinates[-1]
        if index < len(boundary) - 1:
            # A second loop must not be merged into the first native face.
            if current in visited:
                return items, None
            visited.add(current)
    if current != b:
        return items, None

    canonical = json.dumps(commands, separators=(",", ":"), allow_nan=False)
    proof = {
        "schema": "bcs.freecad.source-fill-boundary/1",
        "policy": "cancel_exact_opposite_fill_bridge",
        "source_paint_order": path_group.get("seqno"),
        "fill_rule": "even_odd",
        "source_commands_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "source_item_count": len(items),
        "retained_item_range": [1, stop],
        "retained_item_range_convention": "zero_based_half_open",
        "cancelled_bridge": [list(a), list(b)],
        "closure_origin": ("explicit_reverse_command" if explicit
                           else "implicit_pdf_fill_closure"),
    }
    return items[1:stop], proof


def _source_closed_fill_boundary(path_group):
    """Prove an already closed fill independently of its stroke close flag."""
    items = path_group.get("items", [])
    if (path_group.get("type") not in ("f", "fs")
            or path_group.get("fill") is None
            or (path_group.get("closePath") is not None
                and path_group.get("closePath") is not False)
            or type(path_group.get("even_odd")) is not bool):
        return items, None
    commands = _source_line_cubic_commands(items)
    if commands is None or len(commands) < 2:
        return items, None
    start = current = commands[0][1][0]
    visited = {start}
    for index, (_kind, points) in enumerate(commands):
        last = index == len(commands) - 1
        if points[0] != current or (points[-1] in visited
                                   and not (last and points[-1] == start)):
            return items, None
        current = points[-1]
        visited.add(current)
    if current != start:
        return items, None
    try:
        from .PDFSourceFill import SourceFillError, _prove_simple, signed_source_area
    except ImportError:
        from PDFSourceFill import SourceFillError, _prove_simple, signed_source_area
    contour = tuple((kind, *points) for kind, points in commands)
    try:
        _prove_simple(contour, lambda: None)
        if signed_source_area(contour) == 0:
            return items, None
    except (SourceFillError, TypeError):
        # Legacy source hosts may lack an API used by the conservative proof.
        # No proof means the existing per-item fallback, never a page failure.
        return items, None
    canonical = json.dumps(commands, separators=(",", ":"), allow_nan=False)
    return items, {
        "schema": "bcs.freecad.source-fill-boundary/1",
        "policy": "retain_exact_closed_pdf_fill",
        "source_paint_order": path_group.get("seqno"),
        "fill_rule": "even_odd" if path_group["even_odd"] else "nonzero",
        "source_commands_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "source_item_count": len(items),
        "retained_item_range": [0, len(items)],
        "retained_item_range_convention": "zero_based_half_open",
        "closure_origin": "explicit_repeated_source_endpoint",
        "source_stroke_close_path": path_group.get("closePath"),
        "stroke_closure": "unchanged_source_close_path",
    }


def _source_collinear_zero_ink_fill(path_group):
    """Only original connected line points on one exact line prove no fill ink.

    Signed area alone cannot prove this: a self-crossing path can have opposite
    nonempty paint regions. Near-collinear points and cubic controls are refused.
    """
    if (path_group.get("type") not in ("f", "fs")
            or path_group.get("fill") is None
            or (path_group.get("closePath") is not None
                and type(path_group.get("closePath")) is not bool)
            or type(path_group.get("even_odd")) is not bool):
        return None
    commands = _source_line_cubic_commands(path_group.get("items", []))
    if commands is None or any(kind != "l" for kind, _points in commands):
        return None
    points = [commands[0][1][0]]
    for _kind, endpoints in commands:
        if endpoints[0] != points[-1]:
            return None
        points.append(endpoints[-1])
    from fractions import Fraction
    anchor = tuple(Fraction(value) for value in points[0])
    coordinates = [tuple(Fraction(value) for value in point) for point in points]
    direction = next((point for point in coordinates if point != anchor), anchor)
    dx, dy = direction[0] - anchor[0], direction[1] - anchor[1]
    if any((point[0] - anchor[0]) * dy != (point[1] - anchor[1]) * dx
           for point in coordinates):
        return None
    canonical = json.dumps(commands, separators=(",", ":"), allow_nan=False)
    return {
        "schema": "bcs.freecad.source-zero-ink-fill/1",
        "policy": "omit_exact_collinear_line_fill",
        "source_paint_order": path_group.get("seqno"),
        "fill_rule": "even_odd" if path_group["even_odd"] else "nonzero",
        "source_commands_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "source_item_count": len(commands),
        "source_stroke_close_path": path_group.get("closePath"),
        "proof_basis": "exact_rational_collinearity_of_all_original_connected_line_points",
        "visible_fill_ink_expected": False,
        "fill_omitted": True,
        "stroke_policy": "unchanged_source_stroke",
    }


def _source_implicit_fill_boundary(path_group):
    """Close one proved connected open PDF fill, without closing its stroke.

    Only explicit line/cubic endpoints establish connectivity. Native vertex
    ordering cannot authorize a connector, and separate loops are not merged.
    Native validity still has to establish that the resulting face is usable.
    """
    items = path_group.get("items", [])
    if (path_group.get("type") not in ("f", "fs")
            or path_group.get("fill") is None
            or path_group.get("closePath") not in (None, False)
            or type(path_group.get("even_odd")) is not bool):
        return items, None
    commands = _source_line_cubic_commands(items)
    if commands is None or len(commands) < 2:
        return items, None
    start = current = commands[0][1][0]
    visited = {start}
    for _kind, points in commands:
        if points[0] != current or points[-1] in visited:
            return items, None
        current = points[-1]
        visited.add(current)
    canonical = json.dumps(commands, separators=(",", ":"), allow_nan=False)
    proof = {
        "schema": "bcs.freecad.source-fill-boundary/1",
        "policy": "close_connected_pdf_fill",
        "source_paint_order": path_group.get("seqno"),
        "fill_rule": "even_odd" if path_group["even_odd"] else "nonzero",
        "source_commands_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "source_item_count": len(items),
        "retained_item_range": [0, len(items)],
        "retained_item_range_convention": "zero_based_half_open",
        "closure_origin": "implicit_pdf_fill_closure",
        "fill_closing_segment": [list(current), list(start)],
        "stroke_closure": "unchanged_open_source",
    }
    return list(items) + [("l", current, start)], proof


class DrawingGeometryFailure(Exception):
    """A requested source drawing could not become valid native geometry."""


class DrawingCleanupFailure(RuntimeError):
    """Failed drawing objects could not be proven absent; roll back the run."""


def _require_valid_drawing_shape(shape, context):
    try:
        valid = not shape.isNull() and shape.isValid()
    except Exception as exc:
        raise DrawingGeometryFailure("Native drawing %s validity could not be checked" % context) from exc
    if valid is not True:
        raise DrawingGeometryFailure("Native drawing %s is null or invalid" % context)
    return shape


def _source_fill_boundary_edges(items, page_h, opts, scale):
    """Build every retained source line/cubic without length or curve fitting."""
    edges = []
    for item in items:
        try:
            points = [_to_fc(_xy(value), page_h, opts, scale) for value in item[1:]]
            if item[0] == "l" and len(points) == 2:
                edge = Part.LineSegment(*points).toShape()
            elif item[0] == "c" and len(points) == 4:
                curve = Part.BezierCurve()
                curve.setPoles(points)
                edge = curve.toShape()
            else:
                raise DrawingGeometryFailure("Source fill boundary has an unsupported command")
        except (RuntimeError, ValueError, TypeError) as exc:
            raise DrawingGeometryFailure("Source fill boundary construction failed") from exc
        edges.append(_require_valid_drawing_shape(edge, "source fill edge"))
    return edges


def _make_shape_obj(edges: List, closed: bool, make_face: bool, fc_doc=None):
    """Build a valid native wire/face; never substitute a wire for a failed fill."""
    if not edges:
        return None
    doc = fc_doc or FreeCAD.ActiveDocument
    try:
        wire = Part.Wire(edges)
        if closed and not wire.isClosed():
            if wire.Vertexes:
                p0 = wire.Vertexes[0].Point
                pN = wire.Vertexes[-1].Point
                if _len2d(_v(p0.x, p0.y), _v(pN.x, pN.y)) > ZERO_TOL:
                    closer = Part.LineSegment(pN, p0).toShape()
                    wire = Part.Wire(edges + [closer])
        _require_valid_drawing_shape(wire, "wire")
        if make_face:
            if not wire.isClosed():
                raise DrawingGeometryFailure("Native drawing fill has an open boundary")
            shape = _require_valid_drawing_shape(Part.Face(wire), "face")
            name = "Face"
        else:
            shape, name = wire, "Wire"
    except (RuntimeError, ValueError, TypeError) as exc:
        raise DrawingGeometryFailure("Native drawing construction failed") from exc
    obj = doc.addObject("Part::Feature", name)
    try:
        obj.Shape = shape
        _require_valid_drawing_shape(obj.Shape, "stored " + name)
    except DrawingGeometryFailure:
        # Never leave the refused shape behind for the caller to trip over.
        _discard_host_objects(doc, [obj])
        raise
    return obj


# Wall-clock budgets for painting self-crossing fills by their fill rule. One
# item may take WINDING_FILL_ITEM_SECONDS; all such items on one page together
# WINDING_FILL_PAGE_SECONDS. Past either, the item steps down exactly as it
# did before (outline plus a reported item, "winding fill budget exceeded")
# and the page continues: one hard boundary must never cost the page its
# import timeout.
WINDING_FILL_ITEM_SECONDS = 20.0
WINDING_FILL_PAGE_SECONDS = 60.0


def _make_winding_fill_obj(edges: List, even_odd: bool, fc_doc, face_failure, cancel=lambda: False,
                           budget_s=None):
    """A closed fill OCC could not face, painted by its own fill rule.

    Returns ``(obj, receipt)``. When the painted cells cannot be proved and
    built within ``budget_s`` seconds, the original face failure is raised
    again (with the reason), so the item steps down exactly as it did before.
    """
    try:
        from .PDFWindingFill import BUDGET_REASON, try_painted_region
    except ImportError:
        from PDFWindingFill import BUDGET_REASON, try_painted_region
    if budget_s is not None and not budget_s > 0:
        raise DrawingGeometryFailure(
            "%s; not paintable by its fill rule either: %s: this page's %g s for such fills is used up"
            % (face_failure, BUDGET_REASON, WINDING_FILL_PAGE_SECONDS)) from face_failure
    region, receipt, reason = try_painted_region(edges, even_odd, Part, Vector, cancel, budget_s)
    if region is None:
        raise DrawingGeometryFailure(
            "%s; not paintable by its fill rule either: %s" % (face_failure, reason)) from face_failure
    doc = fc_doc or FreeCAD.ActiveDocument
    obj = doc.addObject("Part::Feature", "WindingRuleFill")
    try:
        obj.Shape = region
        _require_valid_drawing_shape(obj.Shape, "stored winding-rule fill")
        obj.addProperty("App::PropertyString", "PDFWindingRuleFillJSON", "PDF Source")
        obj.PDFWindingRuleFillJSON = json.dumps(receipt, sort_keys=True)
    except (DrawingGeometryFailure, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        _discard_host_objects(doc, [obj])
        if isinstance(exc, DrawingGeometryFailure):
            raise
        raise DrawingGeometryFailure("Winding-rule fill could not be stored") from exc
    return obj, receipt


def _make_visual_fill_obj(path_group, fc_doc, transform, scale, source_sha, page_num):
    """A closed curve fill the winding painter refused, drawn display-only.

    The painter keeps its work limits; a curved boundary flattened past them
    still has a source fill rule. Qt resolves the crossings by that rule
    (Codex's ``visual_closed_curve_fill``); the result is polygonal, so it is
    display-only, never a source-exact boundary, never extruded, and the
    caller reports it as a step-down. Returns ``(obj, receipt)``, or
    ``(None, None)`` when it cannot be built: the caller then steps the item
    down exactly as before. Raises no geometry error.
    """
    try:
        from .PDFSourceFill import visual_closed_curve_fill
    except ImportError:
        from PDFSourceFill import visual_closed_curve_fill
    even_odd = path_group.get("even_odd")
    commands = _source_line_cubic_commands(path_group.get("items"))
    doc = fc_doc or FreeCAD.ActiveDocument
    obj = None
    try:
        shape = visual_closed_curve_fill(commands, even_odd, Part, transform, scale)
        if shape is None:
            return None, None
        receipt = {
            "representation": "polygonal_winding_fill",
            "source_pdf_sha256": source_sha,
            "source_page": int(page_num),
            "source_paint_order": _finite_json(path_group.get("seqno")),
            "source_commands_sha256": hashlib.sha256(json.dumps(
                commands, separators=(",", ":")).encode("utf-8")).hexdigest(),
            "fill_rule": "even_odd" if even_odd else "nonzero",
            "native_area": float(shape.Area),
        }
        obj = doc.addObject("Part::Feature", "PDF_Visual_Fill")
        obj.Shape = shape
        # visual_closed_curve_fill already proved the face valid and checked
        # its area. A second full validity check of thousands of polygon
        # edges costs as much again; storing it can only raise or leave it empty.
        if obj.Shape.isNull():
            raise DrawingGeometryFailure("Polygonal winding fill was not stored")
        obj.addProperty("App::PropertyBool", "PDFDisplayOnlyGeometry", "PDF Source")
        obj.PDFDisplayOnlyGeometry = True
        obj.addProperty("App::PropertyString", "PDFVisualFillJSON", "PDF Source")
        obj.PDFVisualFillJSON = json.dumps(receipt, sort_keys=True)
    except (DrawingGeometryFailure, ImportError, RuntimeError, ValueError, TypeError,
            AttributeError, OverflowError):
        if obj is not None:
            _discard_host_objects(doc, [obj])
        return None, None
    return obj, receipt


def _record_winding_rule_fill(opts: ImportOptions, page_num: int, path_group, obj, receipt) -> None:
    """List a self-crossing fill painted by its fill rule (delivered, not degraded)."""
    report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(report_extra, dict):
        report_extra = opts._report_extra = {}
    block = report_extra.setdefault("winding_rule_fills", [])
    block.append(dict(
        {key: receipt[key] for key in (
            "policy", "fill_rule", "boundary_edge_count", "arrangement_cell_count",
            "painted_cell_count", "cell_winding_histogram", "unsampled_sliver_cells",
            "unsampled_sliver_area", "implicit_closing_segment", "native_area", "delivery")},
        page=int(page_num), source_paint_order=_finite_json(path_group.get("seqno")),
        created_entity_id=str(getattr(obj, "Name", "") or "")))


def _discard_host_objects(doc, objects, parent=None) -> List[str]:
    """Remove only owned item objects and prove absence before any step-down.

    A refused removal, unreadable absence or changed ownership is fatal. It
    must escape the geometry fallback into the existing transaction rollback.
    """
    removed = []
    errors = []
    for host_obj in reversed([obj for obj in (objects or []) if obj is not None]):
        try:
            name = str(getattr(host_obj, "Name", "") or "")
            if not name:
                raise ValueError("owned object has no stable name")
            current = doc.getObject(name)
        except Exception as exc:
            errors.append("owned object lookup: %s" % exc)
            continue
        if current is not None and current is not host_obj:
            errors.append("owned object identity changed for %s" % name)
            continue  # Never remove an original/replacement that reused a name.
        if parent is not None:
            try:
                if host_obj in list(getattr(parent, "Group", []) or []):
                    parent.removeObject(host_obj)
            except Exception as exc:
                errors.append("parent removal(%s): %s" % (name, exc))
        if current is not None:
            try:
                doc.removeObject(name)
            except Exception as exc:
                errors.append("document removal(%s): %s" % (name, exc))
        try:
            if doc.getObject(name) is not None:
                errors.append("owned object remains live: %s" % name)
            else:
                removed.append(name)
        except Exception as exc:
            errors.append("absence readback(%s): %s" % (name, exc))
        if parent is not None:
            try:
                if host_obj in list(getattr(parent, "Group", []) or []):
                    errors.append("owned object remains in parent: %s" % name)
            except Exception as exc:
                errors.append("parent absence readback(%s): %s" % (name, exc))
    if errors:
        raise DrawingCleanupFailure("Native drawing item cleanup failed: %s" % "; ".join(errors))
    return removed


def _edges_have_nonfinite_points(edges) -> bool:
    """True when any readable edge vertex is NaN or infinite."""
    for edge in edges:
        try:
            points = [vertex.Point for vertex in edge.Vertexes]
        except (AttributeError, RuntimeError, TypeError):
            continue
        for point in points:
            try:
                coords = (float(point.x), float(point.y), float(getattr(point, "z", 0.0)))
            except (AttributeError, TypeError, ValueError, OverflowError):
                return True
            if not all(math.isfinite(value) for value in coords):
                return True
    return False


def _outline_closing_edge(edges):
    """The edge a closed source path implies between its last and first point."""
    try:
        first = edges[0].Vertexes[0].Point
        last = edges[-1].Vertexes[-1].Point
    except (AttributeError, IndexError, RuntimeError, TypeError):
        return None
    try:
        if _len2d(_v(first.x, first.y), _v(last.x, last.y)) <= ZERO_TOL:
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    return _edge_line(last, first)


def _attach_source_fill_boundary(obj, proof, page_num, page_h, opts, scale, pdf_path):
    digest = str(getattr(opts, "_pdf_sha256", "") or "")
    if not digest:
        digest = _pdf_file_sha256(pdf_path)
        opts._pdf_sha256 = digest
    receipt = dict(proof, source_pdf_sha256=digest, source_page=int(page_num),
                   source_page_height=float(page_h), coordinate_scale=float(scale),
                   page_rotation_matrix=list(_page_matrix_values(opts)), flip_y=bool(opts.flip_y),
                   boundary_representation="original_lines_and_cubic_bezier_controls")
    if proof.get("policy") == "close_connected_pdf_fill":
        receipt["boundary_representation"] = "original_lines_and_cubic_bezier_controls_plus_pdf_fill_closure"
    obj.addProperty("App::PropertyString", "PDFSourceFillBoundaryJSON", "PDF Source")
    obj.PDFSourceFillBoundaryJSON = json.dumps(receipt, sort_keys=True)
    if json.loads(obj.PDFSourceFillBoundaryJSON) != receipt:
        raise DrawingGeometryFailure("Source fill-boundary provenance was not retained")
    return receipt


def _normalize_model3d_mode(raw) -> str:
    mode = str(raw or "off").strip().lower().replace("-", "_").replace(" ", "_")
    if mode in {"yes", "true", "on", "auto_if_evidence"}:
        return "auto"
    if mode in {"closed", "closed_shapes", "extrude_closed_shapes", "force"}:
        return "extrude"
    if mode in {"auto", "extrude"}:
        return mode
    return "off"


def _model3d_depth_units(opts: ImportOptions) -> float:
    try:
        depth = float(getattr(opts, "model3d_depth_mm", 3.175) or 3.175)
    except (TypeError, ValueError):
        depth = 3.175
    return max(0.0, depth)


def _model3d_should_extrude(
    opts: ImportOptions,
    *,
    is_closed: bool,
    fill,
    face_area: float,
    page_area: float,
) -> bool:
    mode = _normalize_model3d_mode(getattr(opts, "model3d_mode", "off"))
    if mode == "off" or not is_closed:
        return False
    if _model3d_depth_units(opts) <= 0.0:
        return False
    if face_area <= 1e-6:
        return False
    # Skip full-page paper/background fills and border frames.
    if page_area > 1e-6 and face_area / page_area >= 0.80:
        return False
    if mode == "auto":
        if not bool(getattr(opts, "_model3d_intent_feasible", False)):
            return False
        # Auto is deliberately conservative: only extrude filled closed
        # regions when the drawing text supplies third-dimension evidence.
        return fill is not None
    return True


def _make_model3d_obj(edges: List, fc_doc=None):
    if not edges:
        return None
    doc = fc_doc or FreeCAD.ActiveDocument
    try:
        wire = Part.Wire(edges)
        if not wire.isClosed() and wire.Vertexes:
            p0 = wire.Vertexes[0].Point
            pN = wire.Vertexes[-1].Point
            if _len2d(_v(p0.x, p0.y), _v(pN.x, pN.y)) > ZERO_TOL:
                closer = Part.LineSegment(pN, p0).toShape()
                wire = Part.Wire(edges + [closer])
        if not wire.isClosed():
            return None
        face = Part.Face(wire)
        if face.Area <= 1e-6:
            return None
        obj = doc.addObject("Part::Feature", "PDF_3D_Solid")
        obj.Shape = face
        return obj
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return None


def _extrude_model3d_obj(obj, opts: ImportOptions) -> bool:
    if obj is None:
        return False
    try:
        depth = _model3d_depth_units(opts)
        obj.Shape = obj.Shape.extrude(Vector(0, 0, depth))
        return True
    except (RuntimeError, ValueError, TypeError, AttributeError) as e:
        _warn(f"3D extrusion failed: {e}")
        return False


def _persist_geometry_style_metadata(
    obj,
    stroke_rgb,
    fill_rgb,
    width,
    dashes,
    opts: ImportOptions,
) -> bool:
    """Persist the *effective* view style App-side so it survives a headless save.

    FreeCADCmd has no ViewObject and writes no GuiDocument.xml, so everything
    ``_apply_style`` puts on the view is lost on GUI open (dashed lines render
    solid, weights flatten to 2 px, colours default).  These four properties are
    the same contract text already carries in ``PDFText*`` and are read back by
    ``PDFStyleRestore`` when the document opens in the GUI.

    ``PDFLineWidthPt`` is 0.0 and ``PDFDashPattern`` is "" whenever the import
    options disabled that mapping, so the restore reproduces the same look the
    GUI import produced.  Never raises: hosts without ``addProperty`` are skipped.
    """
    add_property = getattr(obj, "addProperty", None)
    if not callable(add_property):
        return False
    try:
        width_pt = float(width) if (opts.assign_linewidth and width is not None) else 0.0
        if width_pt != width_pt or width_pt < 0.0:
            width_pt = 0.0
    except (TypeError, ValueError):
        width_pt = 0.0
    dash_metadata = ""
    try:
        if opts.map_dashes and dashes and len(dashes) >= 2 and all(d > 0 for d in dashes):
            dash_metadata = ",".join(format(float(d), ".9g") for d in dashes)
    except (TypeError, ValueError):
        dash_metadata = ""
    values = (
        ("App::PropertyString", "PDFStrokeRGB", _format_color_metadata(stroke_rgb)),
        ("App::PropertyString", "PDFFillRGB", _format_color_metadata(fill_rgb)),
        ("App::PropertyFloat", "PDFLineWidthPt", width_pt),
        ("App::PropertyString", "PDFDashPattern", dash_metadata),
    )
    try:
        properties = set(getattr(obj, "PropertiesList", []) or [])
        for property_kind, property_name, property_value in values:
            if property_name not in properties:
                add_property(property_kind, property_name, "PDF Import")
                properties.add(property_name)
            setattr(obj, property_name, property_value)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return False
    return True


def _record_geometry_style_evidence(opts: ImportOptions, *, persisted: bool, view_styled: bool) -> None:
    """Count what really happened so the import report cannot claim GUI style headless."""
    try:
        if persisted:
            opts._geometry_style_app_objects = int(
                getattr(opts, "_geometry_style_app_objects", 0) or 0
            ) + 1
        if view_styled:
            opts._geometry_style_view_objects = int(
                getattr(opts, "_geometry_style_view_objects", 0) or 0
            ) + 1
    except (AttributeError, TypeError, ValueError):
        pass


def _geometry_style_report_payload(opts: ImportOptions) -> Dict[str, Any]:
    """Report block: is geometry look persisted App-side, and was a GUI view styled?"""
    app_objects = int(getattr(opts, "_geometry_style_app_objects", 0) or 0)
    view_objects = int(getattr(opts, "_geometry_style_view_objects", 0) or 0)
    if app_objects == 0 and view_objects == 0:
        verification = "no_geometry_style_applied"
    elif view_objects >= app_objects and view_objects > 0:
        verification = "gui_view_and_app_metadata"
    elif view_objects > 0:
        verification = "mixed_view_and_app_metadata"
    else:
        verification = "headless_app_metadata"
    return {
        "app_metadata_objects": app_objects,
        "view_styled_objects": view_objects,
        "style_verification": verification,
        "view_style_verified": verification == "gui_view_and_app_metadata",
    }


def _apply_planar_fill_material(obj, view, fill_rgb):
    """Display planar PDF ink without CAD lighting darkening its source color.

    A native emissive material survives FCStd save/reopen without a custom view
    provider. Solids and non-XY faces retain the ordinary shaded CAD material.
    Source RGB remains recorded independently in PDFFillRGB.
    """
    shape = getattr(obj, "Shape", None)
    if shape is None or not shape.Faces or shape.Solids:
        return False
    if float(shape.BoundBox.ZLength) > ZERO_TOL:
        return False
    if hasattr(view, "ShapeAppearance"):
        materials = list(view.ShapeAppearance)
        target = "ShapeAppearance"
    elif hasattr(view, "ShapeMaterial"):
        materials = [view.ShapeMaterial]
        target = "ShapeMaterial"
    else:
        return False
    if not materials:
        return False
    for material in materials:
        material.AmbientColor = (0.0, 0.0, 0.0)
        material.DiffuseColor = (0.0, 0.0, 0.0)
        material.SpecularColor = (0.0, 0.0, 0.0)
        material.EmissiveColor = tuple(fill_rgb)
        material.Shininess = 0.0
    setattr(view, target, materials if target == "ShapeAppearance" else materials[0])
    return True


def _apply_planar_outline_display(obj, view, stroke_rgb, fill_rgb):
    """Keep an editable planar face without inventing a PDF fill.

    Closed source strokes may be delivered as native faces. FreeCAD's default
    Flat Lines mode paints their interiors gray even when the PDF has no fill.
    Only the display changes; stroked/fill geometry and source colors remain.
    """
    if stroke_rgb is None or fill_rgb is not None:
        return False
    shape = getattr(obj, "Shape", None)
    if shape is None or not shape.Faces or shape.Solids:
        return False
    if float(shape.BoundBox.ZLength) > ZERO_TOL:
        return False
    view.DisplayMode = "Wireframe"
    return True


def _apply_style(
    obj,
    stroke_rgb,
    fill_rgb,
    width,
    dashes,
    opts: ImportOptions,
    *,
    persist_metadata: bool = True,
):
    """Set source stroke/fill color, line width, and dash style on a ViewObject.

    The same style is persisted App-side first (``PDFStrokeRGB`` / ``PDFFillRGB``
    / ``PDFLineWidthPt`` / ``PDFDashPattern``) so a headless FreeCADCmd save keeps
    the contract and ``PDFStyleRestore`` can re-apply it on GUI open.  Pass
    ``persist_metadata=False`` from that restore path (metadata already there).
    """
    persisted = False
    if persist_metadata:
        persisted = _persist_geometry_style_metadata(
            obj, stroke_rgb, fill_rgb, width, dashes, opts
        )
    view_styled = False
    try:
        vo = obj.ViewObject
        if vo is None:
            raise AttributeError("headless host: no ViewObject")
        view_styled = True
        visible_rgb = stroke_rgb or fill_rgb
        if visible_rgb is not None:
            try:
                vo.LineColor = visible_rgb
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
            try:
                vo.PointColor = visible_rgb
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
        if fill_rgb is not None:
            try:
                vo.ShapeColor = fill_rgb
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
            try:
                _apply_planar_fill_material(obj, vo, fill_rgb)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                # Older view providers may expose only the original color.
                # Keep their source-colored material rather than failing import.
                pass
            if stroke_rgb is None:
                try:
                    proof = json.loads(getattr(obj, "PDFSourceFillBoundaryJSON", "{}"))
                    winding_fill = bool(getattr(obj, "PDFWindingRuleFillJSON", ""))
                    visual_fill = bool(getattr(obj, "PDFVisualFillJSON", ""))
                    clipped_stroke = getattr(obj, "PDFStrokeClipBoundsPt", None)
                    tiling_pattern = hasattr(obj, "PDFPatternPaintOrder")
                    if tiling_pattern or winding_fill or visual_fill or clipped_stroke or proof.get("policy") in {
                            "close_connected_pdf_fill", "retain_exact_closed_pdf_fill"}:
                        # This face boundary is fill only; any genuine source
                        # stroke is a separate styled object, including caps.
                        # Persisted provenance also applies this on GUI reopen.
                        # A winding-rule fill's cell edges and a polygonal
                        # fill's polygon edges are never a stroke.
                        display_kind = ("tiling pattern" if tiling_pattern
                                        else "winding-rule fill" if winding_fill
                                        else "polygonal winding fill" if visual_fill
                                        else "clipped stroke" if clipped_stroke
                                        else "implicit fill" if proof["policy"] == "close_connected_pdf_fill"
                                        else "fill-only")
                        try:
                            vo.DisplayMode = "Shaded"
                            if vo.DisplayMode != "Shaded":
                                raise DrawingGeometryFailure("Native %s display was not retained" % display_kind)
                        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                            raise DrawingGeometryFailure("Native %s display could not be set" % display_kind) from exc
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    pass
        else:
            try:
                _apply_planar_outline_display(obj, vo, stroke_rgb, fill_rgb)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass
        if opts.assign_linewidth and width is not None:
            try:
                # width from get_drawings() is in PDF points (1 pt = 1/72 in).
                # FreeCAD LineWidth is in screen pixels at ~96 dpi.
                # 1 pt ≈ 1.333 px at 96 dpi.  Preserve relative variation;
                # use a 1 px floor so hairlines stay visible without inflating
                # heavier lines that carry structural meaning.
                lw_px = float(width) * (96.0 / 72.0)
                vo.LineWidth = max(1.0, round(lw_px, 1))
            except (TypeError, ValueError, AttributeError):
                vo.LineWidth = 1.0
        else:
            try:
                vo.LineWidth = 1.0
            except (AttributeError, RuntimeError):
                pass
        if opts.map_dashes and dashes and len(dashes) >= 2:
            if all(d > 0 for d in dashes):
                if len(dashes) == 2:
                    # [dash, gap] → simple dashed
                    vo.DrawStyle = "Dashed"
                elif len(dashes) >= 4:
                    # [dash, gap, dot, gap] → center line / dashdot
                    vo.DrawStyle = "Dashdot"
                elif len(dashes) == 3:
                    vo.DrawStyle = "Dashdot"
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    if persist_metadata:
        _record_geometry_style_evidence(
            opts, persisted=persisted, view_styled=view_styled
        )


def _make_group(parent, label: str, fc_doc=None):
    doc = fc_doc or FreeCAD.ActiveDocument
    grp = doc.addObject("App::DocumentObjectGroup", label)
    parent.addObject(grp)
    return grp


_temp_files: List[str] = []

def _register_temp_cleanup(path: str):
    """Track a temp file for later cleanup."""
    _temp_files.append(path)

def cleanup_temp_files():
    """Remove temp raster images from previous imports."""
    removed = 0
    for p in list(_temp_files):
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed += 1
            _temp_files.remove(p)
        except OSError:
            pass
    if removed:
        _msg(f"Cleaned up {removed} temporary raster image(s)")

def _ensure_doc():
    doc = FreeCAD.ActiveDocument
    if doc is None:
        doc = FreeCAD.newDocument("PDF_Import")
    # Note: temp file cleanup is deferred to explicit calls, not run
    # automatically here, to avoid deleting images still referenced by
    # Image::ImagePlane objects from the previous import.
    return doc


# ──────────────────────────────────────────────────────────────────────
# Path item parsing helpers  (handles all PyMuPDF item formats)
# ──────────────────────────────────────────────────────────────────────
def _parse_point(data) -> Tuple[float, float]:
    """Parse a moveto / lineto data payload → (x, y)."""
    if len(data) == 1:
        return _xy(data[0])
    if len(data) >= 2:
        if _is_point(data[0]):
            return _xy(data[0])
        return float(data[0]), float(data[1])
    return 0.0, 0.0


def _parse_cubic(data) -> Tuple[Tuple[float, float], ...]:
    """Parse curveto data → ((x1,y1), (x2,y2), (x3,y3))."""
    if len(data) == 3 and all(_is_point(d) for d in data):
        return _xy(data[0]), _xy(data[1]), _xy(data[2])
    if len(data) >= 6:
        return ((float(data[0]), float(data[1])),
                (float(data[2]), float(data[3])),
                (float(data[4]), float(data[5])))
    # 3 points as tuples
    if len(data) == 3:
        return _xy(data[0]), _xy(data[1]), _xy(data[2])
    raise ValueError(f"Cannot parse cubic data: {data}")


def _parse_quad(data) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Parse quadratic Bezier ('v') → ((cx,cy), (x,y))."""
    if len(data) == 2 and all(_is_point(d) for d in data):
        return _xy(data[0]), _xy(data[1])
    if len(data) >= 4:
        return ((float(data[0]), float(data[1])),
                (float(data[2]), float(data[3])))
    if len(data) == 2:
        return _xy(data[0]), _xy(data[1])
    raise ValueError(f"Cannot parse quad data: {data}")


def _parse_rect(data) -> Tuple[float, float, float, float]:
    """Parse 're' data → (x, y, w, h). Handles Rect, (Rect, int), or 4 floats."""
    # PyMuPDF may give (Rect,), (Rect, winding_number), or (x, y, w, h)
    if len(data) >= 1 and _is_rect(data[0]):
        return _rect_coords(data[0])
    if len(data) == 1:
        return _rect_coords(data[0])
    if len(data) >= 4:
        try:
            return float(data[0]), float(data[1]), float(data[2]), float(data[3])
        except (TypeError, ValueError, IndexError):
            pass
    if len(data) >= 2 and _is_point(data[0]) and _is_point(data[1]):
        x0, y0 = _xy(data[0])
        x1, y1 = _xy(data[1])
        return x0, y0, x1 - x0, y1 - y0
    return 0.0, 0.0, 0.0, 0.0


def _polyline_edges_to_arcs(edges: List, opts: ImportOptions) -> List:
    """Detect runs of line segments that form circular arcs and replace
    them with true Part::Arc edges.

    Many PDF generators (Tekla, SDS2, etc.) pre-linearize circles and arcs
    into 16-32 segment polylines. This function reconstructs true arcs.
    """
    if len(edges) < 3:
        return edges

    # Extract vertices from consecutive line edges
    verts = []
    for e in edges:
        try:
            v = e.Vertexes
            if not verts:
                verts.append(v[0].Point)
            verts.append(v[-1].Point)
        except (AttributeError, TypeError, IndexError):
            verts.append(None)  # non-line edge (already an arc, etc.)

    if len(verts) < 4:
        return edges

    # Scan for runs of vertices that fit a circle
    result_edges = []
    i = 0
    n = len(edges)

    while i < n:
        # Try to find the longest arc starting at position i
        best_arc_end = -1
        best_arc = None

        # Need at least 4 edges (5 vertices) for a reliable arc fit.
        # 3-edge runs are often orthogonal corners that can falsely circle-fit.
        for j in range(i + 4, min(i + 65, n + 1)):  # max 64 segments
            run_verts = verts[i:j + 1]
            # Skip if any vertex is None (non-line edge in the run)
            if any(v is None for v in run_verts):
                break
            if len(run_verts) < 5:
                continue
            if not _polyline_run_is_smooth(run_verts):
                continue

            try:
                pts_2d = [_v(v.x, v.y, 0) for v in run_verts]
                center, r, rms = _circle_fit(pts_2d)

                # Accept if fit is good relative to the radius
                tol = max(opts.arc_fit_tol_mm, r * 0.005)  # 0.5% of radius
                if rms < tol and r > 0.1:
                    # Check arc sweep is meaningful and midpoint-consistent.
                    # We only accept the minor sweep between endpoints; if the
                    # sampled midpoint is far from that sweep's centerline,
                    # this is likely a false arc candidate.
                    v0 = pts_2d[0] - center
                    vN = pts_2d[-1] - center
                    vm = pts_2d[len(pts_2d) // 2] - center
                    if v0.Length > ZERO_TOL and vN.Length > ZERO_TOL and vm.Length > ZERO_TOL:
                        a0 = math.atan2(v0.y, v0.x)
                        aN = math.atan2(vN.y, vN.x)
                        am = math.atan2(vm.y, vm.x)

                        sweep = _normalize_angle(aN - a0)
                        if abs(sweep) * 180.0 / math.pi < opts.min_arc_angle_deg:
                            continue

                        test_mid = _normalize_angle(a0 + sweep * 0.5)
                        mid_diff = abs(_normalize_angle(am - test_mid))
                        if mid_diff > (math.pi / 2.0):
                            continue

                        best_arc_end = j
                        mid_idx = len(pts_2d) // 2
                        best_arc = (run_verts[0], run_verts[mid_idx], run_verts[-1])
            except ValueError:
                pass

        if best_arc is not None and best_arc_end > i + 3:
            # Replace edges[i:best_arc_end] with a single arc
            p_start, p_mid, p_end = best_arc
            arc_edge = _edge_arc(p_start, p_mid, p_end)
            if arc_edge is not None:
                result_edges.append(arc_edge)
                i = best_arc_end
                continue

        # No arc found starting here — keep the original edge
        result_edges.append(edges[i])
        i += 1

    return result_edges


# ──────────────────────────────────────────────────────────────────────
# Text layout helpers
# ──────────────────────────────────────────────────────────────────────
def _estimate_text_width_units(text: str) -> float:
    """Rough width estimate in font-size units for Draft text."""
    units = 0.0
    for ch in text or "":
        if ch in "ilI|":
            units += 0.35
        elif ch == "1":
            units += 0.45
        elif ch in " /'-\".":
            units += 0.30
        elif ch in "MW@#%":
            units += 0.95
        else:
            units += 0.65
    return units


def _estimate_text_width_mm(text: str, font_size_fc: float) -> float:
    return _estimate_text_width_units(text) * font_size_fc




# Lowercase characters whose glyphs genuinely descend below the baseline.
# ONLY lowercase forms — uppercase Q, J, etc. do NOT descend in standard
# engineering/technical fonts.  Symbols like / ( ) [ ] | are rendered ON
# the baseline in virtually all fonts used in shop drawings.
_DESCENDER_CHARS = frozenset("gjpqyçÿýĝĵ")


def _effective_descender(text: str, font_descender: float) -> float:
    """Return the descender offset to apply for *text*.

    Draft.make_text anchors at the bottom-left of the bounding box,
    but PDF positions text at the baseline.  The full font descender
    must be applied only when the rendered text actually contains
    glyphs that descend below the baseline (g, j, p, q, y — lowercase
    only).

    For all-caps or non-descending text (common in BOMs, dimension
    labels, and title blocks), we apply only a small fraction of the
    descender to avoid pushing the label below its correct position
    within table cells and annotation boxes.
    """
    if not text:
        return font_descender
    has_descenders = any(ch in _DESCENDER_CHARS for ch in text)
    if has_descenders:
        return font_descender          # full correction
    # All-caps / numeric rows in schedules and title blocks are typically
    # baseline-tight; keep the correction minimal for these runs.
    if text.upper() == text:
        return font_descender * 0.02
    # No descending glyphs — apply only a small fraction of the descender.
    # Draft and PDF font metrics can differ slightly; using too much offset
    # pushes all-caps table text visibly low.
    # Keep a conservative baseline-to-bbox gap for non-descending text.
    #
    # Tuned from 15% -> 8% based on OCR/engineering title-block samples.
    # This keeps descender-bearing words accurate while improving alignment
    # for labels like "TOTAL WEIGHT THIS DRAWING".
    # No descending glyphs — apply ~8% of the descender as a minimal
    # baseline-to-bottom-of-bbox gap (accounts for the tiny space most
    # fonts leave below the baseline even for non-descending glyphs).
    return font_descender * 0.08


def _resolve_pdf_host_font(font_name: str, flags: Any = None) -> Dict[str, Any]:
    """Host font resolution record for one PDF span font (see PDFHostFonts)."""
    from PDFHostFonts import resolve_host_font

    return resolve_host_font(font_name, flags)


def _normalize_pdf_font_name(font_name: str, flags: Any = None) -> str:
    """Map a PDF span font name to the font name handed to Draft Text/Labels.

    PDF fonts arrive as subset/PostScript names like "ABCDEE+Helvetica-Bold" or
    "ArialNarrow,Bold"; Draft needs a host family name ("Arial Narrow Bold").
    A variant is never collapsed to its base family: that silently changes the
    text width. ``flags`` are the PyMuPDF span flags (bold/italic rescue a name
    MuPDF truncated). Empty input returns ""; non-empty input never does.
    """
    raw = str(font_name or "").strip()
    if not raw:
        return ""
    return str(_resolve_pdf_host_font(raw, flags).get("host_font") or "") or raw


def _line_angle_deg(line: dict, opts: Optional[ImportOptions] = None) -> float:
    text_dir = line.get("dir", (1.0, 0.0))
    if text_dir and len(text_dir) >= 2:
        try:
            dx, dy = _transform_pdf_direction(
                (float(text_dir[0]), float(text_dir[1])), opts
            )
            return math.degrees(math.atan2(dy, dx))
        except (TypeError, ValueError):
            pass
    return 0.0


def _normalize_text_angle_deg(angle_deg: float) -> float:
    """Normalize to [-90, 90] for orientation tests."""
    a = float(angle_deg) % 180.0
    if a > 90.0:
        a -= 180.0
    return a


def _rotated_text_threshold_deg(default: float = 12.0) -> float:
    """Shared threshold for routing rotated/diagonal labels."""
    raw = os.environ.get("BC_PDF_ROTATED_LABEL_DEG", "").strip()
    if raw:
        try:
            val = float(raw)
            if 0.0 <= val <= 89.0:
                return val
        except (TypeError, ValueError):
            pass
    return float(default)


def _apply_text_local_y_offset(pos: "Vector", angle_deg: float, offset_fc: float) -> "Vector":
    """Apply baseline->bbox offset in the text's local +Y axis (rotation aware)."""
    if abs(float(offset_fc)) <= 1e-12:
        return pos
    a = math.radians(float(angle_deg))
    dx = -math.sin(a) * float(offset_fc)
    dy = math.cos(a) * float(offset_fc)
    try:
        pos.x += dx
        pos.y += dy
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    return pos


def _span_origin_pdf(span: dict) -> Optional[Tuple[float, float]]:
    """Return a best-effort PDF-space baseline origin for one span."""
    o = span.get("origin")
    if o and len(o) >= 2:
        try:
            return float(o[0]), float(o[1])
        except (TypeError, ValueError):
            pass

    bbox = span.get("bbox")
    if bbox and len(bbox) >= 4:
        try:
            x0, _y0, _x1, y1 = [float(v) for v in bbox[:4]]
            size_pt = max(0.0, float(span.get("size", 0.0) or 0.0))
            desc = abs(float(span.get("descender", -0.2) or -0.2))
            return x0, (y1 - desc * size_pt)
        except (TypeError, ValueError):
            return None
    return None


def _span_bbox_pdf(span: dict) -> Optional[Tuple[float, float, float, float]]:
    """Return a normalized PDF-space bbox for one span, if available."""
    from pdfcadcore.text_scale import span_bbox_pdf as _core_span_bbox_pdf

    return _core_span_bbox_pdf(span)


def _fit_font_size_to_span_bbox(
    text: str,
    font_size_fc: float,
    span: dict,
    scale: float,
    angle_deg: float = 0.0,
) -> float:
    """Return nominal host text size; bboxes are placement hints only."""
    from pdfcadcore.text_scale import fit_font_size_to_span_bbox

    return fit_font_size_to_span_bbox(
        text,
        font_size_fc,
        span,
        scale,
        angle_deg,
        estimate_width_units=_estimate_text_width_units,
    )


def _span_source_color(span: dict) -> Optional[Tuple[float, float, float]]:
    # Constant alpha (/ca) is composited against the white page once, like pdfcadcore
    # does for the other hosts; FreeCAD's TextColor has no alpha channel.
    return _composite_alpha(_optional_color(span.get("color")), _span_alpha(span))


def _apply_text_color(obj, rgb: Optional[Tuple[float, float, float]]) -> None:
    """Apply a source text color to Draft text or ShapeString view providers."""
    if rgb is None:
        return
    try:
        vo = obj.ViewObject
    except (AttributeError, RuntimeError):
        return
    for prop in ("TextColor", "ShapeColor", "LineColor", "PointColor"):
        try:
            setattr(vo, prop, rgb)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass


def _apply_text3d_display_style(obj) -> None:
    """Keep screen-width edge outlines from closing small 3D glyph counters.

    The exact source solids remain editable. Only their initial native display
    changes; operators can still choose wireframe or flat lines explicitly.
    """
    view = getattr(obj, "ViewObject", None)
    if view is not None:
        try:
            try:
                from .PDFStyleRestore import apply_text3d_filled_style, parse_rgb
            except ImportError:
                from PDFStyleRestore import apply_text3d_filled_style, parse_rgb
            apply_text3d_filled_style(view, parse_rgb(getattr(obj, "PDFTextColorRGB", None)))
        except (AttributeError, RuntimeError, TypeError, ValueError, ImportError):
            pass


def _render_text_spans_exact_labels(
    tdict: dict,
    text_group,
    page_h: float,
    opts: ImportOptions,
    scale: float,
    only_rotated: bool = False,
    layout_context: Optional[dict] = None,
) -> int:
    """Render and verify exactly one Draft label per eligible PDF span."""
    del layout_context
    if Draft is None or text_group is None:
        attempt = {
            "source_item_id": "page",
            "requested_type": "labels",
            "attempted_type": "labels",
            "final_type": None,
            "outcome": "failed",
            "reason": "freecad_draft_or_group_unavailable",
            "created_entity_ids": [],
            "removed_entity_ids": [],
            "cleanup_complete": True,
        }
        opts.text_delivery_attempts.append(attempt)
        raise TextRepresentationFailure(
            "Labels unavailable: FreeCAD Draft/group missing", attempt
        )

    delivered: List[Tuple[dict, str, Any, int]] = []
    owned: List[Any] = []
    attempts_for_call: List[Dict[str, Any]] = []
    page_num = int(getattr(opts, "_provenance_page", 1) or 1)
    rotated_threshold = _rotated_text_threshold_deg()

    def fail_attempt(attempt: Dict[str, Any], reason: str, evidence: Dict[str, Any]):
        doc = _text_host_document(owned[0] if owned else None, text_group)
        removed, cleanup_complete = (
            _remove_owned_text_objects(doc, text_group, owned)
            if doc is not None
            else ([], not owned)
        )
        removed_set = set(removed)
        for earlier in attempts_for_call:
            if earlier.get("outcome") == "verified":
                earlier["outcome"] = "rolled_back"
                earlier["final_type"] = None
                earlier["superseded_by"] = attempt.get("source_item_id")
                earlier["removed_entity_ids"] = [
                    entity_id
                    for entity_id in list(earlier.get("created_entity_ids") or [])
                    if entity_id in removed_set
                ]
                earlier["cleanup_complete"] = all(
                    entity_id in removed_set
                    for entity_id in list(earlier.get("created_entity_ids") or [])
                )
        attempt.update({
            "outcome": "failed",
            "reason": reason,
            "evidence": dict(evidence),
            "removed_entity_ids": removed,
            "cleanup_complete": bool(cleanup_complete),
            "final_type": None,
        })
        attempts_for_call.append(attempt)
        opts.text_delivery_attempts.extend(attempts_for_call)
        opts.text_delivered_counts.pop("native_label", None)
        raise TextRepresentationFailure(
            "Labels failed for %s: %s" % (attempt["source_item_id"], reason),
            attempt,
        )

    for block_index, block in enumerate(tdict.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines", [])):
            spans = line.get("spans", []) or []
            if not spans:
                continue
            angle_deg = _line_angle_deg(line, opts)
            norm_angle = _normalize_text_angle_deg(angle_deg)
            if only_rotated and abs(norm_angle) < rotated_threshold:
                continue

            for span_index, span in enumerate(spans):
                source_text = str(span.get("text", "") or "")
                if not source_text or source_text.isspace():
                    continue
                from pdfcadcore.text_scale import effective_span_font_size_pt

                source_item_id = "p%d:b%d:l%d:s%d" % (
                    page_num, block_index, line_index, span_index
                )
                attempt = {
                    "source_item_id": source_item_id,
                    "requested_type": "labels",
                    "attempted_type": "labels",
                    "created_entity_ids": [],
                    "removed_entity_ids": [],
                    "cleanup_complete": False,
                    "superseded_by": None,
                }
                # Source direction is authoritative. Content heuristics (for
                # example, recognizing a BOM quantity) must never rotate or
                # reposition a requested text representation.
                span_angle_deg = angle_deg
                size_pt = effective_span_font_size_pt(span, span_angle_deg)
                if size_pt <= 0.0:
                    size_pt = 3.0
                font_size_fc = max(0.1, size_pt * scale)
                font_size_fc = _fit_font_size_to_span_bbox(
                    source_text, font_size_fc, span, scale, span_angle_deg
                )
                origin = _span_origin_pdf(span)
                if not origin:
                    fail_attempt(
                        attempt,
                        "source_origin_unavailable",
                        {"source_font": str(span.get("font", "") or "")},
                    )

                pos = _to_fc(origin, page_h, opts, scale)
                font_name = _normalize_pdf_font_name(
                    span.get("font", ""), span.get("flags")
                )
                # Draft text is placed from a host text-box anchor while PDF
                # spans report a baseline origin. Apply the same local-axis
                # correction for horizontal and rotated exact labels so leader
                # callouts do not drift when switching modes.
                try:
                    desc = float(span.get("descender", -0.2) or -0.2)
                except (TypeError, ValueError):
                    desc = -0.2
                offset_fc = _effective_descender(source_text, desc) * font_size_fc * 0.35
                if abs(offset_fc) > 1e-12:
                    pos = _apply_text_local_y_offset(pos, span_angle_deg, offset_fc)
                rot = Rotation(Vector(0, 0, 1), span_angle_deg)
                doc = _text_host_document(None, text_group)
                before_objects = (
                    {id(obj) for obj in _document_objects(doc)}
                    if doc is not None
                    else set()
                )
                try:
                    t = Draft.make_text(
                        [source_text], placement=Placement(pos, rot)
                    )
                except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    if doc is not None:
                        owned.extend(
                            obj for obj in _document_objects(doc)
                            if id(obj) not in before_objects and obj not in owned
                        )
                    fail_attempt(
                        attempt,
                        "label creation failed",
                        {
                            "source_font": str(span.get("font", "") or ""),
                            "exception": "%s: %s" % (exc.__class__.__name__, exc),
                            "item_specific_attempted": True,
                        },
                    )
                if t is None:
                    fail_attempt(
                        attempt,
                        "label creation returned no host object",
                        {"item_specific_attempted": True},
                    )
                owned.append(t)

                try:
                    t.ViewObject.FontSize = font_size_fc
                    if font_name:
                        t.ViewObject.FontName = font_name
                    t.ViewObject.Justification = "Left"
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    pass
                _apply_text_color(t, _span_source_color(span))

                try:
                    text_group.addObject(t)
                    add_property = getattr(t, "addProperty", None)
                    if callable(add_property):
                        add_property("App::PropertyString", "PDFSourceItemId", "PDF Import")
                        add_property("App::PropertyString", "PDFRepresentation", "PDF Import")
                        t.PDFSourceItemId = source_item_id
                        t.PDFRepresentation = "labels"
                except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                    fail_attempt(
                        attempt,
                        "label host annotation failed",
                        {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
                    )

                actual_text = getattr(t, "Text", None)
                if isinstance(actual_text, (list, tuple)):
                    source_text_preserved = list(actual_text) == [source_text]
                else:
                    source_text_preserved = str(actual_text or "") == source_text
                entity_id = _host_object_id(t)
                if not entity_id or not source_text_preserved:
                    fail_attempt(
                        attempt,
                        "label host verification failed",
                        {
                            "host_entity_id": entity_id,
                            "source_text_preserved": source_text_preserved,
                            "host_entity_type": str(getattr(t, "TypeId", "") or ""),
                        },
                    )

                attempt.update({
                    "outcome": "verified",
                    "reason": "requested Labels delivered",
                    "final_type": "labels",
                    "created_entity_ids": [entity_id],
                    "cleanup_complete": True,
                    "evidence": {
                        "host_entity_type": str(getattr(t, "TypeId", "") or ""),
                        "source_text_preserved": True,
                        "source_font": str(span.get("font", "") or ""),
                        "font_name": font_name,
                        "font_status": _resolve_pdf_host_font(
                            span.get("font", ""), span.get("flags")
                        )["status"],
                        "rotation_deg": float(span_angle_deg),
                        "font_size": float(font_size_fc),
                    },
                })
                attempts_for_call.append(attempt)
                stable_index = block_index * 1_000_000 + line_index * 10_000 + span_index
                delivered.append((span, source_item_id, t, stable_index))

    opts.text_delivery_attempts.extend(attempts_for_call)
    _record_text_delivery(opts, "native_label", len(delivered))
    try:
        from pdfcadcore.source_provenance import record_text_span_provenance

        for span, _source_item_id, label_obj, stable_index in delivered:
            record_text_span_provenance(
                opts,
                page=page_num,
                span=span,
                text=str(span.get("text", "") or ""),
                created_entity_type="native_label",
                parent_handle=_host_object_id(label_obj),
                import_mode=str(getattr(opts, "import_mode", "") or ""),
                text_mode="labels",
                span_index=stable_index,
            )
    except (ImportError, TypeError, ValueError):
        pass
    return len(delivered)


def _ensure_writable_cache_dir(candidate: Path, probe_prefix: str) -> Path:
    candidate.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=probe_prefix, dir=str(candidate), delete=True
    ):
        pass
    return candidate


def _shapestring_font_cache_dir() -> Path:
    try:
        base = Path(FreeCAD.getUserAppDataDir())
        return _ensure_writable_cache_dir(
            base / "Mod" / "PDFVectorImporter" / "font_cache",
            ".bc-font-cache-write-",
        )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return _ensure_writable_cache_dir(
            Path(tempfile.gettempdir()) / "bc_fc_pdf_font_cache",
            ".bc-font-cache-write-",
        )


def _verified_staged_font_sha256(
    opts: Optional["ImportOptions"],
    staged_path: Path,
) -> str:
    """Hash a staged font once per import while its path identity is unchanged.

    Dense pages resolve the same staged TTF/OTF for every span. Re-reading and
    re-hashing identical bytes is pure I/O. Identity is (resolved path, size,
    mtime_ns); any identity change forces a fresh content hash. Mismatch against
    the staged record remains a hard failure at the caller.
    """
    resolved = staged_path.resolve()
    stat = resolved.stat()
    identity = (str(resolved), int(stat.st_size), int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))))
    memo = None
    if opts is not None:
        memo = getattr(opts, "_staged_font_sha_memo", None)
        if not isinstance(memo, dict):
            memo = {}
            opts._staged_font_sha_memo = memo
        cached = memo.get(identity[0])
        if (
            isinstance(cached, tuple)
            and len(cached) == 2
            and cached[0] == identity
            and isinstance(cached[1], str)
            and re.fullmatch(r"[0-9a-f]{64}", cached[1])
        ):
            return cached[1]
    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    if memo is not None:
        memo[identity[0]] = (identity, digest)
    return digest


def _stage_page_shapestring_fonts(
    pdf_doc,
    page,
    opts: ImportOptions,
    *,
    pdf_sha256: Optional[str] = None,
    page_number: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """Stage fonts and optionally record one completed proof-bound page session."""
    from PDFEmbeddedFonts import EmbeddedFontInventoryError, stage_page_fonts

    exact_context_requested = pdf_sha256 is not None or page_number is not None
    context_digest = ""
    context_page = 0
    if exact_context_requested:
        if not isinstance(pdf_sha256, str):
            raise ValueError("proof-capable font staging requires a PDF SHA-256")
        context_digest = pdf_sha256.strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", context_digest) is None:
            raise ValueError("proof-capable font staging requires a valid PDF SHA-256")
        if type(page_number) is not int or page_number <= 0:
            raise ValueError("proof-capable font staging requires a positive page number")
        context_page = page_number
        existing_sessions = getattr(
            opts, "_shapestring_font_staging_sessions", []
        )
        if existing_sessions is None:
            existing_sessions = []
        if not isinstance(existing_sessions, list):
            raise ValueError("font staging sessions must be a list")
        # A retry owns this digest/page slot immediately.  If staging raises,
        # no stale completed session for the same page may survive and certify
        # the failed retry as an exact-font absence.
        opts._shapestring_font_staging_sessions = [
            existing
            for existing in existing_sessions
            if not (
                isinstance(existing, dict)
                and existing.get("pdf_sha256") == context_digest
                and existing.get("page_number") == context_page
            )
        ]

    failures = list(getattr(opts, "_font_stage_failures", []) or [])
    prior_failure_count = len(failures)
    try:
        staged = stage_page_fonts(
            pdf_doc,
            page,
            _shapestring_font_cache_dir(),
            failures=failures,
        )
    except Exception as exc:
        if exact_context_requested:
            reason = (
                "embedded_font_inventory_failed"
                if isinstance(exc, EmbeddedFontInventoryError)
                else "embedded_font_page_staging_failed"
            )
            page_failure = {
                "reason": reason,
                "exception": "%s: %s" % (exc.__class__.__name__, exc),
                "pdf_sha256": context_digest,
                "page_number": context_page,
            }
            sessions = list(
                getattr(opts, "_shapestring_font_staging_sessions", []) or []
            )
            sessions.append(
                {
                    "pdf_sha256": context_digest,
                    "page_number": context_page,
                    "staging_complete": False,
                    "records": {},
                    "failures": copy.deepcopy(failures[prior_failure_count:]),
                    "page_failure": page_failure,
                }
            )
            opts._shapestring_font_staging_sessions = sessions
        raise
    telemetry_page = int(getattr(opts, "_provenance_page", 0) or 0)
    if telemetry_page > 0:
        for failure in failures[prior_failure_count:]:
            failure.setdefault("page", telemetry_page)
    opts._font_stage_failures = failures
    merged = dict(getattr(opts, "_shapestring_font_paths", {}) or {})
    merged.update(staged)
    opts._shapestring_font_paths = merged
    if exact_context_requested:
        session = {
            "pdf_sha256": context_digest,
            "page_number": context_page,
            "staging_complete": True,
            "records": copy.deepcopy(staged),
            "failures": copy.deepcopy(failures[prior_failure_count:]),
        }
        sessions = list(opts._shapestring_font_staging_sessions)
        sessions = [
            existing
            for existing in sessions
            if not (
                isinstance(existing, dict)
                and existing.get("pdf_sha256") == context_digest
                and existing.get("page_number") == context_page
            )
        ]
        sessions.append(session)
        opts._shapestring_font_staging_sessions = sessions
    return staged


# MuPDF caps the font name it reports on a text span at 24 characters, so a
# longer BaseFont arrives truncated -- e.g. the inventory's
# "JAAAAA+NotoSansSymbols-Regular-Subsetted" reaches the span as
# "NotoSansSymbols-Regular-" (exactly 24 chars). The normalized keys then differ
# and the exact-font lookup reports `font_not_observed_in_completed_inventory`,
# aborting the import even though the font WAS staged successfully.
_MUPDF_SPAN_FONT_NAME_LIMIT = 24


def _unique_truncated_font_key(raw_name, key, candidate_keys):
    """Resolve a MuPDF-truncated span font name to its one staged key.

    Deliberately conservative, because a loose prefix rule would substitute the
    WRONG font -- "Arial" is a prefix of "ArialNarrow". Two guards:

    * the raw span name must be at the truncation limit, so names that were
      never truncated still have to match exactly;
    * exactly one candidate may extend the key. Zero or several means the
      identity is not proven and the caller keeps its existing behaviour.
    """
    if len(str(raw_name or "")) != _MUPDF_SPAN_FONT_NAME_LIMIT:
        return None
    if not key:
        return None
    matches = [
        candidate for candidate in candidate_keys
        if candidate != key and str(candidate).startswith(key)
    ]
    return matches[0] if len(matches) == 1 else None


def _canonical_font_identity(font_name: str) -> Dict[str, str]:
    """Bind a stripped PDF font name to the shared exact normalization key."""
    from PDFEmbeddedFonts import normalize_font_key

    raw_name = str(font_name or "").strip()
    return {
        "raw_name": raw_name,
        "normalized_key": normalize_font_key(raw_name),
    }


def _font_source_result(
    source: str,
    outcome: str,
    font_identity: Dict[str, str],
    **details,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "source": source,
        "outcome": outcome,
        "font_identity": dict(font_identity),
    }
    result.update(details)
    return result


# These outcomes prove that the source PDF has no usable exact embedded font
# program for this span. They are deterministic absence, not importer failure,
# so the finite representation ladder may continue. Any exception attached to
# the same record remains terminal because it indicates a runtime fault.
_PROVEN_EXACT_FONT_ABSENCE_REASONS = frozenset({
    "embedded_font_payload_empty",
    "embedded_font_has_no_unicode_cmap",
    "embedded_font_format_unsupported",
})


def _embedded_font_program_unusable(exception_text: Any) -> bool:
    """True when embedded staging failed because the font program itself is unusable.

    Corrupt cmap / broken SFNT tables mean the embedded bytes cannot drive
    ShapeString. That is an embedded-source miss, but requested 3D Text must
    still try the exact Windows family/style alias (e.g. Arial Italic →
    ariali.ttf) before aborting or descending the ladder.
    """
    text = str(exception_text or "").strip().lower()
    if not text:
        return False
    needles = (
        "corrupt cmap",
        "cmap failed validation",
        "cmap table format",
        "not a truetype",
        "not a valid ttf",
        "bad sfnt",
        "invalid sfnt",
        "ttferror",
        "ttlib.ttliberror",
        "ttliberror",
    )
    return any(needle in text for needle in needles)


def _resolve_shapestring_font_path_with_evidence(
    font_name: str,
    opts: Optional[ImportOptions] = None,
    *,
    pdf_sha256: Optional[str] = None,
    page_number: Optional[int] = None,
    _allow_unbound_compat: bool = False,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Resolve one exact font and retain auditable embedded/system results.

    Only a clean miss is reported as ``not_found``.  Corrupt metadata, stale
    staged files, hash/IO failures, and lookup exceptions are ``invalid`` so
    callers cannot mistake a runtime failure for proof that the font is absent.
    """
    context_digest = ""
    context_page = 0
    staging_complete = False
    if not _allow_unbound_compat:
        if (
            not isinstance(pdf_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None
            or type(page_number) is not int
            or page_number <= 0
        ):
            raw_name = str(font_name or "").strip()
            identity = {"raw_name": raw_name, "normalized_key": ""}
            return None, [_font_source_result(
                "embedded_font",
                "invalid",
                identity,
                pdf_sha256=pdf_sha256,
                page_number=page_number,
                staging_complete=False,
                reason="font_proof_context_invalid",
            )]
        context_digest = pdf_sha256
        context_page = page_number

    def source_result(
        source: str,
        outcome: str,
        identity: Dict[str, str],
        **details,
    ) -> Dict[str, Any]:
        if not _allow_unbound_compat:
            details.update({
                "pdf_sha256": context_digest,
                "page_number": context_page,
                "staging_complete": staging_complete,
            })
        return _font_source_result(source, outcome, identity, **details)

    try:
        font_identity = _canonical_font_identity(font_name)
    except Exception as exc:
        raw_name = str(font_name or "").strip()
        identity = {"raw_name": raw_name, "normalized_key": ""}
        return None, [source_result(
            "embedded_font",
            "invalid",
            identity,
            reason="font_identity_normalization_failed",
            exception="%s: %s" % (exc.__class__.__name__, exc),
        )]

    key = font_identity["normalized_key"]
    if not font_identity["raw_name"] or not key:
        return None, [source_result(
            "embedded_font",
            "invalid",
            font_identity,
            reason="malformed_font_identity",
        )]

    if _allow_unbound_compat:
        embedded = (
            getattr(opts, "_shapestring_font_paths", {}) if opts is not None else {}
        )
        failures = getattr(opts, "_font_stage_failures", []) if opts is not None else []
    else:
        try:
            sessions = (
                getattr(opts, "_shapestring_font_staging_sessions", [])
                if opts is not None
                else []
            )
        except Exception as exc:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="font_staging_session_lookup_failed",
                exception="%s: %s" % (exc.__class__.__name__, exc),
            )]
        if not isinstance(sessions, list):
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="malformed_font_staging_sessions",
            )]
        exact_sessions: List[Dict[str, Any]] = []
        try:
            for session in sessions:
                if not isinstance(session, dict):
                    return None, [source_result(
                        "embedded_font",
                        "invalid",
                        font_identity,
                        reason="malformed_font_staging_session",
                    )]
                session_digest = session.get("pdf_sha256")
                session_page = session.get("page_number")
                if (
                    not isinstance(session_digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", session_digest) is None
                    or type(session_page) is not int
                    or session_page <= 0
                ):
                    return None, [source_result(
                        "embedded_font",
                        "invalid",
                        font_identity,
                        reason="malformed_font_staging_session",
                    )]
                if (
                    session_digest == context_digest
                    and session_page == context_page
                ):
                    exact_sessions.append(session)
        except Exception as exc:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="font_staging_session_lookup_failed",
                exception="%s: %s" % (exc.__class__.__name__, exc),
            )]
        if not exact_sessions:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason=(
                    "font_staging_session_missing"
                    if not sessions
                    else "font_staging_session_mismatch"
                ),
            )]
        if len(exact_sessions) != 1:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="duplicate_font_staging_session",
            )]
        session = exact_sessions[0]
        try:
            page_failure = session.get("page_failure")
            if session.get("staging_complete") is not True:
                if page_failure is not None:
                    if (
                        not isinstance(page_failure, dict)
                        or page_failure.get("reason")
                        not in {
                            "embedded_font_inventory_failed",
                            "embedded_font_page_staging_failed",
                        }
                        or page_failure.get("pdf_sha256") != context_digest
                        or page_failure.get("page_number") != context_page
                        or not isinstance(page_failure.get("exception"), str)
                        or not page_failure.get("exception")
                    ):
                        return None, [source_result(
                            "embedded_font",
                            "invalid",
                            font_identity,
                            reason="malformed_font_staging_page_failure",
                        )]
                    return None, [source_result(
                        "embedded_font",
                        "invalid",
                        font_identity,
                        reason=page_failure["reason"],
                        exception=page_failure["exception"],
                        page_failure=copy.deepcopy(page_failure),
                    )]
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="font_staging_session_incomplete",
                )]
            if page_failure not in (None, {}):
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="completed_font_session_has_page_failure",
                )]
            embedded = session.get("records")
            failures = session.get("failures")
        except Exception as exc:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="font_staging_session_lookup_failed",
                exception="%s: %s" % (exc.__class__.__name__, exc),
            )]
        staging_complete = True

    try:
        if embedded is None:
            if _allow_unbound_compat:
                embedded = {}
            else:
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="malformed_staged_font_lookup",
                )]
        if not isinstance(embedded, dict):
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="malformed_staged_font_lookup",
            )]
        record_present = key in embedded
        lookup_key = key
        if not record_present:
            truncated_key = _unique_truncated_font_key(
                font_identity.get("raw_name"), key, embedded.keys()
            )
            if truncated_key is not None:
                lookup_key = truncated_key
                record_present = True
        record = embedded[lookup_key] if record_present else None
    except Exception as exc:
        return None, [source_result(
            "embedded_font",
            "invalid",
            font_identity,
            reason="staged_font_lookup_failed",
            exception="%s: %s" % (exc.__class__.__name__, exc),
        )]

    results: List[Dict[str, Any]] = []
    if record_present:
        if not isinstance(record, dict):
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="malformed_staged_font_record",
            )]

        try:
            path_value = record.get("path")
            sha_value = record.get("sha256")
            source_value = record.get("source")
            xref_value = record.get("xref")
        except Exception as exc:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="staged_font_record_lookup_failed",
                exception="%s: %s" % (exc.__class__.__name__, exc),
            )]
        if (
            not isinstance(path_value, str)
            or not path_value
            or path_value != path_value.strip()
            or not isinstance(sha_value, str)
            or re.fullmatch(r"[0-9a-f]{64}", sha_value) is None
            or source_value != "pdf_embedded"
            or type(xref_value) is not int
            or xref_value <= 0
        ):
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="malformed_staged_font_record",
            )]

        staged_path = Path(path_value)
        try:
            if not staged_path.is_file():
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="staged_font_file_missing",
                    path=path_value,
                    sha256=sha_value,
                )]
            actual_sha = _verified_staged_font_sha256(opts, staged_path)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="staged_font_file_unreadable",
                path=path_value,
                sha256=sha_value,
                exception="%s: %s" % (exc.__class__.__name__, exc),
            )]
        if actual_sha != sha_value:
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="staged_font_sha256_mismatch",
                path=path_value,
                sha256=sha_value,
                actual_sha256=actual_sha,
            )]
        return path_value, [source_result(
            "embedded_font",
            "found",
            font_identity,
            path=path_value,
            sha256=sha_value,
            xref=xref_value,
        )]

    exact_nonembedded_observation: Optional[Dict[str, Any]] = None
    exact_unusable_observation: Optional[Dict[str, Any]] = None
    try:
        if failures is None:
            if _allow_unbound_compat:
                failures = []
            else:
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="malformed_font_staging_failures",
                )]
        if not isinstance(failures, list):
            return None, [source_result(
                "embedded_font",
                "invalid",
                font_identity,
                reason="malformed_font_staging_failures",
            )]
        for failure in failures:
            if not isinstance(failure, dict):
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="malformed_font_staging_failure",
                )]
            failed_name_value = failure.get("font")
            if not isinstance(failed_name_value, str):
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason="malformed_font_staging_failure",
                )]
            failed_name = failed_name_value.strip()
            if not failed_name:
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason=str(
                        failure.get("reason")
                        or "malformed_font_staging_failure"
                    ),
                    exception=str(failure.get("exception") or ""),
                )]
            failed_key = _canonical_font_identity(failed_name)["normalized_key"]
            if failure.get("outcome") == "not_embedded":
                ordinary_absence = bool(
                    failure.get("reason") == "embedded_font_not_present"
                    and type(failure.get("xref")) is int
                    and failure.get("xref") == 0
                    and not str(failure.get("exception") or "")
                )
                type3_absence = bool(
                    failure.get("reason") == "embedded_type3_font_program_unavailable"
                    and type(failure.get("xref")) is int
                    and failure.get("xref") == 0
                    and (
                        failure.get("inventory_xref") is None
                        # A Type3 row may legitimately carry its own xref: the font
                        # OBJECT exists, only the font PROGRAM is absent. Requiring
                        # None alone rejected every real-world Type3 font as a
                        # malformed observation and aborted the entire import.
                        or (type(failure.get("inventory_xref")) is int
                            and failure.get("inventory_xref") > 0)
                    )
                    and str(failure.get("font_type") or "").strip().lower() == "type3"
                    and not str(failure.get("exception") or "")
                )
                if not (ordinary_absence or type3_absence):
                    return None, [source_result(
                        "embedded_font",
                        "invalid",
                        font_identity,
                        reason="malformed_font_inventory_observation",
                    )]
                if failed_key == key and exact_nonembedded_observation is None:
                    exact_nonembedded_observation = copy.deepcopy(failure)
                continue
            if failed_key == key:
                failure_reason = str(
                    failure.get("reason") or "embedded_font_staging_failed"
                )
                failure_exception = str(failure.get("exception") or "")
                proven_absence = (
                    failure_reason in _PROVEN_EXACT_FONT_ABSENCE_REASONS
                    and not failure_exception
                )
                unusable_program = (
                    failure_reason == "embedded_font_staging_failed"
                    and _embedded_font_program_unusable(failure_exception)
                )
                if proven_absence or unusable_program:
                    if (
                        failure.get("outcome") != "failed"
                        or type(failure.get("xref")) is not int
                        or failure.get("xref") <= 0
                    ):
                        return None, [source_result(
                            "embedded_font",
                            "invalid",
                            font_identity,
                            reason="malformed_font_staging_failure",
                        )]
                    if exact_unusable_observation is None:
                        exact_unusable_observation = copy.deepcopy(failure)
                    continue
                return None, [source_result(
                    "embedded_font",
                    "invalid",
                    font_identity,
                    reason=failure_reason,
                    exception=failure_exception,
                )]
    except Exception as exc:
        return None, [source_result(
            "embedded_font",
            "invalid",
            font_identity,
            reason="font_staging_failure_lookup_failed",
            exception="%s: %s" % (exc.__class__.__name__, exc),
        )]

    embedded_absence_details: Dict[str, Any] = {}
    if (
        exact_nonembedded_observation is None
        and exact_unusable_observation is None
        and not _allow_unbound_compat
    ):
        # A completed staging session that simply does not contain this font is
        # the clean miss this function's contract describes -- not a runtime
        # fault. Every way of *failing to establish* that has already returned
        # "invalid" above: a missing/mismatched/duplicated session, an
        # incomplete session, a session carrying a page-level failure, a
        # malformed staged record or failure entry, and any lookup exception.
        # Reaching here means staging ran to completion and the font is absent,
        # which is exactly the proof the ladder needs.
        #
        # Reporting it as "invalid" made absence indistinguishable from an I/O
        # fault, so 3D Text -- the only mode that requires an exact font to
        # extrude outlines -- aborted the whole cell instead of descending,
        # while text/labels/glyphs/geometry/raster all succeeded on the same
        # document. Two distinct situations reach here: a font that was never
        # staged at all, and a page whose staging failures named other fonts and
        # so could not be attributed to the span requesting this one.
        embedded_absence_details["absent_from_completed_inventory"] = True
        # Keep the proof honest: if the page had staging failures that could not
        # be attributed to this font, say so rather than implying a clean page.
        unattributed = len(failures or [])
        if unattributed:
            embedded_absence_details["unattributed_page_staging_failures"] = (
                unattributed
            )
    if exact_nonembedded_observation is not None:
        embedded_absence_details["inventory_observation"] = (
            exact_nonembedded_observation
        )
    if exact_unusable_observation is not None:
        embedded_absence_details["unusable_observation"] = (
            exact_unusable_observation
        )
    results.append(source_result(
        "embedded_font",
        "not_found",
        font_identity,
        **embedded_absence_details,
    ))

    # Exact Windows family/style aliases only.  Helvetica is intentionally not
    # mapped to Arial: visual similarity is not source-font identity.
    system_files = {
        "arial": "arial.ttf",
        "arialmt": "arial.ttf",
        "arialbold": "arialbd.ttf",
        "arialboldmt": "arialbd.ttf",
        "arialitalic": "ariali.ttf",
        "arialitalicmt": "ariali.ttf",
        "arialbolditalic": "arialbi.ttf",
        "arialbolditalicmt": "arialbi.ttf",
        # Arial Narrow / Arial Black are their own families, never "Arial".
        "arialnarrow": "ARIALN.TTF",
        "arialnarrowbold": "ARIALNB.TTF",
        "arialnarrowitalic": "ARIALNI.TTF",
        "arialnarrowbolditalic": "ARIALNBI.TTF",
        "arialblack": "ariblk.ttf",
        "calibri": "calibri.ttf",
        "calibriregular": "calibri.ttf",
        "calibribold": "calibrib.ttf",
        "calibriitalic": "calibrii.ttf",
        "calibribolditalic": "calibriz.ttf",
        "timesnewroman": "times.ttf",
        "timesnewromanpsmt": "times.ttf",
        "timesnewromanbold": "timesbd.ttf",
        "timesnewromanpsboldmt": "timesbd.ttf",
        "timesnewromanitalic": "timesi.ttf",
        "timesnewromanpsitalicmt": "timesi.ttf",
        "couriernew": "cour.ttf",
        "couriernewpsmt": "cour.ttf",
        "couriernewbold": "courbd.ttf",
        "couriernewpsboldmt": "courbd.ttf",
    }
    filename = system_files.get(key)
    if not filename:
        results.append(source_result(
            "system_font", "not_found", font_identity
        ))
        return None, results

    system_path = os.path.join(
        os.environ.get("WINDIR", r"C:\Windows"), "Fonts", filename
    )
    try:
        if not Path(system_path).is_file():
            results.append(source_result(
                "system_font", "not_found", font_identity
            ))
            return None, results
        with open(system_path, "rb") as font_file:
            font_file.read(1)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        results.append(source_result(
            "system_font",
            "invalid",
            font_identity,
            reason="system_font_file_unreadable",
            path=system_path,
            exception="%s: %s" % (exc.__class__.__name__, exc),
        ))
        return None, results

    results.append(source_result(
        "system_font", "found", font_identity, path=system_path
    ))
    return system_path, results


def _resolve_shapestring_font_path(
    font_name: str, opts: Optional[ImportOptions] = None
) -> Optional[str]:
    """Compatibility wrapper returning only the old optional exact-font path."""
    try:
        path, _source_results = _resolve_shapestring_font_path_with_evidence(
            font_name, opts, _allow_unbound_compat=True
        )
        return path
    except Exception:
        return None


def _record_shapestring_skip(opts: ImportOptions, reason: str) -> None:
    skips = getattr(opts, "shapestring_skips", None)
    if skips is None:
        return
    skips[reason] = int(skips.get(reason, 0)) + 1


def _record_text_delivery(opts: ImportOptions, bucket: str, count: int) -> None:
    """Accumulate DELIVERED text-entity counts by bucket (TEXTMODE-1)."""
    if int(count or 0) <= 0:
        return
    delivered = getattr(opts, "text_delivered_counts", None)
    if delivered is None:
        return
    delivered[bucket] = int(delivered.get(bucket, 0)) + int(count)


FREECAD_TEXT_IMPORTER_IDENTITY = "bluecollarsystems.freecad.pdf_vector_importer"

# Draft Labels are built with points=[anchor, anchor]; Draft's default
# ArrowTypeStart "Dot" then draws a 1 mm world-sized marker over the first
# glyph of every span (extra ink not in the PDF).  Same constant as
# PDFStyleRestore.LABEL_ARROW_TYPE so creation and GUI-open restore agree.
# FreeCAD 1.0 Labels have ArrowType (no "None") + ArrowSize instead; there a
# zero arrow size hides the marker (PDFStyleRestore.LABEL_ARROW_SIZE_FALLBACK).
LABEL_ARROW_TYPE = "None"
LABEL_ARROW_SIZE_FALLBACK = 0.0


TEXT_ITEM_FALLBACK_LADDERS = {
    "text": ("text", "labels", "3d_text", "glyphs", "geometry", "raster"),
    "labels": ("labels", "text", "3d_text", "glyphs", "geometry", "raster"),
    "3d_text": ("3d_text", "glyphs", "geometry", "text", "labels", "raster"),
    # Outline requests stay within outline semantics. If neither SVG outline
    # representation exists, an exact raster crop preserves appearance; native
    # or 3D text would silently substitute a different font/representation.
    "glyphs": ("glyphs", "geometry", "raster"),
    "geometry": ("geometry", "glyphs", "raster"),
    "raster": ("raster",),
}

CLOSED_SVG_ITEM_IMPOSSIBILITY_REASONS = frozenset(
    {
        "svg_renderer_unavailable",
        "svg_payload_too_large",
        "svg_has_no_glyph_placements",
        "svg_glyph_outlines_unavailable",
        "svg_item_glyph_bounds_unavailable",
        "svg_item_raster_source_only",
        "svg_item_assignment_empty",
    }
)

# A degraded item is listed per item in the report. One sheet whose dominant
# embedded font is unusable degrades every span on the page, so the list is
# capped and the total plus a truncated flag are always stated.
TEXT_ITEM_DEGRADE_REPORT_LIMIT = 200

# The console says the same thing, but a report view is not a report: the
# per-item lines are capped and one closing line names the rest, matching the
# clipped-fill and host-font console precedents.
TEXT_ITEM_DEGRADE_CONSOLE_LIMIT = 20

# Evidence a degraded item carries into the report. The builders' evidence
# dicts also hold whole character layouts; only the identifying fields are
# copied, and every string value is bounded.
TEXT_ITEM_DEGRADE_EVIDENCE_KEYS = (
    "stage",
    "reason_code",
    "exception",
    "font_path",
    "font_identity",
    "font_name",
    "font_source",
    "source_character_index",
    "source_character_codepoint",
    "cleanup_error",
    "ownership_collection_error",
    "unknown_post_baseline_entity_ids",
)


def _bounded_report_text(value: Any, limit: int = 120) -> str:
    """One report/console field's text, bounded so one span cannot flood it."""
    text = str(value if value is not None else "")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _bounded_rung_evidence(evidence: Any) -> Dict[str, Any]:
    """The identifying part of a builder's failure evidence, bounded."""
    if not isinstance(evidence, dict):
        return {}
    bounded: Dict[str, Any] = {}
    for key in TEXT_ITEM_DEGRADE_EVIDENCE_KEYS:
        if key not in evidence:
            continue
        value = evidence[key]
        if isinstance(value, str):
            bounded[key] = _bounded_report_text(value, 240)
        elif isinstance(value, dict):
            bounded[key] = {
                str(sub_key): _bounded_report_text(sub_value, 120)
                if isinstance(sub_value, str)
                else sub_value
                for sub_key, sub_value in value.items()
            }
        elif isinstance(value, (list, tuple)):
            bounded[key] = [
                _bounded_report_text(entry, 120) if isinstance(entry, str) else entry
                for entry in list(value)[:10]
            ]
        else:
            bounded[key] = value
    return bounded


def _text_item_rung_outcome(
    attempted: str,
    outcome: str,
    reason: Any,
    attempt: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One ladder rung's verdict exactly as the degrade report states it."""
    record: Dict[str, Any] = {
        "attempted_type": str(attempted),
        "outcome": str(outcome),
        "reason": str(reason or ""),
    }
    evidence = _bounded_rung_evidence((attempt or {}).get("evidence"))
    if evidence:
        record["evidence"] = evidence
    return record


def _degraded_text_item_record(
    item: Dict[str, Any],
    requested: str,
    attempted_types: List[str],
    rung_outcomes: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """The ladder's terminal answer when no rung could deliver this item.

    Owner directive 2026-09-19: one text item that cannot be delivered costs
    that item, not the document. The classification each builder produced is
    unchanged and stays in the ledger; only the consequence is different.
    """
    outcomes = [dict(entry) for entry in rung_outcomes]
    attempted_outcomes = [
        entry for entry in outcomes if entry.get("outcome") != "skipped"
    ]
    proof_class = (
        "proven_impossible"
        if attempted_outcomes
        and all(
            entry.get("outcome") == "proven_impossible" for entry in attempted_outcomes
        )
        else "unproven_failure"
    )
    return {
        "source_item_id": str(item.get("source_item_id") or ""),
        "requested_type": requested,
        "attempted_type": attempted_types[-1] if attempted_types else requested,
        "final_type": None,
        "outcome": "degraded",
        "verified": False,
        "reason": "text_item_degraded",
        "attempted_types": list(attempted_types),
        "rung_outcomes": outcomes,
        "proof_class": proof_class,
        # Every rung the ladder advanced across proved it removed exactly what
        # it created; an incomplete cleanup is still document-fatal.
        "created_entity_ids": [],
        "removed_entity_ids": [],
        "cleanup_complete": True,
    }


def _normalize_requested_text_type(requested_type: str) -> str:
    if not isinstance(requested_type, str):
        raise ValueError("requested text representation must be a string")
    normalized = re.sub(r"[\s-]+", "_", requested_type.strip().lower())
    normalized = {
        "label": "labels",
        "native_text": "text",
        "draft_text": "text",
        "text3d": "3d_text",
        "3dtext": "3d_text",
        "3d": "3d_text",
        "outline": "glyphs",
        "outlines": "glyphs",
    }.get(normalized, normalized)
    if normalized not in TEXT_ITEM_FALLBACK_LADDERS:
        raise ValueError("unsupported requested text representation")
    return normalized


def _plain_text_source_value(value: Any, field_name: str) -> Any:
    """Copy PyMuPDF text data into host-independent Python containers."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("%s contains a non-finite number" % field_name)
        return value
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            if not isinstance(key, (str, int, float, bool)):
                raise ValueError("%s contains a non-plain dictionary key" % field_name)
            result[key] = _plain_text_source_value(
                child, "%s.%s" % (field_name, key)
            )
        return result
    if isinstance(value, tuple):
        return tuple(
            _plain_text_source_value(child, field_name) for child in value
        )
    if isinstance(value, list):
        return [
            _plain_text_source_value(child, field_name) for child in value
        ]
    try:
        if all(hasattr(value, attr) for attr in ("x0", "y0", "x1", "y1")):
            return tuple(float(getattr(value, attr)) for attr in ("x0", "y0", "x1", "y1"))
        if all(hasattr(value, attr) for attr in ("x", "y")):
            return (float(value.x), float(value.y))
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("%s cannot be copied safely" % field_name) from exc
    raise ValueError("%s contains a host-specific value" % field_name)


def _finite_source_tuple(value: Any, length: int, field_name: str) -> Tuple[float, ...]:
    plain = _plain_text_source_value(value, field_name)
    if not isinstance(plain, (tuple, list)) or len(plain) != length:
        raise ValueError("%s must contain %d numeric values" % (field_name, length))
    numbers: List[float] = []
    for component in plain:
        if isinstance(component, bool):
            raise ValueError("%s contains a non-numeric value" % field_name)
        try:
            number = float(component)
        except (TypeError, ValueError) as exc:
            raise ValueError("%s contains a non-numeric value" % field_name) from exc
        if not math.isfinite(number):
            raise ValueError("%s contains a non-finite number" % field_name)
        numbers.append(number)
    return tuple(numbers)


def _iter_text_source_items(
    tdict: dict,
    page_num: int,
    pdf_sha256: str,
    requested_type: str,
):
    """Yield canonical, stable, host-independent source items for one page."""
    if not isinstance(tdict, dict):
        raise ValueError("text dictionary must be a dictionary")
    if type(page_num) is not int or page_num <= 0:
        raise ValueError("page number must be a positive integer")
    if not isinstance(pdf_sha256, str):
        raise ValueError("PDF SHA-256 must be a string")
    digest = pdf_sha256.strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("PDF SHA-256 must be exactly 64 hexadecimal characters")
    requested = _normalize_requested_text_type(requested_type)

    blocks = tdict.get("blocks", [])
    if not isinstance(blocks, list):
        raise ValueError("text dictionary blocks must be a list")
    for block_index, block in enumerate(blocks):
        if not isinstance(block, dict):
            raise ValueError("text block must be a dictionary")
        if block.get("type") != 0:
            continue
        lines = block.get("lines", [])
        if not isinstance(lines, list):
            raise ValueError("text block lines must be a list")
        for line_index, line in enumerate(lines):
            if not isinstance(line, dict):
                raise ValueError("text line must be a dictionary")
            spans = line.get("spans", [])
            if not isinstance(spans, list):
                raise ValueError("text line spans must be a list")
            for span_index, source_span in enumerate(spans):
                if not isinstance(source_span, dict):
                    raise ValueError("text span must be a dictionary")
                source_text = source_span.get("text", "")
                if not isinstance(source_text, str):
                    raise ValueError("text span content must be a string")
                is_control = bool(source_text) and all(ord(char) < 32 for char in source_text)
                if not source_text or (source_text.isspace() and not is_control):
                    continue

                source_font = source_span.get("font", "")
                if not isinstance(source_font, str):
                    raise ValueError("text span font must be a string")
                font_identity = _canonical_font_identity(source_font)
                bbox = _finite_source_tuple(
                    source_span.get("bbox"), 4, "span.bbox"
                )
                origin = _finite_source_tuple(
                    source_span.get("origin"), 2, "span.origin"
                )
                line_direction = _finite_source_tuple(
                    line.get("dir"), 2, "line.dir"
                )
                if math.hypot(line_direction[0], line_direction[1]) <= 1e-12:
                    raise ValueError("line direction must be non-zero")
                rotation_deg = _line_angle_deg({"dir": line_direction})
                if not math.isfinite(rotation_deg):
                    raise ValueError("line direction angle must be finite")
                span = _plain_text_source_value(source_span, "span")
                if type(span) is not dict:
                    raise ValueError("canonical span must be a plain dictionary")

                yield {
                    "importer_identity": FREECAD_TEXT_IMPORTER_IDENTITY,
                    "pdf_sha256": digest,
                    "page_number": page_num,
                    "source_item_id": "p%d:b%d:l%d:s%d" % (
                        page_num, block_index, line_index, span_index
                    ),
                    "requested_type": requested,
                    "text": source_text,
                    "font_identity": dict(font_identity),
                    "bbox": bbox,
                    "origin": origin,
                    "line_direction": line_direction,
                    "rotation_deg": float(rotation_deg),
                    "span": span,
                    "block_index": block_index,
                    "line_index": line_index,
                    "span_index": span_index,
                }


class TextItemImpossible(RuntimeError):
    """One exact source item cannot use one exact representation."""

    def __init__(
        self,
        message: str,
        *,
        attempt: Dict[str, Any],
        proof: Dict[str, Any],
    ):
        super().__init__(message)
        self.attempt = dict(attempt or {})
        self.proof = dict(proof or {})


class Text3DExactFontOutlinesUnavailable(RuntimeError):
    """A complete exact-font wire build returned no item outline geometry."""

    reason_code = "text3d_exact_font_outlines_unavailable"

    def __init__(self, evidence: Dict[str, Any]):
        self.evidence = dict(evidence or {})
        super().__init__(
            "exact font produced no outlines for the complete 3D text item"
        )


def _raise_nul_source_text_impossible(
    item: Dict[str, Any],
    requested: str,
    attempted: str,
) -> None:
    """Prove that FreeCAD string-backed text cannot persist a source NUL."""
    source_text = item.get("text") if isinstance(item, dict) else None
    nul_indices = (
        [index for index, character in enumerate(source_text) if character == "\x00"]
        if isinstance(source_text, str)
        else []
    )
    if (
        not nul_indices
        or attempted not in {"text", "labels", "3d_text"}
        or requested not in TEXT_ITEM_FALLBACK_LADDERS
        or attempted not in TEXT_ITEM_FALLBACK_LADDERS[requested]
    ):
        return

    source_text_sha256 = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    source_result = {
        "source": "freecad_string_value_domain",
        "outcome": "proven_impossible",
        "reason_code": "source_text_contains_nul",
        "pdf_sha256": item.get("pdf_sha256"),
        "page_number": item.get("page_number"),
        "source_item_id": item.get("source_item_id"),
        "source_text_sha256": source_text_sha256,
        "nul_codepoint_indices": list(nul_indices),
    }
    proof = {
        "item_specific_proven_impossible": True,
        "importer_identity": FREECAD_TEXT_IMPORTER_IDENTITY,
        "pdf_sha256": item.get("pdf_sha256"),
        "page_number": item.get("page_number"),
        "source_item_id": item.get("source_item_id"),
        "requested_type": requested,
        "attempted_type": attempted,
        "reason_code": "source_text_contains_nul",
        "evidence": {
            "source_text_sha256": source_text_sha256,
            "nul_codepoint_indices": list(nul_indices),
            "host_value_domain": "freecad_string_property",
        },
        "attempted_source_results": [source_result],
        "attempted_sources_complete": True,
        "created_entity_ids": [],
        "removed_entity_ids": [],
        "cleanup_complete": True,
    }
    attempt = {
        "source_item_id": item.get("source_item_id"),
        "requested_type": requested,
        "attempted_type": attempted,
        "final_type": None,
        "outcome": "proven_impossible",
        "reason": "source_text_contains_nul",
        "reason_code": "source_text_contains_nul",
        "created_entity_ids": [],
        "removed_entity_ids": [],
        "cleanup_complete": True,
        "evidence": dict(proof["evidence"]),
        "proof": proof,
    }
    raise TextItemImpossible(
        "%s cannot persist source NUL for %s"
        % (attempted, item.get("source_item_id") or "item"),
        attempt=attempt,
        proof=proof,
    )


def _validated_entity_ids(value, *, field_name: str, allow_empty: bool) -> List[str]:
    if not isinstance(value, list):
        raise ValueError("%s must be a list" % field_name)
    if not allow_empty and not value:
        raise ValueError("%s must not be empty" % field_name)
    if any(
        not isinstance(entity_id, str)
        or not entity_id
        or entity_id != entity_id.strip()
        for entity_id in value
    ):
        raise ValueError("%s must contain exact nonempty string ids" % field_name)
    if len(value) != len(set(value)):
        raise ValueError("%s must contain unique ids" % field_name)
    return list(value)


def _validate_item_impossibility_proof(
    item: Dict[str, Any],
    requested: str,
    attempted: str,
    proof: Dict[str, Any],
) -> Dict[str, Any]:
    """Return a copy only when an impossibility proof is exact and complete."""
    if not isinstance(item, dict) or not isinstance(proof, dict):
        raise ValueError("item and impossibility proof must be dictionaries")
    if proof.get("item_specific_proven_impossible") is not True:
        raise ValueError("proof is not item-specifically proven impossible")
    if (
        item.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
        or proof.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
    ):
        raise ValueError("proof importer identity does not exactly match FreeCAD")

    pdf_sha256 = proof.get("pdf_sha256")
    if (
        not isinstance(pdf_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None
        or pdf_sha256 != item.get("pdf_sha256")
    ):
        raise ValueError("proof PDF SHA-256 does not exactly match the source item")

    page_number = proof.get("page_number")
    if (
        type(page_number) is not int
        or page_number <= 0
        or type(item.get("page_number")) is not int
        or page_number != item.get("page_number")
    ):
        raise ValueError("proof page number does not exactly match the source item")

    source_item_id = proof.get("source_item_id")
    if (
        not isinstance(source_item_id, str)
        or not source_item_id
        or source_item_id != source_item_id.strip()
        or source_item_id != item.get("source_item_id")
    ):
        raise ValueError("proof source item id does not exactly match")
    if proof.get("requested_type") != requested:
        raise ValueError("proof requested representation does not exactly match")
    if proof.get("attempted_type") != attempted:
        raise ValueError("proof attempted representation does not exactly match")
    if (
        requested not in TEXT_ITEM_FALLBACK_LADDERS
        or attempted not in TEXT_ITEM_FALLBACK_LADDERS[requested]
        or attempted == "raster"
    ):
        raise ValueError("attempted representation is not a fallible ladder rung")

    reason_code = proof.get("reason_code")
    if reason_code == "source_text_contains_nul":
        if attempted not in {"text", "labels", "3d_text"}:
            raise ValueError("NUL-text proof does not apply to this representation")
        source_text = item.get("text")
        nul_indices = (
            [
                index
                for index, character in enumerate(source_text)
                if character == "\x00"
            ]
            if isinstance(source_text, str)
            else []
        )
        source_text_sha256 = (
            hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            if isinstance(source_text, str)
            else ""
        )
        evidence = proof.get("evidence")
        attempted_source_results = proof.get("attempted_source_results")
        if (
            not nul_indices
            or not isinstance(evidence, dict)
            or evidence.get("source_text_sha256") != source_text_sha256
            or evidence.get("nul_codepoint_indices") != nul_indices
            or evidence.get("host_value_domain") != "freecad_string_property"
            or not isinstance(attempted_source_results, list)
            or len(attempted_source_results) != 1
            or not isinstance(attempted_source_results[0], dict)
            or attempted_source_results[0].get("source")
            != "freecad_string_value_domain"
            or attempted_source_results[0].get("outcome")
            != "proven_impossible"
            or attempted_source_results[0].get("reason_code") != reason_code
            or attempted_source_results[0].get("pdf_sha256") != pdf_sha256
            or attempted_source_results[0].get("page_number") != page_number
            or attempted_source_results[0].get("source_item_id") != source_item_id
            or attempted_source_results[0].get("source_text_sha256")
            != source_text_sha256
            or attempted_source_results[0].get("nul_codepoint_indices")
            != nul_indices
            or proof.get("attempted_sources_complete") is not True
        ):
            raise ValueError("NUL-text impossibility evidence is incomplete")
        created_ids = _validated_entity_ids(
            proof.get("created_entity_ids"),
            field_name="created_entity_ids",
            allow_empty=True,
        )
        removed_ids = _validated_entity_ids(
            proof.get("removed_entity_ids"),
            field_name="removed_entity_ids",
            allow_empty=True,
        )
        if (
            proof.get("cleanup_complete") is not True
            or set(created_ids) != set(removed_ids)
        ):
            raise ValueError("NUL-text impossibility cleanup is incomplete")
        return dict(proof)

    if attempted in {"glyphs", "geometry"}:
        if reason_code not in CLOSED_SVG_ITEM_IMPOSSIBILITY_REASONS:
            raise ValueError("SVG impossibility reason is not a closed predicate")
        evidence = proof.get("evidence")
        if not isinstance(evidence, dict) or not evidence:
            raise ValueError("SVG impossibility evidence is empty")
        if reason_code == "svg_item_assignment_empty":
            renderer_evidence = evidence.get("renderer_evidence")
            if (
                not isinstance(renderer_evidence, dict)
                or renderer_evidence.get("source_item_id") != source_item_id
                or renderer_evidence.get("assignment_method")
                != "source_manifest_global_bounded_v1"
                or renderer_evidence.get("matched_placement_indices") != []
                or renderer_evidence.get("global_unmatched_placement_indices") != []
                or type(renderer_evidence.get("placement_count")) is not int
                or renderer_evidence.get("placement_count") <= 0
            ):
                raise ValueError(
                    "global empty-assignment impossibility evidence is incomplete"
                )
        attempted_source_results = proof.get("attempted_source_results")
        if (
            not isinstance(attempted_source_results, list)
            or len(attempted_source_results) != 1
            or not isinstance(attempted_source_results[0], dict)
            or attempted_source_results[0].get("source") != "svg_item_renderer"
            or attempted_source_results[0].get("outcome")
            != "proven_impossible"
            or attempted_source_results[0].get("reason_code") != reason_code
            or attempted_source_results[0].get("pdf_sha256") != pdf_sha256
            or attempted_source_results[0].get("page_number") != page_number
            or attempted_source_results[0].get("source_item_id") != source_item_id
            or proof.get("attempted_sources_complete") is not True
        ):
            raise ValueError("SVG impossibility source result is incomplete")
        created_ids = _validated_entity_ids(
            proof.get("created_entity_ids"),
            field_name="created_entity_ids",
            allow_empty=True,
        )
        removed_ids = _validated_entity_ids(
            proof.get("removed_entity_ids"),
            field_name="removed_entity_ids",
            allow_empty=True,
        )
        if proof.get("cleanup_complete") is not True:
            raise ValueError("proof cleanup is incomplete")
        if set(created_ids) != set(removed_ids):
            raise ValueError("proof cleanup did not remove exactly the owned entities")
        return dict(proof)

    if attempted != "3d_text":
        raise ValueError("representation has no closed impossibility predicate")
    if reason_code not in {
        "exact_font_unavailable",
        Text3DExactFontOutlinesUnavailable.reason_code,
    }:
        raise ValueError("proof reason is not a closed exact-font predicate")

    font_identity = proof.get("font_identity")
    item_font_identity = item.get("font_identity")
    if (
        not isinstance(font_identity, dict)
        or not isinstance(item_font_identity, dict)
        or font_identity != item_font_identity
    ):
        raise ValueError("proof font identity does not exactly match")
    raw_name = font_identity.get("raw_name")
    normalized_key = font_identity.get("normalized_key")
    if (
        not isinstance(raw_name, str)
        or not raw_name.strip()
        or raw_name != raw_name.strip()
        or not isinstance(normalized_key, str)
        or not normalized_key
        or normalized_key != normalized_key.strip()
        or normalized_key != _canonical_font_identity(raw_name)["normalized_key"]
    ):
        raise ValueError("proof font identity lacks an exact normalized binding")

    if reason_code == Text3DExactFontOutlinesUnavailable.reason_code:
        source_text = item.get("text")
        source_text_sha256 = (
            hashlib.sha256(
                source_text.encode("utf-8", errors="surrogatepass")
            ).hexdigest()
            if isinstance(source_text, str)
            else ""
        )
        source_text_length = len(source_text) if isinstance(source_text, str) else -1
        non_whitespace_count = (
            sum(not character.isspace() for character in source_text)
            if isinstance(source_text, str)
            else -1
        )
        evidence = proof.get("evidence")
        required_evidence_keys = {
            "source_text_sha256",
            "source_text_length",
            "non_whitespace_character_count",
            "glyph_inventory_length",
            "glyph_outline_count",
            "wire_string_completed",
            "font_sha256",
            "font_source",
            "exact_3d_path_results",
        }
        font_sha256 = (
            evidence.get("font_sha256") if isinstance(evidence, dict) else None
        )
        font_source = (
            evidence.get("font_source") if isinstance(evidence, dict) else None
        )
        exact_path_results = (
            evidence.get("exact_3d_path_results")
            if isinstance(evidence, dict)
            else None
        )
        part_result = (
            exact_path_results[0]
            if isinstance(exact_path_results, list) and len(exact_path_results) == 2
            else None
        )
        shapestring_result = (
            exact_path_results[1]
            if isinstance(exact_path_results, list) and len(exact_path_results) == 2
            else None
        )
        if (
            not isinstance(source_text, str)
            or not source_text
            or source_text.isspace()
            or not isinstance(evidence, dict)
            or set(evidence) != required_evidence_keys
            or evidence.get("source_text_sha256") != source_text_sha256
            or type(evidence.get("source_text_length")) is not int
            or evidence.get("source_text_length") != source_text_length
            or type(evidence.get("non_whitespace_character_count")) is not int
            or evidence.get("non_whitespace_character_count")
            != non_whitespace_count
            or type(evidence.get("glyph_inventory_length")) is not int
            or evidence.get("glyph_inventory_length") != source_text_length
            or type(evidence.get("glyph_outline_count")) is not int
            or evidence.get("glyph_outline_count") != 0
            or evidence.get("wire_string_completed") is not True
            or not isinstance(font_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", font_sha256) is None
            or font_source not in {"embedded_font", "system_font"}
            or not isinstance(part_result, dict)
            or set(part_result)
            != {
                "implementation",
                "outcome",
                "source_text_sha256",
                "source_text_length",
                "non_whitespace_character_count",
                "glyph_inventory_length",
                "glyph_outline_count",
                "wire_string_completed",
            }
            or part_result.get("implementation") != "part_make_wire_string"
            or part_result.get("outcome") != "zero_geometry"
            or part_result.get("source_text_sha256") != source_text_sha256
            or type(part_result.get("source_text_length")) is not int
            or part_result.get("source_text_length") != source_text_length
            or type(part_result.get("non_whitespace_character_count")) is not int
            or part_result.get("non_whitespace_character_count")
            != non_whitespace_count
            or type(part_result.get("glyph_inventory_length")) is not int
            or part_result.get("glyph_inventory_length") != source_text_length
            or type(part_result.get("glyph_outline_count")) is not int
            or part_result.get("glyph_outline_count") != 0
            or part_result.get("wire_string_completed") is not True
            or not isinstance(shapestring_result, dict)
            or set(shapestring_result)
            != {
                "implementation",
                "outcome",
                "recompute_completed",
                "shape_present",
                "shape_is_null",
                "face_count",
                "wire_count",
            }
            or shapestring_result.get("implementation") != "draft_shapestring"
            or shapestring_result.get("outcome") != "zero_geometry"
            or shapestring_result.get("recompute_completed") is not True
            or shapestring_result.get("shape_present") is not True
            or type(shapestring_result.get("shape_is_null")) is not bool
            or type(shapestring_result.get("face_count")) is not int
            or shapestring_result.get("face_count") != 0
            or type(shapestring_result.get("wire_count")) is not int
            or shapestring_result.get("wire_count") != 0
        ):
            raise ValueError("zero-outline exact-font evidence is incomplete")

        attempted_source_results = proof.get("attempted_source_results")
        allowed_source_orders = (
            ["embedded_font"],
            ["embedded_font", "system_font"],
        )
        source_order = (
            [
                result.get("source") if isinstance(result, dict) else None
                for result in attempted_source_results
            ]
            if isinstance(attempted_source_results, list)
            else []
        )
        found_indices = (
            [
                index
                for index, result in enumerate(attempted_source_results)
                if isinstance(result, dict) and result.get("outcome") == "found"
            ]
            if isinstance(attempted_source_results, list)
            else []
        )
        allowed_result_keys = {
            "source",
            "outcome",
            "font_identity",
            "pdf_sha256",
            "page_number",
            "staging_complete",
            "sha256",
        }
        if (
            not isinstance(attempted_source_results, list)
            or source_order not in allowed_source_orders
            or found_indices != [len(attempted_source_results) - 1]
            or any(
                not isinstance(result, dict)
                or result.get("font_identity") != font_identity
                or result.get("pdf_sha256") != pdf_sha256
                or result.get("page_number") != page_number
                or result.get("staging_complete") is not True
                or not set(result).issubset(allowed_result_keys)
                or set(result)
                != (
                    allowed_result_keys
                    if result.get("outcome") == "found"
                    else allowed_result_keys - {"sha256"}
                )
                or "path" in result
                or (
                    index < len(attempted_source_results) - 1
                    and result.get("outcome") != "not_found"
                )
                for index, result in enumerate(attempted_source_results)
            )
            or attempted_source_results[-1].get("sha256") != font_sha256
            or attempted_source_results[-1].get("source") != font_source
            or proof.get("attempted_sources_complete") is not True
        ):
            raise ValueError("zero-outline exact-font source results are incomplete")

        created_ids = _validated_entity_ids(
            proof.get("created_entity_ids"),
            field_name="created_entity_ids",
            allow_empty=True,
        )
        removed_ids = _validated_entity_ids(
            proof.get("removed_entity_ids"),
            field_name="removed_entity_ids",
            allow_empty=True,
        )
        if (
            not created_ids
            or proof.get("cleanup_complete") is not True
            or set(created_ids) != set(removed_ids)
        ):
            raise ValueError(
                "zero-outline impossibility did not clean its exact-font host"
            )
        return dict(proof)

    evidence = proof.get("evidence")
    if (
        not isinstance(evidence, dict)
        or not evidence
        or evidence.get("normalized_key") != normalized_key
    ):
        raise ValueError("proof evidence must be a nonempty dictionary")

    attempted_source_results = proof.get("attempted_source_results")
    if (
        not isinstance(attempted_source_results, list)
        or len(attempted_source_results) != 2
        or [
            result.get("source") if isinstance(result, dict) else None
            for result in attempted_source_results
        ] != ["embedded_font", "system_font"]
        or any(
            not isinstance(result, dict)
            or result.get("outcome") != "not_found"
            or result.get("font_identity") != font_identity
            or result.get("pdf_sha256") != pdf_sha256
            or result.get("page_number") != page_number
            or result.get("staging_complete") is not True
            for result in attempted_source_results
        )
        or proof.get("attempted_sources_complete") is not True
    ):
        raise ValueError(
            "proof must contain exact embedded/system font not-found results"
        )

    created_ids = _validated_entity_ids(
        proof.get("created_entity_ids"),
        field_name="created_entity_ids",
        allow_empty=True,
    )
    removed_ids = _validated_entity_ids(
        proof.get("removed_entity_ids"),
        field_name="removed_entity_ids",
        allow_empty=True,
    )
    if proof.get("cleanup_complete") is not True:
        raise ValueError("proof cleanup is incomplete")
    if set(created_ids) != set(removed_ids):
        raise ValueError("proof cleanup did not remove exactly the owned entities")

    return dict(proof)


def _validated_recorded_text_fallback_proof(
    requested: str,
    source_item_id: str,
    proof: Any,
) -> Dict[str, Any]:
    """Validate that fallback authority is exact, complete, and item-bound."""
    if not isinstance(proof, dict):
        raise ValueError("fallback proof must be a dictionary")
    validated = dict(proof)
    if validated.get("item_specific_proven_impossible") is not True:
        raise ValueError("requested representation is not proven impossible")
    if validated.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY:
        raise ValueError("fallback proof importer identity is invalid")
    pdf_sha256 = validated.get("pdf_sha256")
    if not isinstance(pdf_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None:
        raise ValueError("fallback proof PDF SHA-256 is invalid")
    page_number = validated.get("page_number")
    if type(page_number) is not int or page_number <= 0:
        raise ValueError("fallback proof page number is invalid")
    if validated.get("source_item_id") != source_item_id:
        raise ValueError("fallback proof source item id does not exactly match")
    if validated.get("requested_type") != requested:
        raise ValueError("fallback proof requested representation does not match")
    if not str(validated.get("attempted_type") or "").strip():
        raise ValueError("fallback proof attempted representation is missing")
    evidence = validated.get("evidence")
    if not isinstance(evidence, dict) or not evidence:
        raise ValueError("fallback proof evidence is empty")
    attempted_types = validated.get("attempted_types")
    if (
        not isinstance(attempted_types, list)
        or requested not in attempted_types
        or any(not isinstance(value, str) or not value for value in attempted_types)
    ):
        raise ValueError("fallback proof attempted representations are incomplete")
    attempted_source_results = validated.get("attempted_source_results")
    if not isinstance(attempted_source_results, list) or not attempted_source_results:
        raise ValueError("fallback proof source results are empty")
    if validated.get("attempted_sources_complete") is not True:
        raise ValueError("fallback proof source inspection is incomplete")
    _validated_entity_ids(
        validated.get("created_entity_ids"),
        field_name="fallback proof created_entity_ids",
        allow_empty=True,
    )
    _validated_entity_ids(
        validated.get("removed_entity_ids"),
        field_name="fallback proof removed_entity_ids",
        allow_empty=True,
    )
    if validated.get("cleanup_complete") is not True:
        raise ValueError("fallback proof cleanup is incomplete")

    proof_chain = validated.get("proof_chain")
    if proof_chain is not None:
        if not isinstance(proof_chain, list) or not proof_chain:
            raise ValueError("fallback proof chain is empty")
        for chain_proof in proof_chain:
            if not isinstance(chain_proof, dict):
                raise ValueError("fallback proof chain entry is invalid")
            if (
                chain_proof.get("item_specific_proven_impossible") is not True
                or chain_proof.get("importer_identity")
                != FREECAD_TEXT_IMPORTER_IDENTITY
                or chain_proof.get("pdf_sha256") != pdf_sha256
                or chain_proof.get("page_number") != page_number
                or chain_proof.get("source_item_id") != source_item_id
                or chain_proof.get("requested_type") != requested
                or chain_proof.get("cleanup_complete") is not True
            ):
                raise ValueError("fallback proof chain is not bound to the source item")
            chain_evidence = chain_proof.get("evidence")
            if not isinstance(chain_evidence, dict) or not chain_evidence:
                raise ValueError("fallback proof chain evidence is empty")

    return validated


def _record_text_mode_fallback(
    opts: ImportOptions,
    *,
    requested: str,
    delivered: str,
    reason: str,
    count: int,
    source_item_id: str,
    proof: Dict[str, Any],
) -> None:
    """Record only an item-specific, evidence-backed representation fallback."""
    requested = str(requested or "").strip().lower()
    delivered = str(delivered or "").strip().lower()
    reason = str(reason or "").strip()
    source_item_id = str(source_item_id or "").strip()
    if (
        int(count or 0) <= 0
        or not requested
        or not delivered
        or requested == delivered
        or not reason
        or not source_item_id
    ):
        raise ValueError("fallback record requires exact modes, reason, count, and source id")
    proof = _validated_recorded_text_fallback_proof(
        requested,
        source_item_id,
        proof,
    )
    events = getattr(opts, "text_mode_fallbacks", None)
    if events is None:
        raise ValueError("fallback ledger unavailable")
    for event in events:
        if (
            event.get("requested") == requested
            and event.get("delivered") == delivered
            and event.get("reason") == reason
            and event.get("proof") == proof
        ):
            source_ids = list(event.get("source_item_ids") or [])
            if source_item_id not in source_ids:
                source_ids.append(source_item_id)
                event["count"] = int(event.get("count", 0)) + int(count)
            event["source_item_ids"] = source_ids
            return
    events.append(
        {
            "requested": requested,
            "delivered": delivered,
            "reason": reason,
            "count": int(count),
            "source_item_ids": [source_item_id],
            "proof": proof,
        }
    )


class TextRepresentationFailure(RuntimeError):
    """A requested text representation failed without proven fallback authority."""

    def __init__(self, message: str, attempt: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.attempt = dict(attempt or {})


def _append_text_item_attempt(opts: ImportOptions, attempt: Dict[str, Any]) -> None:
    ledger = getattr(opts, "text_delivery_attempts", None)
    if not isinstance(ledger, list):
        raise ValueError("text delivery attempt ledger is unavailable")
    entry = dict(attempt or {})
    if not ledger or ledger[-1] != entry:
        ledger.append(entry)


def _failed_text_item_attempt(
    item: Dict[str, Any],
    requested: str,
    attempted: str,
    reason: str,
    reported: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    reported = reported if isinstance(reported, dict) else {}

    def reported_ids(field_name: str) -> List[str]:
        value = reported.get(field_name)
        if not isinstance(value, list):
            return []
        return [
            entity_id
            for entity_id in value
            if isinstance(entity_id, str) and entity_id
        ]

    created_ids = reported_ids("created_entity_ids")
    removed_ids = reported_ids("removed_entity_ids")
    cleanup_complete = bool(
        reported.get("cleanup_complete") is True
        and set(created_ids) == set(removed_ids)
    )
    return {
        "source_item_id": str(item.get("source_item_id") or ""),
        "requested_type": requested,
        "attempted_type": attempted,
        "final_type": None,
        "outcome": "failed",
        "reason": str(reason or "text_delivery_failed"),
        "created_entity_ids": created_ids,
        "removed_entity_ids": removed_ids,
        "cleanup_complete": cleanup_complete,
    }


def _page_text_setup_failure(
    item: Dict[str, Any],
    requested: str,
    attempted: str,
    stage: str,
    error: BaseException,
) -> TextRepresentationFailure:
    """A page-scoped setup step failed for this rung, and it owns no host object.

    Reading the page's source character geometry and staging the page's
    embedded fonts happen inside the native and 3D deliverers but belong to the
    page, not to the item: the first only reads the PDF and the second only
    writes the add-on's font cache. Neither can leave a host object behind, so
    the attempt states an exact empty cleanup and the ladder may walk to a rung
    that does not need that setup. The ledger reason is the same
    ``generic_exception:<Class>`` this failure has always produced - the
    classification is unchanged, only the consequence is.
    """
    attempt = _failed_text_item_attempt(
        item,
        requested,
        attempted,
        "generic_exception:%s" % error.__class__.__name__,
        {
            "created_entity_ids": [],
            "removed_entity_ids": [],
            "cleanup_complete": True,
        },
    )
    attempt["evidence"] = {
        "stage": stage,
        "exception": "%s: %s" % (error.__class__.__name__, error),
    }
    return TextRepresentationFailure(
        "%s delivery failed without a validated impossibility proof: %s page "
        "setup failed: %s" % (attempted, stage, error),
        attempt,
    )


def _normalize_impossible_attempt(
    item: Dict[str, Any],
    requested: str,
    attempted: str,
    attempt: Dict[str, Any],
    proof: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(attempt, dict) or not attempt:
        raise ValueError("typed impossibility must include an exact attempt")
    if attempt.get("source_item_id") != item.get("source_item_id"):
        raise ValueError("impossibility attempt source item id does not match")
    if attempt.get("requested_type") != requested:
        raise ValueError("impossibility attempt requested representation does not match")
    if attempt.get("attempted_type") != attempted:
        raise ValueError("impossibility attempt representation does not match")
    if attempt.get("final_type") is not None:
        raise ValueError("impossible attempt cannot have a final representation")
    if attempt.get("outcome") != "proven_impossible":
        raise ValueError("impossibility attempt outcome is not proven_impossible")
    if attempt.get("reason_code") != proof.get("reason_code"):
        raise ValueError("impossibility attempt reason does not match its proof")

    created_ids = _validated_entity_ids(
        attempt.get("created_entity_ids"),
        field_name="attempt.created_entity_ids",
        allow_empty=True,
    )
    removed_ids = _validated_entity_ids(
        attempt.get("removed_entity_ids"),
        field_name="attempt.removed_entity_ids",
        allow_empty=True,
    )
    if created_ids != proof.get("created_entity_ids"):
        raise ValueError("impossibility attempt created ids do not match its proof")
    if removed_ids != proof.get("removed_entity_ids"):
        raise ValueError("impossibility attempt removed ids do not match its proof")
    if attempt.get("cleanup_complete") is not True:
        raise ValueError("impossibility attempt cleanup is incomplete")

    normalized = dict(attempt)
    normalized["proof"] = dict(proof)
    return normalized


def _normalize_verified_text_item_result(
    item: Dict[str, Any],
    requested: str,
    attempted: str,
    result: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(result, dict) or not result:
        raise ValueError("deliverer returned no result")
    if result.get("outcome") != "verified":
        raise ValueError("deliverer result is not verified")
    if result.get("source_item_id") != item.get("source_item_id"):
        raise ValueError("deliverer result source item id does not match")
    if "requested_type" in result and result.get("requested_type") != requested:
        raise ValueError("deliverer result requested representation does not match")
    if result.get("attempted_type") != attempted:
        raise ValueError("deliverer result attempted representation does not match")
    if result.get("final_type") != attempted:
        raise ValueError("deliverer result final representation does not match")
    created_ids = _validated_entity_ids(
        result.get("created_entity_ids"),
        field_name="created_entity_ids",
        allow_empty=False,
    )
    removed_ids = _validated_entity_ids(
        result.get("removed_entity_ids", []),
        field_name="removed_entity_ids",
        allow_empty=True,
    )
    delivery_ids = _validated_entity_ids(
        result.get("delivery_entity_ids", created_ids),
        field_name="delivery_entity_ids",
        allow_empty=False,
    )
    support_ids = _validated_entity_ids(
        result.get("support_entity_ids", []),
        field_name="support_entity_ids",
        allow_empty=True,
    )
    created_set = set(created_ids)
    removed_set = set(removed_ids)
    delivery_set = set(delivery_ids)
    support_set = set(support_ids)
    if not removed_set.issubset(created_set):
        raise ValueError("deliverer result reports removal of an unowned entity")
    if (
        not delivery_set.issubset(created_set)
        or not support_set.issubset(created_set)
        or delivery_set.intersection(support_set)
        or delivery_set.union(support_set) != created_set
    ):
        raise ValueError("deliverer result delivery/support ownership is invalid")
    if not created_set.difference(removed_set):
        raise ValueError("deliverer result has no verified final entity")
    if result.get("cleanup_complete") is not True:
        raise ValueError("deliverer result cleanup is unverified")
    evidence = result.get("evidence")
    if not isinstance(evidence, dict) or not evidence:
        raise ValueError("deliverer result evidence is empty or unverified")

    normalized = dict(result)
    normalized.update(
        {
            "requested_type": requested,
            "attempted_type": attempted,
            "final_type": attempted,
            "created_entity_ids": created_ids,
            "delivery_entity_ids": delivery_ids,
            "support_entity_ids": support_ids,
            "removed_entity_ids": removed_ids,
            "evidence": dict(evidence),
        }
    )
    return normalized


def _aggregate_text_item_fallback_proof(
    item: Dict[str, Any],
    requested: str,
    attempted_types: List[str],
    proofs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    proof_chain = [dict(proof) for proof in proofs]
    last_proof = proof_chain[-1]
    aggregate = {
        "item_specific_proven_impossible": True,
        "importer_identity": item.get("importer_identity"),
        "pdf_sha256": item.get("pdf_sha256"),
        "page_number": item.get("page_number"),
        "source_item_id": item.get("source_item_id"),
        "requested_type": requested,
        "attempted_type": last_proof["attempted_type"],
        "reason_code": last_proof["reason_code"],
        "evidence": {
            "reason_codes": [proof["reason_code"] for proof in proof_chain],
            "proof_chain_length": len(proof_chain),
        },
        "attempted_types": list(attempted_types),
        "attempted_source_results": [
            dict(result)
            for proof in proof_chain
            for result in proof["attempted_source_results"]
        ],
        "attempted_sources_complete": True,
        "created_entity_ids": [
            entity_id
            for proof in proof_chain
            for entity_id in proof["created_entity_ids"]
        ],
        "removed_entity_ids": [
            entity_id
            for proof in proof_chain
            for entity_id in proof["removed_entity_ids"]
        ],
        "cleanup_complete": True,
        "proof_chain": proof_chain,
    }
    for proof in proof_chain:
        if proof.get("font_identity"):
            aggregate["font_identity"] = dict(proof["font_identity"])
            break
    return aggregate


def _run_text_item_fallback_ladder(
    item: Dict[str, Any],
    requested: str,
    deliverers: Dict[str, Any],
    opts: ImportOptions,
) -> Dict[str, Any]:
    """Deliver one source item, or report exactly why it could not be delivered.

    Advancing across an exact proven impossibility is unchanged. A rung that
    failed *without* proof now also advances, but only when its own attempt
    shows it removed every host object it made: an orphan object leaves the
    document in an unknown state and is still fatal. When no rung delivers,
    the item is returned as a degraded record rather than costing the whole
    document (owner directive 2026-09-19). The failure classification every
    builder produces is untouched and stays in the attempt ledger.
    """
    requested_mode = requested if isinstance(requested, str) else ""
    bound_item = copy.deepcopy(item) if isinstance(item, dict) else {}
    source_item_id = bound_item.get("source_item_id")
    item_requested = bound_item.get("requested_type")
    if (
        requested_mode not in TEXT_ITEM_FALLBACK_LADDERS
        or not isinstance(item, dict)
        or bound_item.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
        or not isinstance(source_item_id, str)
        or not source_item_id
        or source_item_id != source_item_id.strip()
        or (item_requested is not None and item_requested != requested_mode)
        or not isinstance(deliverers, dict)
    ):
        failed = _failed_text_item_attempt(
            bound_item,
            requested_mode,
            requested_mode,
            "invalid_fallback_executor_input",
        )
        _append_text_item_attempt(opts, failed)
        raise TextRepresentationFailure("Invalid text item fallback request", failed)

    attempted_types: List[str] = []
    validated_proofs: List[Dict[str, Any]] = []
    rung_outcomes: List[Dict[str, Any]] = []
    unproven_rung_failure = False
    for attempted_mode in TEXT_ITEM_FALLBACK_LADDERS[requested_mode]:
        deliverer = deliverers.get(attempted_mode)
        if not callable(deliverer):
            failed = _failed_text_item_attempt(
                bound_item,
                requested_mode,
                attempted_mode,
                "deliverer_unavailable",
            )
            _append_text_item_attempt(opts, failed)
            raise TextRepresentationFailure(
                "%s deliverer is unavailable" % attempted_mode,
                failed,
            )
        attempted_types.append(attempted_mode)

        try:
            result = deliverer(copy.deepcopy(bound_item), attempted_mode, opts)
        except ImportCancelled:
            # Cancellation is the operator's answer, never a delivery failure.
            raise
        except TextItemImpossible as impossible:
            try:
                proof = _validate_item_impossibility_proof(
                    bound_item,
                    requested_mode,
                    attempted_mode,
                    impossible.proof,
                )
                proven_attempt = _normalize_impossible_attempt(
                    bound_item,
                    requested_mode,
                    attempted_mode,
                    impossible.attempt,
                    proof,
                )
            except Exception as proof_error:
                failed = _failed_text_item_attempt(
                    bound_item,
                    requested_mode,
                    attempted_mode,
                    "invalid_impossibility_proof",
                    impossible.attempt,
                )
                _append_text_item_attempt(opts, failed)
                raise TextRepresentationFailure(
                    "%s impossibility proof rejected: %s"
                    % (attempted_mode, proof_error),
                    failed,
                ) from impossible
            _append_text_item_attempt(opts, proven_attempt)
            validated_proofs.append(proof)
            if proven_attempt.get("removed_entity_ids"):
                # A proof that built and then removed a host object frees a
                # name FreeCAD hands straight to the next item.
                _refresh_native_text_index_after_item_rollback(opts)
            rung_outcomes.append(
                _text_item_rung_outcome(
                    attempted_mode,
                    "proven_impossible",
                    proof.get("reason_code"),
                    proven_attempt,
                )
            )
            if attempted_mode == "raster":
                # The terminal rung proved itself impossible: there is nothing
                # below it, so the item is degraded rather than the document.
                break
            continue
        except TextRepresentationFailure as failure:
            if not failure.attempt:
                # No attempt record means the builder broke its own contract.
                failed = _failed_text_item_attempt(
                    bound_item,
                    requested_mode,
                    attempted_mode,
                    "text_representation_failure",
                )
                _append_text_item_attempt(opts, failed)
                raise TextRepresentationFailure(str(failure), failed) from failure
            failed = dict(failure.attempt)
            _append_text_item_attempt(opts, failed)
            if failed.get("cleanup_complete") is not True:
                # Host objects this rung created are still in the document.
                # That is structural, not one item's problem.
                raise
            if failed.get("removed_entity_ids"):
                _refresh_native_text_index_after_item_rollback(opts)
            unproven_rung_failure = True
            rung_outcomes.append(
                _text_item_rung_outcome(
                    attempted_mode, "failed", failed.get("reason"), failed
                )
            )
            continue
        except Exception as error:
            # An exception that escaped the deliverer carries no cleanup record
            # at all, so what it left behind is unknown and the document is
            # still the right blast radius. A step that provably owns no host
            # object - the page-scoped source read and font staging in
            # ``_render_canonical_text_items`` - states that exactly and raises
            # TextRepresentationFailure above instead of arriving here, which
            # is how a locked font cache costs its items and not the sheet.
            failed = _failed_text_item_attempt(
                bound_item,
                requested_mode,
                attempted_mode,
                "generic_exception:%s" % error.__class__.__name__,
            )
            _append_text_item_attempt(opts, failed)
            raise TextRepresentationFailure(
                "%s delivery failed without a validated impossibility proof: %s"
                % (attempted_mode, error),
                failed,
            ) from error

        try:
            normalized = _normalize_verified_text_item_result(
                bound_item,
                requested_mode,
                attempted_mode,
                result,
            )
        except Exception as result_error:
            failed = _failed_text_item_attempt(
                bound_item,
                requested_mode,
                attempted_mode,
                "empty_mismatched_or_unverified_result",
                result if isinstance(result, dict) else None,
            )
            _append_text_item_attempt(opts, failed)
            raise TextRepresentationFailure(
                "%s returned an empty, mismatched, or unverified result: %s"
                % (attempted_mode, result_error),
                failed,
            ) from result_error

        normalized["attempted_types"] = list(attempted_types)
        normalized["proof_chain"] = [dict(proof) for proof in validated_proofs]
        if unproven_rung_failure:
            # Drawn, but not at the requested representation and without a
            # proof that the requested one was impossible. That is a degrade:
            # it is reported per item and it keeps the sheet uncertified.
            normalized["representation_degraded"] = True
            normalized["rung_outcomes"] = [dict(entry) for entry in rung_outcomes]
            normalized["proof_class"] = "unproven_failure"
        _append_text_item_attempt(opts, normalized)
        if validated_proofs and not unproven_rung_failure:
            fallback_proof = _aggregate_text_item_fallback_proof(
                bound_item,
                requested_mode,
                attempted_types,
                validated_proofs,
            )
            _record_text_mode_fallback(
                opts,
                requested=requested_mode,
                delivered=attempted_mode,
                reason="proof_gated:" + " -> ".join(
                    "%s:%s" % (proof["attempted_type"], proof["reason_code"])
                    for proof in validated_proofs
                ),
                count=1,
                source_item_id=source_item_id,
                proof=fallback_proof,
            )
        return normalized

    # Every rung is spent, including the terminal raster crop. The item is
    # degraded: nothing is drawn for it, it is never counted as delivered, and
    # the report names it with every rung's own verdict.
    degraded = _degraded_text_item_record(
        bound_item, requested_mode, attempted_types, rung_outcomes
    )
    _append_text_item_attempt(opts, degraded)
    return degraded


def _build_text_size_crosschecks(opts: ImportOptions) -> Dict[str, Any]:
    """P1-5 (SU parity): declared-vs-achieved 3D Text size telemetry blocks.

    Width: per delivered native 3D Text span, the achieved/declared
    baseline-advance ratio from the same measurements the importer already
    verified against the 3% tolerance (evidence ``verified_advance`` over
    ``target_advance``/``source_advance``). Height: faithful nominal target
    heights (PDF text matrix -> FC mm); the per-axis width calibration never
    rescales the height axis (exactly 1.0), mirroring SketchUp's
    ``text_height_crosscheck``/``text_width_crosscheck`` report blocks.
    Returns only the blocks that have data (empty dict on raster-only or
    text-free imports).
    """
    ledger = getattr(opts, "text_delivery_attempts", None)
    entries = ledger if isinstance(ledger, list) else []
    width_ratios: List[float] = []
    height_samples: List[float] = []
    out_of_tolerance = 0
    failed_attempts = 0
    for attempt in entries:
        if not isinstance(attempt, dict):
            continue
        if str(attempt.get("attempted_type") or "") != "3d_text":
            continue
        if str(attempt.get("outcome") or "") != "verified":
            failed_attempts += 1
            continue
        evidence = attempt.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        declared = evidence.get("target_advance", evidence.get("source_advance"))
        achieved = evidence.get("verified_advance")
        try:
            declared_f = float(declared)
            achieved_f = float(achieved)
        except (TypeError, ValueError):
            declared_f = achieved_f = float("nan")
        if (
            math.isfinite(declared_f)
            and declared_f > 0.0
            and math.isfinite(achieved_f)
            and achieved_f > 0.0
        ):
            width_ratios.append(achieved_f / declared_f)
            if abs(achieved_f - declared_f) > max(0.05, declared_f * 0.03):
                out_of_tolerance += 1
        try:
            nominal_f = float(evidence.get("nominal_height"))
        except (TypeError, ValueError):
            nominal_f = float("nan")
        if math.isfinite(nominal_f) and nominal_f > 0.0:
            height_samples.append(nominal_f)

    blocks: Dict[str, Any] = {}
    if width_ratios or failed_attempts:
        ratios = sorted(width_ratios)
        blocks["text_width_crosscheck"] = {
            "sample_count": len(ratios),
            "min_factor": round(ratios[0], 5) if ratios else 0.0,
            "median_factor": round(ratios[len(ratios) // 2], 5) if ratios else 0.0,
            "max_factor": round(ratios[-1], 5) if ratios else 0.0,
            "policy": "verified_over_declared_baseline_advance",
            "out_of_tolerance_count": out_of_tolerance,
            "failed_attempt_count": failed_attempts,
            "note": (
                "Achieved/declared baseline-advance ratios for delivered "
                "native 3D Text spans (per-axis X calibration; the height "
                "axis is never rescaled). Every delivered span already "
                "passed the importer's max(0.05mm, 3%) advance verification, "
                "so out_of_tolerance_count > 0 indicates a verification bug."
            ),
        }
    if height_samples:
        heights = sorted(height_samples)
        blocks["text_height_crosscheck"] = {
            "sample_count": len(heights),
            "min_mm": round(heights[0], 5),
            "median_mm": round(heights[len(heights) // 2], 5),
            "max_mm": round(heights[-1], 5),
            "policy": "nominal_pdf_text_matrix_height_mm",
            "note": (
                "Faithful nominal PDF target heights (text-matrix pt -> mm "
                "x scale) for delivered native 3D Text spans. The width "
                "calibration scales the baseline axis only; the height axis "
                "factor is always exactly 1.0."
            ),
        }
    return blocks


def _write_terminal_representation_failure_report(
    *,
    pdf_path: str,
    opts: ImportOptions,
    total_pages: int,
    pages_imported: int,
    elapsed_ms: float,
    failure: BaseException,
) -> str:
    """Persist the exact failed attempt after the document transaction aborts."""
    report_extra = dict(getattr(opts, "_report_extra", {}) or {})
    report_extra.update(
        {
            "result_status": "failed",
            "terminal_failure": {
                "type": failure.__class__.__name__,
                "message": str(failure),
                "attempt": dict(getattr(failure, "attempt", {}) or {}),
            },
        }
    )
    opts._report_extra = report_extra
    opts.phase_timings_ms["total_ms"] = float(elapsed_ms)
    fallback_used, fallback_reason = _report_fallback_state(opts)
    report_path = opts.import_report_path or _default_import_report_path(pdf_path)
    return write_import_report(
        pdf_path=pdf_path,
        output_path=report_path,
        opts=opts,
        pages_imported=int(pages_imported),
        total_pages=int(total_pages),
        primitive_count=0,
        text_count=sum(
            int(value or 0)
            for value in (getattr(opts, "text_delivered_counts", {}) or {}).values()
        ),
        elapsed_ms=float(elapsed_ms),
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
    )


def _host_object_id(obj) -> str:
    return str(getattr(obj, "Name", "") or getattr(obj, "Label", "") or "")


def _document_objects(doc, *, required: bool = False) -> List[Any]:
    try:
        return list(getattr(doc, "Objects", []) or [])
    except (AttributeError, RuntimeError, TypeError):
        if required:
            raise
        return []


def _prepare_native_text_object_index(
    opts: ImportOptions,
    doc,
    *,
    refresh: bool = False,
    required: bool = False,
) -> Dict[str, Any]:
    """Index document membership once per text-delivery batch.

    FreeCAD's ``Document.Objects`` accessor materializes the complete object
    collection.  Reading it for every source span makes native text delivery
    quadratic on drawing sheets.  The import is synchronous, so one index at
    the start of each page is authoritative; successful deliveries extend it
    in constant time.  A terminal failure still performs a full scan so any
    partially-created factory objects can be rolled back safely.
    """
    index = getattr(opts, "_native_text_object_index", None)
    if not isinstance(index, dict) or index.get("document") is not doc:
        index = {
            "document": doc,
            "object_ids": set(),
            "entity_ids": set(),
        }
        refresh = True
    if refresh:
        objects = _document_objects(doc, required=required)
        index["object_ids"] = {id(host_obj) for host_obj in objects}
        index["entity_ids"] = {
            entity_id
            for entity_id in (_host_object_id(host_obj) for host_obj in objects)
            if entity_id
        }
    opts._native_text_object_index = index
    return index


def _refresh_native_text_index_after_item_rollback(opts: ImportOptions) -> None:
    """Rebuild the page's native-object index after an item-scoped rollback.

    FreeCAD recycles a removed object's ``Name``. A rolled-back item leaves
    its name in this index, so the next native delivery sees its own brand-new
    object as one that already existed and fails
    ``native_text_creation_or_style_failed`` — measured as one degraded item
    turning into 2,152 on a 2,376-span sheet. ``_restore_page_result_telemetry``
    does the same thing for page- and import-scoped rollbacks.
    """
    index = getattr(opts, "_native_text_object_index", None)
    if not isinstance(index, dict):
        return
    doc = index.get("document")
    if doc is None:
        opts._native_text_object_index = None
        return
    _prepare_native_text_object_index(opts, doc, refresh=True)


def _remember_native_text_object(opts: ImportOptions, host_obj) -> None:
    """Extend the page object index after a verified delivery. O(1)."""
    index = getattr(opts, "_native_text_object_index", None)
    if not isinstance(index, dict):
        return
    object_ids = index.get("object_ids")
    entity_ids = index.get("entity_ids")
    if isinstance(object_ids, set):
        object_ids.add(id(host_obj))
    entity_id = _host_object_id(host_obj)
    if entity_id and isinstance(entity_ids, set):
        entity_ids.add(entity_id)


def _text_host_document(shape_string, text_group):
    for candidate in (
        getattr(shape_string, "Document", None),
        getattr(text_group, "Document", None),
        getattr(FreeCAD, "ActiveDocument", None) if FreeCAD is not None else None,
    ):
        if candidate is not None:
            return candidate
    return None


def _remove_owned_text_objects(doc, text_group, owned: List[Any]) -> Tuple[List[str], bool]:
    """Remove only objects created by the current attempt, in reverse order."""
    owned_records: List[Tuple[Any, str]] = []
    for obj in owned:
        try:
            obj_id = _host_object_id(obj)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            obj_id = ""
        owned_records.append((obj, obj_id))

    removed: List[str] = []
    seen = set()
    for obj, obj_id in reversed(owned_records):
        if not obj_id or obj_id in seen:
            continue
        seen.add(obj_id)
        current = None
        try:
            current = doc.getObject(obj_id)
        except (AttributeError, RuntimeError, TypeError):
            current = next(
                (candidate for candidate in _document_objects(doc) if candidate is obj),
                None,
            )
        if current is not obj:
            continue
        try:
            remove_from_group = getattr(text_group, "removeObject", None)
            if callable(remove_from_group):
                remove_from_group(obj)
            elif hasattr(text_group, "objects") and obj in text_group.objects:
                text_group.objects.remove(obj)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
        try:
            doc.removeObject(obj_id)
            removed.append(obj_id)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            continue

    live_ids = {_host_object_id(obj) for obj in _document_objects(doc)}
    complete = all(not obj_id or obj_id not in live_ids for _obj, obj_id in owned_records)
    return removed, complete


def _source_span_advance_fc(span: dict, line: dict, scale: float) -> float:
    """Return the source span's baseline advance in host units."""
    bbox = _span_bbox_pdf(span)
    direction = line.get("dir", (1.0, 0.0)) or (1.0, 0.0)
    try:
        dx, dy = float(direction[0]), float(direction[1])
    except (IndexError, TypeError, ValueError):
        dx, dy = 1.0, 0.0
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        dx, dy, length = 1.0, 0.0, 1.0
    ux, uy = dx / length, dy / length

    # Axis-aligned source spans carry their exact advance directly in bbox.
    # recover_span_quad can expand those bounds using font metrics by ~1%,
    # which is enough to create visible drift across long table headings.
    if bbox and abs(uy) <= 1e-7:
        advance = abs(float(bbox[2]) - float(bbox[0]))
    elif bbox and abs(ux) <= 1e-7:
        advance = abs(float(bbox[3]) - float(bbox[1]))
    else:
        try:
            quad = fitz.recover_span_quad(direction, span)
            left = _xy(quad.ul)
            right = _xy(quad.ur)
            advance = math.hypot(right[0] - left[0], right[1] - left[1])
        except (AttributeError, RuntimeError, TypeError, ValueError):
            if not bbox:
                return 0.0
            x0, y0, x1, y1 = bbox
            advance = abs(ux) * abs(x1 - x0) + abs(uy) * abs(y1 - y0)
    return max(0.0, float(advance) * abs(float(scale)))


def _shape_baseline_extent(shape, angle_deg: float) -> Optional[float]:
    """Project a host shape onto its rendered text-baseline axis."""
    try:
        vertices = list(getattr(shape, "Vertexes", []) or [])
        if not vertices:
            return None
        radians = math.radians(float(angle_deg))
        ux, uy = math.cos(radians), math.sin(radians)
        projected = [
            float(vertex.Point.x) * ux + float(vertex.Point.y) * uy
            for vertex in vertices
        ]
        return max(projected) - min(projected)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None


def _annotate_text_host_object(obj, source_item_id: str, representation: str) -> None:
    """Persist stable source identity and requested representation on a host object."""
    properties = set(getattr(obj, "PropertiesList", []) or [])
    add_property = getattr(obj, "addProperty", None)
    for name, value in (
        ("PDFSourceItemId", source_item_id),
        ("PDFRepresentation", representation),
    ):
        if name not in properties and callable(add_property):
            add_property("App::PropertyString", name, "PDF Import")
            properties.add(name)
        setattr(obj, name, str(value))
    if representation == "raster" and str(getattr(obj, "TypeId", "")) == "Image::ImagePlane":
        view = getattr(obj, "ViewObject", None)
        if view is not None:
            # Source pixels already contain the PDF renderer's colors. Native
            # material lighting would turn white image backgrounds gray.
            view.DisplayMode = "No shading"
            try:
                from PDFImageRenderSync import ensure_image_render_sync
            except ImportError:
                from .PDFImageRenderSync import ensure_image_render_sync
            ensure_image_render_sync(obj)


def _format_color_metadata(
    source_color: Optional[Tuple[float, float, float]],
) -> str:
    """Format a source color as persisted metadata (read-only companion of
    _persist_text_style_metadata so verifiers never re-write properties)."""
    return (
        ",".join(format(float(channel), ".9g") for channel in source_color)
        if source_color is not None
        else ""
    )


def _persist_text_style_metadata(
    obj,
    *,
    font_name: str,
    font_size: float,
    source_color: Optional[Tuple[float, float, float]],
) -> str:
    """Persist source style on an App object, including in headless FreeCADCmd."""
    color_metadata = _format_color_metadata(source_color)
    properties = set(getattr(obj, "PropertiesList", []) or [])
    add_property = getattr(obj, "addProperty", None)
    for property_kind, property_name, property_value in (
        ("App::PropertyString", "PDFTextFontName", str(font_name)),
        ("App::PropertyFloat", "PDFTextFontSize", float(font_size)),
        ("App::PropertyString", "PDFTextJustification", "Left"),
        ("App::PropertyString", "PDFTextColorRGB", color_metadata),
    ):
        if property_name not in properties and callable(add_property):
            add_property(property_kind, property_name, "PDF Import")
            properties.add(property_name)
        setattr(obj, property_name, property_value)
    return color_metadata


def _make_shapestring_host(doc, source_text: str, font_path: str):
    """Create a ShapeString host WITHOUT tessellating it (perf lever P1).

    Draft.make_shapestring recomputes immediately at its default Size=100
    (draftmake/make_shapestring.py), so every span used to tessellate twice:
    once at the wrong size in the factory and again after the caller set the
    real Size. Constructing the Part::Part2DObjectPython with the Draft
    ShapeString proxy directly defers the one real tessellation to
    _create_verified_text3d_entity's recompute at final properties.

    Falls back to the Draft factory (identical semantics, slower) whenever the
    Draft internals are unavailable, so behavior never changes — only cost.
    """
    proxy_cls = None
    try:
        from draftobjects.shapestring import ShapeString as proxy_cls  # type: ignore
    except ImportError:
        proxy_cls = None
    if proxy_cls is not None and doc is not None and hasattr(doc, "addObject"):
        obj = None
        try:
            obj = doc.addObject("Part::Part2DObjectPython", "ShapeString")
            proxy_cls(obj)
            obj.String = source_text
            obj.FontFile = font_path
            obj.Tracking = 0
            if FreeCAD is not None and bool(getattr(FreeCAD, "GuiUp", False)):
                try:
                    from draftviewproviders.view_shapestring import (
                        ViewProviderShapeString,
                    )

                    ViewProviderShapeString(obj.ViewObject)
                except (ImportError, AttributeError, RuntimeError, TypeError, ValueError):
                    pass
            return obj
        except (AttributeError, RuntimeError, TypeError, ValueError):
            # Never leak a half-built host object into the document.
            if obj is not None:
                try:
                    doc.removeObject(obj.Name)
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    pass
    make_shapestring = getattr(
        Draft,
        "make_shapestring",
        getattr(Draft, "makeShapeString", None),
    )
    if not callable(make_shapestring):
        raise AttributeError("Draft ShapeString API unavailable")
    return make_shapestring(source_text, font_path)


def _shape_solid_count(shape) -> int:
    """Count solids without materializing the full OCC sub-shape array."""
    count_element = getattr(shape, "countElement", None)
    if callable(count_element):
        try:
            return int(count_element("Solid"))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
    try:
        return len(list(getattr(shape, "Solids", []) or []))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 0


def _persist_text3d_source_metadata(
    obj,
    *,
    source_text: str,
    font_path: str,
    font_sha256: str,
    depth: float,
    target_advance_fc: float,
    horizontal_scale: float,
) -> None:
    """Record the exact source span and geometry recipe for save/reopen.

    The values are provenance only: changing them would not reshape the solid
    letters, so each one is shown read-only in the property editor.

    ``PDFSourceText`` stays the original characters when FreeCAD can store
    them. Control characters and other code points that FreeCAD 26 replaces
    with ``_`` on save are written as a reversible escape. The fingerprint is
    always the hash of the original text.
    """
    if not isinstance(source_text, str) or not source_text or "\x00" in source_text:
        raise ValueError("3D Text source metadata is invalid")
    if not isinstance(font_path, str) or not font_path:
        raise ValueError("3D Text font metadata is invalid")
    numeric_values = (float(depth), float(target_advance_fc), float(horizontal_scale))
    if any(not math.isfinite(value) or value <= 0.0 for value in numeric_values):
        raise ValueError("3D Text dimension metadata is invalid")
    font_digest = str(font_sha256 or "").lower()
    if font_digest and re.fullmatch(r"[0-9a-f]{64}", font_digest) is None:
        raise ValueError("3D Text font digest metadata is invalid")

    properties = set(getattr(obj, "PropertiesList", []) or [])
    add_property = getattr(obj, "addProperty", None)
    source_digest = hashlib.sha256(
        source_text.encode("utf-8", errors="surrogatepass")
    ).hexdigest()
    readable_source_text = encode_readable_property_text(source_text)
    values = (
        ("App::PropertyString", "PDFSourceText", readable_source_text),
        ("App::PropertyString", "PDFSourceTextSHA256", source_digest),
        ("App::PropertyString", "PDFFontFile", font_path),
        ("App::PropertyString", "PDFFontFileSHA256", font_digest),
        ("App::PropertyFloat", "PDFExtrusionDepth", numeric_values[0]),
        ("App::PropertyFloat", "PDFTargetAdvance", numeric_values[1]),
        ("App::PropertyFloat", "PDFHorizontalScale", numeric_values[2]),
        (
            "App::PropertyString",
            "PDFGeometryEncoding",
            "exact_glyph_solid_compound_v1",
        ),
    )
    set_editor_mode = getattr(obj, "setEditorMode", None)
    for property_kind, property_name, property_value in values:
        if property_name not in properties and callable(add_property):
            add_property(property_kind, property_name, "PDF Import")
            properties.add(property_name)
        setattr(obj, property_name, property_value)
        if callable(set_editor_mode):
            # 1 = read-only in the property editor; Python can still set it.
            set_editor_mode(property_name, 1)


def _closed_text3d_wires(wire_shapes: List[Any]) -> List[Any]:
    """Normalize FreeType wire fragments into closed outline wires."""
    closed: List[Any] = []
    for wire_shape in wire_shapes or ():
        try:
            if bool(getattr(wire_shape, "isClosed", lambda: False)()):
                shape_type = str(getattr(wire_shape, "ShapeType", "") or "")
                if shape_type == "Wire":
                    closed.append(wire_shape)
                    continue
                nested_closed = [
                    wire
                    for wire in list(getattr(wire_shape, "Wires", []) or [])
                    if bool(getattr(wire, "isClosed", lambda: False)())
                ]
                if nested_closed:
                    closed.extend(nested_closed)
                    continue
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
        edges = list(getattr(wire_shape, "Edges", []) or [])
        if not edges:
            continue
        connected = Part.Compound(edges).connectEdgesToWires()
        for wire in list(getattr(connected, "Wires", []) or []):
            if bool(getattr(wire, "isClosed", lambda: False)()):
                closed.append(wire)
    return closed


def _text3d_faces_for_outlines(wire_shapes: List[Any]) -> List[Any]:
    """Create counter-aware faces from one or more glyph outlines."""
    wire_list = _closed_text3d_wires(wire_shapes)
    if not wire_list:
        raise RuntimeError("source glyph did not produce closed outline wires")
    errors: List[str] = []
    for maker in (
        "Part::FaceMakerBullseye",
        "Part::FaceMakerCheese",
        "Part::FaceMakerSimple",
    ):
        try:
            face_shape = Part.makeFace(wire_list, maker)
            faces = list(getattr(face_shape, "Faces", []) or [])
            if not faces and str(getattr(face_shape, "ShapeType", "")) == "Face":
                faces = [face_shape]
            if not faces:
                raise RuntimeError("face maker returned no faces")
            for face in faces:
                try:
                    if float(face.normalAt(0, 0).z) < 0.0:
                        face.reverse()
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    pass
            return faces
        except Exception as exc:
            errors.append("%s: %s: %s" % (maker, exc.__class__.__name__, exc))
    raise RuntimeError("source glyph face creation failed (%s)" % "; ".join(errors))


class _Text3DOutlineMemo:
    """Bounded import-scoped cache of exact unit faces and unit extrusions."""

    MAX_ENTRIES = 2048

    def __init__(self):
        self._cache: Dict[Tuple[str, str], Tuple[Any, float, int]] = {}
        self._solid_cache: Dict[tuple, Tuple[Any, float, float, float]] = {}
        # Glyph solids after one character's font-matrix linear part (scale,
        # rotation, shear; no translation), each proven once: see
        # _verified_text3d_linear_glyph.
        self._linear_cache: Dict[tuple, Tuple[Any, float, int, Tuple[float, ...]]] = {}
        self.hits = 0
        self.misses = 0
        self.solid_hits = 0
        self.solid_misses = 0
        self.linear_hits = 0
        self.linear_misses = 0
        self.evictions = 0
        self.last_solid_volume = 0.0
        self.last_solid_count = 0
        self.last_ink_min = 0.0
        self.last_ink_max = 0.0

    def _evict_oldest_if_full(self, cache) -> None:
        if len(cache) < self.MAX_ENTRIES:
            return
        oldest_key = next(iter(cache))
        cache.pop(oldest_key, None)
        self.evictions += 1

    def get_or_build(self, key, builder):
        normalized_key = (str(key[0]), str(key[1]))
        cached = self._cache.get(normalized_key)
        if cached is not None:
            self.hits += 1
            shape, native_advance, visible_character_count, xmin, xmax = cached
            self.last_ink_min = float(xmin)
            self.last_ink_max = float(xmax)
            return (
                shape,
                float(native_advance),
                int(visible_character_count),
            )
        self.misses += 1
        shape, native_advance, visible_character_count = builder()
        bbox = getattr(shape, "BoundBox", None)
        xmin = float(getattr(bbox, "XMin", 0.0) or 0.0)
        xmax = float(getattr(bbox, "XMax", 0.0) or 0.0)
        self.last_ink_min = xmin
        self.last_ink_max = xmax
        self._evict_oldest_if_full(self._cache)
        self._cache[normalized_key] = (
            shape,
            float(native_advance),
            int(visible_character_count),
            xmin,
            xmax,
        )
        return shape, float(native_advance), int(visible_character_count)

    def get_or_build_compound(self, key, builder):
        normalized_key = (
            str(key[0]),
            str(key[1]),
            round(float(key[2]), 9),
            round(float(key[3]), 9),
            round(float(key[4]), 9),
        )
        cached = self._solid_cache.get(normalized_key)
        if cached is not None:
            self.solid_hits += 1
            (
                solid,
                horizontal_scale,
                native_advance,
                verified_advance,
                volume,
                solid_count,
            ) = cached
            self.last_solid_volume = float(volume)
            self.last_solid_count = int(solid_count)
            return (
                solid,
                float(horizontal_scale),
                float(native_advance),
                float(verified_advance),
            )
        self.solid_misses += 1
        solid, horizontal_scale, native_advance, verified_advance = builder()
        volume = float(self.last_solid_volume)
        solid_count = int(self.last_solid_count)
        if volume <= 0.0:
            volume = float(getattr(solid, "Volume", 0.0) or 0.0)
            self.last_solid_volume = volume
        if solid_count <= 0:
            solid_count = _shape_solid_count(solid)
            self.last_solid_count = solid_count
        self._evict_oldest_if_full(self._solid_cache)
        self._solid_cache[normalized_key] = (
            solid,
            float(horizontal_scale),
            float(native_advance),
            float(verified_advance),
            volume,
            solid_count,
        )
        return (
            solid,
            float(horizontal_scale),
            float(native_advance),
            float(verified_advance),
        )

    def get_or_build_linear(self, key, builder):
        """Return (linear_shape, verified_volume, solid_count, bounds) for key."""
        cached = self._linear_cache.get(key)
        if cached is not None:
            self.linear_hits += 1
            return cached
        self.linear_misses += 1
        built = builder()
        self._evict_oldest_if_full(self._linear_cache)
        self._linear_cache[key] = built
        return built

    def snapshot_stats(self) -> Dict[str, int]:
        return {
            "hits": int(self.hits),
            "misses": int(self.misses),
            "evictions": int(self.evictions),
            "solid_hits": int(self.solid_hits),
            "solid_misses": int(self.solid_misses),
            "linear_hits": int(self.linear_hits),
            "linear_misses": int(self.linear_misses),
        }

    def clear(self) -> None:
        self._cache.clear()
        self._solid_cache.clear()
        self._linear_cache.clear()


_ACTIVE_TEXT3D_OUTLINE_MEMO: Optional[_Text3DOutlineMemo] = None
_FONT_KERN_PROBE_CACHE: Dict[
    str,
    Tuple[Dict[int, str], List[Dict[Tuple[str, str], float]], Dict[str, Tuple[float, float]]],
] = {}
_FONT_ADVANCE_SCALE: Dict[str, float] = {}
_FONT_EM_SCALE: Dict[Tuple[str, str], float] = {}


def _clear_font_kern_probe_cache() -> None:
    _FONT_KERN_PROBE_CACHE.clear()
    _FONT_ADVANCE_SCALE.clear()
    _FONT_EM_SCALE.clear()


def _font_kern_probe_tables(
    font_path: str,
) -> Tuple[Dict[int, str], List[Dict[Tuple[str, str], float]], Dict[str, Tuple[float, float]]]:
    """Load cmap, classic kern, and hmtx tables once per font file for this import."""
    cached = _FONT_KERN_PROBE_CACHE.get(font_path)
    if cached is not None:
        return cached
    try:
        from fontTools.ttLib import TTFont

        font = TTFont(font_path, lazy=True, recalcTimestamp=False)
    except Exception as exc:
        raise RuntimeError(
            "source font classic kerning could not be verified"
        ) from exc

    try:
        # A cmap or hmtx table fontTools cannot decode is MISSING MEASUREMENT
        # DATA, not proof that the font is unusable. PDF subsetters routinely
        # ship an hmtx whose trailing side-bearing array was dropped while hhea
        # still describes the full face, and fontTools' strict reader refuses
        # it - while FreeType and OCC draw every one of those glyphs. Both
        # callers already cope with an absent table (_font_units_string_advance
        # returns None and _measure_text3d_pen_advance falls back to the wire
        # probe), so report the table as absent and let them decide.
        try:
            cmap = font.getBestCmap()
        except Exception:
            cmap = None
        cmap_table = dict(cmap) if isinstance(cmap, dict) else {}
        kern_tables: List[Dict[Tuple[str, str], float]] = []
        if "kern" in font:
            raw_tables = getattr(font["kern"], "kernTables", None)
            if not isinstance(raw_tables, (list, tuple)):
                raise RuntimeError(
                    "source font classic kerning table is malformed"
                )
            for table in raw_tables:
                raw_pairs = getattr(table, "kernTable", None)
                if not isinstance(raw_pairs, dict):
                    raise RuntimeError(
                        "source font classic kerning table is malformed"
                    )
                kern_tables.append(dict(raw_pairs))
        hmtx_metrics: Dict[str, Tuple[float, float]] = {}
        try:
            if "hmtx" in font:
                raw_metrics = getattr(font["hmtx"], "metrics", None)
                if isinstance(raw_metrics, dict):
                    for glyph_name, metric in raw_metrics.items():
                        if not isinstance(metric, (tuple, list)) or not metric:
                            continue
                        try:
                            width = float(metric[0])
                            lsb = float(metric[1]) if len(metric) > 1 else 0.0
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(width):
                            hmtx_metrics[str(glyph_name)] = (width, lsb)
        except Exception:
            # Undecodable advance metrics: measured from the outlines instead.
            hmtx_metrics = {}
        payload = (cmap_table, kern_tables, hmtx_metrics)
        _FONT_KERN_PROBE_CACHE[font_path] = payload
        return payload
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(
            "source font classic kerning could not be verified"
        ) from exc
    finally:
        close = getattr(font, "close", None)
        if callable(close):
            close()


def _text3d_zero_kern_probe_candidates(
    source_text: str, font_path: str
) -> List[str]:
    """Return visible font glyphs that cannot kern with the source tail."""
    if not isinstance(source_text, str) or not source_text:
        raise RuntimeError("source font tail glyph could not be verified")
    cmap, kern_tables, _hmtx = _font_kern_probe_tables(font_path)
    if not cmap:
        # An unreadable character map is not evidence about any one glyph, and
        # it must never be mistaken for "this font has no glyph for that
        # codepoint".
        raise RuntimeError("source font character map could not be verified")
    left_glyph = cmap.get(ord(source_text[-1]))
    if not isinstance(left_glyph, str) or not left_glyph:
        raise RuntimeError(
            "source font has no glyph for source character U+%04X"
            % ord(source_text[-1])
        )

    candidate_characters = []
    for character in (*source_text, "M", "I", "0", "|", "."):
        if character.isspace() or character in candidate_characters:
            continue
        candidate_characters.append(character)

    verified_candidates = []
    for character in candidate_characters:
        right_glyph = cmap.get(ord(character))
        if not isinstance(right_glyph, str) or not right_glyph:
            continue
        pair_is_zero = True
        for table in kern_tables:
            raw_value = table.get((left_glyph, right_glyph), 0)
            try:
                kern_value = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "source font classic kerning value is malformed"
                ) from exc
            if not math.isfinite(kern_value):
                raise RuntimeError(
                    "source font classic kerning value is malformed"
                )
            if kern_value != 0.0:
                pair_is_zero = False
                break
        if pair_is_zero:
            verified_candidates.append(character)
    if not verified_candidates:
        raise RuntimeError("source font has no verified zero-kern advance probe")
    return verified_candidates


def _font_units_string_advance(source_text: str, font_path: str) -> Optional[float]:
    """Sum classic kern + hmtx advances in font units for one source string."""
    cmap, kern_tables, hmtx = _font_kern_probe_tables(font_path)
    if not hmtx:
        return None
    advance = 0.0
    previous_glyph = None
    for character in source_text:
        glyph = cmap.get(ord(character))
        if not isinstance(glyph, str) or not glyph:
            return None
        if previous_glyph is not None:
            for table in kern_tables:
                try:
                    advance += float(table.get((previous_glyph, glyph), 0) or 0)
                except (TypeError, ValueError):
                    return None
        metric = hmtx.get(glyph)
        if not isinstance(metric, (tuple, list)) or not metric:
            return None
        try:
            width = float(metric[0])
        except (TypeError, ValueError):
            return None
        if not math.isfinite(width):
            return None
        advance += width
        previous_glyph = glyph
    if not math.isfinite(advance) or advance <= 0.0:
        return None
    return advance


def _measure_text3d_pen_advance_via_wires(source_text: str, font_path: str) -> float:
    """Measure the source pen advance without folding outer whitespace into ink."""
    for probe in _text3d_zero_kern_probe_candidates(source_text, font_path):
        try:
            standalone = Part.makeWireString(probe, font_path, 1.0, 0)
            appended = Part.makeWireString(source_text + probe, font_path, 1.0, 0)
            if (
                not isinstance(standalone, (list, tuple))
                or len(standalone) != 1
                or not isinstance(appended, (list, tuple))
                or len(appended) != len(source_text) + 1
            ):
                continue
            standalone_wires = list(standalone[0] or [])
            appended_wires = list(appended[-1] or [])
            if not standalone_wires or not appended_wires:
                continue
            standalone_probe = Part.Compound(standalone_wires)
            appended_probe = Part.Compound(appended_wires)
            standalone_origin = float(standalone_probe.BoundBox.XMin)
            appended_origin = float(appended_probe.BoundBox.XMin)
            native_advance = appended_origin - standalone_origin
        except Exception:
            continue
        if math.isfinite(native_advance) and native_advance > 1e-9:
            return native_advance
    raise RuntimeError("source font pen advance could not be measured")


def _measure_text3d_pen_advance(source_text: str, font_path: str) -> float:
    """Measure unit pen advance; reuse one wire-probe scale per font file."""
    font_units = _font_units_string_advance(source_text, font_path)
    scale = _FONT_ADVANCE_SCALE.get(font_path)
    if font_units is not None and scale is not None:
        native_advance = font_units * scale
        if math.isfinite(native_advance) and native_advance > 1e-9:
            return native_advance
    probed = _measure_text3d_pen_advance_via_wires(source_text, font_path)
    if font_units is not None:
        scale = probed / font_units
        if math.isfinite(scale) and scale > 1e-12:
            _FONT_ADVANCE_SCALE[font_path] = scale
    return probed


class _Text3DGlyfOutline:
    """One ``glyf`` glyph that draws itself without any advance metrics."""

    def __init__(self, glyf_table, glyph):
        self._glyf_table = glyf_table
        self._glyph = glyph

    def draw(self, pen) -> None:
        self._glyph.draw(pen, self._glyf_table)


class _Text3DGlyfOutlineSet:
    """Source glyph outlines read straight from ``glyf``.

    fontTools' own glyph set eagerly loads ``hmtx`` advance widths, and a PDF
    subset font routinely ships a truncated ``hmtx`` while ``hhea`` still
    describes the full face. The em-ink measurement needs the outlines and
    ``unitsPerEm`` only, so an undecodable advance table must not cost the
    measurement - these are the same contours fontTools would have drawn.
    """

    def __init__(self, glyf_table):
        self._glyf_table = glyf_table

    def __getitem__(self, glyph_name):
        return _Text3DGlyfOutline(self._glyf_table, self._glyf_table[glyph_name])


def _text3d_source_glyph_outlines(font):
    """Return a glyph set for em-ink measurement, advance metrics or not."""
    try:
        return font.getGlyphSet()
    except Exception:
        # Only for a static TrueType outline font: a variable font's default
        # instance is not the instance the page uses, and a CFF font has no
        # glyf table to read instead.
        if "glyf" not in font or "gvar" in font:
            raise
        return _Text3DGlyfOutlineSet(font["glyf"])


def _text3d_source_em_scale(
    source_text: str, font_path: str, native_shape, native_size: float = 1.0
) -> float:
    """Calibrate native outline height to exact source-font ink at PDF em size.

    Host advance rounding and cap-height normalization must not determine Y.
    Measure the actual source glyph contours independently in font units and
    preserve the native baseline while scaling their visible height.
    """
    key = (font_path, source_text)
    ink_height_em = _FONT_EM_SCALE.get(key)
    if ink_height_em is None:
        try:
            from fontTools.ttLib import TTFont
            from fontTools.pens.boundsPen import BoundsPen

            font = TTFont(font_path, lazy=True, recalcTimestamp=False)
            try:
                units_per_em = float(font["head"].unitsPerEm)
                if not math.isfinite(units_per_em) or units_per_em <= 0.0:
                    raise ValueError("invalid unitsPerEm")
                cmap = font.getBestCmap()
                glyphs = _text3d_source_glyph_outlines(font)
                bounds = []
                for character in source_text:
                    if character.isspace():
                        continue
                    pen = BoundsPen(glyphs)
                    glyphs[cmap[ord(character)]].draw(pen)
                    if pen.bounds:
                        bounds.append(pen.bounds)
                if not bounds:
                    raise ValueError("no visible source glyph ink")
                ink_height_em = (
                    max(bound[3] for bound in bounds)
                    - min(bound[1] for bound in bounds)
                ) / units_per_em
                if not math.isfinite(ink_height_em) or ink_height_em <= 0.0:
                    raise ValueError("invalid source glyph ink")
            finally:
                font.close()
        except Exception as exc:
            raise RuntimeError("source font em ink could not be verified") from exc
        _FONT_EM_SCALE[key] = ink_height_em
    try:
        local_shape = native_shape.copy()
        if hasattr(local_shape, "Placement"):
            local_shape.Placement = Placement()
        native_height = float(local_shape.BoundBox.YLength)
        scale = float(native_size) * ink_height_em / native_height
        if not math.isfinite(scale) or scale <= 0.0:
            raise ValueError("invalid native glyph ink")
    except Exception as exc:
        raise RuntimeError("native source font ink could not be measured") from exc
    return scale


def _build_exact_text3d_outline_template(source_text: str, font_path: str):
    """Build exact counter-aware faces once at unit font size."""
    characters = Part.makeWireString(source_text, font_path, 1.0, 0)
    if not isinstance(characters, (list, tuple)) or len(characters) != len(source_text):
        raise RuntimeError("source glyph inventory does not match source text")
    outlines: List[Any] = []
    visible_character_count = 0
    missing_visible_outline = False
    for source_character, character_wires in zip(
        source_text, characters, strict=True
    ):
        if source_character.isspace():
            continue
        visible_character_count += 1
        character_outlines = list(character_wires or [])
        if not character_outlines:
            missing_visible_outline = True
            continue
        outlines.extend(character_outlines)
    if visible_character_count <= 0:
        raise RuntimeError("source font produced no visible glyph outlines")
    if not outlines:
        raise Text3DExactFontOutlinesUnavailable(
            {
                "implementation": "part_make_wire_string",
                "outcome": "zero_geometry",
                "source_text_sha256": hashlib.sha256(
                    source_text.encode("utf-8", errors="surrogatepass")
                ).hexdigest(),
                "source_text_length": len(source_text),
                "non_whitespace_character_count": visible_character_count,
                "glyph_inventory_length": len(characters),
                "glyph_outline_count": 0,
                "wire_string_completed": True,
            }
        )
    if missing_visible_outline:
        raise RuntimeError("source glyph produced no outline geometry")
    native_advance = _measure_text3d_pen_advance(source_text, font_path)
    faces = _text3d_faces_for_outlines(outlines)
    face_compound = Part.Compound(faces)
    if (
        bool(getattr(face_compound, "isNull", lambda: True)())
        or not list(getattr(face_compound, "Faces", []) or [])
    ):
        raise RuntimeError("source glyph faces could not be verified")
    return face_compound, native_advance, visible_character_count


def _bake_exact_text3d_compound_shape(
    *,
    source_text: str,
    font_path: str,
    font_size_fc: float,
    depth: float,
    target_advance_fc: float,
):
    """Scale unit faces, extrude to depth, and verify one span's solids."""
    build_template = lambda: _build_exact_text3d_outline_template(
        source_text, font_path
    )
    if _ACTIVE_TEXT3D_OUTLINE_MEMO is None:
        face_template, unit_advance, visible_character_count = build_template()
    else:
        face_template, unit_advance, visible_character_count = (
            _ACTIVE_TEXT3D_OUTLINE_MEMO.get_or_build(
                (source_text, font_path), build_template
            )
        )
    try:
        if _ACTIVE_TEXT3D_OUTLINE_MEMO is not None:
            unit_ink_min = float(_ACTIVE_TEXT3D_OUTLINE_MEMO.last_ink_min)
            unit_ink_max = float(_ACTIVE_TEXT3D_OUTLINE_MEMO.last_ink_max)
        else:
            bbox = face_template.BoundBox
            unit_ink_min = float(bbox.XMin)
            unit_ink_max = float(bbox.XMax)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError("source glyph ink bounds could not be measured") from exc
    if (
        not math.isfinite(unit_ink_min)
        or not math.isfinite(unit_ink_max)
        or unit_ink_max <= unit_ink_min
    ):
        raise RuntimeError("source glyph ink bounds could not be measured")

    numeric_values = (
        float(font_size_fc),
        float(depth),
        float(target_advance_fc),
    )
    native_advance = unit_advance * numeric_values[0]
    horizontal_scale = numeric_values[2] / native_advance
    if (
        not math.isfinite(horizontal_scale)
        or horizontal_scale <= 1e-4
        or horizontal_scale >= 1e4
    ):
        raise RuntimeError("source glyph horizontal scale is invalid")

    matrix_factory = getattr(FreeCAD, "Matrix", None)
    if not callable(matrix_factory):
        raise RuntimeError("FreeCAD affine matrix API unavailable")
    pen_scale = float(numeric_values[2] / unit_advance)
    matrix = matrix_factory()
    matrix.A11 = pen_scale
    matrix.A22 = float(numeric_values[0]) * _text3d_source_em_scale(
        source_text, font_path, face_template
    )
    transformed_faces = face_template.transformGeometry(matrix)
    if (
        visible_character_count <= 0
        or transformed_faces is None
        or bool(getattr(transformed_faces, "isNull", lambda: True)())
    ):
        raise RuntimeError("source text produced no visible solid glyphs")

    extruded = transformed_faces.extrude(Vector(0.0, 0.0, numeric_values[1]))
    volume = float(getattr(extruded, "Volume", 0.0) or 0.0) if extruded is not None else 0.0
    solid_count = _shape_solid_count(extruded) if extruded is not None else 0
    if (
        extruded is None
        or bool(getattr(extruded, "isNull", lambda: True)())
        or solid_count <= 0
        or not math.isfinite(volume)
        or volume <= 0.0
    ):
        raise RuntimeError("source glyph extrusion did not produce verified solids")
    compound = extruded
    try:
        verified_ink_min = float(compound.BoundBox.XMin)
        verified_ink_max = float(compound.BoundBox.XMax)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError("3D Text compound geometry verification failed") from exc
    expected_ink_min = unit_ink_min * pen_scale
    expected_ink_max = unit_ink_max * pen_scale
    verified_advance = unit_advance * pen_scale
    tolerance = max(0.05, numeric_values[2] * 0.03)
    if (
        bool(getattr(compound, "isNull", lambda: True)())
        or solid_count <= 0
        or not math.isfinite(volume)
        or volume <= 0.0
        or not math.isfinite(verified_ink_min)
        or not math.isfinite(verified_ink_max)
        or abs(verified_ink_min - expected_ink_min) > tolerance
        or abs(verified_ink_max - expected_ink_max) > tolerance
        or not math.isfinite(verified_advance)
        or abs(verified_advance - numeric_values[2]) > tolerance
    ):
        raise RuntimeError("3D Text compound geometry verification failed")
    if _ACTIVE_TEXT3D_OUTLINE_MEMO is not None:
        _ACTIVE_TEXT3D_OUTLINE_MEMO.last_solid_volume = volume
        _ACTIVE_TEXT3D_OUTLINE_MEMO.last_solid_count = int(solid_count)
    return compound, horizontal_scale, native_advance, verified_advance


def _build_exact_text3d_compound_shape(
    *,
    source_text: str,
    font_path: str,
    font_size_fc: float,
    depth: float,
    target_advance_fc: float,
):
    """Bake one source span into exact, width-calibrated glyph solids."""
    if Part is None or FreeCAD is None or Vector is None:
        raise RuntimeError("FreeCAD Part geometry API unavailable")
    numeric_values = (
        float(font_size_fc),
        float(depth),
        float(target_advance_fc),
    )
    if any(not math.isfinite(value) or value <= 0.0 for value in numeric_values):
        raise RuntimeError("3D Text compound dimensions are invalid")
    if not isinstance(source_text, str) or not source_text or source_text.isspace():
        raise RuntimeError("3D Text compound source is empty")

    bake = lambda: _bake_exact_text3d_compound_shape(
        source_text=source_text,
        font_path=font_path,
        font_size_fc=numeric_values[0],
        depth=numeric_values[1],
        target_advance_fc=numeric_values[2],
    )
    if _ACTIVE_TEXT3D_OUTLINE_MEMO is None:
        return bake()
    return _ACTIVE_TEXT3D_OUTLINE_MEMO.get_or_build_compound(
        (
            source_text,
            font_path,
            numeric_values[0],
            numeric_values[1],
            numeric_values[2],
        ),
        bake,
    )


def _source_em_text3d_pen_advance(source_text, font_path, font_size_fc):
    """Bake source-font em geometry without fitting ink to declared PDF widths."""
    builder = lambda: _build_exact_text3d_outline_template(source_text, font_path)
    template = (builder() if _ACTIVE_TEXT3D_OUTLINE_MEMO is None else
                _ACTIVE_TEXT3D_OUTLINE_MEMO.get_or_build((source_text, font_path), builder))
    face_template, unit_advance, _visible_count = template
    em_scale = _text3d_source_em_scale(source_text, font_path, face_template)
    advance = float(unit_advance) * float(font_size_fc) * em_scale
    if not math.isfinite(advance) or advance <= 0.0:
        raise RuntimeError("source font em advance is invalid")
    return advance


def _text3d_linear_glyph_key(text, font_path, font_size_fc, depth, baseline, up):
    """Memo key for one glyph solid under one character's font-matrix linear part.

    Size and depth follow the source-solid memo (9 decimals). The linear terms
    are rounded to 1e-12, which merges float noise only; the stored shape is
    built from the first exact matrix seen with that key.
    """
    return (
        str(text),
        str(font_path),
        round(float(font_size_fc), 9),
        round(float(depth), 9),
        tuple(round(float(value), 12) for value in (baseline[0], baseline[1], up[0], up[1])),
    )


def _text3d_solid_mass_center(shape):
    """Volume-weighted centre of a shape's solids, measured once per solid.

    OCC exposes a mass center on each Solid, not on a Compound. Derive the
    centre from live solids so compound glyphs (i, punctuation, disconnected
    font contours) receive the same check. Each property access runs an OCC
    mass calculation, so each solid's measurements are read exactly once.
    """
    masses = [(float(solid.Volume), solid.CenterOfMass) for solid in shape.Solids]
    total = sum(volume for volume, _center in masses)
    if not math.isfinite(total) or total <= 0.0:
        raise RuntimeError("3D source character has no positive solid mass")
    return FreeCAD.Vector(*(sum(volume * getattr(center, axis)
        for volume, center in masses) / total
        for axis in ("x", "y", "z")))


def _verified_text3d_linear_glyph(source_shape, baseline, up):
    """Apply a character's font-matrix linear part and prove it, once per key.

    Returns (linear_shape, verified_volume, solid_count, bounds). The proofs
    are the ones every character used to repeat: solid count, volume-weighted
    mass centre, every vertex, and the affine volume. Translation is applied
    afterwards per character (see _text3d_translated_glyph_copy); a pure
    translation cannot change any of these measurements.
    """
    matrix = FreeCAD.Matrix()
    matrix.A11, matrix.A21 = baseline[0], baseline[1]
    matrix.A12, matrix.A22 = up[0], up[1]
    matrix.A14, matrix.A24, matrix.A34 = 0.0, 0.0, 0.0
    # Always run transformGeometry, even for an identity linear part: it is
    # what turns the glyph faces into the BSpline surfaces main has always
    # delivered (and that the page-edge clip proof accepts).
    transformed = source_shape.transformGeometry(matrix)
    source_solids = _shape_solid_count(source_shape)
    if (transformed is None or transformed.isNull()
            or _shape_solid_count(transformed) != source_solids):
        raise RuntimeError("3D source character transform lost solid geometry")

    def verify_point(source_point, actual_point):
        expected = (baseline[0] * source_point.x + up[0] * source_point.y,
                    baseline[1] * source_point.x + up[1] * source_point.y,
                    source_point.z)
        actual = (actual_point.x, actual_point.y, actual_point.z)
        if any(not math.isfinite(value) for value in actual) or any(
            not math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-8)
            for a, b in zip(actual, expected, strict=True)
        ):
            raise RuntimeError("3D source character affine coordinates were not preserved")

    verify_point(_text3d_solid_mass_center(source_shape),
                 _text3d_solid_mass_center(transformed))
    source_vertices, target_vertices = source_shape.Vertexes, transformed.Vertexes
    if len(source_vertices) != len(target_vertices):
        raise RuntimeError("3D source character transform changed vertex inventory")
    for source_vertex, target_vertex in zip(source_vertices, target_vertices, strict=True):
        verify_point(source_vertex.Point, target_vertex.Point)
    determinant = baseline[0] * up[1] - baseline[1] * up[0]
    expected_volume = float(source_shape.Volume) * abs(determinant)
    if not math.isclose(float(transformed.Volume), expected_volume,
                        rel_tol=1e-7, abs_tol=1e-9):
        raise RuntimeError("3D source character affine volume was not preserved")
    box = transformed.BoundBox
    bounds = tuple(float(getattr(box, name)) for name in
                   ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax"))
    if not all(math.isfinite(value) for value in bounds):
        raise RuntimeError("3D source character bounds are not finite")
    return transformed, expected_volume, source_solids, bounds


def _text3d_translated_glyph_copy(linear_shape, origin):
    """A proven glyph solid placed at the character origin, geometry shared.

    The source geometry is immutable. Give each occurrence its own placement
    while sharing the verified glyph topology. The host's world-space geometry
    accessors include that location during clipping and native save/reopen.
    """
    matrix = FreeCAD.Matrix()
    matrix.A11, matrix.A21 = 1.0, 0.0
    matrix.A12, matrix.A22 = 0.0, 1.0
    matrix.A14, matrix.A24, matrix.A34 = origin
    transformed = getattr(linear_shape, "transformed", None)
    if callable(transformed):
        return transformed(matrix, False)
    placed = linear_shape.copy()
    placed.transformShape(matrix, True)
    return placed


def _build_positioned_text3d_compound_shape(
    *, source_text, font_path, font_size_fc, depth, target_advance_fc,
    source_character_layout,
):
    """Keep each native solid glyph at its actual PDF character transform.

    Each character's matrix is split into its linear part (font scale,
    rotation, shear) and its origin. The glyph solid under a given linear
    part is built and proven once per import (memo key: character, font,
    size, depth, linear terms); every character then gets its own placement
    of that shared solid at its own origin, checked by its bounding-box shift.
    """
    characters = source_character_layout["characters"]
    if "".join(row["text"] for row in characters) != source_text:
        raise ValueError("3D source character layout is incomplete")
    memo = _ACTIVE_TEXT3D_OUTLINE_MEMO
    local_linear: Dict[tuple, tuple] = {}

    def linear_glyph(key, builder):
        if memo is not None:
            return memo.get_or_build_linear(key, builder)
        cached = local_linear.get(key)
        if cached is None:
            cached = local_linear[key] = builder()
        return cached

    shapes = []
    expected_solids = 0
    expected_total_volume = 0.0
    for row in characters:
        if row["text"].isspace():
            continue
        baseline_scale = float(row["baseline_scale"])
        up_scale = float(row["up_scale"])
        baseline = [component * baseline_scale for component in row["baseline_axis"]]
        up = [component * up_scale for component in row["up_axis"]]

        def build_linear(text=row["text"], baseline=baseline, up=up,
                         scales=(baseline_scale, up_scale)):
            try:
                em_advance = _source_em_text3d_pen_advance(
                    text, font_path, font_size_fc)
                baked = _build_exact_text3d_compound_shape(
                    source_text=text, font_path=font_path,
                    font_size_fc=font_size_fc, depth=depth,
                    target_advance_fc=em_advance,
                )
            except Text3DExactFontOutlinesUnavailable:
                # One empty glyph is not impossibility proof for the whole item.
                # Recheck the complete source string before the existing verified
                # ShapeString/representation ladder is allowed to see that proof.
                _build_exact_text3d_outline_template(source_text, font_path)
                raise RuntimeError("isolated source glyph outline is unavailable") from None
            if any(not math.isfinite(value) or value <= 0.0 for value in scales):
                raise ValueError("3D source character matrix scale is invalid")
            return _verified_text3d_linear_glyph(baked[0], baseline, up)

        linear_shape, glyph_volume, glyph_solids, linear_bounds = linear_glyph(
            _text3d_linear_glyph_key(row["text"], font_path, font_size_fc, depth,
                                     baseline, up),
            build_linear,
        )
        origin = tuple(float(value) for value in row["local_origin"])
        placed = _text3d_translated_glyph_copy(linear_shape, origin)
        if (placed is None or placed.isNull()
                or _shape_solid_count(placed) != glyph_solids):
            raise RuntimeError("3D source character transform lost solid geometry")
        box = placed.BoundBox
        placed_bounds = tuple(float(getattr(box, name)) for name in
                              ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax"))
        shifts = origin + origin
        if any(not math.isfinite(actual) or not math.isclose(
                actual, expected + shift, rel_tol=0.0, abs_tol=1e-9)
               for actual, expected, shift in zip(
                   placed_bounds, linear_bounds, shifts, strict=True)):
            raise RuntimeError("3D source character affine coordinates were not preserved")
        expected_solids += glyph_solids
        expected_total_volume += glyph_volume
        shapes.append(placed)
    if not shapes or expected_solids <= 0:
        raise RuntimeError("3D source character layout produced no solids")
    compound = Part.Compound(shapes)
    volume = float(compound.Volume)
    if (compound.isNull() or _shape_solid_count(compound) != expected_solids
            or not math.isfinite(volume) or volume <= 0.0
            or not math.isclose(volume, expected_total_volume,
                                rel_tol=1e-7, abs_tol=1e-9)):
        raise RuntimeError("3D source character compound failed verification")
    if _ACTIVE_TEXT3D_OUTLINE_MEMO is not None:
        _ACTIVE_TEXT3D_OUTLINE_MEMO.last_solid_count = expected_solids
        _ACTIVE_TEXT3D_OUTLINE_MEMO.last_solid_volume = volume
    # Each glyph retains its own font matrix and origin. The declared source
    # advance describes pen positions; it never stretches the glyph ink.
    return compound, 1.0, target_advance_fc, target_advance_fc, volume, expected_solids


def _shape_keeps_verified_volume(shape, verified_shape, verified_volume) -> bool:
    """True when ``shape`` still carries the already-verified solid volume.

    A host shape that shares the verified OCC geometry (isPartner: same
    geometry, any placement) has exactly the verified volume, so the costly
    re-integration of every glyph solid is skipped. Anything else is
    measured again.
    """
    is_partner = getattr(shape, "isPartner", None)
    if verified_shape is not None and callable(is_partner):
        try:
            if bool(is_partner(verified_shape)):
                return True
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
    volume = float(getattr(shape, "Volume", 0.0) or 0.0)
    return math.isclose(volume, float(verified_volume), rel_tol=1e-7, abs_tol=1e-9)


def _create_verified_compound_text3d_entity(
    doc,
    *,
    source_text: str,
    font_path: str,
    font_size_fc: float,
    depth: float,
    target_advance_fc: float,
    placement,
    text_group,
    baseline_object_ids: Optional[set] = None,
    configure_host=None,
    source_character_layout=None,
):
    """Create one persistent Part::Feature carrying an exact 3D source span."""
    protected_baseline_ids = set(baseline_object_ids or ())
    if any(type(object_id) is not int for object_id in protected_baseline_ids):
        raise RuntimeError("3D Text ownership baseline is invalid")
    build_arguments = dict(source_text=source_text, font_path=font_path,
                           font_size_fc=font_size_fc, depth=depth,
                           target_advance_fc=target_advance_fc)
    if source_character_layout is None:
        baked = _build_exact_text3d_compound_shape(**build_arguments)
    else:
        baked = _build_positioned_text3d_compound_shape(
            **build_arguments, source_character_layout=source_character_layout)
    compound, horizontal_scale, native_advance, verified_advance = baked[:4]
    if len(baked) > 4:
        baked_volume = float(baked[4])
    elif _ACTIVE_TEXT3D_OUTLINE_MEMO is not None:
        baked_volume = float(
            getattr(_ACTIVE_TEXT3D_OUTLINE_MEMO, "last_solid_volume", 0.0) or 0.0
        )
    else:
        baked_volume = float(getattr(compound, "Volume", 0.0) or 0.0)
    if len(baked) > 5:
        baked_solid_count = int(baked[5])
    elif _ACTIVE_TEXT3D_OUTLINE_MEMO is not None:
        baked_solid_count = int(
            getattr(_ACTIVE_TEXT3D_OUTLINE_MEMO, "last_solid_count", 0) or 0
        )
    else:
        baked_solid_count = 0
    host_obj = None
    try:
        host_obj = doc.addObject("Part::Feature", "PDF_3D_Text")
        if host_obj is None:
            raise RuntimeError("Part::Feature factory returned no host object")
        if id(host_obj) in protected_baseline_ids:
            raise RuntimeError("Part::Feature factory returned a pre-existing object")
        host_obj.Label = "PDF 3D Text"
        host_obj.Shape = compound
        host_obj.Placement = placement
        if callable(configure_host):
            configure_host(host_obj)
        shape = getattr(host_obj, "Shape", None)
        if (
            str(getattr(host_obj, "TypeId", "") or "") != "Part::Feature"
            or shape is None
            or bool(getattr(shape, "isNull", lambda: True)())
            or (
                baked_solid_count <= 0
                and _shape_solid_count(shape) <= 0
            )
        ):
            raise RuntimeError("Part::Feature did not preserve verified solid 3D text")
        if source_character_layout is not None and (
            _shape_solid_count(shape) != baked_solid_count
            or not _shape_keeps_verified_volume(shape, compound, baked_volume)
        ):
            raise RuntimeError("Part::Feature changed positioned source glyph geometry")
        text_group.addObject(host_obj)
        return (
            host_obj,
            float(horizontal_scale),
            float(native_advance),
            float(verified_advance),
            float(baked_volume),
        )
    except Exception:
        if host_obj is not None:
            _remove_owned_text_objects(doc, text_group, [host_obj])
        raise


def _create_verified_text3d_entity(
    shape_string,
    *,
    font_size_fc: float,
    depth: float,
    target_advance_fc: float,
    baseline_angle_deg: float,
    text_group,
    baseline_object_ids: Optional[set] = None,
    configure_host=None,
):
    """Create and verify a width-calibrated ShapeString clone + extrusion."""
    try:
        protected_baseline_ids = set(baseline_object_ids or ())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("3D Text ownership baseline is invalid") from exc
    if any(type(object_id) is not int for object_id in protected_baseline_ids):
        raise RuntimeError("3D Text ownership baseline is invalid")
    if id(shape_string) in protected_baseline_ids:
        raise RuntimeError("ShapeString is a pre-existing baseline object")

    doc = _text_host_document(shape_string, text_group)
    if doc is None:
        raise RuntimeError("FreeCAD document unavailable for Part::Extrusion")

    shape_string.Size = float(font_size_fc)
    try:
        # ScaleToSize normalizes against the font cap-height and changed the
        # supplied chart's horizontal scale by ~1.8x. Preserve native font
        # units, then apply the PDF's authoritative text-matrix width below.
        shape_string.ScaleToSize = False
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    try:
        # P2 perf lever: keep the ShapeString as wires only. Draft's
        # MakeFace=True runs makeFace + Face.validate per character (the two
        # dominant costs on dense pages) and a per-execute sticky-font probe.
        # Part::Extrusion(Solid=True) builds identical solids from the wires
        # (FaceMakerCheese honors glyph counters; measured volume ratio 1.0
        # against the faces path on hole-bearing glyphs "O8ABe00").
        shape_string.MakeFace = False
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    # P1 ordering: all custom property writes must land BEFORE this object's
    # only recompute — post-recompute writes re-touch the object and force the
    # page-end doc.recompute() to tessellate every span again (measured ~2x).
    if callable(configure_host):
        configure_host(shape_string)
    try:
        doc.recompute([shape_string])
    except TypeError:
        doc.recompute()

    support_shape = getattr(shape_string, "Shape", None)
    if support_shape is None:
        raise RuntimeError("ShapeString did not produce face or wire geometry")
    is_null = getattr(support_shape, "isNull", None)
    if not callable(is_null):
        raise RuntimeError("ShapeString shape null-state API is unavailable")
    raw_shape_is_null = is_null()
    if type(raw_shape_is_null) is not bool:
        raise RuntimeError("ShapeString shape null-state result is malformed")
    shape_is_null = raw_shape_is_null
    # FreeCAD's real Part shapes expose both collections. Keep the verification
    # tolerant of older/test host proxies that omit an empty collection while
    # still requiring at least one concrete face or wire before extrusion.
    support_faces = list(getattr(support_shape, "Faces", ()) or ())
    support_wires = list(getattr(support_shape, "Wires", ()) or ())
    if not support_faces and not support_wires:
        raise Text3DExactFontOutlinesUnavailable(
            {
                "implementation": "draft_shapestring",
                "outcome": "zero_geometry",
                "recompute_completed": True,
                "shape_present": True,
                "shape_is_null": shape_is_null,
                "face_count": 0,
                "wire_count": 0,
            }
        )
    if shape_is_null:
        raise RuntimeError("ShapeString produced a null shape with geometry")

    native_advance = _shape_baseline_extent(support_shape, baseline_angle_deg)
    if native_advance is None or native_advance <= 1e-9:
        raise RuntimeError("ShapeString baseline extent could not be measured")
    if not math.isfinite(target_advance_fc) or target_advance_fc <= 1e-9:
        raise RuntimeError("source span baseline advance is unavailable")
    x_scale = float(target_advance_fc) / float(native_advance)
    if not math.isfinite(x_scale) or x_scale <= 1e-4 or x_scale >= 1e4:
        raise RuntimeError("source span horizontal scale is invalid")

    clone_factory = getattr(Draft, "clone", None)
    if not callable(clone_factory):
        raise RuntimeError("Draft clone API unavailable for exact text width")
    calibrated_support = clone_factory(shape_string)
    if isinstance(calibrated_support, (list, tuple)):
        calibrated_support = calibrated_support[0] if calibrated_support else None
    if calibrated_support is None:
        raise RuntimeError("Draft clone did not create calibrated text support")
    if id(calibrated_support) in protected_baseline_ids:
        raise RuntimeError("Draft clone returned a pre-existing baseline object")
    if calibrated_support is shape_string:
        raise RuntimeError("Draft clone returned the source ShapeString")
    calibrated_support.Scale = Vector(
        float(x_scale),
        _text3d_source_em_scale(
            str(getattr(shape_string, "String", "") or ""),
            str(getattr(shape_string, "FontFile", "") or ""),
            support_shape,
            float(font_size_fc),
        ),
        1.0,
    )
    try:
        calibrated_support.Label = "PDF 3D Text Calibrated Support"
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    if callable(configure_host):
        configure_host(calibrated_support)
    try:
        doc.recompute([calibrated_support])
    except TypeError:
        doc.recompute()

    calibrated_shape = getattr(calibrated_support, "Shape", None)
    if (
        calibrated_shape is None
        or bool(getattr(calibrated_shape, "isNull", lambda: True)())
        or not (
            list(getattr(calibrated_shape, "Faces", []) or [])
            or list(getattr(calibrated_shape, "Wires", []) or [])
        )
    ):
        raise RuntimeError(
            "calibrated ShapeString clone did not produce face or wire geometry"
        )
    verified_advance = _shape_baseline_extent(calibrated_shape, baseline_angle_deg)
    tolerance = max(0.05, float(target_advance_fc) * 0.03)
    if (
        verified_advance is None
        or abs(float(verified_advance) - float(target_advance_fc)) > tolerance
    ):
        raise RuntimeError(
            "calibrated ShapeString width verification failed "
            "(target %.6g, actual %s)"
            % (target_advance_fc, verified_advance)
        )

    extrusion = doc.addObject("Part::Extrusion", "PDF_3D_Text")
    if extrusion is None:
        raise RuntimeError("Part::Extrusion factory returned no host object")
    if id(extrusion) in protected_baseline_ids:
        raise RuntimeError(
            "Part::Extrusion factory returned a pre-existing baseline object"
        )
    if extrusion is shape_string or extrusion is calibrated_support:
        raise RuntimeError("Part::Extrusion factory returned an existing support object")
    extrusion.Base = calibrated_support
    try:
        extrusion.DirMode = "Custom"
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    extrusion.Dir = Vector(0.0, 0.0, float(depth))
    extrusion.Solid = True
    if callable(configure_host):
        configure_host(extrusion)
    try:
        doc.recompute([extrusion])
    except TypeError:
        doc.recompute()

    shape = getattr(extrusion, "Shape", None)
    solids = list(getattr(shape, "Solids", []) or []) if shape is not None else []
    volume = float(getattr(shape, "Volume", 0.0) or 0.0) if shape is not None else 0.0
    if (
        str(getattr(extrusion, "TypeId", "")) != "Part::Extrusion"
        or getattr(extrusion, "Base", None) is not calibrated_support
        or not bool(getattr(extrusion, "Solid", False))
        or shape is None
        or bool(getattr(shape, "isNull", lambda: True)())
        or not solids
        or volume <= 0.0
    ):
        raise RuntimeError("Part::Extrusion did not produce verified solid 3D text")

    for support in (shape_string, calibrated_support):
        app_visibility_verified = False
        try:
            if "Visibility" in set(getattr(support, "PropertiesList", []) or []):
                support.Visibility = False
                app_visibility_verified = getattr(support, "Visibility", None) is False
        except (AttributeError, RuntimeError, TypeError, ValueError):
            app_visibility_verified = False
        view = getattr(support, "ViewObject", None)
        view_visibility_verified = False
        if view is not None:
            try:
                view.Visibility = False
                view_visibility_verified = getattr(view, "Visibility", None) is False
            except (AttributeError, RuntimeError, TypeError, ValueError):
                view_visibility_verified = False
        if not app_visibility_verified and not view_visibility_verified:
            raise RuntimeError("3D Text support visibility could not be disabled")
    text_group.addObject(shape_string)
    text_group.addObject(calibrated_support)
    text_group.addObject(extrusion)
    return extrusion, calibrated_support, x_scale, float(verified_advance)


def _host_text_rotation_deg(obj) -> Optional[float]:
    """Read the rendered host baseline rotation without trusting source input."""
    try:
        if str(getattr(obj, "TypeId", "") or "") == "App::Annotation" and hasattr(
            obj, "Position"
        ):
            return 0.0
        rotation = obj.Placement.Rotation
        mult_vec = getattr(rotation, "multVec", None)
        if callable(mult_vec) and Vector is not None:
            direction = mult_vec(Vector(1.0, 0.0, 0.0))
            angle = math.degrees(math.atan2(float(direction.y), float(direction.x)))
            return angle if math.isfinite(angle) else None
        if hasattr(rotation, "angle"):
            angle = float(rotation.angle)
            return angle if math.isfinite(angle) else None
        if hasattr(rotation, "Angle"):
            angle = math.degrees(float(rotation.Angle))
            axis = getattr(rotation, "Axis", None)
            if axis is not None and float(getattr(axis, "z", 1.0)) < 0.0:
                angle = -angle
            return angle if math.isfinite(angle) else None
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    return None


def _host_anchor_xyz(obj) -> Optional[Tuple[float, float, float]]:
    """Read a host object's rendered anchor as a finite XYZ tuple."""
    try:
        if str(getattr(obj, "TypeId", "") or "") == "App::Annotation" and hasattr(
            obj, "Position"
        ):
            base = obj.Position
        else:
            base = obj.Placement.Base
        coordinates = tuple(
            float(
                getattr(base, lower)
                if hasattr(base, lower)
                else getattr(base, lower.upper())
            )
            for lower in ("x", "y", "z")
        )
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    return coordinates if all(math.isfinite(value) for value in coordinates) else None


def _rotation_matches(actual: float, expected: float, tolerance: float = 1e-6) -> bool:
    try:
        difference = (float(actual) - float(expected) + 180.0) % 360.0 - 180.0
    except (TypeError, ValueError):
        return False
    return math.isfinite(difference) and abs(difference) <= float(tolerance)


def _deliver_text_item_native(
    item: Dict[str, Any],
    attempted_type: str,
    opts: ImportOptions,
    *,
    text_group,
    page_h: float,
    scale: float,
) -> Dict[str, Any]:
    """Create and reread one exact native Text or Draft Label source item."""
    try:
        bound_item = item if isinstance(item, dict) else {}
    except Exception:
        bound_item = {}
    source_item_id = str(bound_item.get("source_item_id") or "")
    requested_type = bound_item.get("requested_type")
    doc = _text_host_document(None, text_group)
    baseline_objects: Optional[set] = None
    baseline_entity_ids: Optional[set] = None
    object_index: Optional[Dict[str, Any]] = None
    owned: List[Any] = []

    def fail(reason: str, evidence: Optional[Dict[str, Any]] = None):
        if doc is not None and baseline_objects is not None:
            try:
                for host_obj in _document_objects(doc):
                    if id(host_obj) not in baseline_objects and all(
                        candidate is not host_obj for candidate in owned
                    ):
                        owned.append(host_obj)
            except Exception:
                pass
        created_ids = [_host_object_id(host_obj) for host_obj in owned]
        removed_ids: List[str] = []
        cleanup_complete = not owned
        if doc is not None and owned:
            try:
                removed_ids, cleanup_complete = _remove_owned_text_objects(
                    doc, text_group, owned
                )
            except Exception:
                cleanup_complete = False
        attempt = {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": attempted_type,
            "final_type": None,
            "outcome": "failed",
            "reason": str(reason),
            "created_entity_ids": created_ids,
            "removed_entity_ids": removed_ids,
            "cleanup_complete": bool(
                cleanup_complete and set(created_ids) == set(removed_ids)
            ) if created_ids else bool(cleanup_complete and not removed_ids),
            "evidence": dict(evidence or {}),
        }
        raise TextRepresentationFailure(
            "%s failed for %s: %s"
            % (attempted_type, source_item_id or "item", reason),
            attempt,
        )

    try:
        page_number = bound_item.get("page_number")
        indices = (
            bound_item.get("block_index"),
            bound_item.get("line_index"),
            bound_item.get("span_index"),
        )
        expected_source_id = "p%d:b%d:l%d:s%d" % ((page_number,) + indices)
        source_text = bound_item.get("text")
        span = bound_item.get("span")
        pdf_sha256 = bound_item.get("pdf_sha256")
        bbox = _finite_source_tuple(bound_item.get("bbox"), 4, "item.bbox")
        origin = _finite_source_tuple(bound_item.get("origin"), 2, "item.origin")
        direction = _finite_source_tuple(
            bound_item.get("line_direction"), 2, "item.line_direction"
        )
        canonical_rotation_deg = float(bound_item.get("rotation_deg"))
        authoritative_rotation_deg = _line_angle_deg({"dir": direction})
        if (
            attempted_type not in {"text", "labels"}
            or requested_type not in TEXT_ITEM_FALLBACK_LADDERS
            or attempted_type not in TEXT_ITEM_FALLBACK_LADDERS[requested_type]
            or bound_item.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
            or type(page_number) is not int
            or page_number <= 0
            or any(type(index) is not int or index < 0 for index in indices)
            or source_item_id != expected_source_id
            or not isinstance(pdf_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None
            or not isinstance(source_text, str)
            or not source_text
            or source_text.isspace()
            or not isinstance(span, dict)
            or span.get("text") != source_text
            or bbox != _finite_source_tuple(span.get("bbox"), 4, "span.bbox")
            or origin != _finite_source_tuple(span.get("origin"), 2, "span.origin")
            or math.hypot(direction[0], direction[1]) <= 1e-12
            or not math.isfinite(canonical_rotation_deg)
            or not _rotation_matches(
                canonical_rotation_deg, authoritative_rotation_deg
            )
            or doc is None
            or text_group is None
            or Vector is None
            or Placement is None
            or Rotation is None
            or not math.isfinite(float(page_h))
            or not math.isfinite(float(scale))
            or float(scale) <= 0.0
        ):
            raise ValueError("canonical native text delivery context is invalid")
        if attempted_type in {"text", "labels"} and Draft is None:
            raise ValueError("FreeCAD Draft is unavailable for native Text/Labels")
        object_index = _prepare_native_text_object_index(opts, doc)
        baseline_objects = object_index["object_ids"]
        baseline_entity_ids = object_index["entity_ids"]
    except Exception as exc:
        fail(
            "invalid_native_text_source_item",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    _raise_nul_source_text_impossible(
        bound_item,
        requested_type,
        attempted_type,
    )

    try:
        from pdfcadcore.text_scale import effective_span_font_size_pt

        host_rotation_deg = _line_angle_deg({"dir": direction}, opts)
        size_pt = float(effective_span_font_size_pt(span, host_rotation_deg))
        if not math.isfinite(size_pt) or size_pt <= 0.0:
            raise ValueError("source font size is unavailable")
        font_size_fc = _fit_font_size_to_span_bbox(
            source_text,
            size_pt * float(scale),
            span,
            float(scale),
            host_rotation_deg,
        )
        if not math.isfinite(font_size_fc) or font_size_fc <= 0.0:
            raise ValueError("native text font size is invalid")
        anchor = _to_fc(origin, float(page_h), opts, float(scale))
        # Draft's native world text uses a baseline, as does the PDF source.
        # Character positions are source-bound; a font-metric descender offset
        # would shift every character away from that authoritative baseline.
        placement = Placement(
            anchor,
            Rotation(Vector(0.0, 0.0, 1.0), host_rotation_deg),
        )
    except Exception as exc:
        fail(
            "native_text_transform_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        if attempted_type == "text":
            host_obj = Draft.make_text([source_text], placement=placement)
            text_property = "Text"
            expected_type = "App::FeaturePython"
            expected_proxy_type = "Text"
        else:
            host_obj = Draft.make_label(
                target_point=anchor,
                placement=placement,
                label_type="Custom",
                custom_text=source_text,
                direction="Custom",
                points=[anchor, anchor],
            )
            # Draft Label owns source text in CustomText. Its Text property is a
            # derived display value that remains empty until document recompute,
            # which is deliberately deferred until page/import completion.
            text_property = "CustomText"
            expected_type = "App::FeaturePython"
            expected_proxy_type = "Label"
        created_entity_id = _host_object_id(host_obj) if host_obj is not None else ""
        if (
            host_obj is None
            or id(host_obj) in baseline_objects
            or not created_entity_id
            or created_entity_id in baseline_entity_ids
        ):
            raise RuntimeError("native text factory returned no new host object")
        owned.append(host_obj)
        text_group.addObject(host_obj)
        _annotate_text_host_object(host_obj, source_item_id, attempted_type)

        normalized_font = _normalize_pdf_font_name(
            span.get("font", ""), span.get("flags")
        )
        source_color = _span_source_color(span)
        color_metadata = (
            ",".join(format(float(channel), ".9g") for channel in source_color)
            if source_color is not None
            else ""
        )
        properties = set(getattr(host_obj, "PropertiesList", []) or [])
        add_property = getattr(host_obj, "addProperty", None)
        for property_kind, property_name, property_value in (
            ("App::PropertyString", "PDFTextFontName", normalized_font),
            ("App::PropertyFloat", "PDFTextFontSize", float(font_size_fc)),
            ("App::PropertyString", "PDFTextJustification", "Left"),
            ("App::PropertyString", "PDFTextColorRGB", color_metadata),
        ):
            if property_name not in properties and callable(add_property):
                add_property(property_kind, property_name, "PDF Import")
                properties.add(property_name)
            setattr(host_obj, property_name, property_value)

        # FreeCADCmd intentionally has no GUI view provider. Persist and reread
        # the complete style contract on the document object in every host, then
        # additionally require the real view-provider style when one exists.
        view = getattr(host_obj, "ViewObject", None)
        font_properties = []
        color_properties = []
        if view is not None:
            view.FontSize = float(font_size_fc)
            for property_name in ("FontName", "Font"):
                if hasattr(view, property_name):
                    setattr(view, property_name, normalized_font)
                    font_properties.append(property_name)
            if not font_properties:
                raise RuntimeError("native host exposes no writable font property")
            if hasattr(view, "Justification"):
                view.Justification = "Left"
            if source_color is not None:
                for property_name in (
                    "TextColor", "ShapeColor", "LineColor", "PointColor"
                ):
                    if hasattr(view, property_name):
                        setattr(view, property_name, source_color)
                        color_properties.append(property_name)
                if not color_properties:
                    raise RuntimeError("native host exposes no writable color property")
            if attempted_type == "labels":
                # Zero-length leader: no arrow marker, no leader line.
                if hasattr(view, "ArrowTypeStart"):
                    view.ArrowTypeStart = LABEL_ARROW_TYPE
                elif hasattr(view, "ArrowSize"):
                    # FreeCAD 1.0 Labels expose ArrowType (no "None" member)
                    # + ArrowSize; a zero-size marker draws nothing.
                    view.ArrowSize = LABEL_ARROW_SIZE_FALLBACK
                if hasattr(view, "Line"):
                    view.Line = False
    except Exception as exc:
        fail(
            "native_text_creation_or_style_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        entity_id = _host_object_id(host_obj)
        live_object = doc.getObject(entity_id)
        actual_text = getattr(host_obj, text_property, None)
        actual_text_values = (
            list(actual_text)
            if isinstance(actual_text, (list, tuple))
            else [str(actual_text or "")]
        )
        actual_anchor = _host_anchor_xyz(host_obj)
        actual_rotation = _host_text_rotation_deg(host_obj)
        actual_proxy_type = str(
            getattr(getattr(host_obj, "Proxy", None), "Type", "") or ""
        )
        actual_custom_text = getattr(host_obj, "CustomText", None)
        actual_custom_text_values = (
            list(actual_custom_text)
            if isinstance(actual_custom_text, (list, tuple))
            else [str(actual_custom_text or "")]
        )
        metadata_font_name = str(getattr(host_obj, "PDFTextFontName", "") or "")
        metadata_font_size = float(host_obj.PDFTextFontSize)
        metadata_justification = str(
            getattr(host_obj, "PDFTextJustification", "") or ""
        )
        metadata_color = str(getattr(host_obj, "PDFTextColorRGB", "") or "")
        if view is None:
            actual_font_size = metadata_font_size
            actual_fonts = [metadata_font_name]
            actual_justification = metadata_justification
            color_verified = metadata_color == color_metadata
            style_verification = "headless_app_metadata"
            view_style_verified = False
        else:
            actual_font_size = float(view.FontSize)
            actual_fonts = [
                str(getattr(view, property_name) or "")
                for property_name in font_properties
            ]
            actual_justification = (
                str(view.Justification or "")
                if hasattr(view, "Justification")
                else "Left"
            )
            color_verified = source_color is None or any(
                isinstance(getattr(view, property_name, None), (tuple, list))
                and len(getattr(view, property_name)) >= 3
                and all(
                    abs(
                        float(getattr(view, property_name)[index])
                        - source_color[index]
                    )
                    <= 1e-6
                    for index in range(3)
                )
                for property_name in (
                    "TextColor", "ShapeColor", "LineColor", "PointColor"
                )
            )
            style_verification = "gui_view_and_app_metadata"
            view_style_verified = True
        expected_anchor = (float(anchor.x), float(anchor.y), float(anchor.z))
        if (
            not entity_id
            or live_object is not host_obj
            or (expected_type and str(getattr(host_obj, "TypeId", "")) != expected_type)
            or actual_proxy_type != expected_proxy_type
            or actual_text_values != [source_text]
            or (
                attempted_type == "labels"
                and actual_custom_text_values != [source_text]
            )
            or getattr(host_obj, "PDFSourceItemId", None) != source_item_id
            or getattr(host_obj, "PDFRepresentation", None) != attempted_type
            or actual_anchor is None
            or any(
                abs(actual_anchor[index] - expected_anchor[index]) > 1e-7
                for index in range(3)
            )
            or actual_rotation is None
            or not _rotation_matches(actual_rotation, host_rotation_deg)
            or not math.isclose(actual_font_size, font_size_fc, abs_tol=1e-7)
            or normalized_font not in actual_fonts
            or actual_justification != "Left"
            or metadata_font_name != normalized_font
            or not math.isclose(metadata_font_size, font_size_fc, abs_tol=1e-7)
            or metadata_justification != "Left"
            or metadata_color != color_metadata
            or not color_verified
        ):
            raise RuntimeError("native text host evidence could not be verified")
    except Exception as exc:
        fail(
            "native_text_host_verification_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    _remember_native_text_object(opts, host_obj)

    return {
        "source_item_id": source_item_id,
        "requested_type": requested_type,
        "attempted_type": attempted_type,
        "final_type": attempted_type,
        "outcome": "verified",
        "created_entity_ids": [entity_id],
        "removed_entity_ids": [],
        "cleanup_complete": True,
        "evidence": {
            "host_entity_type": str(getattr(host_obj, "TypeId", "") or ""),
            "host_proxy_type": actual_proxy_type,
            "source_text": source_text,
            "source_text_preserved": True,
            "source_text_property": text_property,
            "source_item_id_verified": True,
            "expected_anchor_xyz": expected_anchor,
            "verified_anchor_xyz": tuple(actual_anchor),
            "rotation_deg": float(actual_rotation),
            "font_name": normalized_font,
            # Honest font record: what the PDF asked for, and whether the host
            # draws it with that font itself or substitutes (PDFHostFonts).
            "source_font": str(span.get("font", "") or ""),
            "font_status": _resolve_pdf_host_font(
                span.get("font", ""), span.get("flags")
            )["status"],
            "font_size": float(actual_font_size),
            "source_color": source_color,
            "color_verified": bool(color_verified),
            "style_verification": style_verification,
            "view_style_verified": bool(view_style_verified),
        },
    }


_RASTER_ASSET_DIR_CACHE = None


def _raster_asset_dir() -> Path:
    """Persistent, content-addressed raster assets owned by this importer.

    Writability is probed once per import. Dense text-raster pages create one
    ImagePlane per source span; re-probing the same folder for every span is
    pure Windows create/delete traffic and does not change the published PNG.
    """
    global _RASTER_ASSET_DIR_CACHE
    cached = _RASTER_ASSET_DIR_CACHE
    if isinstance(cached, Path):
        return cached
    try:
        root = Path(FreeCAD.getUserAppDataDir())
        path = _ensure_writable_cache_dir(
            root / "Mod" / "PDFVectorImporter" / "raster_cache",
            ".bc-raster-cache-write-",
        )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        path = _ensure_writable_cache_dir(
            Path(tempfile.gettempdir()) / "bc_fc_pdf_raster_cache",
            ".bc-raster-cache-write-",
        )
    _RASTER_ASSET_DIR_CACHE = path
    return path


def _encode_png_rgba_or_rgb(width: int, height: int, color_type: int, raw: bytes) -> bytes:
    """Lossless PNG, filter-none, zlib level 1. Decoded pixels match ``raw``."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


def _png_bytes_from_pixmap(pix) -> Optional[bytes]:
    """Encode RGB/Gray pixmap samples as PNG without MuPDF's slower default zlib."""
    try:
        width = int(getattr(pix, "width", 0) or 0)
        height = int(getattr(pix, "height", 0) or 0)
        n = int(getattr(pix, "n", 0) or 0)
        stride = int(getattr(pix, "stride", 0) or 0)
        samples = getattr(pix, "samples", None)
        colorspace = getattr(pix, "colorspace", None)
        cs_n = int(getattr(colorspace, "n", 0) or 0)
        alpha = bool(getattr(pix, "alpha", False))
    except (TypeError, ValueError, AttributeError):
        return None
    if (
        width <= 0
        or height <= 0
        or cs_n not in (1, 3)
        or n != cs_n + (1 if alpha else 0)
        or n not in (1, 2, 3, 4)
        or stride < width * n
        or not isinstance(samples, (bytes, bytearray, memoryview))
        or len(samples) < stride * height
    ):
        return None
    color_type = {1: 0, 2: 4, 3: 2, 4: 6}[n]
    row_bytes = width * n
    raw = bytearray(height * (1 + row_bytes))
    view = memoryview(samples)
    cursor = 0
    for row in range(height):
        raw[cursor] = 0
        cursor += 1
        start = row * stride
        raw[cursor:cursor + row_bytes] = view[start:start + row_bytes]
        cursor += row_bytes
    try:
        return _encode_png_rgba_or_rgb(width, height, color_type, bytes(raw))
    except (TypeError, ValueError, OverflowError, zlib.error, struct.error):
        return None


def _save_pixmap_atomic(pix, image_path: Path) -> str:
    """Publish a complete raster atomically. Return SHA-256 of published bytes."""
    image_path.parent.mkdir(parents=True, exist_ok=True)
    payload = _png_bytes_from_pixmap(pix)
    fd, temporary_name = tempfile.mkstemp(
        prefix=image_path.stem + ".",
        suffix=".png",
        dir=str(image_path.parent),
    )
    os.close(fd)
    temporary_path = Path(temporary_name)
    try:
        if payload is None:
            pix.save(str(temporary_path))
            if not temporary_path.is_file() or temporary_path.stat().st_size <= 0:
                raise RuntimeError("raster renderer produced an empty temporary asset")
            digest = _path_sha256(temporary_path)
        else:
            temporary_path.write_bytes(payload)
            if temporary_path.stat().st_size <= 0:
                raise RuntimeError("raster renderer produced an empty temporary asset")
            digest = hashlib.sha256(payload).hexdigest()
        for attempt_index in range(8):
            try:
                os.replace(str(temporary_path), str(image_path))
                break
            except PermissionError:
                if attempt_index >= 7:
                    raise
                # Windows can briefly deny replacement while another importer
                # publishes the same content-addressed key. Keep retries bounded.
                time.sleep(0.005 * (attempt_index + 1))
        return digest
    finally:
        try:
            if temporary_path.exists():
                temporary_path.unlink()
        except OSError:
            pass


def _path_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolved_path_key(path: Path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _raster_file_evidence(
    host_obj,
    source_asset_path: Path,
    source_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify both FreeCAD raster-file properties by content, not cache pathname."""
    source_path = Path(source_asset_path)
    if not source_path.is_file() or source_path.stat().st_size <= 0:
        raise RuntimeError("persistent source raster asset is unavailable")

    digest_by_resolved_path: Dict[str, str] = {}
    if isinstance(source_sha256, str):
        known = source_sha256.strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", known) is not None:
            digest_by_resolved_path[_resolved_path_key(source_path)] = known

    def digest_for(path: Path) -> str:
        cache_key = _resolved_path_key(path)
        cached = digest_by_resolved_path.get(cache_key)
        if cached is not None:
            return cached
        digest = _path_sha256(path)
        digest_by_resolved_path[cache_key] = digest
        return digest

    source_sha256 = digest_for(source_path)
    evidence: Dict[str, Any] = {
        "source_asset_path": str(source_path),
        "source_asset_sha256": source_sha256,
    }
    for property_name, evidence_name in (
        ("ImageFile", "image_file_path"),
        ("PDFRasterFile", "included_file_path"),
    ):
        actual_path = Path(str(getattr(host_obj, property_name, "") or ""))
        if not actual_path.is_file() or actual_path.stat().st_size <= 0:
            raise RuntimeError("%s raster file is unavailable" % property_name)
        actual_sha256 = digest_for(actual_path)
        if actual_sha256 != source_sha256:
            raise RuntimeError("%s raster content does not match source" % property_name)
        evidence[evidence_name] = str(actual_path)
        evidence[evidence_name + "_sha256"] = actual_sha256
    evidence["raster_content_verified"] = True
    return evidence


def _cached_text_raster_pixmap(
    page,
    clip,
    *,
    requested_dpi: int,
    page_number: int,
    opts: ImportOptions,
):
    """Reuse page commands or a bounded pixmap without reducing requested DPI."""
    try:
        max_pixels = int(
            os.environ.get("BC_FC_TEXT_RASTER_CACHE_MAX_PIXELS", "16000000")
        )
    except (TypeError, ValueError):
        max_pixels = 16_000_000
    max_pixels = max(10_000, max_pixels)
    page_rect = page.rect
    page_area = max(float(page_rect.width) * float(page_rect.height), 1.0)
    effective_dpi = max(72, int(requested_dpi))
    zoom = effective_dpi / 72.0
    cache_key = (
        id(page), int(page_number), effective_dpi,
        float(page_rect.x0), float(page_rect.y0),
        float(page_rect.x1), float(page_rect.y1),
    )
    cache = getattr(opts, "_text_raster_page_cache", None)
    if not isinstance(cache, dict) or cache.get("key") != cache_key:
        display_list = page.get_displaylist()
        cache = {
            "key": cache_key, "display_list": display_list,
            "effective_dpi": effective_dpi, "render_count": 0,
        }
        if page_area * zoom * zoom <= max_pixels:
            cache["pixmap"] = display_list.get_pixmap(
                matrix=fitz.Matrix(zoom, zoom), alpha=False,
            )
            cache["render_count"] = 1
        opts._text_raster_page_cache = cache
    full_pixmap = cache.get("pixmap")
    if full_pixmap is None:
        # Reuse parsed drawing commands on large sheets, rendering only each
        # small text patch. A page-sized cache limit must not downsample text.
        # Complete page colors against the PDF's white background: retaining
        # alpha would composite highlights a second time over native artwork.
        pixmap = cache["display_list"].get_pixmap(
            matrix=fitz.Matrix(zoom, zoom), clip=clip, alpha=False,
        )
        cache["render_count"] += 1
        return pixmap, effective_dpi

    pixel_rect = fitz.IRect(
        int(math.floor(float(full_pixmap.x) + (float(clip.x0) - float(page_rect.x0)) * zoom)),
        int(math.floor(float(full_pixmap.y) + (float(clip.y0) - float(page_rect.y0)) * zoom)),
        int(math.ceil(float(full_pixmap.x) + (float(clip.x1) - float(page_rect.x0)) * zoom)),
        int(math.ceil(float(full_pixmap.y) + (float(clip.y1) - float(page_rect.y0)) * zoom)),
    )
    pixel_rect &= full_pixmap.irect
    if pixel_rect.is_empty or pixel_rect.width <= 0 or pixel_rect.height <= 0:
        raise RuntimeError("source item raster cache crop is empty")
    try:
        cropped = fitz.Pixmap(full_pixmap, pixel_rect)
    except (TypeError, ValueError, RuntimeError, AttributeError):
        cropped = fitz.Pixmap(
            full_pixmap.colorspace, pixel_rect, bool(full_pixmap.alpha)
        )
        cropped.copy(full_pixmap, pixel_rect)
    return cropped, effective_dpi


def _raster_source_coverage_bbox(item, page, opts):
    """Keep real source glyph quads outside a shorter font bbox in the crop."""
    bbox = _finite_source_tuple(item.get("bbox"), 4, "item.bbox")
    if fitz is None or not isinstance(page, fitz.Page):
        return bbox
    cache = getattr(opts, "_raster_source_quad_cache", None)
    key = (item.get("pdf_sha256"), item.get("page_number"))
    if not isinstance(cache, dict) or cache.get("key") != key:
        # The very dictionary _page_text_dict copied this item's text from, so
        # the identity below is the one thing it cannot be made to disagree on.
        cache = {"key": key, "raw": _recovered_raw_text_dict(page, opts)}
        opts._raster_source_quad_cache = cache
    block = cache["raw"]["blocks"][item["block_index"]]
    line = block["lines"][item["line_index"]]
    span = line["spans"][item["span_index"]]
    chars = span.get("chars", ())
    if (block.get("type") != 0 or "".join(c.get("c", "") for c in chars) != item["text"]
            or tuple(span["bbox"]) != bbox or span.get("font") != item["span"].get("font")
            or tuple(span["origin"]) != tuple(item["origin"])):
        raise ValueError("Raster character coverage is not bound to the source item")
    points = [(bbox[0], bbox[1]), (bbox[2], bbox[3])]
    for char in chars:
        quad = char.get("quad")
        if quad is not None:
            if len(quad) != 4:
                raise ValueError("Raster source glyph quad must have four corners")
            points.extend(_finite_source_tuple(point, 2, "character.quad") for point in quad)
    return (min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points))


def _deliver_text_item_raster(
    item: Dict[str, Any],
    attempted_type: str,
    opts: ImportOptions,
    *,
    page,
    page_h: float,
    scale: float,
    fc_doc,
    parent_group,
) -> Dict[str, Any]:
    """Render one exact source span to a persistent verified ImagePlane patch."""
    try:
        bound_item = item if isinstance(item, dict) else {}
    except Exception:
        bound_item = {}
    source_item_id = str(bound_item.get("source_item_id") or "")
    requested_type = bound_item.get("requested_type")
    owned: List[Any] = []
    baseline_ids: set = set()

    def fail(reason: str, evidence: Optional[Dict[str, Any]] = None):
        if fc_doc is not None and baseline_ids:
            for host_obj in _document_objects(fc_doc):
                if id(host_obj) not in baseline_ids and all(
                    candidate is not host_obj for candidate in owned
                ):
                    owned.append(host_obj)
        created_ids = [_host_object_id(host_obj) for host_obj in owned]
        removed_ids: List[str] = []
        cleanup_complete = not owned
        if owned:
            try:
                removed_ids, cleanup_complete = _remove_owned_text_objects(
                    fc_doc, parent_group, owned
                )
            except Exception:
                cleanup_complete = False
        attempt = {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": attempted_type,
            "final_type": None,
            "outcome": "failed",
            "reason": str(reason),
            "created_entity_ids": created_ids,
            "removed_entity_ids": removed_ids,
            "cleanup_complete": bool(
                cleanup_complete and set(created_ids) == set(removed_ids)
            ) if created_ids else bool(cleanup_complete and not removed_ids),
            "evidence": dict(evidence or {}),
        }
        raise TextRepresentationFailure(
            "Raster delivery failed for %s: %s"
            % (source_item_id or "item", reason),
            attempt,
        )

    try:
        page_number = bound_item.get("page_number")
        indices = (
            bound_item.get("block_index"),
            bound_item.get("line_index"),
            bound_item.get("span_index"),
        )
        expected_source_id = "p%d:b%d:l%d:s%d" % ((page_number,) + indices)
        bbox = _finite_source_tuple(bound_item.get("bbox"), 4, "item.bbox")
        pdf_sha256 = bound_item.get("pdf_sha256")
        if (
            attempted_type != "raster"
            or requested_type not in TEXT_ITEM_FALLBACK_LADDERS
            or TEXT_ITEM_FALLBACK_LADDERS[requested_type][-1] != "raster"
            or bound_item.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
            or source_item_id != expected_source_id
            or not isinstance(pdf_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None
            or bbox[2] <= bbox[0]
            or bbox[3] <= bbox[1]
            or page is None
            or fc_doc is None
            or parent_group is None
            or Vector is None
            or Placement is None
            or Rotation is None
            or not math.isfinite(float(page_h))
            or not math.isfinite(float(scale))
            or float(scale) <= 0.0
        ):
            raise ValueError("canonical raster item delivery context is invalid")
        object_index = _prepare_native_text_object_index(opts, fc_doc)
        baseline_ids = object_index["object_ids"]
    except Exception as exc:
        fail(
            "invalid_raster_text_source_item",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        dpi = max(72, int(getattr(opts, "raster_dpi", 200) or 200))
        coverage_bbox = _raster_source_coverage_bbox(bound_item, page, opts)
        clip = fitz.Rect(*coverage_bbox)
        page_rect = page.rect
        clip &= fitz.Rect(
            float(page_rect.x0),
            float(page_rect.y0),
            float(page_rect.x1),
            float(page_rect.y1),
        )
        if clip.is_empty or clip.width <= 0.0 or clip.height <= 0.0:
            raise ValueError("source item raster clip is empty")
        effective_dpi = dpi
        if fitz is not None and isinstance(page, fitz.Page):
            pix, effective_dpi = _cached_text_raster_pixmap(
                page,
                clip,
                requested_dpi=dpi,
                page_number=page_number,
                opts=opts,
            )
        else:
            zoom = dpi / 72.0
            pix = page.get_pixmap(
                matrix=fitz.Matrix(zoom, zoom),
                clip=clip,
                alpha=False,
            )
        if int(getattr(pix, "width", 0) or 0) <= 0 or int(
            getattr(pix, "height", 0) or 0
        ) <= 0:
            raise RuntimeError("source item raster contains no pixels")
        cache_key = hashlib.sha256(
            (
                "%s|%d|%s|%.9g,%.9g,%.9g,%.9g|%d"
                % (
                    bound_item.get("pdf_sha256"),
                    page_number,
                    source_item_id,
                    clip.x0,
                    clip.y0,
                    clip.x1,
                    clip.y1,
                    effective_dpi,
                )
            ).encode("utf-8")
        ).hexdigest()
        asset_dir = _raster_asset_dir()
        image_path = asset_dir / ("text_%s.png" % cache_key)
        raster_sha256 = _save_pixmap_atomic(pix, image_path)
        if not image_path.is_file() or image_path.stat().st_size <= 0:
            raise RuntimeError("source item raster was not persisted")
    except Exception as exc:
        fail(
            "raster_text_render_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        rendered_clip = clip
        if hasattr(pix, "x") and hasattr(pix, "y"):
            # Raster pixels cover outward-rounded device bounds. Place those
            # exact bounds instead of stretching them back into the text bbox.
            zoom = effective_dpi / 72.0
            rendered_clip = fitz.Rect(
                pix.x / zoom, pix.y / zoom,
                (pix.x + pix.width) / zoom, (pix.y + pix.height) / zoom,
            )
        transformed = [
            _to_fc(point, float(page_h), opts, float(scale))
            for point in (
                (rendered_clip.x0, rendered_clip.y0),
                (rendered_clip.x0, rendered_clip.y1),
                (rendered_clip.x1, rendered_clip.y0),
                (rendered_clip.x1, rendered_clip.y1),
            )
        ]
        xs = [float(point.x) for point in transformed]
        ys = [float(point.y) for point in transformed]
        expected_width = max(xs) - min(xs)
        expected_height = max(ys) - min(ys)
        # Native ImagePlane coordinates are centered on Placement. Keep the
        # completed page patch on the drawing plane, not below white fills.
        expected_anchor = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, 0.0)
        if expected_width <= 0.0 or expected_height <= 0.0:
            raise ValueError("source item raster placement has no area")
        host_obj = fc_doc.addObject("Image::ImagePlane", "PDF_Text_Raster")
        if host_obj is None or id(host_obj) in baseline_ids:
            raise RuntimeError("ImagePlane factory returned no new host object")
        owned.append(host_obj)
        host_obj.ImageFile = str(image_path)
        host_obj.XSize = float(expected_width)
        host_obj.YSize = float(expected_height)
        host_obj.Placement = Placement(
            Vector(*expected_anchor),
            Rotation(),
        )
        add_property = getattr(host_obj, "addProperty", None)
        if not callable(add_property):
            raise RuntimeError("ImagePlane cannot embed its raster asset")
        properties = set(getattr(host_obj, "PropertiesList", []) or [])
        if "PDFRasterFile" not in properties:
            add_property("App::PropertyFileIncluded", "PDFRasterFile", "PDF Import")
            properties.add("PDFRasterFile")
        host_obj.PDFRasterFile = str(image_path)
        if "PDFSourceSHA256" not in properties:
            add_property("App::PropertyString", "PDFSourceSHA256", "PDF Import")
            properties.add("PDFSourceSHA256")
        host_obj.PDFSourceSHA256 = pdf_sha256
        if "PDFRasterSHA256" not in properties:
            add_property("App::PropertyString", "PDFRasterSHA256", "PDF Import")
            properties.add("PDFRasterSHA256")
        host_obj.PDFRasterSHA256 = raster_sha256
        _annotate_text_host_object(host_obj, source_item_id, "raster")
        view = getattr(host_obj, "ViewObject", None)
        if view is not None:
            view.DisplayMode = "No shading"
        parent_group.addObject(host_obj)
        _recompute_page_if_needed(fc_doc, opts)
    except Exception as exc:
        fail(
            "raster_text_host_creation_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        entity_id = _host_object_id(host_obj)
        actual_anchor = _host_anchor_xyz(host_obj)
        raster_file_evidence = _raster_file_evidence(
            host_obj, image_path, source_sha256=raster_sha256
        )
        if (
            not entity_id
            or fc_doc.getObject(entity_id) is not host_obj
            or str(getattr(host_obj, "TypeId", "")) != "Image::ImagePlane"
            or str(getattr(host_obj, "PDFSourceSHA256", "")) != pdf_sha256
            or str(getattr(host_obj, "PDFRasterSHA256", ""))
            != raster_file_evidence["source_asset_sha256"]
            or not math.isclose(float(host_obj.XSize), expected_width, abs_tol=1e-7)
            or not math.isclose(float(host_obj.YSize), expected_height, abs_tol=1e-7)
            or actual_anchor is None
            or any(
                abs(actual_anchor[index] - expected_anchor[index]) > 1e-7
                for index in range(3)
            )
            or getattr(host_obj, "PDFSourceItemId", None) != source_item_id
            or getattr(host_obj, "PDFRepresentation", None) != "raster"
        ):
            raise RuntimeError("raster text host evidence could not be verified")
    except Exception as exc:
        fail(
            "raster_text_host_verification_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    _remember_native_text_object(opts, host_obj)
    return {
        "source_item_id": source_item_id,
        "requested_type": requested_type,
        "attempted_type": "raster",
        "final_type": "raster",
        "outcome": "verified",
        "created_entity_ids": [entity_id],
        "removed_entity_ids": [],
        "cleanup_complete": True,
        "evidence": {
            "host_entity_type": "Image::ImagePlane",
            "raster_file": str(image_path),
            "raster_file_included": True,
            "pdf_sha256": pdf_sha256,
            "pixel_width": int(pix.width),
            "pixel_height": int(pix.height),
            "dpi": effective_dpi,
            "requested_dpi": dpi,
            "source_bbox": bbox,
            "source_raster_coverage_bbox": coverage_bbox,
            "raster_bbox": tuple(rendered_clip),
            "expected_anchor_xyz": expected_anchor,
            "verified_anchor_xyz": tuple(actual_anchor),
            "x_size": float(expected_width),
            "y_size": float(expected_height),
            **raster_file_evidence,
        },
    }


def _deliver_text_item_3d(
    item: Dict[str, Any],
    attempted_type: str,
    opts: ImportOptions,
    *,
    text_group,
    page_h: float,
    scale: float,
    raw_source_dict=None,
    source_page_quad=None,
    source_font_binding=None,
) -> Dict[str, Any]:
    """Deliver and verify exactly one canonical 3D Text source item."""
    try:
        bound_item = item if isinstance(item, dict) else {}
    except Exception:
        bound_item = {}
    source_item_id = str(bound_item.get("source_item_id") or "")
    requested_type = bound_item.get("requested_type")
    owned: List[Any] = []
    doc = None
    baseline_objects = set()
    baseline_valid = False
    creation_started = False
    ownership_collection_failed = False
    ownership_collection_error = ""

    def add_owned(obj) -> None:
        if obj is not None and baseline_valid and id(obj) in baseline_objects:
            raise RuntimeError("host factory returned a pre-existing baseline object")
        if obj is not None and not any(candidate is obj for candidate in owned):
            owned.append(obj)

    def collect_owned() -> Optional[str]:
        nonlocal ownership_collection_failed, ownership_collection_error
        if doc is None:
            return None
        if not baseline_valid:
            return "baseline object snapshot is unavailable"
        if ownership_collection_failed:
            return ownership_collection_error or "prior ownership collection failed"
        try:
            current_objects = list(getattr(doc, "Objects", []) or [])
        except Exception as exc:
            error = "%s: %s" % (exc.__class__.__name__, exc)
            if creation_started:
                ownership_collection_failed = True
                ownership_collection_error = error
            return error
        for host_obj in current_objects:
            if id(host_obj) not in baseline_objects:
                add_owned(host_obj)
        return None

    def owned_ids() -> Tuple[List[str], bool]:
        entity_ids: List[str] = []
        complete = True
        for host_obj in owned:
            try:
                entity_id = _host_object_id(host_obj)
            except Exception:
                entity_id = ""
            if not entity_id or entity_id in entity_ids:
                complete = False
                continue
            entity_ids.append(entity_id)
        if len(entity_ids) != len(owned):
            complete = False
        return entity_ids, complete

    def terminal_failure(
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ):
        collection_error = None
        if baseline_valid and creation_started:
            collection_error = collect_owned()
        created_ids, ids_complete = owned_ids()
        removed_ids: List[str] = []
        helper_complete = not owned
        cleanup_error = ""
        if doc is not None and owned:
            try:
                removed_ids, helper_complete = _remove_owned_text_objects(
                    doc, text_group, owned
                )
            except Exception as exc:
                cleanup_error = "%s: %s" % (exc.__class__.__name__, exc)
                helper_complete = False
        live_objects: List[Any] = []
        owned_still_live = False
        unknown_post_baseline: List[Any] = []
        if baseline_valid and creation_started:
            try:
                live_objects = list(getattr(doc, "Objects", []) or []) if doc is not None else []
                owned_still_live = any(
                    candidate is host_obj
                    for candidate in live_objects
                    for host_obj in owned
                )
                known_owned = {id(host_obj) for host_obj in owned}
                unknown_post_baseline = [
                    candidate
                    for candidate in live_objects
                    if id(candidate) not in baseline_objects
                    and id(candidate) not in known_owned
                ]
            except Exception as exc:
                live_objects = []
                owned_still_live = True
                cleanup_error = cleanup_error or "%s: %s" % (
                    exc.__class__.__name__, exc
                )
        unknown_ids: List[str] = []
        for host_obj in unknown_post_baseline:
            try:
                entity_id = _host_object_id(host_obj)
            except Exception:
                entity_id = ""
            unknown_ids.append(entity_id or "unidentified_host_object_%d" % id(host_obj))
        cleanup_complete = bool(
            helper_complete
            and ids_complete
            and not owned_still_live
            and set(removed_ids) == set(created_ids)
            and not ownership_collection_failed
            and not unknown_ids
        )
        failure_evidence = dict(evidence or {})
        effective_collection_error = ownership_collection_error or collection_error
        if effective_collection_error:
            failure_evidence["ownership_collection_error"] = effective_collection_error
        if unknown_ids:
            failure_evidence["unknown_post_baseline_entity_ids"] = unknown_ids
        if cleanup_error:
            failure_evidence["cleanup_error"] = cleanup_error
        attempt = {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": attempted_type,
            "final_type": None,
            "outcome": "failed",
            "reason": str(reason),
            "created_entity_ids": created_ids,
            "removed_entity_ids": removed_ids,
            "cleanup_complete": cleanup_complete,
            "evidence": failure_evidence,
        }
        raise TextRepresentationFailure(
            "3D Text failed for %s: %s" % (source_item_id or "item", reason),
            attempt,
        )

    if (
        attempted_type != "3d_text"
        or requested_type not in TEXT_ITEM_FALLBACK_LADDERS
        or attempted_type not in TEXT_ITEM_FALLBACK_LADDERS[requested_type]
    ):
        terminal_failure(
            "unsupported_3d_text_attempt",
            {
                "accepted_attempted_type": "3d_text",
                "accepted_requested_types": sorted(TEXT_ITEM_FALLBACK_LADDERS),
            },
        )

    try:
        page_number = bound_item.get("page_number")
        block_index = bound_item.get("block_index")
        line_index = bound_item.get("line_index")
        span_index = bound_item.get("span_index")
        expected_source_id = "p%d:b%d:l%d:s%d" % (
            page_number, block_index, line_index, span_index
        )
        pdf_sha256 = bound_item.get("pdf_sha256")
        source_text = bound_item.get("text")
        font_identity = bound_item.get("font_identity")
        span = bound_item.get("span")
        if (
            bound_item.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
            or type(page_number) is not int
            or page_number <= 0
            or any(
                type(index) is not int or index < 0
                for index in (block_index, line_index, span_index)
            )
            or source_item_id != expected_source_id
            or not isinstance(pdf_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None
            or not isinstance(source_text, str)
            or not source_text
            or source_text.isspace()
            or not isinstance(font_identity, dict)
            or not isinstance(span, dict)
            or span.get("text") != source_text
        ):
            raise ValueError("canonical item identity is incomplete")
        source_font = span.get("font")
        if (
            not isinstance(source_font, str)
            or font_identity != _canonical_font_identity(source_font)
        ):
            raise ValueError("canonical item font identity does not match its span")
        bbox = _finite_source_tuple(bound_item.get("bbox"), 4, "item.bbox")
        origin = _finite_source_tuple(bound_item.get("origin"), 2, "item.origin")
        line_direction = _finite_source_tuple(
            bound_item.get("line_direction"), 2, "item.line_direction"
        )
        if (
            not isinstance(bound_item.get("bbox"), tuple)
            or not isinstance(bound_item.get("origin"), tuple)
            or not isinstance(bound_item.get("line_direction"), tuple)
            or bbox != _finite_source_tuple(span.get("bbox"), 4, "span.bbox")
            or origin != _finite_source_tuple(span.get("origin"), 2, "span.origin")
            or math.hypot(line_direction[0], line_direction[1]) <= 1e-12
        ):
            raise ValueError("canonical item placement does not match its span")
        rotation_deg = float(bound_item.get("rotation_deg"))
        authoritative_rotation = _line_angle_deg({"dir": line_direction})
        if (
            not math.isfinite(rotation_deg)
            or not _rotation_matches(rotation_deg, authoritative_rotation)
        ):
            raise ValueError("canonical item rotation does not match line direction")
    except Exception as exc:
        terminal_failure(
            "invalid_3d_text_source_item",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    _raise_nul_source_text_impossible(
        bound_item,
        requested_type,
        attempted_type,
    )

    try:
        font_path = None
        if source_font_binding is not None:
            from PDFEmbeddedFonts import verify_bound_item_font
            font_path = verify_bound_item_font(bound_item, source_font_binding)
        if font_path is not None:
            source_results = [_font_source_result(
                "embedded_font", "found", font_identity,
                path=font_path, sha256=source_font_binding["sha256"],
                pdf_sha256=pdf_sha256, page_number=page_number, staging_complete=True,
                source_item_id=source_item_id,
                source_program_sha256=source_font_binding["source_sha256"],
                source_origin=source_font_binding["source_origin"],
                source_binding_method=source_font_binding["source_binding_method"],
                source_program_candidates=source_font_binding["source_program_candidates"],
                original_characters=source_font_binding["original_characters"],
            )]
        else:
            font_path, source_results = _resolve_shapestring_font_path_with_evidence(
                font_identity["raw_name"], opts,
                pdf_sha256=pdf_sha256, page_number=page_number,
            )
        source_results = copy.deepcopy(source_results)
    except Exception as exc:
        terminal_failure(
            "exact_font_resolution_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    valid_result_list = bool(
        isinstance(source_results, list)
        and 1 <= len(source_results) <= 2
        and all(isinstance(result, dict) for result in source_results)
        and [result.get("source") for result in source_results]
        in (["embedded_font"], ["embedded_font", "system_font"])
        and all(
            result.get("font_identity") == font_identity
            and result.get("pdf_sha256") == pdf_sha256
            and result.get("page_number") == page_number
            and result.get("staging_complete") is True
            for result in source_results
        )
    )
    if not valid_result_list:
        terminal_failure(
            "exact_font_resolution_invalid",
            {"attempted_source_results": source_results},
        )

    exhaustive_absence = bool(
        font_path is None
        and len(source_results) == 2
        and [result.get("source") for result in source_results]
        == ["embedded_font", "system_font"]
        and all(result.get("outcome") == "not_found" for result in source_results)
    )
    if exhaustive_absence:
        attempt = {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": "3d_text",
            "final_type": None,
            "outcome": "proven_impossible",
            "reason_code": "exact_font_unavailable",
            "created_entity_ids": [],
            "removed_entity_ids": [],
            "cleanup_complete": True,
        }
        proof = {
            "item_specific_proven_impossible": True,
            "importer_identity": FREECAD_TEXT_IMPORTER_IDENTITY,
            "pdf_sha256": pdf_sha256,
            "page_number": page_number,
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": "3d_text",
            "reason_code": "exact_font_unavailable",
            "font_identity": dict(font_identity),
            "evidence": {
                "normalized_key": font_identity["normalized_key"],
                "exact_sources": ["embedded_font", "system_font"],
                "exhaustive": True,
            },
            "attempted_source_results": source_results,
            "attempted_sources_complete": True,
            "created_entity_ids": [],
            "removed_entity_ids": [],
            "cleanup_complete": True,
        }
        raise TextItemImpossible(
            "Exact source font is unavailable for %s" % source_item_id,
            attempt=attempt,
            proof=proof,
        )

    found_results = [
        result for result in source_results if result.get("outcome") == "found"
    ]
    if (
        not isinstance(font_path, str)
        or not font_path
        or font_path != font_path.strip()
        or len(found_results) != 1
        or source_results[-1] is not found_results[0]
        or found_results[0].get("path") != font_path
        or any(
            result.get("outcome") not in {"not_found", "found"}
            for result in source_results
        )
    ):
        terminal_failure(
            "exact_font_resolution_invalid",
            {"attempted_source_results": source_results},
        )
    font_source_result = copy.deepcopy(found_results[0])
    raw_font_digest = font_source_result.get("sha256")
    if raw_font_digest in (None, "") and font_source_result.get("source") == "system_font":
        font_digest = ""
    elif (
        not isinstance(raw_font_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", raw_font_digest) is None
    ):
        terminal_failure(
            "exact_font_resolution_invalid",
            {
                "attempted_source_results": source_results,
                "font_path": font_path,
            },
        )
    else:
        font_digest = raw_font_digest

    if (
        Draft is None
        or Vector is None
        or Placement is None
        or Rotation is None
        or text_group is None
    ):
        terminal_failure(
            "freecad_3d_text_host_unavailable",
            {"attempted_source_results": source_results},
        )
    doc = _text_host_document(None, text_group)
    if doc is None:
        terminal_failure(
            "freecad_3d_text_document_unavailable",
            {"attempted_source_results": source_results},
        )
    try:
        object_index = _prepare_native_text_object_index(opts, doc, required=True)
        baseline_objects = object_index["object_ids"]
        baseline_valid = True
    except Exception as exc:
        terminal_failure(
            "freecad_3d_text_document_snapshot_failed",
            {
                "attempted_source_results": source_results,
                "exception": "%s: %s" % (exc.__class__.__name__, exc),
            },
        )

    source_character_layout = None
    try:
        page_height = float(page_h)
        item_scale = float(scale)
        if (
            not math.isfinite(page_height)
            or not math.isfinite(item_scale)
            or item_scale <= 0.0
        ):
            raise ValueError("page height and scale must be finite with positive scale")
        from pdfcadcore.text_scale import effective_span_font_size_pt

        host_rotation_deg = _line_angle_deg({"dir": line_direction}, opts)
        if not math.isfinite(host_rotation_deg):
            raise ValueError("host text rotation is invalid")
        size_pt = float(effective_span_font_size_pt(span, host_rotation_deg))
        if not math.isfinite(size_pt) or size_pt <= 0.0:
            raise ValueError("source font size is unavailable")
        font_size_fc = _fit_font_size_to_span_bbox(
            source_text,
            size_pt * item_scale,
            span,
            item_scale,
            host_rotation_deg,
        )
        if not math.isfinite(font_size_fc) or font_size_fc <= 0.0:
            raise ValueError("source font size transform is invalid")
        target_advance_fc = _source_span_advance_fc(
            span, {"dir": line_direction}, item_scale
        )
        if not math.isfinite(target_advance_fc) or target_advance_fc <= 1e-9:
            raise ValueError("source span advance is unavailable")
        pos = _to_fc(origin, page_height, opts, item_scale)
        rot = Rotation(Vector(0.0, 0.0, 1.0), host_rotation_deg)
        if raw_source_dict is not None:
            try:
                from .PDFText3DLayout import build_source_character_layout
            except ImportError:
                from PDFText3DLayout import build_source_character_layout
            source_character_layout = build_source_character_layout(
                bound_item, raw_source_dict, scale=item_scale,
                font_size=font_size_fc, font_name=source_font,
                host_rotation_deg=host_rotation_deg,
                flip_y=bool(getattr(opts, "flip_y", True)),
                page_matrix=_page_matrix_values(opts),
            )
            source_pen_points = [coordinate
                for char in source_character_layout["characters"]
                for coordinate in (char["local_origin"][0],
                    char["local_origin"][0] + char["advance"] * char["baseline_axis"][0])]
            target_advance_fc = max(source_pen_points) - min(source_pen_points)
            if not math.isfinite(target_advance_fc) or target_advance_fc <= 1e-9:
                raise ValueError("positioned source span advance is unavailable")
    except Exception as exc:
        terminal_failure(
            "text_transform_or_dimension_failed",
            {
                "attempted_source_results": source_results,
                "exception": "%s: %s" % (exc.__class__.__name__, exc),
            },
        )

    depth = max(font_size_fc * 0.12, 0.05)
    source_color = _span_source_color(span)
    normalized_font = _normalize_pdf_font_name(source_font, span.get("flags"))
    compound_failure_evidence: Optional[Dict[str, Any]] = None
    compound_zero_outline_evidence: Optional[Dict[str, Any]] = None
    stage = "host_annotation"

    def _configure_item_host(host_obj):
        nonlocal stage
        stage = "host_annotation"
        _annotate_text_host_object(host_obj, source_item_id, "3d_text")
        stage = "source_color"
        _persist_text_style_metadata(
            host_obj,
            font_name=normalized_font,
            font_size=font_size_fc,
            source_color=source_color,
        )
        _apply_text_color(host_obj, source_color)
        _apply_text3d_display_style(host_obj)
        stage = "calibration_extrusion"

    # Fast exact path: make all glyph solids in memory and persist the entire
    # source span as one Part::Feature. This avoids three parametric document
    # objects and three recomputes per span while retaining the proven
    # ShapeString/clone/extrusion implementation as an internal same-mode
    # fallback whenever the baked solid cannot verify.
    try:
        creation_started = True
        stage = "compound_3d_text"
        positioned_arguments = ({"source_character_layout": source_character_layout}
                                if source_character_layout is not None else {})
        created = _create_verified_compound_text3d_entity(
            doc,
            source_text=source_text,
            font_path=font_path,
            font_size_fc=font_size_fc,
            depth=depth,
            target_advance_fc=target_advance_fc,
            placement=Placement(pos, rot),
            text_group=text_group,
            baseline_object_ids=baseline_objects,
            configure_host=_configure_item_host,
            **positioned_arguments,
        )
        (
            compound_entity,
            horizontal_scale,
            native_advance_fc,
            verified_advance_fc,
        ) = created[:4]
        baked_volume = float(created[4]) if len(created) > 4 else 0.0
        # The creator verified this host shape against the baked compound.
        # Keep a handle so the final check can prove it is still that shape.
        verified_host_shape = getattr(compound_entity, "Shape", None)
        add_owned(compound_entity)
        stage = "compound_source_metadata"
        _persist_text3d_source_metadata(
            compound_entity,
            source_text=source_text,
            font_path=font_path,
            font_sha256=font_digest,
            depth=depth,
            target_advance_fc=target_advance_fc,
            horizontal_scale=horizontal_scale,
        )
        if source_character_layout is not None:
            if "PDFSourceCharacterLayoutJSON" not in compound_entity.PropertiesList:
                compound_entity.addProperty("App::PropertyString", "PDFSourceCharacterLayoutJSON", "PDF Import")
            compound_entity.PDFSourceCharacterLayoutJSON = json.dumps(
                source_character_layout, sort_keys=True, separators=(",", ":"), allow_nan=False)

        color_metadata = _format_color_metadata(source_color)
        view = getattr(compound_entity, "ViewObject", None)
        style_verification = "headless_app_metadata"
        if (
            str(getattr(compound_entity, "PDFTextFontName", "") or "")
            != normalized_font
            or not math.isclose(
                float(compound_entity.PDFTextFontSize),
                float(font_size_fc),
                abs_tol=1e-7,
            )
            or str(getattr(compound_entity, "PDFTextJustification", "") or "")
            != "Left"
            or str(getattr(compound_entity, "PDFTextColorRGB", "") or "")
            != color_metadata
        ):
            raise RuntimeError("source text style metadata could not be verified")
        if view is not None:
            if source_color is not None:
                rendered_colors = [
                    getattr(view, prop, None)
                    for prop in ("TextColor", "ShapeColor", "LineColor", "PointColor")
                ]
                if not any(
                    isinstance(color, (tuple, list))
                    and len(color) >= 3
                    and all(
                        abs(float(color[index]) - float(source_color[index])) <= 1e-6
                        for index in range(3)
                    )
                    for color in rendered_colors
                ):
                    raise RuntimeError("source text color could not be verified")
            style_verification = "gui_view_and_app_metadata"

        stage = "compound_host_verification"
        created_ids, ids_complete = owned_ids()
        compound_id = _host_object_id(compound_entity)
        verified_rotation_deg = _host_text_rotation_deg(compound_entity)
        verified_anchor_xyz = _host_anchor_xyz(compound_entity)
        expected_anchor_xyz = (float(pos.x), float(pos.y), float(pos.z))
        shape = getattr(compound_entity, "Shape", None)
        if _ACTIVE_TEXT3D_OUTLINE_MEMO is not None:
            solid_count = int(
                getattr(_ACTIVE_TEXT3D_OUTLINE_MEMO, "last_solid_count", 0) or 0
            )
        else:
            solid_count = 0
        if solid_count <= 0:
            solid_count = _shape_solid_count(shape) if shape is not None else 0
        volume = float(baked_volume)
        if volume <= 0.0:
            volume = float(getattr(shape, "Volume", 0.0) or 0.0) if shape is not None else 0.0
        if source_character_layout is not None:
            actual_solid_count = _shape_solid_count(shape) if shape is not None else 0
            if actual_solid_count != solid_count or not _shape_keeps_verified_volume(
                shape, verified_host_shape, volume
            ):
                raise RuntimeError("assigned positioned source glyph geometry changed")
            solid_count = actual_solid_count
        live_object = doc.getObject(compound_id) if compound_id else None
        metadata_verified = bool(
            decode_readable_property_text(
                str(getattr(compound_entity, "PDFSourceText", None) or "")
            )
            == source_text
            and getattr(compound_entity, "PDFSourceTextSHA256", None)
            == hashlib.sha256(
                source_text.encode("utf-8", errors="surrogatepass")
            ).hexdigest()
            and getattr(compound_entity, "PDFFontFile", None) == font_path
            and getattr(compound_entity, "PDFFontFileSHA256", None) == font_digest
            and getattr(compound_entity, "PDFGeometryEncoding", None)
            == "exact_glyph_solid_compound_v1"
            and math.isclose(
                float(compound_entity.PDFExtrusionDepth),
                float(depth),
                abs_tol=1e-9,
            )
            and math.isclose(
                float(compound_entity.PDFTargetAdvance),
                float(target_advance_fc),
                abs_tol=1e-9,
            )
            and math.isclose(
                float(compound_entity.PDFHorizontalScale),
                float(horizontal_scale),
                abs_tol=1e-9,
            )
        )
        if (
            not ids_complete
            or created_ids != [compound_id]
            or live_object is not compound_entity
            or getattr(compound_entity, "PDFSourceItemId", None) != source_item_id
            or getattr(compound_entity, "PDFRepresentation", None) != "3d_text"
            or str(getattr(compound_entity, "TypeId", "") or "") != "Part::Feature"
            or shape is None
            or bool(getattr(shape, "isNull", lambda: True)())
            or solid_count <= 0
            or not math.isfinite(volume)
            or volume <= 0.0
            or verified_rotation_deg is None
            or not _rotation_matches(verified_rotation_deg, host_rotation_deg)
            or verified_anchor_xyz is None
            or any(
                abs(verified_anchor_xyz[index] - expected_anchor_xyz[index]) > 1e-7
                for index in range(3)
            )
            or not metadata_verified
            or not math.isfinite(float(native_advance_fc))
            or not math.isfinite(float(verified_advance_fc))
            or abs(float(verified_advance_fc) - target_advance_fc)
            > max(0.05, target_advance_fc * 0.03)
        ):
            raise RuntimeError("compound 3D Text host evidence could not be verified")

        page_clip = None
        if source_page_quad is not None:
            stage = "source_page_text_clip"
            from PDFPageTextClip import clip_native_text_shape
            page_clip = clip_native_text_shape(
                compound_entity, source_page_quad, part=Part, vector=Vector)
            if page_clip is not None:
                shape = compound_entity.Shape
                solid_count = _shape_solid_count(shape)
                volume = float(shape.Volume) if not shape.isNull() else 0.0
        _remember_native_text_object(opts, compound_entity)
        return {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": "3d_text",
            "final_type": "3d_text",
            "outcome": "verified",
            "created_entity_ids": created_ids,
            "delivery_entity_ids": [compound_id],
            "support_entity_ids": [],
            "removed_entity_ids": [],
            "cleanup_complete": True,
            "evidence": {
                "implementation": "exact_glyph_solid_compound_v1",
                "source_text": source_text,
                "source_text_preserved": True,
                "source_metadata_editable": True,
                "source_item_id": source_item_id,
                "source_item_id_verified": True,
                "entity_type": "Part::Feature",
                "host_entity_count": 1,
                "solid_count": int(solid_count),
                "volume": volume,
                "rotation_deg": float(verified_rotation_deg),
                "verified_anchor_xyz": tuple(verified_anchor_xyz),
                "target_advance": float(target_advance_fc),
                "native_advance": float(native_advance_fc),
                "verified_advance": float(verified_advance_fc),
                "font_path": font_path,
                "font_file_sha256": font_digest,
                "font_source_result": font_source_result,
                "nominal_height": float(font_size_fc),
                "horizontal_scale": float(horizontal_scale),
                "extrusion_depth": float(depth),
                "source_color": source_color,
                "color_verified": True,
                "style_verification": style_verification,
                "view_style_verified": style_verification
                == "gui_view_and_app_metadata",
                "source_character_layout": source_character_layout,
                "source_page_clip": page_clip,
                "advance_verification": ("original_source_character_origins_and_font_matrix"
                    if source_character_layout is not None else "whole_span_font_pen_advance"),
            },
        }
    except Text3DExactFontOutlinesUnavailable as exc:
        collection_error = collect_owned()
        if collection_error or owned:
            terminal_failure(
                "text3d_zero_outline_proof_ownership_invalid",
                {
                    "attempted_source_results": source_results,
                    "font_path": font_path,
                    "outline_evidence": dict(exc.evidence),
                    "ownership_collection_error": collection_error,
                },
            )
        compound_zero_outline_evidence = dict(exc.evidence)
        compound_failure_evidence = {
            "stage": stage,
            "reason_code": Text3DExactFontOutlinesUnavailable.reason_code,
        }
        owned.clear()
        creation_started = False
    except Exception as exc:
        compound_failure_evidence = {
            "stage": stage,
            "exception": "%s: %s" % (exc.__class__.__name__, exc),
            # Which font file the failure was measured against. Without it a
            # degraded item names a stage and an exception and nothing an
            # operator can act on.
            "font_path": font_path,
            "font_source": (font_source_result or {}).get("source"),
        }
        if stage == "source_page_text_clip":
            terminal_failure("source_page_text_clip_failed", compound_failure_evidence)
        if source_character_layout is not None:
            terminal_failure("positioned_3d_text_failed", compound_failure_evidence)
        if owned:
            collection_error = collect_owned()
            if collection_error:
                terminal_failure(
                    "compound_3d_text_cleanup_failed",
                    {
                        "attempted_source_results": source_results,
                        "font_path": font_path,
                        "compound_failure": compound_failure_evidence,
                        "ownership_collection_error": collection_error,
                    },
                )
            removed_ids, cleanup_complete = _remove_owned_text_objects(
                doc, text_group, owned
            )
            if (
                not cleanup_complete
                or any(
                    id(host_obj) not in baseline_objects
                    for host_obj in list(getattr(doc, "Objects", []) or [])
                )
            ):
                terminal_failure(
                    "compound_3d_text_cleanup_failed",
                    {
                        "attempted_source_results": source_results,
                        "font_path": font_path,
                        "compound_failure": compound_failure_evidence,
                        "removed_entity_ids": removed_ids,
                    },
                )
        owned.clear()
        creation_started = False

    try:
        creation_started = True
        if compound_zero_outline_evidence is not None:
            make_shapestring = getattr(
                Draft,
                "make_shapestring",
                getattr(Draft, "makeShapeString", None),
            )
            if not callable(make_shapestring):
                raise AttributeError("Draft ShapeString API unavailable")
            shape_string = make_shapestring(source_text, font_path)
        else:
            shape_string = _make_shapestring_host(
                _text_host_document(None, text_group), source_text, font_path
            )
        if shape_string is None:
            raise RuntimeError("Draft ShapeString returned no host object")
        add_owned(shape_string)
        collection_error = collect_owned()
        if collection_error:
            raise RuntimeError("owned object collection failed: %s" % collection_error)
    except Exception as exc:
        terminal_failure(
            "shapestring_creation_failed",
            {
                "attempted_source_results": source_results,
                "font_path": font_path,
                "exception": "%s: %s" % (exc.__class__.__name__, exc),
            },
        )

    stage = "placement"
    try:
        shape_string.Placement = Placement(pos, rot)
        stage = "calibration_extrusion"
        (
            extrusion,
            calibrated_support,
            horizontal_scale,
            verified_advance_fc,
        ) = _create_verified_text3d_entity(
            shape_string,
            font_size_fc=font_size_fc,
            depth=depth,
            target_advance_fc=target_advance_fc,
            baseline_angle_deg=host_rotation_deg,
            text_group=text_group,
            baseline_object_ids=baseline_objects,
            configure_host=_configure_item_host,
        )
        if source_character_layout is not None:
            add_owned(calibrated_support)
            add_owned(extrusion)
            terminal_failure("positioned_3d_text_legacy_layout_unverified")
        add_owned(calibrated_support)
        add_owned(extrusion)
        collection_error = collect_owned()
        if collection_error:
            raise RuntimeError("owned object collection failed: %s" % collection_error)

        stage = "source_color"
        color_metadata = _format_color_metadata(source_color)
        style_verifications: List[str] = []
        for host_obj in (shape_string, calibrated_support, extrusion):
            if (
                str(getattr(host_obj, "PDFTextFontName", "") or "")
                != normalized_font
                or not math.isclose(
                    float(host_obj.PDFTextFontSize),
                    float(font_size_fc),
                    abs_tol=1e-7,
                )
                or str(getattr(host_obj, "PDFTextJustification", "") or "")
                != "Left"
                or str(getattr(host_obj, "PDFTextColorRGB", "") or "")
                != color_metadata
            ):
                raise RuntimeError("source text style metadata could not be verified")
            view = getattr(host_obj, "ViewObject", None)
            if view is None:
                style_verifications.append("headless_app_metadata")
                continue
            if source_color is not None:
                rendered_colors = [
                    getattr(view, prop, None)
                    for prop in ("TextColor", "ShapeColor", "LineColor", "PointColor")
                ]
                if not any(
                    isinstance(color, (tuple, list))
                    and len(color) >= 3
                    and all(
                        abs(float(color[index]) - float(source_color[index])) <= 1e-6
                        for index in range(3)
                    )
                    for color in rendered_colors
                ):
                    raise RuntimeError("source text color could not be verified")
            style_verifications.append("gui_view_and_app_metadata")

        stage = "host_verification"
        created_ids, ids_complete = owned_ids()
        required_objects = (shape_string, calibrated_support, extrusion)
        required_ids = [_host_object_id(host_obj) for host_obj in required_objects]
        source_text_preserved = getattr(shape_string, "String", None) == source_text
        source_item_id_verified = all(
            getattr(host_obj, "PDFSourceItemId", None) == source_item_id
            and getattr(host_obj, "PDFRepresentation", None) == "3d_text"
            for host_obj in required_objects
        )
        verified_rotation_deg = _host_text_rotation_deg(shape_string)
        calibrated_rotation_deg = _host_text_rotation_deg(calibrated_support)
        verified_anchor_xyz = _host_anchor_xyz(shape_string)
        calibrated_anchor_xyz = _host_anchor_xyz(calibrated_support)
        expected_anchor_xyz = (
            float(pos.x),
            float(pos.y),
            float(pos.z),
        )
        anchors_match = bool(
            verified_anchor_xyz is not None
            and calibrated_anchor_xyz is not None
            and all(
                abs(verified_anchor_xyz[index] - expected_anchor_xyz[index]) <= 1e-7
                for index in range(3)
            )
            and all(
                abs(calibrated_anchor_xyz[index] - expected_anchor_xyz[index]) <= 1e-7
                for index in range(3)
            )
        )
        shape = getattr(extrusion, "Shape", None)
        solids = list(getattr(shape, "Solids", []) or []) if shape is not None else []
        volume = float(getattr(shape, "Volume", 0.0) or 0.0) if shape is not None else 0.0
        live_owned = all(
            bool(_host_object_id(host_obj))
            and doc.getObject(_host_object_id(host_obj)) is host_obj
            for host_obj in owned
        )
        if (
            not ids_complete
            or not created_ids
            or any(not entity_id or entity_id not in created_ids for entity_id in required_ids)
            or not live_owned
            or not source_text_preserved
            or not source_item_id_verified
            or str(getattr(extrusion, "TypeId", "") or "") != "Part::Extrusion"
            or shape is None
            or bool(getattr(shape, "isNull", lambda: True)())
            or not solids
            or not math.isfinite(volume)
            or volume <= 0.0
            or verified_rotation_deg is None
            or calibrated_rotation_deg is None
            or not _rotation_matches(verified_rotation_deg, host_rotation_deg)
            or not _rotation_matches(calibrated_rotation_deg, host_rotation_deg)
            or not anchors_match
            or getattr(extrusion, "Base", None) is not calibrated_support
            or not math.isfinite(float(verified_advance_fc))
            or abs(float(verified_advance_fc) - target_advance_fc)
            > max(0.05, target_advance_fc * 0.03)
        ):
            raise RuntimeError("3D Text host evidence could not be verified")
        if source_page_quad is not None:
            stage = "source_page_text_clip"
            from PDFPageTextClip import clip_native_text_shape
            # Contained native ink needs no mutation. A crossing parametric
            # extrusion must not be accepted through an unclipped legacy path.
            clip_native_text_shape(extrusion, source_page_quad, part=Part, vector=Vector)
    except Text3DExactFontOutlinesUnavailable as exc:
        shapestring_zero_outline_evidence = dict(exc.evidence)
        if compound_zero_outline_evidence is None:
            terminal_failure(
                "%s_failed" % stage,
                {
                    "attempted_source_results": source_results,
                    "font_path": font_path,
                    "exception": "%s: %s" % (exc.__class__.__name__, exc),
                },
            )

        cleanup_failure = None
        try:
            terminal_failure(
                "text3d_zero_outline_cleanup",
                {
                    "exact_3d_path_results": [
                        dict(compound_zero_outline_evidence),
                        dict(shapestring_zero_outline_evidence),
                    ],
                },
            )
        except TextRepresentationFailure as caught_cleanup:
            cleanup_failure = caught_cleanup
        if cleanup_failure is None or not cleanup_failure.attempt.get(
            "cleanup_complete"
        ):
            if cleanup_failure is not None:
                raise cleanup_failure from exc
            raise RuntimeError(
                "zero-outline cleanup did not produce evidence"
            ) from exc

        cleanup_attempt = dict(cleanup_failure.attempt)
        created_ids = list(cleanup_attempt.get("created_entity_ids") or [])
        removed_ids = list(cleanup_attempt.get("removed_entity_ids") or [])
        owned.clear()
        creation_started = False

        proof_font_digest = font_digest
        if not proof_font_digest:
            try:
                proof_font_digest = _path_sha256(Path(font_path))
            except Exception as hash_error:
                terminal_failure(
                    "exact_font_hash_failed",
                    {
                        "font_source": font_source_result.get("source"),
                        "exception": "%s: %s"
                        % (hash_error.__class__.__name__, hash_error),
                    },
                )
        if (
            not isinstance(proof_font_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", proof_font_digest) is None
        ):
            terminal_failure(
                "exact_font_hash_invalid",
                {"font_source": font_source_result.get("source")},
            )

        proof_source_results: List[Dict[str, Any]] = []
        for source_result in source_results:
            public_result = {
                "source": source_result.get("source"),
                "outcome": source_result.get("outcome"),
                "font_identity": copy.deepcopy(source_result.get("font_identity")),
                "pdf_sha256": source_result.get("pdf_sha256"),
                "page_number": source_result.get("page_number"),
                "staging_complete": source_result.get("staging_complete"),
            }
            if source_result.get("outcome") == "found":
                public_result["sha256"] = proof_font_digest
            proof_source_results.append(public_result)

        part_path_result = dict(compound_zero_outline_evidence)
        shapestring_path_result = dict(shapestring_zero_outline_evidence)
        proof_evidence = {
            "source_text_sha256": part_path_result.get("source_text_sha256"),
            "source_text_length": part_path_result.get("source_text_length"),
            "non_whitespace_character_count": part_path_result.get(
                "non_whitespace_character_count"
            ),
            "glyph_inventory_length": part_path_result.get(
                "glyph_inventory_length"
            ),
            "glyph_outline_count": part_path_result.get("glyph_outline_count"),
            "wire_string_completed": part_path_result.get("wire_string_completed"),
            "font_sha256": proof_font_digest,
            "font_source": font_source_result.get("source"),
            "exact_3d_path_results": [
                part_path_result,
                shapestring_path_result,
            ],
        }
        proof = {
            "item_specific_proven_impossible": True,
            "importer_identity": FREECAD_TEXT_IMPORTER_IDENTITY,
            "pdf_sha256": pdf_sha256,
            "page_number": page_number,
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": "3d_text",
            "reason_code": Text3DExactFontOutlinesUnavailable.reason_code,
            "font_identity": dict(font_identity),
            "evidence": proof_evidence,
            "attempted_source_results": proof_source_results,
            "attempted_sources_complete": True,
            "created_entity_ids": created_ids,
            "removed_entity_ids": removed_ids,
            "cleanup_complete": True,
        }
        attempt = {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": "3d_text",
            "final_type": None,
            "outcome": "proven_impossible",
            "reason": Text3DExactFontOutlinesUnavailable.reason_code,
            "reason_code": Text3DExactFontOutlinesUnavailable.reason_code,
            "created_entity_ids": created_ids,
            "removed_entity_ids": removed_ids,
            "cleanup_complete": True,
            "evidence": dict(proof_evidence),
            "proof": proof,
        }
        raise TextItemImpossible(
            "Exact source font produced no 3D outlines for %s" % source_item_id,
            attempt=attempt,
            proof=proof,
        ) from exc
    except Exception as exc:
        terminal_failure(
            "%s_failed" % stage,
            {
                "attempted_source_results": source_results,
                "font_path": font_path,
                "exception": "%s: %s" % (exc.__class__.__name__, exc),
            },
        )

    for host_obj in owned:
        _remember_native_text_object(opts, host_obj)
    return {
        "source_item_id": source_item_id,
        "requested_type": requested_type,
        "attempted_type": "3d_text",
        "final_type": "3d_text",
        "outcome": "verified",
        "created_entity_ids": created_ids,
        "delivery_entity_ids": [required_ids[2]],
        "support_entity_ids": required_ids[:2],
        "removed_entity_ids": [],
        "cleanup_complete": True,
        "evidence": {
            "implementation": "parametric_shapestring_fallback_v1",
            "compound_failure": compound_failure_evidence,
            "source_text": source_text,
            "source_text_preserved": True,
            "source_item_id": source_item_id,
            "source_item_id_verified": True,
            "entity_type": str(getattr(extrusion, "TypeId", "") or ""),
            "host_entity_count": 3,
            "solid_count": len(solids),
            "volume": volume,
            "rotation_deg": float(verified_rotation_deg),
            "verified_anchor_xyz": tuple(verified_anchor_xyz),
            "target_advance": float(target_advance_fc),
            "verified_advance": float(verified_advance_fc),
            "font_path": font_path,
            "font_source_result": font_source_result,
            "nominal_height": float(font_size_fc),
            "horizontal_scale": float(horizontal_scale),
            "extrusion_depth": float(depth),
            "source_color": source_color,
            "color_verified": True,
            "style_verification": (
                style_verifications[0]
                if len(set(style_verifications)) == 1
                else "mixed_view_and_app_metadata"
            ),
            "view_style_verified": all(
                value == "gui_view_and_app_metadata"
                for value in style_verifications
            ),
        },
    }


def _render_text_spans_3d(
    tdict: dict,
    text_group,
    page_h: float,
    opts: ImportOptions,
    scale: float,
    layout_context: Optional[dict] = None,
) -> int:
    """Render verified native 3D Text without silently changing representation."""
    if Draft is None or text_group is None:
        attempt = {
            "source_item_id": "page",
            "requested_type": "3d_text",
            "attempted_type": "3d_text",
            "outcome": "failed",
            "reason": "freecad_draft_or_group_unavailable",
            "created_entity_ids": [],
            "removed_entity_ids": [],
            "cleanup_complete": True,
        }
        opts.text_delivery_attempts.append(attempt)
        raise TextRepresentationFailure("3D Text unavailable: FreeCAD Draft/group missing", attempt)

    delivered: List[Tuple[dict, str, Any, Any, int]] = []
    owned: List[Any] = []
    attempts_for_call: List[Dict[str, Any]] = []
    page_num = int(getattr(opts, "_provenance_page", 1) or 1)

    def fail_attempt(attempt: Dict[str, Any], reason: str, evidence: Dict[str, Any]):
        doc = _text_host_document(owned[0] if owned else None, text_group)
        removed, cleanup_complete = (
            _remove_owned_text_objects(doc, text_group, owned) if doc is not None
            else ([], not owned)
        )
        removed_set = set(removed)
        for earlier in attempts_for_call:
            if earlier.get("outcome") == "verified":
                earlier["outcome"] = "rolled_back"
                earlier["final_type"] = None
                earlier["superseded_by"] = attempt.get("source_item_id")
                earlier["removed_entity_ids"] = [
                    entity_id
                    for entity_id in (
                        list(earlier.get("created_entity_ids") or [])
                        + list(earlier.get("support_entity_ids") or [])
                    )
                    if entity_id in removed_set
                ]
                earlier["cleanup_complete"] = all(
                    entity_id in removed_set
                    for entity_id in (
                        list(earlier.get("created_entity_ids") or [])
                        + list(earlier.get("support_entity_ids") or [])
                    )
                )
        attempt.update(
            {
                "outcome": "failed",
                "reason": reason,
                "evidence": evidence,
                "removed_entity_ids": removed,
                "cleanup_complete": bool(cleanup_complete),
                "final_type": None,
            }
        )
        attempts_for_call.append(attempt)
        opts.text_delivery_attempts.extend(attempts_for_call)
        opts.text_delivered_counts.pop("native_3d_text", None)
        raise TextRepresentationFailure(
            "3D Text failed for %s: %s" % (attempt["source_item_id"], reason),
            attempt,
        )

    for block_index, block in enumerate(tdict.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines", [])):
            spans = line.get("spans", []) or []
            if not spans:
                continue
            angle_deg = _line_angle_deg(line, opts)

            for span_index, span in enumerate(spans):
                source_text = str(span.get("text", "") or "")
                if not source_text or source_text.isspace():
                    continue
                source_item_id = "p%d:b%d:l%d:s%d" % (
                    page_num, block_index, line_index, span_index
                )
                attempt = {
                    "source_item_id": source_item_id,
                    "requested_type": "3d_text",
                    "attempted_type": "3d_text",
                    "created_entity_ids": [],
                    "support_entity_ids": [],
                    "removed_entity_ids": [],
                    "cleanup_complete": False,
                    "superseded_by": None,
                }
                from pdfcadcore.text_scale import effective_span_font_size_pt

                # Quantity-column heuristics must never change source rotation.
                # The source line direction is authoritative for 3D Text.
                span_angle_deg = angle_deg
                size_pt = effective_span_font_size_pt(span, span_angle_deg)
                font_size_fc = max(0.1, size_pt * scale)
                font_size_fc = _fit_font_size_to_span_bbox(
                    source_text, font_size_fc, span, scale, span_angle_deg
                )

                origin = _span_origin_pdf(span)
                if not origin:
                    fail_attempt(
                        attempt,
                        "source_origin_unavailable",
                        {"source_font": str(span.get("font", "") or "")},
                    )
                pos = _to_fc(origin, page_h, opts, scale)
                rot = Rotation(Vector(0, 0, 1), span_angle_deg)
                target_advance_fc = _source_span_advance_fc(span, line, scale)

                source_font = str(span.get("font", "") or "").strip()
                font_path = _resolve_shapestring_font_path(source_font, opts)
                if not font_path:
                    _record_shapestring_skip(opts, "exact_source_font_unavailable")
                    fail_attempt(
                        attempt,
                        "exact source font unavailable",
                        {"source_font": source_font, "item_specific_attempted": True},
                    )

                doc = _text_host_document(None, text_group)
                before_objects = {id(obj) for obj in _document_objects(doc)} if doc is not None else set()
                try:
                    ss = _make_shapestring_host(doc, source_text, font_path)
                except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    if doc is not None:
                        owned.extend(
                            obj for obj in _document_objects(doc)
                            if id(obj) not in before_objects and obj not in owned
                        )
                    _record_shapestring_skip(opts, "shapestring_failed")
                    fail_attempt(
                        attempt,
                        "shapestring creation failed",
                        {
                            "source_font": source_font,
                            "font_path": font_path,
                            "exception": "%s: %s" % (exc.__class__.__name__, exc),
                            "item_specific_attempted": True,
                        },
                    )
                owned.append(ss)
                try:
                    ss.Placement = Placement(pos, rot)
                    depth = max(font_size_fc * 0.12, 0.05)
                    span_color = _span_source_color(span)

                    def _configure_span_host(
                        host_obj, _sid=source_item_id, _color=span_color
                    ):
                        # P1 ordering: writes land before each host object's
                        # only recompute (see _create_verified_text3d_entity).
                        _annotate_text_host_object(host_obj, _sid, "3d_text")
                        _apply_text_color(host_obj, _color)

                    (
                        extrusion,
                        calibrated_support,
                        horizontal_scale,
                        verified_advance_fc,
                    ) = _create_verified_text3d_entity(
                        ss,
                        font_size_fc=font_size_fc,
                        depth=depth,
                        target_advance_fc=target_advance_fc,
                        baseline_angle_deg=span_angle_deg,
                        text_group=text_group,
                        configure_host=_configure_span_host,
                    )
                    owned.extend([calibrated_support, extrusion])
                except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                    if doc is not None:
                        owned.extend(
                            obj for obj in _document_objects(doc)
                            if id(obj) not in before_objects and obj not in owned
                        )
                    _record_shapestring_skip(opts, "extrusion_verification_failed")
                    fail_attempt(
                        attempt,
                        "3D extrusion verification failed",
                        {
                            "source_font": source_font,
                            "font_path": font_path,
                            "exception": "%s: %s" % (exc.__class__.__name__, exc),
                            "item_specific_attempted": True,
                        },
                    )

                attempt.update(
                    {
                        "outcome": "verified",
                        "reason": "requested 3D Text delivered",
                        "final_type": "3d_text",
                        "created_entity_ids": [_host_object_id(extrusion)],
                        "support_entity_ids": [
                            _host_object_id(ss),
                            _host_object_id(calibrated_support),
                        ],
                        "cleanup_complete": True,
                        "evidence": {
                            "entity_type": str(getattr(extrusion, "TypeId", "")),
                            "source_font": source_font,
                            "font_path": font_path,
                            "source_text_preserved": getattr(ss, "String", source_text) == source_text,
                            "rotation_deg": float(span_angle_deg),
                            "nominal_height": float(font_size_fc),
                            "source_advance": float(target_advance_fc),
                            "verified_advance": float(verified_advance_fc),
                            "horizontal_scale": float(horizontal_scale),
                            "extrusion_depth": float(depth),
                            "solid_count": len(getattr(extrusion.Shape, "Solids", []) or []),
                            "volume": float(getattr(extrusion.Shape, "Volume", 0.0) or 0.0),
                        },
                    }
                )
                attempts_for_call.append(attempt)
                stable_index = block_index * 1_000_000 + line_index * 10_000 + span_index
                delivered.append(
                    (span, source_item_id, extrusion, calibrated_support, stable_index)
                )

    if not delivered:
        attempt = {
            "source_item_id": "p%d:page" % page_num,
            "requested_type": "3d_text",
            "attempted_type": "3d_text",
            "created_entity_ids": [],
            "support_entity_ids": [],
        }
        fail_attempt(attempt, "no non-whitespace source text items", {"item_specific_attempted": True})

    opts.text_delivery_attempts.extend(attempts_for_call)
    _record_text_delivery(opts, "native_3d_text", len(delivered))
    try:
        from pdfcadcore.source_provenance import record_text_span_provenance

        for span, _source_item_id, extrusion, _support, stable_index in delivered:
            record_text_span_provenance(
                opts,
                page=page_num,
                span=span,
                text=str(span.get("text", "") or ""),
                created_entity_type="native_3d_text",
                parent_handle=_host_object_id(extrusion),
                import_mode=str(getattr(opts, "import_mode", "") or ""),
                text_mode="3d_text",
                span_index=stable_index,
            )
    except (ImportError, TypeError, ValueError):
        pass
    return len(delivered)


def _render_requested_svg_text(
    pdf_path: str,
    page_num: int,
    page_h: float,
    page_w: float,
    scale: float,
    fc_doc,
    parent_group,
    opts: ImportOptions,
) -> Tuple[dict, dict]:
    """Render Glyphs or Geometry and prove that the requested type survived."""
    requested = str(getattr(opts, "text_mode", "") or "").strip().lower()
    if requested not in {"glyphs", "geometry"}:
        raise ValueError("SVG text renderer requires glyphs or geometry mode")

    failure_evidence: Dict[str, Any] = {}
    failure_reason = "svg_text_render_failed"
    try:
        from PDFVectorImporter.src.PDFSvgTextRenderer import (
            TextRepresentationRenderError,
            render_text,
        )
    except (RuntimeError, ValueError, TypeError, OSError, ImportError, AttributeError) as exc:
        failure_reason = "svg_renderer_exception"
        failure_evidence = {"exception": "%s: %s" % (exc.__class__.__name__, exc)}
        result = None
    else:
        try:
            result = render_text(
                pdf_path,
                page_num,
                page_h,
                scale,
                page_w,
                fc_doc=fc_doc,
                parent_group=parent_group,
                flip_y=opts.flip_y,
                representation=requested,
            )
        except TextRepresentationRenderError as exc:
            failure_reason = str(getattr(exc, "reason", "") or failure_reason)
            failure_evidence = dict(getattr(exc, "evidence", {}) or {})
            result = None
        except (RuntimeError, ValueError, TypeError, OSError, ImportError, AttributeError) as exc:
            failure_reason = "svg_renderer_exception"
            failure_evidence = {"exception": "%s: %s" % (exc.__class__.__name__, exc)}
            result = None

    if result:
        entity_type = str(result.get("entity_type", "") or "").strip().lower()
        outcome = str(result.get("outcome", "") or "").strip().lower()
        created_ids = [
            str(value)
            for value in list(result.get("created_entity_ids") or [])
            if str(value or "")
        ]
        entity_count = int(result.get("entities", 0) or 0)
        delivery_count = (
            int(result.get("raw_edges", 0) or 0)
            if requested == "geometry"
            else int(result.get("glyphs", 0) or 0)
        )
        result_attempts = list(result.get("delivery_attempts") or [])
        attempts_match = bool(result_attempts) and all(
            str(item.get("requested_type", "") or "").strip().lower() == requested
            and str(item.get("attempted_type", "") or "").strip().lower() == requested
            and str(item.get("final_type", "") or "").strip().lower() == requested
            and str(item.get("outcome", "") or "").strip().lower() == "verified"
            for item in result_attempts
        )
        verified = (
            outcome == "verified"
            and entity_type == requested
            and entity_count > 0
            and delivery_count > 0
            and len(created_ids) == entity_count
            and len(set(created_ids)) == entity_count
            and attempts_match
        )
        if verified:
            opts.text_delivery_attempts.extend(result_attempts)
            bucket = (
                "raw_geometry_edges" if requested == "geometry"
                else "outline_curve_or_mesh"
            )
            _record_text_delivery(opts, bucket, delivery_count)
            return result, {
                "entity_type": requested,
                "count": delivery_count,
                "font_rendered": False,
                "examples": [],
            }
        failure_reason = "requested_representation_verification_failed"
        failure_evidence = {
            "renderer_outcome": outcome,
            "renderer_entity_type": entity_type,
            "entity_count": entity_count,
            "delivery_count": delivery_count,
            "created_entity_ids": created_ids,
            "attempts_match": attempts_match,
        }

    attempt = {
        "source_item_id": "p%d:page" % int(page_num),
        "requested_type": requested,
        "attempted_type": requested,
        "final_type": None,
        "outcome": "failed",
        "reason": failure_reason,
        "created_entity_ids": list(failure_evidence.get("created_entity_ids") or []),
        "support_entity_ids": [],
        "removed_entity_ids": list(failure_evidence.get("removed_entity_ids") or []),
        "cleanup_complete": bool(failure_evidence.get("cleanup_complete", True)),
        "evidence": failure_evidence,
    }
    opts.text_delivery_attempts.append(attempt)
    opts.text_delivered_counts.pop("outline_curve_or_mesh", None)
    opts.text_delivered_counts.pop("raw_geometry_edges", None)
    raise TextRepresentationFailure(
        "%s rendering failed: %s" % (requested, failure_reason),
        attempt,
    )


def _deliver_text_item_svg(
    item: Dict[str, Any],
    attempted_type: str,
    opts: ImportOptions,
    *,
    pdf_path: str,
    page_h: float,
    page_w: float,
    scale: float,
    fc_doc,
    parent_group,
    render_cache: Optional[Dict[str, Any]] = None,
    source_page_quad=None,
) -> Dict[str, Any]:
    """Deliver one canonical item as verified SVG Glyphs or raw Geometry."""
    try:
        bound_item = item if isinstance(item, dict) else {}
    except Exception:
        bound_item = {}
    source_item_id = str(bound_item.get("source_item_id") or "")
    requested_type = bound_item.get("requested_type")

    def raise_attempt(
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
        *,
        cleanup_complete: bool = True,
    ):
        failure_evidence = dict(evidence or {})
        attempt = {
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": attempted_type,
            "final_type": None,
            "outcome": "failed",
            "reason": str(reason),
            "created_entity_ids": list(
                failure_evidence.get("created_entity_ids") or []
            ),
            "support_entity_ids": [],
            "removed_entity_ids": list(
                failure_evidence.get("removed_entity_ids") or []
            ),
            "cleanup_complete": bool(cleanup_complete),
            "evidence": failure_evidence,
        }
        raise TextRepresentationFailure(
            "%s delivery failed for %s: %s"
            % (attempted_type, source_item_id or "item", reason),
            attempt,
        )

    try:
        page_number = bound_item.get("page_number")
        block_index = bound_item.get("block_index")
        line_index = bound_item.get("line_index")
        span_index = bound_item.get("span_index")
        pdf_sha256 = bound_item.get("pdf_sha256")
        bbox = _finite_source_tuple(bound_item.get("bbox"), 4, "item.bbox")
        source_text = bound_item.get("text")
        span = bound_item.get("span")
        span_bbox = _finite_source_tuple(
            span.get("bbox") if isinstance(span, dict) else None,
            4,
            "span.bbox",
        )
        expected_source_item_id = "p%d:b%d:l%d:s%d" % (
            page_number,
            block_index,
            line_index,
            span_index,
        )
        if (
            bound_item.get("importer_identity") != FREECAD_TEXT_IMPORTER_IDENTITY
            or type(page_number) is not int
            or page_number <= 0
            or any(
                type(index) is not int or index < 0
                for index in (block_index, line_index, span_index)
            )
            or source_item_id != expected_source_item_id
            or not isinstance(pdf_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None
            or not isinstance(source_text, str)
            or not source_text
            or source_text.isspace()
            or not isinstance(span, dict)
            or span.get("text") != source_text
            or requested_type not in TEXT_ITEM_FALLBACK_LADDERS
            or str(getattr(opts, "text_mode", "") or "").strip().lower()
            != requested_type
            or attempted_type not in {"glyphs", "geometry"}
            or attempted_type not in TEXT_ITEM_FALLBACK_LADDERS[requested_type]
            or not isinstance(bound_item.get("bbox"), tuple)
            or not isinstance(span.get("bbox"), tuple)
            or span_bbox != bbox
            or bbox[2] <= bbox[0]
            or bbox[3] <= bbox[1]
            or not isinstance(pdf_path, str)
            or not pdf_path.strip()
            or fc_doc is None
            or any(
                not math.isfinite(float(value)) or float(value) <= 0.0
                for value in (page_h, page_w, scale)
            )
        ):
            raise ValueError("canonical SVG text item delivery context is invalid")
    except Exception as exc:
        raise_attempt(
            "invalid_svg_text_source_item",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        baseline_object_ids = {
            id(host_obj)
            for host_obj in list(getattr(fc_doc, "Objects", []) or [])
        }
    except Exception as exc:
        raise_attempt(
            "svg_text_document_snapshot_failed",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    def fail_after_render(
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ):
        failure_evidence = dict(evidence or {})
        evidence_created = [
            value
            for value in list(failure_evidence.get("created_entity_ids") or [])
            if isinstance(value, str) and value
        ]
        evidence_removed = [
            value
            for value in list(failure_evidence.get("removed_entity_ids") or [])
            if isinstance(value, str) and value
        ]
        collection_error = ""
        owned_now: List[Any] = []
        try:
            current_objects = list(getattr(fc_doc, "Objects", []) or [])
            owned_now = [
                host_obj
                for host_obj in current_objects
                if id(host_obj) not in baseline_object_ids
            ]
        except Exception as exc:
            collection_error = "%s: %s" % (exc.__class__.__name__, exc)
        current_created = [_host_object_id(host_obj) for host_obj in owned_now]
        current_removed: List[str] = []
        helper_complete = not owned_now
        if owned_now:
            try:
                current_removed, helper_complete = _remove_owned_text_objects(
                    fc_doc, parent_group, owned_now
                )
            except Exception as exc:
                failure_evidence["cleanup_error"] = "%s: %s" % (
                    exc.__class__.__name__, exc
                )
                helper_complete = False
        created_ids = list(dict.fromkeys(evidence_created + current_created))
        removed_ids = list(dict.fromkeys(evidence_removed + current_removed))
        cleanup_complete = bool(
            not collection_error
            and helper_complete
            and failure_evidence.get("cleanup_complete", True) is True
            and all(created_ids)
            and set(created_ids) == set(removed_ids)
        ) if created_ids else bool(
            not collection_error
            and helper_complete
            and failure_evidence.get("cleanup_complete", True) is True
            and not removed_ids
        )
        failure_evidence["created_entity_ids"] = created_ids
        failure_evidence["removed_entity_ids"] = removed_ids
        failure_evidence["cleanup_complete"] = cleanup_complete
        if collection_error:
            failure_evidence["ownership_collection_error"] = collection_error
        raise_attempt(
            reason,
            failure_evidence,
            cleanup_complete=cleanup_complete,
        )

    def impossible_after_render(
        reason: str,
        evidence: Optional[Dict[str, Any]] = None,
    ):
        cleaned_attempt: Dict[str, Any] = {}
        try:
            fail_after_render(reason, evidence)
        except TextRepresentationFailure as cleaned_failure:
            cleaned_attempt = dict(cleaned_failure.attempt or {})
        if cleaned_attempt.get("cleanup_complete") is not True:
            raise TextRepresentationFailure(
                "SVG item impossibility cleanup was incomplete",
                cleaned_attempt,
            )
        created_ids = list(cleaned_attempt.get("created_entity_ids") or [])
        removed_ids = list(cleaned_attempt.get("removed_entity_ids") or [])
        proof_evidence = {
            "source_item_id": source_item_id,
            "source_bbox": bbox,
            "renderer_reason": reason,
            "renderer_evidence": dict(evidence or {}),
        }
        proof = {
            "item_specific_proven_impossible": True,
            "importer_identity": FREECAD_TEXT_IMPORTER_IDENTITY,
            "pdf_sha256": pdf_sha256,
            "page_number": page_number,
            "source_item_id": source_item_id,
            "requested_type": requested_type,
            "attempted_type": attempted_type,
            "reason_code": reason,
            "evidence": proof_evidence,
            "attempted_source_results": [
                {
                    "source": "svg_item_renderer",
                    "outcome": "proven_impossible",
                    "reason_code": reason,
                    "pdf_sha256": pdf_sha256,
                    "page_number": page_number,
                    "source_item_id": source_item_id,
                }
            ],
            "attempted_sources_complete": True,
            "created_entity_ids": created_ids,
            "removed_entity_ids": removed_ids,
            "cleanup_complete": True,
        }
        impossible_attempt = dict(cleaned_attempt)
        impossible_attempt.update(
            {
                "final_type": None,
                "outcome": "proven_impossible",
                "reason": reason,
                "reason_code": reason,
                "proof": proof,
            }
        )
        raise TextItemImpossible(
            "%s is proven impossible for %s" % (attempted_type, source_item_id),
            attempt=impossible_attempt,
            proof=proof,
        )

    try:
        from PDFVectorImporter.src.PDFSvgTextRenderer import (
            TextRepresentationRenderError,
            render_text,
        )
    except Exception as exc:
        fail_after_render(
            "svg_renderer_exception",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        result = render_text(
            pdf_path,
            page_number,
            float(page_h),
            float(scale),
            float(page_w),
            fc_doc=fc_doc,
            parent_group=parent_group,
            flip_y=bool(getattr(opts, "flip_y", True)),
            representation=attempted_type,
            source_item=bound_item,
            requested_representation=requested_type,
            page_rotation_matrix=_page_matrix_values(opts),
            render_cache=render_cache,
            defer_recompute=True,
        )
    except TextRepresentationRenderError as exc:
        renderer_reason = str(
            getattr(exc, "reason", "") or "svg_text_render_failed"
        )
        renderer_evidence = dict(getattr(exc, "evidence", {}) or {})
        if renderer_reason in CLOSED_SVG_ITEM_IMPOSSIBILITY_REASONS:
            impossible_after_render(renderer_reason, renderer_evidence)
        fail_after_render(renderer_reason, renderer_evidence)
    except Exception as exc:
        fail_after_render(
            "svg_renderer_exception",
            {"exception": "%s: %s" % (exc.__class__.__name__, exc)},
        )

    try:
        created_ids = result.get("created_entity_ids")
        attempts = result.get("delivery_attempts")
        attempt = attempts[0]
        entity_count = result.get("entities")
        delivery_count = (
            result.get("raw_edges")
            if attempted_type == "geometry"
            else result.get("glyphs")
        )
        item_filter_evidence = result.get("item_filter")
        attempt_evidence = attempt.get("evidence")
        child_ids = attempt_evidence.get("child_source_item_ids")
        matched_indices = (
            item_filter_evidence.get("matched_placement_indices")
            if isinstance(item_filter_evidence, dict)
            else None
        )
        glyph_ids = (
            attempt_evidence.get("glyph_source_item_ids")
            if attempted_type == "glyphs"
            else None
        )
        expected_glyph_ids = (
            ["%s:g%d" % (source_item_id, index) for index in matched_indices]
            if isinstance(matched_indices, list)
            and all(type(index) is int and index >= 0 for index in matched_indices)
            else None
        )
        child_id_pattern = re.compile(
            re.escape(source_item_id)
            + (r":geometry" if attempted_type == "geometry" else r":glyphs")
        )
        if (
            not isinstance(result, dict)
            or result.get("outcome") != "verified"
            or result.get("entity_type") != attempted_type
            or result.get("source_item_id") != source_item_id
            or type(entity_count) is not int
            or entity_count <= 0
            or type(delivery_count) is not int
            or delivery_count <= 0
            or not isinstance(created_ids, list)
            or len(created_ids) != entity_count
            or any(not isinstance(value, str) or not value for value in created_ids)
            or len(set(created_ids)) != entity_count
            or not isinstance(attempts, list)
            or len(attempts) != 1
            or not isinstance(attempt, dict)
            or attempt.get("source_item_id") != source_item_id
            or attempt.get("requested_type") != requested_type
            or attempt.get("attempted_type") != attempted_type
            or attempt.get("final_type") != attempted_type
            or attempt.get("outcome") != "verified"
            or attempt.get("created_entity_ids") != created_ids
            or type(attempt.get("delivery_count")) is not int
            or attempt.get("delivery_count") != delivery_count
            or attempt.get("support_entity_ids") != []
            or attempt.get("removed_entity_ids") != []
            or attempt.get("cleanup_complete") is not True
            or not isinstance(item_filter_evidence, dict)
            or not item_filter_evidence.get("matched_placement_indices")
            or not isinstance(attempt_evidence, dict)
            or attempt_evidence.get("source_item_bbox") != bbox
            or attempt_evidence.get("matched_placement_indices")
            != item_filter_evidence.get("matched_placement_indices")
            or not isinstance(child_ids, list)
            or len(child_ids) != entity_count
            or any(
                not isinstance(child_id, str)
                or child_id_pattern.fullmatch(child_id) is None
                for child_id in child_ids
            )
            or len(set(child_ids)) != entity_count
            or (
                attempted_type == "glyphs"
                and (
                    entity_count != 1
                    or child_ids != [source_item_id + ":glyphs"]
                    or not isinstance(glyph_ids, list)
                    or glyph_ids != expected_glyph_ids
                    or len(glyph_ids) != delivery_count
                    or len(set(glyph_ids)) != delivery_count
                    or attempt_evidence.get("glyph_count") != delivery_count
                    or attempt_evidence.get("glyph_grouping")
                    != "source_item_compound_v1"
                )
            )
        ):
            raise ValueError("item-filtered SVG result contract is invalid")

        current_objects = list(getattr(fc_doc, "Objects", []) or [])
        delivered_objects = [
            host_obj
            for host_obj in current_objects
            if id(host_obj) not in baseline_object_ids
        ]
        delivered_ids = [_host_object_id(host_obj) for host_obj in delivered_objects]
        live_child_ids = [
            getattr(host_obj, "PDFSourceItemId", None)
            for host_obj in delivered_objects
        ]
        glyph_host_metadata_valid = True
        if attempted_type == "glyphs":
            glyph_host_metadata_valid = False
            if len(delivered_objects) == 1:
                glyph_host = delivered_objects[0]
                try:
                    glyph_host_metadata_valid = (
                        int(glyph_host.PDFGlyphCount) == delivery_count
                        and list(glyph_host.PDFGlyphSourceItemIds or []) == glyph_ids
                        and str(glyph_host.PDFGlyphGrouping or "")
                        == "source_item_compound_v1"
                    )
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    glyph_host_metadata_valid = False
        if (
            len(delivered_objects) != entity_count
            or set(delivered_ids) != set(created_ids)
            or len(live_child_ids) != entity_count
            or len(set(live_child_ids)) != entity_count
            or set(live_child_ids) != set(child_ids)
            or not glyph_host_metadata_valid
            or any(
                str(getattr(host_obj, "TypeId", "") or "") != "Part::Feature"
                or getattr(host_obj, "PDFParentSourceItemId", None) != source_item_id
                or getattr(host_obj, "PDFRepresentation", None) != attempted_type
                for host_obj in delivered_objects
            )
        ):
            raise ValueError("item-filtered SVG host entities are invalid")
        for host_obj in delivered_objects:
            _persist_text_style_metadata(
                host_obj, font_name=str(span.get("font") or ""),
                font_size=float(span.get("size") or 0.) * float(scale),
                source_color=_span_source_color(span),
            )
            view = getattr(host_obj, "ViewObject", None)
            if view is not None:
                _apply_text_color(host_obj, _span_source_color(span))
                # Raw outline modes retain every editable source edge. A thin
                # initial viewport stroke avoids closing small glyph counters.
                view.LineWidth = 1.0
                if attempted_type == "glyphs" and getattr(host_obj, "PDFGlyphFillJSON", ""):
                    try:
                        from .PDFStyleRestore import has_source_glyph_fill
                    except ImportError:
                        from PDFStyleRestore import has_source_glyph_fill
                    if has_source_glyph_fill(host_obj):
                        _apply_text3d_display_style(host_obj)
        if source_page_quad is not None:
            from PDFPageTextClip import clip_native_text_shape
            page_clips = []
            for host_obj in delivered_objects:
                proof = clip_native_text_shape(
                    host_obj, source_page_quad, part=Part, vector=Vector)
                if proof is not None:
                    page_clips.append({"entity_id": _host_object_id(host_obj), **proof})
            if page_clips:
                attempt["evidence"]["source_page_clips"] = page_clips
    except Exception as exc:
        result_summary = {
            "exception": "%s: %s" % (exc.__class__.__name__, exc),
            "created_entity_ids": (
                list(result.get("created_entity_ids") or [])
                if isinstance(result, dict)
                else []
            ),
        }
        fail_after_render(
            "requested_representation_verification_failed",
            result_summary,
        )

    # A later failed native item rolls back every object created since its
    # baseline. A verified glyph or geometry object belongs to this completed
    # item and must already be in that baseline when the next item starts.
    for host_obj in delivered_objects:
        _remember_native_text_object(opts, host_obj)
    return copy.deepcopy(attempt)


def _bind_native_source_layout(item, delivered, raw_dict, *, opts, scale, doc, group,
                               source_page_quad=None):
    """Complete native delivery or roll back every object owned by the attempt."""
    created_ids = list(delivered["created_entity_ids"])
    owned = [obj for name in created_ids if (obj := doc.getObject(name)) is not None]
    try:
        try:
            from .PDFTextLayout import bind_source_page_clip, build_source_affine_layout, persist_source_layout
        except ImportError:
            from PDFTextLayout import bind_source_page_clip, build_source_affine_layout, persist_source_layout
        evidence = delivered["evidence"]
        layout = build_source_affine_layout(item, raw_dict,
            scale=scale, font_size=evidence["font_size"], font_name=evidence["font_name"],
            host_rotation_deg=evidence["rotation_deg"], flip_y=opts.flip_y,
            page_matrix=_page_matrix_values(opts))
        if len(owned) != len(created_ids):
            raise RuntimeError("Native source-layout object disappeared")
        installed = [persist_source_layout(host, bind_source_page_clip(layout, host, source_page_quad)
                     if source_page_quad is not None else layout) for host in owned]
        for host, proof in zip(owned, installed, strict=True):
            if getattr(host, "ViewObject", None) is not None and not proof.get("native_nodes_installed"):
                raise RuntimeError("Native source-layout display was not installed")
        evidence["source_character_layout"] = installed
        return delivered
    except Exception as exc:
        removed_ids, cleanup_complete = _remove_owned_text_objects(doc, group, owned)
        # Name the character the layout could not place. Without it a degraded
        # item says only "source character advance is degenerate".
        failure_evidence = {"exception": "%s: %s" % (type(exc).__name__, exc)}
        character_index = getattr(exc, "source_character_index", None)
        if type(character_index) is int:
            failure_evidence["source_character_index"] = character_index
            failure_evidence["source_character_codepoint"] = str(
                getattr(exc, "source_character_codepoint", "") or ""
            )
        font_name = (delivered.get("evidence") or {}).get("font_name")
        if font_name:
            failure_evidence["font_name"] = str(font_name)
        attempt = dict(delivered, outcome="failed", final_type=None,
            reason="native_source_layout_failed", created_entity_ids=created_ids,
            removed_entity_ids=removed_ids, cleanup_complete=bool(cleanup_complete and
                all(doc.getObject(name) is None for name in created_ids)),
            evidence=failure_evidence)
        raise TextRepresentationFailure("Native source character layout failed", attempt) from exc


def _render_canonical_text_items(
    *,
    pdf_doc,
    page,
    pdf_path: str,
    page_num: int,
    page_h: float,
    page_w: float,
    scale: float,
    fc_doc,
    parent_group,
    opts: ImportOptions,
    pdf_sha256: str,
    raw_tdict: Optional[dict] = None,
    markup_parent=None,
) -> Dict[str, Any]:
    """Deliver raw PDF spans through the finite item representation contract.

    Items a PDF markup painted are delivered into ``markup_parent()`` instead
    of ``parent_group`` when it is given; nothing else about them changes.
    """
    requested = _normalize_requested_text_type(str(opts.text_mode or ""))
    source_page_quad = None
    if fitz is not None and isinstance(page, fitz.Page):
        source_page_rect = page.rect * page.derotation_matrix
        source_page_quad = []
        for point in (source_page_rect.tl, source_page_rect.tr,
                      source_page_rect.br, source_page_rect.bl):
            model_point = _to_fc((point.x, point.y), page_h, opts, scale)
            source_page_quad.append((float(model_point.x), float(model_point.y)))
    source_dict = raw_tdict if raw_tdict is not None else _page_text_dict(page, opts)
    items = list(
        _iter_text_source_items(source_dict, int(page_num), pdf_sha256, requested)
    )
    markup_spans = _markup_text_spans(page, opts)
    markup_item_ids = {
        item["source_item_id"] for item in items
        if markup_spans and (item.get("block_index"), item.get("line_index"),
                             item.get("span_index")) in markup_spans
    }
    # Read by the deliverers below when they run, so each item lands in its group.
    delivery_group = parent_group
    _cache_canonical_text_metadata(
        opts,
        items,
        page_num=int(page_num),
        page_w=float(page_w),
        page_h=float(page_h),
    )
    # The source roster this import is answerable for. build_import_contract_ready
    # needs it to judge text_representation_delivery, so it is stated whether or
    # not anything degrades.
    run_report_extra = getattr(opts, "_report_extra", None)
    if not isinstance(run_report_extra, dict):
        run_report_extra = opts._report_extra = {}
    run_report_extra["text_source_spans"] = int(
        run_report_extra.get("text_source_spans", 0) or 0
    ) + len(items)

    from PDFUnpaintedText import original_unpainted_text_records
    unpainted = original_unpainted_text_records(page, items)
    control_omissions = {}
    if any(item["text"] and all(ord(char) < 32 for char in item["text"]) for item in items):
        from PDFEmbeddedFonts import original_control_omission_records
        if _pdf_file_sha256(pdf_path) != pdf_sha256:
            raise ValueError("original PDF changed before control-ink verification")
        control_omissions = original_control_omission_records(page, items)
        for source_id in control_omissions:
            unpainted.pop(source_id, None)
    proof_groups = {"source_zero_ink_controls": control_omissions, "source_unpainted_text": unpainted}
    omitted_ids = control_omissions.keys() | unpainted.keys()
    visible_items = [item for item in items if item["source_item_id"] not in omitted_ids]
    if omitted_ids and _pdf_file_sha256(pdf_path) != pdf_sha256:
        raise ValueError("original PDF changed during text-paint verification")
    persisted = {}
    for key, property_name in _UNPAINTED_TEXT_PROPERTIES:
        if not proof_groups[key]:
            continue
        encoded = json.dumps(list(proof_groups[key].values()), sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
        if property_name not in parent_group.PropertiesList:
            parent_group.addProperty("App::PropertyString", property_name, "PDF Source")
        setattr(parent_group, property_name, encoded)
        if getattr(parent_group, property_name) != encoded:
            raise ValueError("host did not preserve original text-paint proof")
        run_report_extra.setdefault(key, []).extend(json.loads(encoded))
        persisted[key] = (property_name, encoded)

    font_stage_complete = False
    bound_page_fonts = None
    svg_render_cache: Dict[str, Any] = {
        "source_snapshot_cache": getattr(
            opts, "_svg_source_snapshot_cache", {}
        ),
        "source_item_manifest": [
            {
                "source_order": source_order,
                "source_item_id": item["source_item_id"],
                "page_number": item["page_number"],
                "pdf_sha256": item["pdf_sha256"],
                "bbox": item["bbox"],
                "text": item["text"],
            }
            for source_order, item in enumerate(visible_items)
        ]
    }

    source_character_dict = None
    source_3d_character_dict = None
    page_setup_errors: Dict[str, BaseException] = {}

    def page_text_setup(stage, item, attempted, run):
        """Run one page-scoped setup step, charged to this item, not the sheet.

        A failure here is remembered so a locked font cache or an unreadable
        source font is probed once per page instead of once per span, and every
        later item gets the same exact verdict without re-running it.
        """
        remembered = page_setup_errors.get(stage)
        if remembered is None:
            try:
                return run()
            except (ImportCancelled, KeyboardInterrupt):
                raise
            except Exception as setup_error:
                page_setup_errors[stage] = remembered = setup_error
        raise _page_text_setup_failure(
            item, requested, attempted, stage, remembered
        ) from remembered

    def read_page_character_geometry():
        try:
            from .PDFText3DLayout import read_source_character_geometry
        except ImportError:
            from PDFText3DLayout import read_source_character_geometry
        return read_source_character_geometry(page)

    def deliver_3d(item, attempted, state):
        nonlocal font_stage_complete, source_character_dict, source_3d_character_dict, bound_page_fonts
        if source_3d_character_dict is None and fitz is not None and isinstance(page, fitz.Page):
            source_3d_character_dict = page_text_setup(
                "source_character_geometry",
                item,
                attempted,
                read_page_character_geometry,
            )
            if source_character_dict is None:
                source_character_dict = source_3d_character_dict
        if not font_stage_complete:
            page_text_setup(
                "page_shapestring_fonts",
                item,
                attempted,
                lambda: _stage_page_shapestring_fonts(
                    pdf_doc,
                    page,
                    opts,
                    pdf_sha256=pdf_sha256,
                    page_number=int(page_num),
                ),
            )
            font_stage_complete = True
        if bound_page_fonts is None and fitz is not None and isinstance(page, fitz.Page):
            from PDFEmbeddedFonts import stage_bound_page_fonts
            bound_page_fonts = page_text_setup(
                "original_character_font_programs", item, attempted,
                lambda: stage_bound_page_fonts(page, visible_items, _shapestring_font_cache_dir()),
            )
        source_arguments = ({"raw_source_dict": source_3d_character_dict}
                            if source_3d_character_dict is not None else {})
        return _deliver_text_item_3d(
            item,
            attempted,
            state,
            text_group=delivery_group,
            page_h=page_h,
            scale=scale,
            **source_arguments,
            source_page_quad=source_page_quad,
            source_font_binding=(bound_page_fonts[item["source_item_id"]]
                                 if bound_page_fonts is not None else None),
        )

    def deliver_native(item, attempted, state):
        nonlocal source_character_dict, source_3d_character_dict
        if source_character_dict is None:
            source_character_dict = page_text_setup(
                "source_character_geometry",
                item,
                attempted,
                read_page_character_geometry,
            )
            source_3d_character_dict = source_character_dict
        delivered = _deliver_text_item_native(item, attempted, state,
            text_group=delivery_group, page_h=page_h, scale=scale)
        return _bind_native_source_layout(item, delivered, source_character_dict,
            opts=opts, scale=scale, doc=fc_doc, group=delivery_group,
            source_page_quad=source_page_quad)

    deliverers = {
        "text": deliver_native,
        "labels": deliver_native,
        "3d_text": deliver_3d,
        "glyphs": lambda item, attempted, state: _deliver_text_item_svg(
            item,
            attempted,
            state,
            pdf_path=pdf_path,
            page_h=page_h,
            page_w=page_w,
            scale=scale,
            fc_doc=fc_doc,
            parent_group=delivery_group,
            render_cache=svg_render_cache,
            source_page_quad=source_page_quad,
        ),
        "geometry": lambda item, attempted, state: _deliver_text_item_svg(
            item,
            attempted,
            state,
            pdf_path=pdf_path,
            page_h=page_h,
            page_w=page_w,
            scale=scale,
            fc_doc=fc_doc,
            parent_group=delivery_group,
            render_cache=svg_render_cache,
            source_page_quad=source_page_quad,
        ),
        "raster": lambda item, attempted, state: _deliver_text_item_raster(
            item,
            attempted,
            state,
            page=page,
            page_h=page_h,
            scale=scale,
            fc_doc=fc_doc,
            parent_group=delivery_group,
        ),
    }

    _prepare_native_text_object_index(opts, fc_doc, refresh=True)
    results: List[Dict[str, Any]] = []
    delivered_source_ids: List[str] = []
    final_types: List[str] = []
    delivered_entity_count = 0
    created_host_entity_count = 0
    bucket_by_type = {
        "text": "native_text",
        "labels": "native_label",
        "3d_text": "native_3d_text",
        "glyphs": "outline_curve_or_mesh",
        "geometry": "raw_geometry_edges",
        "raster": "raster_text_patch",
    }
    text_characters_done = 0
    profile = getattr(opts, "_active_page_profile", {}) or {}
    drawing_units = int(profile.get("drawing_operations", 0) or 0)
    total_units = int(profile.get("total_units", 0) or 0)
    # 3D Text builds solid letters and can take most of a second per item, so
    # its progress (and the Cancel check) also ticks every quarter second
    # instead of only every 25 items.
    progress_label = "Building 3D text" if requested == "3d_text" else "Importing text"
    timed_progress = requested == "3d_text"
    last_progress_at = time.monotonic()
    for item_index, item in enumerate(items):
        if item["source_item_id"] in omitted_ids:
            # Preserve the complete roster without claiming a native object or
            # a different text mode for a positively proven invisible control.
            delivered_source_ids.append(item["source_item_id"])
            text_characters_done += len(item["text"])
            continue
        if getattr(opts, "progress_callback", None) and (
            item_index % 25 == 0
            or (timed_progress and time.monotonic() - last_progress_at >= 0.25)
        ):
            last_progress_at = time.monotonic()
            _emit_progress(
                opts,
                page_number=int(page_num),
                stage="text",
                label=f"{progress_label} {item_index}/{len(items)}",
                page_percent=86 + int(8 * item_index / max(len(items), 1)),
                completed_units=min(
                    total_units,
                    drawing_units + text_characters_done,
                ),
                total_units=total_units,
            )
        delivery_group = (markup_parent()
                          if markup_parent is not None
                          and item["source_item_id"] in markup_item_ids
                          else parent_group)
        result = _run_text_item_fallback_ladder(item, requested, deliverers, opts)
        source_item_id = str(result["source_item_id"])
        if result.get("outcome") == "degraded" or result.get(
            "representation_degraded"
        ):
            # Loud, never silent: the item stays in the page's source roster,
            # is listed with every rung's own verdict, adds one warning, and
            # keeps import_contract_ready false for this sheet. The ladder has
            # already refreshed the native-object index for any rung that
            # actually rolled a host object back.
            degraded_entry = _degraded_text_item_report_entry(item, result, opts)
            _record_degraded_text_item(opts, degraded_entry)
            warning_line = _degraded_text_item_warning_line(degraded_entry, opts)
            if warning_line:
                _warn(warning_line)
            if result.get("outcome") == "degraded":
                # Nothing was drawn: no entities, not counted as delivered.
                delivered_source_ids.append(source_item_id)
                text_characters_done += len(str(item.get("text") or ""))
                continue
        results.append(result)
        final_type = str(result["final_type"])
        delivery_ids = result.get(
            "delivery_entity_ids", result.get("created_entity_ids")
        )
        reported_delivery_count = result.get("delivery_count")
        created_count = (
            int(reported_delivery_count)
            if type(reported_delivery_count) is int and reported_delivery_count > 0
            else len(list(delivery_ids or []))
        )
        delivered_source_ids.append(source_item_id)
        final_types.append(final_type)
        delivered_entity_count += created_count
        created_host_entity_count += len(
            list(result.get("created_entity_ids") or [])
        )
        _record_text_delivery(opts, bucket_by_type[final_type], created_count)
        text_characters_done += len(str(item.get("text") or ""))

    if items and getattr(opts, "progress_callback", None):
        _emit_progress(
            opts,
            page_number=int(page_num),
            stage="text",
            label=f"{progress_label} {len(items)}/{len(items)}",
            page_percent=94,
            completed_units=min(
                total_units,
                drawing_units + text_characters_done,
            ),
            total_units=total_units,
        )

    if persisted and _pdf_file_sha256(pdf_path) != pdf_sha256:
        raise ValueError("original PDF changed during text delivery")
    for key, (property_name, encoded) in persisted.items():
        if getattr(parent_group, property_name) != encoded:
            raise ValueError("original text-paint evidence changed during text delivery")
        # Keep a separate immutable-by-report copy only after native metadata
        # and the original PDF have both survived the complete page delivery.
        verified = getattr(opts, "_verified_" + key, {})
        verified.update({record["source_item_id"]: record for record in json.loads(encoded)})
        setattr(opts, "_verified_" + key, verified)
    unique_final_types = sorted(set(final_types))
    return {
        # "mixed" means two or more representations were delivered. A page on
        # which nothing was drawn delivered none, and says so.
        "entity_type": (
            "none"
            if not unique_final_types
            else unique_final_types[0]
            if len(unique_final_types) == 1
            else "mixed"
        ),
        "count": delivered_entity_count,
        "host_entity_count": created_host_entity_count,
        # The full source roster, degraded items included: dropping them here
        # is what would make the loss invisible.
        "source_item_count": len(delivered_source_ids),
        "source_item_ids": delivered_source_ids,
        # Of those, the items a PDF markup painted.
        "markup_source_item_count": len(markup_item_ids),
        "font_rendered": any(value in {"text", "labels", "3d_text"} for value in final_types),
        "examples": [],
        "attempts": results,
    }


def _is_near_horizontal(dx: float, dy: float) -> bool:
    return abs(dx) > 0.95 and abs(dy) < 0.10


def _preprocess_text_blocks(tdict: dict) -> dict:
    """Split PyMuPDF lines conservatively when span coordinates prove the text
    is not a single clean run. This helps when PyMuPDF merges neighboring runs
    that are on almost the same line but should remain separate."""
    for block in tdict.get("blocks", []):
        if block.get("type") != 0:
            continue
        fixed_lines = []
        for line in block.get("lines", []):
            spans = line.get("spans", []) or []
            if not spans:
                continue
            line_dir = line.get("dir", (1.0, 0.0))
            try:
                dx, dy = float(line_dir[0]), float(line_dir[1])
            except (TypeError, ValueError, IndexError):
                dx, dy = 1.0, 0.0
            is_horizontal = _is_near_horizontal(dx, dy)
            current_spans = [spans[0]]
            current_bbox = list(spans[0].get("bbox", (0, 0, 0, 0)))
            prev_bbox = current_bbox[:]
            for span in spans[1:]:
                bbox = list(span.get("bbox", (0, 0, 0, 0)))
                should_split = False
                if is_horizontal:
                    gap_x = float(bbox[0]) - float(prev_bbox[2])
                    gap_y = abs(float(bbox[1]) - float(prev_bbox[1]))
                    # Conservative: split on strong wrap-back / large gaps / clear stacked shift.
                    if gap_x < -1.0 or gap_x > 28.0 or gap_y > 4.0:
                        should_split = True
                else:
                    gap_x = abs(float(bbox[0]) - float(prev_bbox[0]))
                    gap_y = float(bbox[1]) - float(prev_bbox[3])
                    if gap_y > 28.0 or gap_x > 4.0:
                        should_split = True
                if should_split:
                    fixed_lines.append({"spans": current_spans, "bbox": tuple(current_bbox), "dir": line_dir})
                    current_spans = [span]
                    current_bbox = bbox[:]
                else:
                    current_spans.append(span)
                    current_bbox[0] = min(current_bbox[0], bbox[0])
                    current_bbox[1] = min(current_bbox[1], bbox[1])
                    current_bbox[2] = max(current_bbox[2], bbox[2])
                    current_bbox[3] = max(current_bbox[3], bbox[3])
                prev_bbox = bbox[:]
            if current_spans:
                fixed_lines.append({"spans": current_spans, "bbox": tuple(current_bbox), "dir": line_dir})
        block["lines"] = fixed_lines
    return tdict




# ──────────────────────────────────────────────────────────────────────
# Raster page import (scanned PDF fallback)
# ──────────────────────────────────────────────────────────────────────
def _full_page_raster_anchor(w_units: float, h_units: float) -> Tuple[float, float, float]:
    """Placement base of the full-page raster underlay.

    ``Image::ImagePlane`` is drawn centred on its Placement while the page's
    vectors and text occupy ``(0..w_units, 0..h_units)``: the underlay belongs
    at the page centre, 0.1 unit behind the vectors.
    """
    return (float(w_units) / 2.0, float(h_units) / 2.0, -0.1)


def _import_page_as_raster(pdf_doc, page, page_num: int, page_h: float,
                           opts: ImportOptions, scale: float,
                           parent, fc_doc, suppress_text: bool = False):
    """Render, persist, place, and reread one verified full-page ImagePlane.

    ``suppress_text`` renders the underlay from a text-redacted copy of the page. Set it
    whenever the requested text is *also* delivered natively on top of this underlay:
    without it the page's glyphs appear twice, once rasterized and once as native
    entities.
    """
    del page_h
    dpi = opts.raster_dpi or 200

    # Adaptive DPI: scale with page physical size so the image is always
    # readable without wasting memory on large sheets.
    #   A4 / Letter   (≤ 700 cm²)  → 200 DPI (default)
    #   A3 / Tabloid  (700–2000 cm²) → 300 DPI (maps need more detail)
    #   A2 and larger (> 2000 cm²) → 150 DPI (save memory, still readable)
    if not opts.raster_dpi_user_set:   # only adjust when user hasn't explicitly set a value
        w_cm = page.rect.width  * MM_PER_PT / 10.0
        h_cm = page.rect.height * MM_PER_PT / 10.0
        area_cm2 = w_cm * h_cm
        if area_cm2 > 2000:
            dpi = 150
        elif area_cm2 > 700:
            dpi = 300

    dpi, pixel_budget, was_capped = _cap_raster_dpi(page, dpi)
    if was_capped:
        _warn(
            f"Page {page_num}: raster DPI capped to {dpi} "
            f"({pixel_budget:,} pixel budget)"
        )

    pix = None
    last_error = None
    retry_dpis = []
    for candidate in (dpi, max(96, dpi // 2), 96):
        if candidate not in retry_dpis:
            retry_dpis.append(candidate)

    # Render source: the page itself, or a text-redacted copy when the text is being
    # delivered natively on top of this underlay.
    render_doc = None
    render_page = page
    text_suppressed = False
    if suppress_text:
        try:
            render_doc, render_page = _text_free_page_copy(pdf_doc, page)
            text_suppressed = True
        except Exception as exc:  # noqa: BLE001 - never fail the import for this
            render_doc, render_page = None, page
            _warn(
                f"Page {page_num}: could not suppress text in the raster underlay "
                f"({exc}); the underlay will duplicate the natively delivered text"
            )
    try:
        for candidate in retry_dpis:
            try:
                zoom = candidate / 72.0
                mat = fitz.Matrix(zoom, zoom)
                pix = render_page.get_pixmap(matrix=mat)
                dpi = candidate
                break
            except (RuntimeError, MemoryError, ValueError, OverflowError) as e:
                last_error = e
                _warn(
                    f"Page {page_num}: raster render failed at {candidate} DPI: {e}"
                )
    finally:
        if render_doc is not None:
            try:
                render_doc.close()
            except Exception:
                pass
    if pix is None:
        raise RuntimeError(
            "Raster render failed after retries: %s" % (last_error or "unknown error")
        )

    digest = str(getattr(opts, "_pdf_sha256", "") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        digest = hashlib.sha256(
            ("page=%d|dpi=%d|w=%.9g|h=%.9g" % (
                page_num, dpi, float(page.rect.width), float(page.rect.height)
            )).encode("utf-8")
        ).hexdigest()
    asset_dir = _raster_asset_dir()
    asset_dir.mkdir(parents=True, exist_ok=True)
    img_path = asset_dir / ("page_%s_p%d_%ddpi.png" % (digest, page_num, dpi))
    try:
        raster_sha256 = _save_pixmap_atomic(pix, img_path)
    except (RuntimeError, OSError, ValueError, TypeError) as exc:
        raise RuntimeError("Raster asset could not be persisted: %s" % exc) from exc
    if not img_path.is_file() or img_path.stat().st_size <= 0:
        raise RuntimeError("Raster asset was not persisted")

    # Match the vector/text transform exactly: PDF page units multiplied by the
    # effective import scale (MM_PER_PT when scale_to_mm is enabled, plus any
    # user scale). Hybrid imports must not place the raster at an unscaled size.
    w_units = page.rect.width * scale
    h_units = page.rect.height * scale

    baseline_ids = {id(host_obj) for host_obj in _document_objects(fc_doc)}
    ip = None
    try:
        ip = fc_doc.addObject("Image::ImagePlane", f"Page_{page_num}_raster")
        if ip is None or id(ip) in baseline_ids:
            raise RuntimeError("ImagePlane factory returned no new host object")
        ip.ImageFile = str(img_path)
        ip.XSize = w_units
        ip.YSize = h_units
        # Image::ImagePlane renders CENTERED on its Placement (see the per-image
        # patch placement below); the vector/text content spans (0..W, 0..H), so
        # the full-page underlay must be anchored at the page centre -- at the
        # origin it sat half a page down-left of the vectors it underlays
        # (visual oracle, garden-map sheet, 2026-08-16).
        anchor_xyz = _full_page_raster_anchor(w_units, h_units)
        ip.Placement = Placement(_v(*anchor_xyz), Rotation())  # slightly behind vectors
        add_property = getattr(ip, "addProperty", None)
        if not callable(add_property):
            raise RuntimeError("ImagePlane cannot embed its raster asset")
        if "PDFRasterFile" not in set(getattr(ip, "PropertiesList", []) or []):
            add_property("App::PropertyFileIncluded", "PDFRasterFile", "PDF Import")
        ip.PDFRasterFile = str(img_path)
        if "PDFSourceSHA256" not in set(getattr(ip, "PropertiesList", []) or []):
            add_property("App::PropertyString", "PDFSourceSHA256", "PDF Import")
        ip.PDFSourceSHA256 = digest
        if "PDFRasterSHA256" not in set(getattr(ip, "PropertiesList", []) or []):
            add_property("App::PropertyString", "PDFRasterSHA256", "PDF Import")
        ip.PDFRasterSHA256 = raster_sha256
        _annotate_text_host_object(ip, "p%d:page" % int(page_num), "raster")
        parent.addObject(ip)
        _recompute_page_if_needed(fc_doc, opts)
        entity_id = _host_object_id(ip)
        live = fc_doc.getObject(entity_id)
        anchor = _host_anchor_xyz(ip)
        raster_file_evidence = _raster_file_evidence(ip, img_path)
        if (
            not entity_id
            or live is not ip
            or str(getattr(ip, "TypeId", "")) != "Image::ImagePlane"
            or str(getattr(ip, "PDFSourceSHA256", "")) != digest
            or str(getattr(ip, "PDFRasterSHA256", ""))
            != raster_file_evidence["source_asset_sha256"]
            or not math.isclose(float(ip.XSize), float(w_units), abs_tol=1e-7)
            or not math.isclose(float(ip.YSize), float(h_units), abs_tol=1e-7)
            or anchor is None
            or any(
                abs(anchor[index] - expected) > 1e-7
                for index, expected in enumerate(anchor_xyz)
            )
            or getattr(ip, "PDFSourceItemId", None) != "p%d:page" % int(page_num)
            or getattr(ip, "PDFRepresentation", None) != "raster"
        ):
            raise RuntimeError("full-page raster host evidence could not be verified")
    except Exception as exc:
        if ip is not None:
            try:
                _remove_owned_text_objects(fc_doc, parent, [ip])
            except Exception:
                pass
        raise RuntimeError("Raster placement failed: %s" % exc) from exc

    _msg(
        f"Placed page {page_num} as {dpi} DPI raster "
        f"({w_units:.0f} x {h_units:.0f} model units)"
    )
    return {
        "outcome": "verified",
        "entity_type": "raster",
        "created_entity_ids": [entity_id],
        "evidence": {
            "host_entity_type": "Image::ImagePlane",
            "raster_file": str(img_path),
            "raster_file_included": True,
            "pdf_sha256": digest,
            # Whether this underlay was rendered from a text-redacted page copy. When the
            # text is delivered natively on top, a False here means the page's glyphs are
            # drawn twice.
            "text_suppressed": bool(text_suppressed),
            "text_suppression_requested": bool(suppress_text),
            "dpi": int(dpi),
            "pixel_width": int(getattr(pix, "width", 0) or 0),
            "pixel_height": int(getattr(pix, "height", 0) or 0),
            "x_size": float(w_units),
            "y_size": float(h_units),
            **raster_file_evidence,
        },
    }


def _raster_pixel_budget() -> int:
    raw = os.environ.get("BC_FC_RASTER_PIXEL_BUDGET", "").strip()
    try:
        value = int(raw) if raw else 120_000_000
    except (TypeError, ValueError):
        value = 120_000_000
    return max(10_000_000, min(240_000_000, value))


def _cap_raster_dpi(page, requested_dpi: int):
    budget = _raster_pixel_budget()
    dpi = max(72, int(requested_dpi or 200))
    page_area_pt2 = max(1.0, float(page.rect.width) * float(page.rect.height))
    pixels = page_area_pt2 * ((dpi / 72.0) ** 2)
    if pixels <= budget:
        return dpi, budget, False
    capped = int(math.floor(math.sqrt(budget / page_area_pt2) * 72.0))
    capped = max(72, min(dpi, capped))
    return capped, budget, capped != dpi


def _adaptive_patch_dpi(page, opts: ImportOptions, clip) -> int:
    """DPI for a per-image patch: page-adaptive default, clip-budget capped."""
    dpi = int(getattr(opts, "raster_dpi", 200) or 200)
    if not getattr(opts, "raster_dpi_user_set", False):
        w_cm = page.rect.width * MM_PER_PT / 10.0
        h_cm = page.rect.height * MM_PER_PT / 10.0
        area_cm2 = w_cm * h_cm
        if area_cm2 > 2000:
            dpi = 150
        elif area_cm2 > 700:
            dpi = 300
    dpi = max(72, dpi)
    clip_area_pt2 = max(1.0, float(clip.width) * float(clip.height))
    budget = _raster_pixel_budget()
    pixels = clip_area_pt2 * ((dpi / 72.0) ** 2)
    if pixels > budget:
        dpi = max(72, int(math.floor(math.sqrt(budget / clip_area_pt2) * 72.0)))
    return dpi


def _images_only_page_copy(pdf_doc, page, *, mode: str = "all"):
    """Return (tmp_doc, tmp_page): a single-page copy holding ONLY image content.

    Text and vector line-art are redacted out of the copy so per-image patch
    renders never duplicate content that hybrid mode delivers natively
    (R-C dedupe). The caller must close tmp_doc.

    ``mode`` controls markup annotation separation:
    - ``"all"``: keep all images (default when a page has no markup images).
    - ``"base_only"``: strip markup annotations so only base/non-markup images render.
    - ``"markups_only"``: drop page Contents and non-markup annotations so only
      markup annotation images render.
    """
    tmp_doc = fitz.open()
    tmp_doc.insert_pdf(pdf_doc, from_page=page.number, to_page=page.number)
    tmp_page = tmp_doc[0]
    if mode in ("base_only", "markups_only"):
        for annot in list(tmp_page.annots() or ()):
            subtype = _markups._subtype(tmp_doc, int(getattr(annot, "xref", 0) or 0))
            is_markup = subtype in _markups.MARKUP_SUBTYPES
            if (mode == "base_only" and is_markup) or (mode == "markups_only" and not is_markup):
                tmp_page.delete_annot(annot)
        if mode == "markups_only":
            tmp_doc.xref_set_key(tmp_page.xref, "Contents", "null")
            tmp_page = tmp_doc.load_page(0)
            return tmp_doc, tmp_page
    tmp_page.add_redact_annot(tmp_page.rect)
    try:
        tmp_page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE,
            graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
            text=fitz.PDF_REDACT_TEXT_REMOVE,
        )
    except TypeError:
        # Older PyMuPDF without graphics/text kwargs still removes text.
        tmp_page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
    return tmp_doc, tmp_page


def _text_free_page_copy(pdf_doc, page):
    """Return (tmp_doc, tmp_page): a single-page copy with ONLY the text removed.

    Distinct from :func:`_images_only_page_copy`, which also strips line art. When a
    full-page raster underlay is placed *and* the requested text is delivered natively on
    top, the underlay must keep its graphics (it is the graphics delivery) but must not
    carry the text as well -- otherwise every glyph is drawn twice, once in the raster and
    once as a native entity. On the garden-map sheet that overprint rendered the title as
    ``ALVORDCTX x GARDEN MAP AFINAS N MORTHCATTOP`` (visual oracle, 2026-08-18).

    The caller must close tmp_doc.
    """
    tmp_doc = fitz.open()
    tmp_doc.insert_pdf(pdf_doc, from_page=page.number, to_page=page.number)
    tmp_page = tmp_doc[0]
    tmp_page.add_redact_annot(tmp_page.rect)
    try:
        tmp_page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE,
            graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            text=fitz.PDF_REDACT_TEXT_REMOVE,
        )
    except TypeError:
        # Older PyMuPDF without the graphics/text kwargs still removes text; it may also
        # drop touched line art, which degrades the underlay but never duplicates text.
        tmp_page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
    return tmp_doc, tmp_page


def _embedded_image_manifest_sha256(
    instances: List[Tuple[Any, int, str]],
    *,
    pdf_sha256: str,
    page_num: int,
) -> str:
    """Return a stable identity for every image placement on one source page."""
    manifest = {
        "schema": "bc.freecad.embedded-image-manifest.v1",
        "pdf_sha256": str(pdf_sha256),
        "page_number": int(page_num),
        "instances": [
            {
                "index": index,
                "xref": int(xref),
                "bbox": [format(float(value), ".12g") for value in tuple(rect)],
                "image_digest": str(image_digest or ""),
            }
            for index, (rect, xref, image_digest) in enumerate(instances, start=1)
        ],
    }
    payload = json.dumps(
        manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _import_embedded_images_as_planes(pdf_doc, page, page_num: int,
                                      page_h: float, opts: ImportOptions,
                                      scale: float, parent, fc_doc,
                                      markup_parent=None) -> int:
    """Place verified ImagePlanes for the page's embedded image instances.

    Hybrid dedupe (R-C): instead of one full-page ``get_pixmap`` underlay
    that rasterizes text + linework + images (double-render), each embedded
    Tractable inventories render one plane per image block from an images-only
    page copy. Dense inventories render that same images-only page once as a
    transparent full-page composite. Native vectors and native text render
    everything else, so nothing is drawn twice.

    Image::ImagePlane renders CENTERED on its Placement (verified in the
    live FreeCAD GUI viewport, 2026-07-27), so each plane is anchored at
    its block's model-space center. Returns the number of planes placed.
    """
    try:
        infos = page.get_image_info(xrefs=True) or []
    except (RuntimeError, ValueError, TypeError) as exc:
        _warn(f"Page {page_num}: embedded image inventory failed: {exc}")
        return 0
    masked_xrefs = {r["xref"] for r in infos if r.get("has-mask") and r.get("xref")}
    # Pictures a PDF markup (a stamp, say) painted, by position in ``infos``.
    image_markups = _markups.markup_image_infos(page, infos, xrefs=True)
    markup_infos = set(image_markups.indices)
    instances = []
    markup_instances = set()
    for info_index, info in enumerate(infos):
        bbox = info.get("bbox")
        if not bbox:
            continue
        rect = fitz.Rect(bbox) & page.rect
        if rect.is_empty or rect.width <= 0.5 or rect.height <= 0.5:
            continue
        image_digest = info.get("digest") or ""
        if isinstance(image_digest, (bytes, bytearray)):
            image_digest = bytes(image_digest).hex()
        instances.append((rect, int(info.get("xref") or 0), str(image_digest)))
        if info_index in markup_infos:
            markup_instances.add(len(instances))  # 1-based, as idx below
    opts._markup_pictures = {"found": len(markup_instances), "placed": 0}
    if markup_parent is None:
        markup_instances = set()
    if not instances:
        return 0

    digest = str(getattr(opts, "_pdf_sha256", "") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        digest = hashlib.sha256(
            ("page=%d|w=%.9g|h=%.9g|n=%d" % (
                page_num, float(page.rect.width), float(page.rect.height),
                len(instances),
            )).encode("utf-8")
        ).hexdigest()
    asset_dir = _raster_asset_dir()
    asset_dir.mkdir(parents=True, exist_ok=True)

    tmp_docs = []
    base_render_page = page
    markup_render_page = page
    patches_include_page_ink = False
    has_markup_images = bool(markup_instances and markup_parent is not None)
    try:
        if has_markup_images:
            try:
                base_tmp_doc, base_render_page = _images_only_page_copy(
                    pdf_doc, page, mode="base_only"
                )
                tmp_docs.append(base_tmp_doc)
                markup_tmp_doc, markup_render_page = _images_only_page_copy(
                    pdf_doc, page, mode="markups_only"
                )
                tmp_docs.append(markup_tmp_doc)
            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                _warn(
                    f"Page {page_num}: images-only markup split failed ({exc}); "
                    "image patches rendered from the full page may include "
                    "overlapping page ink"
                )
                base_render_page = page
                markup_render_page = page
                patches_include_page_ink = True
        else:
            try:
                tmp_doc, copy_page = _images_only_page_copy(pdf_doc, page)
                tmp_docs.append(tmp_doc)
                base_render_page = copy_page
                markup_render_page = copy_page
            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                _warn(
                    f"Page {page_num}: images-only copy failed ({exc}); "
                    "image patches rendered from the full page may include "
                    "overlapping page ink"
                )
                base_render_page = page
                markup_render_page = page
                patches_include_page_ink = True

        base_entries = [
            (idx, entry)
            for idx, entry in enumerate(instances, start=1)
            if idx not in markup_instances
        ]
        markup_entries = [
            (idx, entry)
            for idx, entry in enumerate(instances, start=1)
            if idx in markup_instances
        ]
        img_group = _make_group(parent, "Images", fc_doc) if base_entries else None

        def _place_dense_composite(
            src_page,
            group_entries,
            target_grp,
            *,
            plane_name: str,
            source_item_id: str,
            file_tag: str,
            is_markup_composite: bool = False,
        ) -> int:
            group_instances = [entry for _i, entry in group_entries]
            profile = getattr(opts, "_active_page_profile", {}) or {}
            _emit_progress(
                opts,
                page_number=int(page_num),
                stage="images",
                label=(
                    f"Rendering {len(group_instances)} embedded images as one composite"
                ),
                page_percent=94,
                completed_units=(
                    int(profile.get("drawing_operations", 0) or 0)
                    + int(profile.get("text_characters", 0) or 0)
                ),
                total_units=int(profile.get("total_units", 0) or 0),
            )
            ip = None
            try:
                dpi = _adaptive_patch_dpi(page, opts, page.rect)
                zoom = dpi / 72.0
                pix = src_page.get_pixmap(
                    matrix=fitz.Matrix(zoom, zoom),
                    clip=src_page.rect,
                    alpha=True,
                )
                if int(getattr(pix, "width", 0) or 0) <= 0 or int(
                    getattr(pix, "height", 0) or 0
                ) <= 0:
                    raise RuntimeError("dense image composite contains no pixels")
                img_path = asset_dir / (
                    "img_%s_p%d_%s_%ddpi.png"
                    % (digest[:16], page_num, file_tag, dpi)
                )
                raster_sha256 = _save_pixmap_atomic(pix, img_path)
                manifest_sha256 = _embedded_image_manifest_sha256(
                    group_instances,
                    pdf_sha256=digest,
                    page_num=page_num,
                )

                corners = [
                    _to_fc(point, page_h, opts, scale)
                    for point in (
                        (page.rect.x0, page.rect.y0),
                        (page.rect.x0, page.rect.y1),
                        (page.rect.x1, page.rect.y0),
                        (page.rect.x1, page.rect.y1),
                    )
                ]
                xs = [float(point.x) for point in corners]
                ys = [float(point.y) for point in corners]
                w_units = max(xs) - min(xs)
                h_units = max(ys) - min(ys)
                center = _v(
                    (max(xs) + min(xs)) / 2.0,
                    (max(ys) + min(ys)) / 2.0,
                    -0.1,
                )
                if w_units <= 0.0 or h_units <= 0.0:
                    raise ValueError("dense image composite placement has no area")

                ip = fc_doc.addObject("Image::ImagePlane", plane_name)
                if ip is None:
                    raise RuntimeError("ImagePlane factory returned no new host object")
                ip.ImageFile = str(img_path)
                ip.XSize = w_units
                ip.YSize = h_units
                ip.Placement = Placement(center, Rotation())
                add_property = getattr(ip, "addProperty", None)
                if not callable(add_property):
                    raise RuntimeError("ImagePlane cannot embed its raster asset")
                props = set(getattr(ip, "PropertiesList", []) or [])
                for property_kind, property_name in (
                    ("App::PropertyFileIncluded", "PDFRasterFile"),
                    ("App::PropertyString", "PDFSourceSHA256"),
                    ("App::PropertyString", "PDFRasterSHA256"),
                    ("App::PropertyInteger", "PDFEmbeddedImageInstanceCount"),
                    ("App::PropertyString", "PDFEmbeddedImageManifestSHA256"),
                    ("App::PropertyString", "PDFEmbeddedImageDelivery"),
                ):
                    if property_name not in props:
                        add_property(property_kind, property_name, "PDF Import")
                        props.add(property_name)
                ip.PDFRasterFile = str(img_path)
                ip.PDFSourceSHA256 = digest
                ip.PDFRasterSHA256 = raster_sha256
                ip.PDFEmbeddedImageInstanceCount = len(group_instances)
                ip.PDFEmbeddedImageManifestSHA256 = manifest_sha256
                ip.PDFEmbeddedImageDelivery = "dense_images_only_composite_v1"
                _annotate_text_host_object(ip, source_item_id, "raster")
                target_grp.addObject(ip)

                entity_id = _host_object_id(ip)
                live = fc_doc.getObject(entity_id)
                raster_file_evidence = _raster_file_evidence(ip, img_path)
                anchor = _host_anchor_xyz(ip)
                expected_anchor = (
                    float(center.x),
                    float(center.y),
                    float(center.z),
                )
                if (
                    not entity_id
                    or live is not ip
                    or str(getattr(ip, "TypeId", "")) != "Image::ImagePlane"
                    or str(getattr(ip, "PDFSourceSHA256", "")) != digest
                    or str(getattr(ip, "PDFRasterSHA256", ""))
                    != raster_file_evidence["source_asset_sha256"]
                    or int(getattr(ip, "PDFEmbeddedImageInstanceCount", 0) or 0)
                    != len(group_instances)
                    or str(getattr(ip, "PDFEmbeddedImageManifestSHA256", ""))
                    != manifest_sha256
                    or str(getattr(ip, "PDFEmbeddedImageDelivery", ""))
                    != "dense_images_only_composite_v1"
                    or not math.isclose(float(ip.XSize), w_units, abs_tol=1e-7)
                    or not math.isclose(float(ip.YSize), h_units, abs_tol=1e-7)
                    or anchor is None
                    or any(
                        abs(anchor[index] - expected_anchor[index]) > 1e-7
                        for index in range(3)
                    )
                    or getattr(ip, "PDFSourceItemId", None) != source_item_id
                    or getattr(ip, "PDFRepresentation", None) != "raster"
                ):
                    raise RuntimeError(
                        "dense image composite host evidence could not be verified"
                    )
            except Exception:
                if ip is not None:
                    try:
                        _remove_owned_text_objects(fc_doc, target_grp, [ip])
                    except Exception:
                        pass
                raise

            opts.image_plane_count = int(
                getattr(opts, "image_plane_count", 0) or 0
            ) + 1
            if is_markup_composite:
                opts._markup_pictures["placed"] += len(group_instances)
            report_extra = dict(getattr(opts, "_report_extra", {}) or {})
            dense_records = list(report_extra.get("dense_image_composites") or [])
            dense_records.append(
                {
                    "page_number": int(page_num),
                    "source_instance_count": len(group_instances),
                    "manifest_sha256": manifest_sha256,
                    "raster_sha256": raster_sha256,
                    "dpi": int(dpi),
                    "pixel_width": int(getattr(pix, "width", 0) or 0),
                    "pixel_height": int(getattr(pix, "height", 0) or 0),
                    "delivery": "dense_images_only_composite_v1",
                    **({"markup": True} if is_markup_composite else {}),
                }
            )
            report_extra["dense_image_composites"] = dense_records
            opts._report_extra = report_extra
            if opts.auto_reason and not is_markup_composite:
                opts.auto_reason = str(opts.auto_reason).replace(
                    "embedded images placed individually (no full-page underlay)",
                    "dense embedded images consolidated into one transparent "
                    "images-only composite (no text/vector underlay)",
                )
            _msg(
                f"Page {page_num}: consolidated {len(group_instances)} embedded image "
                "instances into one transparent images-only plane"
            )
            return 1

        dense_placed = 0
        remaining_entries = []
        if (
            len(base_entries) > DENSE_EMBEDDED_IMAGE_INSTANCE_THRESHOLD
            and not patches_include_page_ink
        ):
            dense_placed += _place_dense_composite(
                base_render_page,
                base_entries,
                img_group,
                plane_name="PDF_Images_p%d_Composite" % page_num,
                source_item_id="p%d:images-composite" % int(page_num),
                file_tag="composite",
                is_markup_composite=False,
            )
        else:
            remaining_entries.extend(base_entries)

        if (
            len(markup_entries) > DENSE_EMBEDDED_IMAGE_INSTANCE_THRESHOLD
            and not patches_include_page_ink
            and markup_parent is not None
        ):
            dense_placed += _place_dense_composite(
                markup_render_page,
                markup_entries,
                markup_parent(),
                plane_name="PDF_MarkupImages_p%d_Composite" % page_num,
                source_item_id="p%d:markup-images-composite" % int(page_num),
                file_tag="markup_composite",
                is_markup_composite=True,
            )
        else:
            remaining_entries.extend(markup_entries)

        if not remaining_entries:
            return dense_placed

        individual_placed = 0
        for idx, (rect, xref, _image_digest) in remaining_entries:
            profile = getattr(opts, "_active_page_profile", {}) or {}
            total_units = int(profile.get("total_units", 0) or 0)
            _emit_progress(
                opts,
                page_number=int(page_num),
                stage="images",
                label=f"Importing embedded image {idx}/{len(instances)}",
                page_percent=94 + int(2 * (idx - 1) / max(len(instances), 1)),
                completed_units=min(
                    total_units,
                    int(profile.get("drawing_operations", 0) or 0)
                    + int(profile.get("text_characters", 0) or 0)
                    + idx
                    - 1,
                ),
                total_units=total_units,
            )
            ip = None
            is_markup_img = idx in markup_instances
            target_group = markup_parent() if is_markup_img else img_group
            patch_source_page = markup_render_page if is_markup_img else base_render_page
            try:
                dpi = _adaptive_patch_dpi(page, opts, rect)
                zoom = dpi / 72.0
                image_plan_matches = [plan for plan in getattr(opts, "_current_image_order_plans", [])
                                      if plan["page"] == int(page_num)
                                      and plan["source_xref"] == xref
                                      and plan["pixel_digest"] == _image_digest
                                      and tuple(plan["source_bbox_pdf"]) == tuple(rect)]
                if len(image_plan_matches) > 1:
                    raise ValueError("Image-order source occurrence is ambiguous")
                image_plan = image_plan_matches[0] if image_plan_matches else None
                if image_plan is not None:
                    try:
                        from .PDFImagePaintOrderProof import exact_image_bytes
                    except ImportError:
                        from PDFImagePaintOrderProof import exact_image_bytes
                    pix = fitz.Pixmap(exact_image_bytes(page, image_plan, fitz))
                else:
                    pix = patch_source_page.get_pixmap(
                        matrix=fitz.Matrix(zoom, zoom),
                        clip=rect,
                        alpha=is_markup_img,
                    )
                if int(getattr(pix, "width", 0) or 0) <= 0 or int(
                        getattr(pix, "height", 0) or 0) <= 0:
                    raise RuntimeError("image patch contains no pixels")
                img_path = asset_dir / (
                    "img_%s_p%d_i%d_%ddpi.png"
                    % (digest[:16], page_num, idx, dpi)
                )
                raster_sha256 = _save_pixmap_atomic(pix, img_path)

                corners = [
                    _to_fc(point, page_h, opts, scale)
                    for point in (
                        (rect.x0, rect.y0), (rect.x0, rect.y1),
                        (rect.x1, rect.y0), (rect.x1, rect.y1),
                    )
                ]
                if image_plan is not None:
                    corners = [_to_fc(point, page_h, opts, scale)
                               for point in image_plan["source_quad_pdf"]]
                xs = [float(p.x) for p in corners]
                ys = [float(p.y) for p in corners]
                w_units = max(xs) - min(xs)
                h_units = max(ys) - min(ys)
                if w_units <= 0.0 or h_units <= 0.0:
                    raise ValueError("image patch placement has no area")
                center_x = (max(xs) + min(xs)) / 2.0
                center_y = (max(ys) + min(ys)) / 2.0
                # Behind native vectors; staggered against z-fighting where
                # neighbouring patch bboxes overlap.
                center_z = 0. if image_plan is not None else -0.1 - 0.002 * ((idx - 1) % 200)

                ip = fc_doc.addObject(
                    "Image::ImagePlane", "PDF_Image_p%d_i%d" % (page_num, idx))
                if ip is None:
                    raise RuntimeError(
                        "ImagePlane factory returned no new host object")
                ip.ImageFile = str(img_path)
                ip.XSize = w_units
                ip.YSize = h_units
                ip.Placement = Placement(
                    _v(center_x, center_y, center_z), Rotation())
                add_property = getattr(ip, "addProperty", None)
                if not callable(add_property):
                    raise RuntimeError(
                        "ImagePlane cannot embed its raster asset")
                props = set(getattr(ip, "PropertiesList", []) or [])
                if "PDFRasterFile" not in props:
                    add_property(
                        "App::PropertyFileIncluded", "PDFRasterFile",
                        "PDF Import")
                ip.PDFRasterFile = str(img_path)
                if "PDFSourceSHA256" not in props:
                    add_property(
                        "App::PropertyString", "PDFSourceSHA256", "PDF Import")
                ip.PDFSourceSHA256 = digest
                if "PDFRasterSHA256" not in props:
                    add_property(
                        "App::PropertyString", "PDFRasterSHA256", "PDF Import")
                ip.PDFRasterSHA256 = raster_sha256
                if image_plan is not None:
                    add_property("App::PropertyString", "PDFOpaqueImageSourceJSON", "PDF Source")
                    ip.PDFOpaqueImageSourceJSON = json.dumps(image_plan, sort_keys=True)
                _annotate_text_host_object(
                    ip, "p%d:img%d" % (int(page_num), idx), "raster")
                target_group.addObject(ip)
                individual_placed += 1
                if idx in markup_instances:
                    opts._markup_pictures["placed"] += 1
                if xref in masked_xrefs:
                    # Its display-only overlay is decided once the page's
                    # native paint exists. Queueing it never fails this plane.
                    pending = getattr(opts, "_pending_masked_images", None)
                    if isinstance(pending, list):
                        pending.append((ip.Name, xref, tuple(rect), dpi))
            except (RuntimeError, OSError, ValueError, TypeError,
                    AttributeError) as exc:
                _warn(
                    f"Page {page_num}: embedded image {idx} "
                    f"(xref {xref}) placement failed: {exc}"
                )
                if ip is not None:
                    try:
                        _remove_owned_text_objects(fc_doc, target_group, [ip])
                    except Exception:
                        pass
        if individual_placed:
            opts.image_plane_count = int(
                getattr(opts, "image_plane_count", 0) or 0) + individual_placed
            _msg(
                f"Page {page_num}: placed {individual_placed} embedded image"
                f"{'s' if individual_placed != 1 else ''} individually"
                + (" (patches may include overlapping page ink)"
                   if patches_include_page_ink else "")
            )
        return dense_placed + individual_placed
    finally:
        for doc_copy in tmp_docs:
            try:
                doc_copy.close()
            except Exception:
                pass


# ──────────────────────────────────────────────────────────────────────
# View autofit
# ──────────────────────────────────────────────────────────────────────
def _pdf_import_root_objects(fc_doc):
    """Return top-level objects created by this importer (page groups)."""
    roots = []
    for obj in fc_doc.Objects:
        name = getattr(obj, "Name", "") or ""
        if not name.startswith("PDF_Page_"):
            continue
        try:
            if obj.isDerivedFrom("App::DocumentObjectGroup"):
                roots.append(obj)
        except (AttributeError, RuntimeError):
            continue
    return roots


def _sheet_view_box(fc_doc):
    """Union of placed PDF paper rectangles, in model millimeters."""
    try:
        from .PDFPaperDisplay import placed_sheet_box, union_sheet_boxes
    except ImportError:
        from PDFPaperDisplay import placed_sheet_box, union_sheet_boxes
    boxes = []
    for obj in _document_objects(fc_doc):
        raw = getattr(obj, "PDFPaperDisplayJSON", None)
        if not raw:
            continue
        try:
            import json
            corners = json.loads(raw).get("corners_mm") or ()
            base = obj.Placement.Base
            boxes.append(placed_sheet_box(corners, (base.x, base.y)))
        except (AttributeError, TypeError, ValueError, KeyError):
            continue
    return union_sheet_boxes(boxes)


# A print is read edge to edge, so the sheet gets a small margin, not the
# bounding-sphere slack Coin's viewAll applies on its own.
_SHEET_VIEW_MARGIN = 1.05


def _fit_view_to_sheet(view, sheet) -> bool:
    """Look straight at the sheet box. A stroke past the crop must not set the zoom.

    The camera is placed from the sheet rectangle itself. "ViewFit" fits the
    whole document, so an off-sheet stroke or an unrelated object would set the
    zoom again; a temporary document object would also touch the document and
    the operator's selection. Neither is used here.
    """
    try:
        x0, y0, x1, y1 = (float(value) for value in sheet)
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(value) for value in (x0, y0, x1, y1)):
        return False
    if x1 <= x0 or y1 <= y0:
        return False
    try:
        from pivy import coin

        width, height = view.getSize()
        if width <= 0 or height <= 0:
            return False
        camera = view.getCameraNode()
        corners = [(x, y, 0.0) for x in (x0, x1) for y in (y0, y1)]
        coordinates = coin.SoCoordinate3()
        coordinates.point.setValues(0, len(corners), corners)
        points = coin.SoPointSet()
        points.numPoints = len(corners)
        node = coin.SoSeparator()
        node.addChild(coordinates)
        node.addChild(points)
        # Position, focal distance and clip planes for the sheet corners.
        camera.viewAll(node, coin.SbViewportRegion(width, height), 1.0)
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError):
        return False
    # viewAll fits the corners' bounding sphere. Set the orthographic height
    # from the rectangle so the sheet fills the window in either orientation.
    # Coin widens a view volume by 1/aspect when the window is taller than wide.
    aspect = float(width) / float(height)
    span_x, span_y = x1 - x0, y1 - y0
    if aspect >= 1.0:
        tight = max(span_y, span_x / aspect)
    else:
        tight = max(span_x, span_y * aspect)
    try:
        camera.height.setValue(tight * _SHEET_VIEW_MARGIN)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        # A perspective camera has no height; the corner fit above stands.
        pass
    return True


def _fit_import_descendant_bounds(view, roots) -> bool:
    """Fit every visible imported child, including hosts with empty group bounds.

    ViewSelection uses group view-provider bounds and can truncate a large
    selection. A temporary eight-corner Coin node fits the complete union
    without changing the document, visibility, or the operator's selection.
    """
    bounds = None
    pending = list(roots)
    seen = set()
    while pending:
        obj = pending.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        provider = getattr(obj, "ViewObject", None)
        if provider is None or not getattr(provider, "Visibility", True):
            continue
        pending.extend(list(getattr(obj, "Group", ()) or ()))
        try:
            box = provider.getBoundingBox()
            values = tuple(float(getattr(box, name)) for name in
                           ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax"))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in values):
            continue
        if any(values[index] > values[index + 3] for index in range(3)):
            continue
        if bounds is None:
            bounds = values
        else:
            bounds = tuple(min(bounds[i], values[i]) for i in range(3)) + tuple(
                max(bounds[i], values[i]) for i in range(3, 6)
            )
    if bounds is None or not any(bounds[i] < bounds[i + 3] for i in range(3)):
        return False
    try:
        from pivy import coin

        width, height = view.getSize()
        if width <= 0 or height <= 0:
            return False
        corners = [(x, y, z) for x in (bounds[0], bounds[3])
                   for y in (bounds[1], bounds[4]) for z in (bounds[2], bounds[5])]
        coordinates = coin.SoCoordinate3()
        coordinates.point.setValues(0, len(corners), corners)
        points = coin.SoPointSet()
        points.numPoints = len(corners)
        node = coin.SoSeparator()
        node.addChild(coordinates)
        node.addChild(points)
        view.getCameraNode().viewAll(node, coin.SbViewportRegion(width, height), 1.1)
        return True
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError):
        return False


def _camera_accepts_straight_on(view) -> bool:
    """True when this view can take the sheet camera helper's direct placement.

    The helper looks top-down and then sets orthographic. Call-order tests, and
    any host whose camera node cannot hold a position and a height, stay on the
    orthographic-then-top path instead of being rewritten.
    """
    try:
        camera = view.getCameraNode()
        aspect = float(camera.aspectRatio.getValue())
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return False
    if not math.isfinite(aspect):
        return False
    try:
        setters = (
            camera.position.setValue,
            camera.height.setValue,
            camera.focalDistance.setValue,
            camera.nearDistance.setValue,
            camera.farDistance.setValue,
        )
    except AttributeError:
        return False
    return all(callable(setter) for setter in setters)


def _apply_sheet_straight_on(view, sheet) -> bool:
    """Frame a known paper box with the straight-on helper. False leaves the old path."""
    if not sheet or not _camera_accepts_straight_on(view):
        return False
    try:
        try:
            from PDFVectorImporter.sheet_camera import apply_straight_on_view
        except ImportError:
            from sheet_camera import apply_straight_on_view
    except ImportError:
        return False
    try:
        return bool(apply_straight_on_view(view, sheet))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return False


_VIEW_REFRAME_DELAYS_MS = (0, 250, 1000)
_VIEW_REFRAME_MODAL_RETRY_MS = 250
_VIEW_REFRAME_MODAL_RETRIES = 2400
_view_reframe_token = 0


def _cancel_import_view_reframe() -> None:
    """Invalidate callbacks before another import can process GUI events."""
    global _view_reframe_token
    _view_reframe_token += 1


def _qt_modules():
    """Qt bindings of the running host, or (None, None) outside the GUI."""
    for package in ("PySide6", "PySide2", "PySide"):
        try:
            module = __import__(package, fromlist=["QtCore", "QtWidgets"])
            return module.QtCore, module.QtWidgets
        except (ImportError, AttributeError):
            continue
    return None, None


def _schedule_import_view_reframe(fc_doc) -> bool:
    """Reapply the sheet frame after Open/Import/drop's own final ViewFit.

    Import-summary modal dialogs run an event loop before the host command
    returns. Wait for those dialogs, then make the bounded settling passes.
    Callbacks belong to this exact document and view, never a reused name.
    """
    QtCore, QtWidgets = _qt_modules()
    try:
        import FreeCADGui as Gui

        active = Gui.ActiveDocument
        if (QtCore is None or not getattr(fc_doc, "Name", "")
                or active is None or active.Document is not fc_doc):
            return False
        view = active.ActiveView
        if view is None:
            return False
    except (ImportError, AttributeError, RuntimeError, ReferenceError):
        return False
    token = _view_reframe_token

    def _still_active():
        try:
            active = Gui.ActiveDocument
            return (active is not None and active.Document is fc_doc
                    and active.ActiveView is view)
        except (AttributeError, RuntimeError, ReferenceError):
            return False

    def _step(index, retries_left):
        if token != _view_reframe_token or not _still_active():
            return
        try:
            modal_open = QtWidgets.QApplication.activeModalWidget() is not None
        except (AttributeError, RuntimeError):
            return
        if modal_open:
            if retries_left > 0:
                _arm(_VIEW_REFRAME_MODAL_RETRY_MS, index, retries_left - 1)
            return
        # Do not yield to another event loop between the ownership check and
        # using the view. The immediate path has already refreshed the GUI.
        _frame_import_view(fc_doc, update_gui=False)
        if index + 1 < len(_VIEW_REFRAME_DELAYS_MS):
            _arm(_VIEW_REFRAME_DELAYS_MS[index + 1] - _VIEW_REFRAME_DELAYS_MS[index],
                 index + 1, _VIEW_REFRAME_MODAL_RETRIES)

    def _arm(delay_ms, index, retries_left):
        try:
            QtCore.QTimer.singleShot(int(delay_ms), lambda: _step(index, retries_left))
        except (AttributeError, RuntimeError, TypeError):
            return False
        return True

    return _arm(_VIEW_REFRAME_DELAYS_MS[0], 0, _VIEW_REFRAME_MODAL_RETRIES)


def _autofit_import_view(fc_doc) -> None:
    """Frame the imported sheets now and again after the host's own fit."""
    _cancel_import_view_reframe()
    token = _view_reframe_token
    if _frame_import_view(fc_doc) and token == _view_reframe_token:
        _schedule_import_view_reframe(fc_doc)


def _frame_import_view(fc_doc, *, update_gui=True) -> bool:
    """Frame imported PDF geometry; return whether an active view existed."""
    try:
        import FreeCADGui as Gui
    except ImportError:
        return False

    if update_gui:
        try:
            Gui.updateGui()
        except (AttributeError, RuntimeError):
            pass

    view = None
    try:
        adoc = Gui.ActiveDocument
        if adoc:
            if getattr(adoc, "Document", fc_doc) is not fc_doc:
                return False
            view = adoc.ActiveView
    except (AttributeError, RuntimeError):
        view = None
    if view is None:
        return False

    roots = _pdf_import_root_objects(fc_doc)
    prior_sel = []
    try:
        prior_sel = list(Gui.Selection.getSelection())
    except (AttributeError, RuntimeError):
        prior_sel = []

    # An animated turn to the top view would still be running when the fit is
    # computed, and would finish by moving the camera again. Turn it off for
    # the duration of the framing and put the operator's setting back.
    animated = False
    try:
        animated = bool(view.isAnimationEnabled())
        if animated:
            view.setAnimationEnabled(False)
    except (AttributeError, RuntimeError, TypeError):
        animated = False

    try:
        # Fit in the final orientation. A later fitAll would replace the
        # selected-sheet bounds with unrelated objects elsewhere in the document.
        sheet = _sheet_view_box(fc_doc)
        # A capable camera uses the straight-on helper: viewTop, then
        # orthographic, then a height taken from the paper. Doing that on
        # every view would reverse the call order the selection-fit tests
        # lock, and would fitAll when the camera node cannot hold a pose.
        if not _apply_sheet_straight_on(view, sheet):
            try:
                view.setCameraType("Orthographic")
                view.viewTop()
            except (AttributeError, RuntimeError):
                pass
            selected_fit = _fit_import_descendant_bounds(view, roots)
            if roots and not selected_fit:
                try:
                    Gui.Selection.clearSelection()
                except (AttributeError, RuntimeError):
                    pass
                for obj in roots:
                    try:
                        Gui.Selection.addSelection(obj)
                    except (AttributeError, RuntimeError):
                        pass
                try:
                    selected_names = {
                        getattr(obj, "Name", "") for obj in Gui.Selection.getSelection()
                    }
                    if all(obj.Name in selected_names for obj in roots):
                        Gui.SendMsgToActiveView("ViewSelection")
                        selected_fit = True
                except (AttributeError, RuntimeError):
                    pass

            framed = bool(sheet) and _fit_view_to_sheet(view, sheet)
            if not framed and not selected_fit:
                try:
                    view.fitAll()
                except (AttributeError, RuntimeError):
                    pass
    finally:
        try:
            Gui.Selection.clearSelection()
            for obj in prior_sel:
                try:
                    Gui.Selection.addSelection(obj)
                except (AttributeError, RuntimeError):
                    pass
        except (AttributeError, RuntimeError):
            pass
        if animated:
            try:
                view.setAnimationEnabled(True)
            except (AttributeError, RuntimeError, TypeError):
                pass
    return True


# ──────────────────────────────────────────────────────────────────────
# Wire-string tessellation memo (perf levers P3 + P4)
# ──────────────────────────────────────────────────────────────────────
class _WireStringMemo:
    """Per-import memo for Part.makeWireString.

    Dense pages commonly repeat identical (text, font, size) spans, and
    Draft's ShapeString.execute
    re-tessellates the "M" cap-height probe — plus the sticky-font "L" probe
    on faces paths — on every execute (P4). FreeType tessellation is
    deterministic for a given (string, font file, size, tracking), so repeat
    calls return fresh copies of the first result. Copies are returned in
    both directions (never the cached originals) because ShapeString.execute
    translates the returned wires in place. Installed per import run and
    always restored, so no state outlives an import.
    """

    def __init__(self, part_module):
        self._part = part_module
        self._original = part_module.makeWireString
        self._cache: Dict[Tuple[str, str, float, float], list] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _copy_result(result):
        return [[wire.copy() for wire in char] for char in result]

    def __call__(self, *args, **kwargs):
        if kwargs or len(args) != 4:
            return self._original(*args, **kwargs)
        string, font_file, size, tracking = args
        try:
            key = (str(string), str(font_file), float(size), float(tracking))
        except (TypeError, ValueError):
            return self._original(*args, **kwargs)
        cached = self._cache.get(key)
        if cached is not None:
            self.hits += 1
            return self._copy_result(cached)
        result = self._original(*args, **kwargs)
        try:
            self._cache[key] = self._copy_result(result)
        except (AttributeError, RuntimeError, TypeError):
            return result  # uncacheable result shape — pass through untouched
        self.misses += 1
        return result

    def install(self):
        self._part.makeWireString = self

    def restore(self):
        if getattr(self._part, "makeWireString", None) is self:
            self._part.makeWireString = self._original
        self._cache.clear()


@contextmanager
def _wirestring_memo_scope(opts: Optional["ImportOptions"] = None):
    """Install import-scoped wire and exact-face memos (always restored)."""
    global _ACTIVE_TEXT3D_OUTLINE_MEMO
    if Part is None or not callable(getattr(Part, "makeWireString", None)):
        yield None
        return
    memo = _WireStringMemo(Part)
    outline_memo = _Text3DOutlineMemo()
    prior_outline_memo = _ACTIVE_TEXT3D_OUTLINE_MEMO
    _ACTIVE_TEXT3D_OUTLINE_MEMO = outline_memo
    memo.install()
    try:
        yield memo
    finally:
        memo.restore()
        _ACTIVE_TEXT3D_OUTLINE_MEMO = prior_outline_memo
        if opts is not None:
            try:
                opts.wirestring_cache_stats = {
                    "hits": int(memo.hits),
                    "misses": int(memo.misses),
                }
                opts.text3d_outline_cache_stats = outline_memo.snapshot_stats()
            except (AttributeError, TypeError):
                pass
        outline_memo.clear()
        _clear_font_kern_probe_cache()


def _memoized_wirestrings(func):
    """Run an import entry point inside a makeWireString memo scope."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        opts = kwargs.get("opts")
        if opts is None:
            for value in args:
                if isinstance(value, ImportOptions):
                    opts = value
                    break
        with _wirestring_memo_scope(opts):
            return func(*args, **kwargs)

    return wrapper


# ──────────────────────────────────────────────────────────────────────
# Page importer
# ──────────────────────────────────────────────────────────────────────
@_memoized_wirestrings
def import_pdf_page(pdf_path: str, page_num: int = 1,
                    opts: Optional[ImportOptions] = None,
                    autofit: bool = True):
    """Import a single PDF page into the active FreeCAD document."""
    _cancel_import_view_reframe()
    fc_doc = _ensure_doc()  # Store reference — don't rely on ActiveDocument later
    if opts is None:
        opts = ImportOptions(ignore_images=not _image_import_available(fc_doc))
    _reset_import_run_state(opts)

    # This entry point may run inside a caller-owned transaction.  Do not open
    # or abort it: remove only objects created by this page, just as the
    # multi-page importer does for an incomplete active page.
    from pdfcadcore.fitz_loader import safe_open

    try:
        baseline_objects = _document_objects(fc_doc, required=True)
        baseline_object_ids = {id(obj) for obj in baseline_objects}
        baseline_object_names = {_host_object_id(obj) for obj in baseline_objects}
        telemetry_snapshot = _snapshot_page_result_telemetry(opts)
        pdf_doc = safe_open(pdf_path)
    except Exception:
        # No page objects can exist yet; do not recompute the caller's model
        # merely because the PDF could not be opened or inventoried safely.
        opts.import_status = "failed"
        raise
    try:
        try:
            result = _import_pdf_page_inner(pdf_doc, pdf_path, page_num, opts, fc_doc)
        finally:
            pdf_doc.close()
    except Exception as failure:
        rollback = _remove_post_baseline_document_objects(
            fc_doc, baseline_object_ids, baseline_object_names
        )
        _restore_page_result_telemetry(opts, telemetry_snapshot)
        opts._report_extra["rollback"] = rollback
        opts.import_status = (
            "cancelled" if isinstance(failure, ImportCancelled) else "failed"
        )
        if isinstance(failure, TextRepresentationFailure):
            if not rollback["cleanup_complete"]:
                failure.attempt["cleanup_complete"] = False
                failure.attempt["rollback"] = rollback
            _append_text_item_attempt(opts, dict(failure.attempt))
        if not rollback["cleanup_complete"]:
            opts.import_status = "failed"
            raise RuntimeError(
                "Single-page import failed and cleanup was incomplete: %s" % rollback
            ) from failure
        raise

    opts.import_status = "success"

    # import_pdf says this once per import; this entry point is its own import.
    clip_fill_warning = _clip_fill_warning_line(opts)
    if clip_fill_warning:
        _warn(clip_fill_warning)
    _emit_glyph_code_console_line(opts)
    geometry_degrade_overflow = _geometry_degrade_console_overflow_line(opts)
    if geometry_degrade_overflow:
        _warn(geometry_degrade_overflow)

    if autofit:
        _autofit_import_view(fc_doc)

    return result


def _compound_clip_fill_shape(path_group, page_h, opts, scale):
    """Build an exact planar clip mask, retaining all even-odd counter holes.

    Covered clip fills are one painted object, not independent filled wires.
    Do not apply segment cleanup or arc fitting to the source mask boundaries.
    """
    group_id = str(path_group.get("bcs_clip_fill_group_id") or "unknown")
    contours = []
    edges = []
    first = None
    current = None

    def point(value):
        return _to_fc(_xy(value), page_h, opts, scale)

    def finish():
        nonlocal edges, first, current
        if edges:
            if _len2d(current, first) > ZERO_TOL:
                edges.append(Part.LineSegment(current, first).toShape())
            wire = Part.Wire(edges)
            if not wire.isClosed():
                raise RuntimeError("Clipped fill %s has an open contour" % group_id)
            contours.append(wire)
        edges, first, current = [], None, None

    def start_segment(start):
        nonlocal first, current
        if current is not None and _len2d(current, start) > ZERO_TOL:
            finish()
        if first is None:
            first = start
        current = start

    for item in path_group.get("items", []):
        kind = item[0]
        if kind == "l" and len(item) == 3:
            start, end = point(item[1]), point(item[2])
            start_segment(start)
            if _len2d(start, end) > ZERO_TOL:
                edges.append(Part.LineSegment(start, end).toShape())
            current = end
        elif kind == "c" and len(item) == 5:
            points = [point(value) for value in item[1:]]
            start_segment(points[0])
            curve = Part.BezierCurve()
            curve.setPoles(points)
            edges.append(curve.toShape())
            current = points[-1]
        elif kind == "re":
            finish()
            x, y, w, h = _parse_rect(item[1:])
            points = [_to_fc(value, page_h, opts, scale) for value in
                      ((x, y), (x + w, y), (x + w, y + h), (x, y + h))]
            if len(item) > 2 and item[2] == -1:
                points.reverse()
            first = current = points[0]
            for end in points[1:] + points[:1]:
                if _len2d(current, end) > ZERO_TOL:
                    edges.append(Part.LineSegment(current, end).toShape())
                current = end
            finish()
        elif kind == "qu" and len(item) == 2:
            finish()
            quad = item[1]
            points = [point(value) for value in (quad.ul, quad.ur, quad.lr, quad.ll)]
            first = current = points[0]
            for end in points[1:] + points[:1]:
                if _len2d(current, end) > ZERO_TOL:
                    edges.append(Part.LineSegment(current, end).toShape())
                current = end
            finish()
        else:
            raise RuntimeError("Clipped fill %s has unsupported path command %r" % (group_id, kind))
    finish()
    if not contours:
        raise RuntimeError("Clipped fill %s has no closed contours" % group_id)
    if len(contours) > 1 and not path_group.get("even_odd", False):
        raise RuntimeError("Clipped fill %s requires unsupported compound nonzero winding" % group_id)
    shape = Part.makeFace(contours, "Part::FaceMakerBullseye")
    if not shape.Faces or not shape.isValid():
        raise RuntimeError("Clipped fill %s could not form valid counter-aware faces" % group_id)
    for face in shape.Faces:
        if face.normalAt(0, 0).z < 0.0:
            face.reverse()
    return shape


def _add_clipped_stroke(row, fc_doc, parent, opts, page_num, page_h, scale, color):
    """Use the clipped pen outline, including ink where the centerline misses a corner."""
    polygons = row.get("bcs_visible_pen_parts", (row["bcs_clipped_stroke_polygon"],))
    obj = None
    degraded = None
    try:
        wires = []
        for polygon in polygons:
            points = [_to_fc(p, page_h, opts, scale) for p in polygon]
            wires.append(Part.makePolygon(points + points[:1]))
        try:
            faces = [Part.Face(wire) for wire in wires]
            for face in faces:
                if not face.isValid() or face.Area <= 0:
                    raise ValueError("clipped stroke did not form a valid face")
                if face.normalAt(0, 0).z < 0:
                    face.reverse()
            shape = faces[0] if len(faces) == 1 else Part.makeCompound(faces)
        except (RuntimeError, ValueError, TypeError) as exc:
            shape = wires[0] if len(wires) == 1 else Part.makeCompound(wires)
            degraded = exc
        obj = fc_doc.addObject("Part::Feature", "ClippedStroke")
        obj.Shape = shape
        obj.addProperty("App::PropertyInteger", "PDFSourceStrokeSeqno", "PDF Source")
        obj.PDFSourceStrokeSeqno = row["seqno"]
        obj.addProperty("App::PropertyFloatList", "PDFStrokeClipBoundsPt", "PDF Source")
        obj.PDFStrokeClipBoundsPt = list(row["bcs_stroke_clip_box"])
        _apply_style(obj, color if degraded else None, None if degraded else color, None, None, opts)
        if parent is not fc_doc:
            parent.addObject(obj)
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        if obj is not None:
            fc_doc.removeObject(obj.Name)
        obj, degraded = None, exc
    if degraded is not None:
        _record_degraded_geometry_item(opts, {
            "page_number": int(page_num), "source_paint_order": row["seqno"],
            "kind": "clipped stroke", "reason": _geometry_failure_reason(degraded),
            "delivered": "outline" if obj is not None else "skipped",
            "created_entity_ids": [obj.Name] if obj is not None else [], "parts_failed": 1,
        })
    return int(obj is not None)


def _add_tiling_pattern(row, fc_doc, parent_for, opts, page_num, page_h, scale):
    """Place the repeated, clipped ink as editable coplanar Part faces."""
    try:
        from .PDFTilingPatterns import vector_regions
    except ImportError:
        from PDFTilingPatterns import vector_regions
    created = []
    try:
        by_color = {}
        want_faces = opts.hatch_to_faces or opts.make_faces
        for rgb, rings in vector_regions(row["tile"], row["sheet"]):
            wires = []
            for ring in rings:
                # Boolean clipping at a tangent can produce successive vertices
                # closer than OpenCascade's linear confusion (1e-7 mm).
                points = []
                for pt in ring:
                    point = _to_fc(pt, page_h, opts, scale)
                    if not points or _len2d(points[-1], point) > 1e-7:
                        points.append(point)
                if len(points) > 1 and _len2d(points[-1], points[0]) <= 1e-7:
                    points.pop()
                if len(points) < 3:
                    continue
                wires.append(Part.makePolygon(points + points[:1]))
            if not wires:
                continue
            if want_faces:
                shape = Part.makeFace(wires, "Part::FaceMakerBullseye")
                if shape.isNull() or not shape.Faces:
                    raise ValueError("pattern contours did not form faces")
            else:
                shape = Part.makeCompound(wires)
            by_color.setdefault(rgb, []).append(shape)
        for color, shapes in by_color.items():
            obj = fc_doc.addObject("Part::Feature", "PDF_TilingPattern")
            created.append(obj)
            obj.Shape = Part.makeCompound(shapes)
            obj.addProperty("App::PropertyInteger", "PDFPatternPaintOrder", "PDF Source")
            obj.PDFPatternPaintOrder = row["seqno"]
            obj.Label = "PDF tiling pattern %d" % row["seqno"]
            _apply_style(obj, None if want_faces else color, color if want_faces else None,
                         None, None, opts)
            group = parent_for(color, row["layer"])
            if group is not fc_doc:
                group.addObject(obj)
    except (ArithmeticError, AttributeError, ImportError, IndexError, KeyError, RuntimeError, TypeError, ValueError) as exc:
        for obj in created:
            fc_doc.removeObject(obj.Name)
        _record_degraded_geometry_item(opts, {
            "page_number": page_num, "source_paint_order": row["seqno"],
            "kind": "tiling pattern", "reason": str(exc), "delivered": "skipped",
            "created_entity_ids": [], "parts_failed": 1,
        })
        return 0
    return len(created)


def _page_visual_inventory(page, import_mode: str):
    """Read vector/image inventory only when the requested strategy needs it."""
    if str(import_mode or "").strip().lower() == "raster":
        return [], 0
    try:
        # A clipped fill the resolver cannot prove is left out on its own and
        # recorded on the returned rows (clip_fill_issues); it never raises, so
        # one mask can no longer empty this inventory or abort the document.
        if fitz is not None and isinstance(page, fitz.Page):
            try:
                from .PDFClippedStrokes import page_drawings
            except ImportError:
                from PDFClippedStrokes import page_drawings
            drawings = page_drawings(page, fitz, _warn)
        else:
            drawings = get_clip_aware_drawings(page)
    except Exception as exc:
        _warn(f"get_drawings() failed: {exc}")
        drawings = []
    try:
        image_count = len(page.get_images(full=True))
    except Exception as exc:
        _warn(f"get_images() failed: {exc}")
        image_count = 0
    return drawings, image_count


def _add_masked_image_displays(page, opts, fc_doc, *, page_num, parent, objects,
                               mapper, source_sha) -> int:
    """Show queued masked images above earlier opaque paint (display only).

    Each masked image keeps its native image plane. One display that cannot
    be proved or written is recorded in picture_items_degraded and skipped;
    it never costs the page. A failure that leaves part of a display behind
    is an uncertain rollback, so it still stops the page.
    """
    try:
        from .PDFMaskedImageDisplay import add_display
    except ImportError:
        from PDFMaskedImageDisplay import add_display
    added = 0
    for candidate in list(getattr(opts, "_pending_masked_images", None) or []):
        names_before = {obj.Name for obj in fc_doc.Objects}
        try:
            entry = add_display(page, fitz, candidate, doc=fc_doc, parent=parent,
                                objects=objects, mapper=mapper,
                                asset_dir=_raster_asset_dir(), save_pixmap=_save_pixmap_atomic,
                                source_sha256=source_sha)
        except Exception as exc:
            leftover = sorted(obj.Name for obj in fc_doc.Objects if obj.Name not in names_before)
            if leftover:
                raise RuntimeError("masked image display left partial objects: "
                                   + ", ".join(leftover)) from exc
            # MuPDF's own errors (FzErrorBase) are not RuntimeError subclasses.
            _record_degraded_picture_item(opts, dict(
                page_number=int(page_num), kind="masked_image_display",
                source_xref=candidate[1], delivered="skipped", reason=str(exc),
                canonical_object=candidate[0]))
            continue
        if entry:
            opts._final_source_paint_displays = list(
                getattr(opts, "_final_source_paint_displays", None) or []) + [entry]
            added += 1
    return added


def _import_pdf_page_inner(pdf_doc, pdf_path, page_num, opts, fc_doc):
    """Inner implementation — pdf_doc is guaranteed to be closed by caller."""
    if pdf_doc.is_encrypted:
        raise ValueError(
            "This PDF is encrypted and cannot be imported. "
            "Please remove the encryption (e.g., print to a new PDF) and try again.")
    if page_num < 1 or page_num > len(pdf_doc):
        raise ValueError(f"Page {page_num} out of range 1..{len(pdf_doc)}")

    opts._provenance_page = int(page_num)
    # Markup text spans are measured per page; never reuse another page's.
    opts._markup_text = None
    opts._markup_pictures = None
    page_existing_object_names = {obj.Name for obj in getattr(fc_doc, "Objects", ())}

    page = pdf_doc.load_page(page_num - 1)
    # PyMuPDF drawing/text coordinates are in unrotated crop-box space.  Apply
    # its authoritative rotation matrix once, then flip the displayed page's Y.
    try:
        opts._page_rotation_matrix = tuple(float(v) for v in page.rotation_matrix)
    except (AttributeError, TypeError, ValueError):
        opts._page_rotation_matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    page_w = float(page.rect.width)
    page_h = float(page.rect.height)
    scale = (MM_PER_PT if opts.scale_to_mm else 1.0) * opts.user_scale
    page_area_units = max(abs(page_w * scale * page_h * scale), 1e-9)

    # ── Progress dialog (created early to cover all phases) ──
    _import_start = time.time()
    progress = None
    QtWidgets = None
    try:
        if FreeCAD.GuiUp:
            from PySide6 import QtWidgets, QtCore
    except ImportError:
        try:
            from PySide2 import QtWidgets, QtCore
        except ImportError:
            QtWidgets = None

    if FreeCAD.GuiUp and QtWidgets and getattr(opts, "progress_callback", None) is None:
        try:
            progress = QtWidgets.QProgressDialog(
                f"Importing PDF page {page_num}...", "Cancel", 0, 100)
            progress.setWindowTitle("PDF Vector Importer")
            progress.setMinimumDuration(500)  # only show if > 500ms
            progress.setWindowModality(QtCore.Qt.WindowModal)
            progress.setValue(0)
        except (AttributeError, RuntimeError, TypeError):
            progress = None

    def _progress_check_cancel():
        """Raise a truthful cancellation signal from the legacy page dialog."""
        if progress and progress.wasCanceled():
            _warn("Import cancelled by user")
            progress.close()
            raise ImportCancelled("PDF import cancelled by user")
        return False

    def _progress_update(value, label, stage="page", completed_units=None):
        """Update the legacy dialog and the UI-neutral progress transport."""
        elapsed = time.time() - _import_start
        profile = getattr(opts, "_active_page_profile", {}) or {}
        total_units = int(profile.get("total_units", 0) or 0)
        if completed_units is None:
            completed_units = int(total_units * max(0, min(100, int(value))) / 100)
        _emit_progress(
            opts,
            page_number=int(page_num),
            stage=stage,
            label=label,
            page_percent=int(value),
            completed_units=int(completed_units),
            total_units=total_units,
        )
        if progress:
            progress.setValue(value)
            progress.setLabelText(f"{label}  [{elapsed:.1f}s]")
            try:
                QtWidgets.QApplication.processEvents()
            except (AttributeError, RuntimeError):
                pass
            _progress_check_cancel()

    raw_tdict = None

    # ── Vector drawings ──
    drawings, n_images = _page_visual_inventory(page, opts.import_mode)
    # What happened to each clipped fill rides on this list object only. The
    # raster-overlay and hatch filters below rebuild plain lists; read it now.
    page_clip_fill_issues = clip_fill_issues(drawings)
    # Rows PDF markups (annotations) painted carry MARKUP_KEY; the paint order
    # set is kept because the display passes below re-read the page.
    page_drawing_markups = drawing_markups(drawings)
    markup_paint_orders = frozenset(
        row.get("seqno") for row in drawings
        if row.get(_markups.MARKUP_KEY) and row.get("type") in ("f", "s", "fs"))
    n_drawings = len(drawings)
    if not getattr(opts, "_active_page_profile", None):
        opts._active_page_profile = _page_complexity_profile(drawings, n_images, None)
        opts._active_page_profile["page_number"] = int(page_num)
    if opts.verbose:
        _msg(f"PDF page {page_num}: {n_drawings} drawing groups, "
             f"{n_images} embedded images found")

    complexity_limit = int(getattr(opts, "max_page_complexity_units", 0) or 0)
    if complexity_limit > 0:
        if opts.import_text and opts.text_mode != "none":
            _progress_update(1, "Estimating page complexity...", "planning")
            try:
                raw_tdict = _page_text_dict(page, opts)
            except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                raise ImportComplexityBudgetExceeded(
                    f"PDF page {int(page_num)} complexity could not be bounded: {exc}"
                ) from exc
        complexity_profile = _page_complexity_profile(drawings, n_images, raw_tdict)
        complexity_profile["page_number"] = int(page_num)
        opts._page_complexity_profiles.append(complexity_profile)
        _enforce_page_complexity_budget(page_num, complexity_profile, complexity_limit)

    # Create host objects only after the explicit complexity gate passes.
    top_group = None
    if opts.create_top_group:
        top_group = fc_doc.addObject(
            "App::DocumentObjectGroup", f"PDF_Page_{page_num}")

    # ── Layer / color grouping ──
    use_ocg = False
    if opts.layer_mode in ("auto", "ocg"):
        try:
            ocgs = pdf_doc.get_ocgs()
            use_ocg = bool(ocgs)
        except (RuntimeError, AttributeError, ValueError):
            use_ocg = False

    group_by_color = False
    if opts.layer_mode == "color":
        group_by_color = True
    elif opts.layer_mode == "none":
        group_by_color = False
    elif opts.layer_mode == "ocg":
        group_by_color = False
    else:  # auto
        group_by_color = opts.group_by_color and not use_ocg

    color_groups: Dict[Tuple[float, float, float], object] = {}
    layer_groups: Dict[str, object] = {}
    # PDF markups get their own group in every grouping choice except "none",
    # which keeps meaning no sub-groups: there they stay where they always were.
    # Sub-groups need the page group (_make_group cannot add to the document).
    group_markups = opts.layer_mode != "none" and top_group is not None
    markup_groups: Dict[str, object] = {}

    def _markup_parent():
        if "group" not in markup_groups:
            group = _make_group(top_group or fc_doc, "PDF_MARKUPS", fc_doc)
            group.Label = _markups.MARKUP_LAYER
            markup_groups["group"] = group
        return markup_groups["group"]

    def _parent_for(stroke_rgb, layer_name, markup=False):
        parent = top_group or fc_doc
        if markup and group_markups:
            return _markup_parent()
        if use_ocg and layer_name:
            if layer_name not in layer_groups:
                layer_groups[layer_name] = _make_group(parent, f"Layer_{layer_name}", fc_doc)
            return layer_groups[layer_name]
        if group_by_color and stroke_rgb is not None:
            key = stroke_rgb
            if key not in color_groups:
                r, g, b = key
                label = f"Color_{int(r*255):02X}{int(g*255):02X}{int(b*255):02X}"
                color_groups[key] = _make_group(parent, label, fc_doc)
            return color_groups[key]
        return parent

    # ── Determine effective import mode ──
    effective_mode = opts.import_mode
    n_text_blocks = 0
    if effective_mode == "auto":
        # Auto-detect: profile the page content to choose best mode
        _progress_update(2, "Analyzing page content...", "analysis")
        try:
            if opts.import_text and opts.text_mode != "none":
                # The exact dictionary is required later for representation
                # delivery. Keep it so a pathological page is interpreted only
                # once for text instead of once here and again at delivery.
                if raw_tdict is None:
                    raw_tdict = _page_text_dict(page, opts)
                n_text_blocks = sum(
                    1
                    for block in raw_tdict.get("blocks", [])
                    if isinstance(block, dict) and block.get("type") == 0
                )
            else:
                # Blocks remains the lightweight path when no text delivery was
                # requested.
                blocks = page.get_text("blocks") or []
                n_text_blocks = sum(
                    1 for block in blocks if len(block) >= 7 and block[6] == 0
                )
        except Exception as e:
            _warn(f"get_text failed during auto-mode: {e}")
            n_text_blocks = 0

        # Build lightweight vector density metrics once so multiple auto rules
        # can reuse the same profile without rescanning the page.
        vg_stats = _vector_group_stats(
            drawings,
            page_area=(page.rect.width * page.rect.height)
        ) if n_drawings > 0 else {}

        # Word extraction is only needed for heavy vector pages where we need
        # to distinguish CAD drawings from text-outline floods.
        n_words = 0
        if n_drawings >= AUTO_GLYPH_DRAWING_THRESHOLD:
            try:
                n_words = len(page.get_text("words"))
            except (RuntimeError, ValueError, TypeError, OSError):
                n_words = 0

        glyph_flood = _looks_like_vector_glyph_flood(
            n_drawings, n_text_blocks, n_words, vg_stats)
        fill_art_flood = _looks_like_fill_art_flood(n_drawings, vg_stats)

        _flood_reason = ""  # human-readable explanation for the log

        if n_drawings < 5 and n_text_blocks == 0:
            # Scanned / pure raster page — no usable vector content
            effective_mode = "raster"
            _flood_reason = "scanned/raster page (no usable vector content)"

        elif n_drawings < 5 and n_text_blocks > 0:
            # Text-only or text-dominant page. Preserve editable text; if a
            # raster image is present, keep it as a background.
            effective_mode = "hybrid" if n_images > 0 else "vector"
            _flood_reason = "text-only page — preserving editable text"

        elif glyph_flood:
            # Vectorized text/map-art flood: huge counts of tiny filled groups.
            # Preserve only a raster appearance by default; if substantial
            # stroked vectors exist, keep a hybrid overlay.
            if vg_stats.get("stroke_ratio", 0.0) <= AUTO_GLYPH_STROKE_SPARSE_RATIO:
                effective_mode = "raster"
            else:
                effective_mode = "hybrid"
            _flood_reason = (
                f"vector glyph flood — "
                f"{n_drawings} groups, "
                f"fill-only={vg_stats.get('fill_only_ratio', 0.0):.0%}, "
                f"tiny-rect={vg_stats.get('tiny_rect_ratio', 0.0):.0%}, "
                f"text_blocks={n_text_blocks}"
            )

        elif fill_art_flood:
            # Map / illustrated-art flood: dominated by filled decorative shapes
            # (garden beds, terrain fills, tree canopies, etc.) with few strokes.
            # Importing as vectors creates unusable geometry — use raster instead.
            # If a meaningful stroke layer exists, hybrid preserves those lines.
            if vg_stats.get("stroke_ratio", 0.0) > AUTO_GLYPH_STROKE_SPARSE_RATIO:
                effective_mode = "hybrid"
            else:
                effective_mode = "raster"
            _flood_reason = (
                f"fill-art flood — "
                f"{n_drawings} groups, "
                f"fill-only={vg_stats.get('fill_only_ratio', 0.0):.0%}, "
                f"strokes={vg_stats.get('stroke_ratio', 0.0):.0%} "
                f"(map/decorative PDF — vectors would be unusable geometry)"
            )

        elif (n_drawings > 3000 and n_images > 20
              and vg_stats.get("stroke_ratio", 1.0) <= 0.35):
            # GIS / topo PDF: dense imagery with sparse linework (low stroke ratio).
            # Garden/CAD maps with many strokes + tiled photos must stay vector/hybrid.
            effective_mode = "raster"
            _flood_reason = (
                f"GIS/topo map — {n_drawings} vector groups over "
                f"{n_images} embedded images "
                f"(stroke_ratio={vg_stats.get('stroke_ratio', 0.0):.0%})"
            )

        elif n_images > 0 and n_drawings > 0:
            # Has both images and vectors — hybrid gives best result
            effective_mode = "hybrid"

        else:
            effective_mode = "vector"

        _default_reasons = {
            "vector": "Standard vector content",
            "hybrid": "Vectors + embedded raster imagery",
            "raster": "Raster rendering selected",
        }
        auto_reason = _flood_reason or _default_reasons.get(effective_mode, "")
        opts.auto_resolved_mode = effective_mode
        opts.auto_reason = auto_reason

        if opts.verbose:
            if _flood_reason:
                _msg(
                    f"Page {page_num}: smart mode override — {_flood_reason}"
                )
            _msg(f"Page {page_num}: auto-detected mode = {effective_mode}"
                 + (" (use Import Mode = Vectors to override)"
                    if effective_mode == "raster" and _flood_reason else ""))

    auto_raster_text_overlay = _auto_raster_needs_text_overlay(
        effective_mode,
        n_text_blocks,
        opts,
    )
    if auto_raster_text_overlay:
        opts.auto_resolved_mode = "hybrid"
        opts.auto_reason = (
            str(opts.auto_reason or "Raster content strategy").rstrip()
            + "; requested text representation preserved"
        )

    if _progress_check_cancel():
        if progress:
            progress.close()
        _recompute_page_if_needed(fc_doc, opts)
        return top_group, None

    placed_full_page_raster_background = False
    full_page_raster_result = None

    # ── Raster-only mode, optionally with the separately requested text layer ──
    if effective_mode == "raster":
        _record_raster_page(opts, opts.auto_reason or "raster mode")
        _msg(f"Page {page_num}: rendering at {opts.raster_dpi} DPI (raster mode)")
        _progress_update(5, f"Rendering raster image at {opts.raster_dpi} DPI...")
        # When the requested text is delivered natively over this underlay, the underlay
        # must not carry the text as well: rasterized glyphs plus native glyphs is a
        # visible overprint, not a redundancy.
        full_page_raster_result = _import_page_as_raster(
            pdf_doc, page, page_num, page_h, opts, scale,
            top_group or fc_doc, fc_doc,
            suppress_text=bool(auto_raster_text_overlay))
        if auto_raster_text_overlay:
            placed_full_page_raster_background = True
            drawings = []
            n_drawings = 0
            effective_mode = "raster_text_overlay"
            _msg(
                f"Page {page_num}: raster background placed; rendering requested "
                f"{opts.text_mode} text representation"
            )
        else:
            _record_page_markups(
                opts, page, page_num, grouped=group_markups,
                drawing_match=page_drawing_markups, drawing_items=0, text_items=0,
                drawings_in_page_raster=True)
            if progress:
                progress.setValue(100)
                progress.close()
            _recompute_page_if_needed(fc_doc, opts)
            _msg(f"Page {page_num}: imported as raster image")
            return top_group, None

    # ── Hybrid mode: native vectors/text + per-image planes (R-C dedupe) ──
    # A full-page underlay would rasterize text, linework AND images, making
    # every natively delivered item exist twice. Hybrid therefore places only
    # the page's genuine embedded images, one ImagePlane per image block, in
    # the Embedded-images section below (placed_full_page_raster_background
    # stays False). Raster and raster_text_overlay modes keep the full-page
    # render — there the raster IS the content delivery.
    if effective_mode == "hybrid":
        _msg(
            f"Page {page_num}: hybrid — vectors and text deliver natively; "
            "embedded images placed individually (no full-page underlay)"
        )
        if opts.auto_resolved_mode == "hybrid":
            opts.auto_reason = (
                str(opts.auto_reason or "Vectors + embedded raster imagery").rstrip()
                + "; embedded images placed individually (no full-page underlay)"
            )
        # Fall through to vector import below

    # ── Legacy raster fallback (vectors mode, backwards compat) ──
    # A sparse drawing is still editable vector content. Only pages without
    # any drawing items can take this full-page scanned-PDF fallback.
    if effective_mode == "vector" and opts.raster_fallback and n_drawings == 0:
        tdict = raw_tdict if raw_tdict is not None else _page_text_dict(page, opts)
        n_text = sum(1 for b in tdict.get("blocks", []) if b.get("type") == 0)
        if n_text == 0:
            _msg(f"Page {page_num}: appears to be scanned/raster — "
                 f"rendering at {opts.raster_dpi} DPI")
            _progress_update(5, f"Rendering raster image at {opts.raster_dpi} DPI...")
            _record_raster_page(
                opts,
                "legacy_vector_raster_fallback: scanned/raster page"
            )
            full_page_raster_result = _import_page_as_raster(
                pdf_doc, page, page_num, page_h, opts, scale,
                top_group or fc_doc, fc_doc)
            if progress:
                progress.setValue(100)
                progress.close()
            _recompute_page_if_needed(fc_doc, opts)
            _msg(f"Page {page_num}: imported as raster image")
            return top_group, None

    # Vector geometry is built from here on. A page delivered as raster above
    # builds no fills, so it reports nothing about them.
    if not placed_full_page_raster_background:
        _record_clip_fill_issues(opts, page_num, page_clip_fill_issues)

    if (not placed_full_page_raster_background and opts.hatch_to_faces and not n_images
            and opts.hatch_mode in ("import", "group") and fitz is not None and isinstance(page, fitz.Page)):
        try:
            from .PDFVisibleStrokes import visible_strokes
        except ImportError:
            from PDFVisibleStrokes import visible_strokes
        try:
            drawings, occlusions = visible_strokes(page, drawings, fitz, map_dashes=opts.map_dashes)
            n_drawings = len(drawings)
            if occlusions:
                opts._report_extra.setdefault("source_stroke_occlusions", []).append(
                    {"page": page_num, "strokes": occlusions})
        except (AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            _warn(f"Could not resolve opaque stroke covers on page {page_num}: {exc}")

    # ── Hatch detection ──
    hatch_indices = set()
    hatch_drawings = []
    if opts.hatch_mode != "import" and n_drawings > 20:
        try:
            import PDFHatchDetector
            hatch_indices = PDFHatchDetector.detect(drawings)
            if hatch_indices:
                n_hatch = len(hatch_indices)
                if opts.verbose:
                    _msg(f"Page {page_num}: {n_hatch} hatch lines detected "
                         f"(mode: {opts.hatch_mode})")
                if opts.hatch_mode == "skip":
                    drawings = [d for i, d in enumerate(drawings)
                                if i not in hatch_indices]
                    n_drawings = len(drawings)
                elif opts.hatch_mode == "group":
                    hatch_drawings = [d for i, d in enumerate(drawings)
                                      if i in hatch_indices]
                    drawings = [d for i, d in enumerate(drawings)
                                if i not in hatch_indices]
                    n_drawings = len(drawings)
        except (RuntimeError, ValueError, TypeError, AttributeError, KeyError, IndexError) as e:
            _warn(f"Hatch detection failed: {e}")

    obj_count = 0
    # Masked images placed on this page; their display overlays come last.
    opts._pending_masked_images = []

    source_sha = str(getattr(opts, "_pdf_sha256", "") or _pdf_file_sha256(pdf_path))
    rect_order_plans = []
    if (not placed_full_page_raster_background and opts.import_text and opts.text_mode != "none"
            and opts.hatch_mode == "import" and opts.hatch_to_faces):
        try:
            from .PDFOpaqueRectOrderProof import plan_opaque_rectangles
        except ImportError:
            from PDFOpaqueRectOrderProof import plan_opaque_rectangles
        if _pdf_file_sha256(pdf_path) != source_sha:
            raise ValueError("Original PDF changed before rectangle-order source proof")
        rect_order_declined = []
        rect_order_plans = plan_opaque_rectangles(page, source_sha, declined=rect_order_declined)
        if _pdf_file_sha256(pdf_path) != source_sha:
            raise ValueError("Original PDF changed during rectangle-order source proof")
        _record_optional_analysis_declined(
            opts, page_num, "opaque_rectangle_paint_order", rect_order_declined)
    rect_order_by_seq = {plan["source_draw_order"]: plan for plan in rect_order_plans}
    image_order_plans = []
    if not opts.ignore_images and not placed_full_page_raster_background and n_images:
        try:
            from .PDFImagePaintOrderProof import plan_opaque_images
        except ImportError:
            from PDFImagePaintOrderProof import plan_opaque_images
        source_sha = str(getattr(opts, "_pdf_sha256", "") or _pdf_file_sha256(pdf_path))
        if _pdf_file_sha256(pdf_path) != source_sha:
            raise ValueError("Original PDF changed before image-order source proof")
        image_order_declined = []
        image_order_plans = plan_opaque_images(page, fitz, source_sha, declined=image_order_declined)
        if not opts.import_text or opts.text_mode == "none":
            image_order_plans = [plan for plan in image_order_plans if not plan["later_text"]]
        if _pdf_file_sha256(pdf_path) != source_sha:
            raise ValueError("Original PDF changed during image-order source proof")
        _record_optional_analysis_declined(
            opts, page_num, "image_paint_order", image_order_declined)
    opts._current_image_order_plans = image_order_plans
    image_order_strokes = {spec["source_draw_order"]: spec for plan in image_order_plans
                           for spec in plan["later_strokes"].values()}

    def _bind_image_order_stroke(obj, source_order):
        if source_order in image_order_strokes:
            obj.addProperty("App::PropertyString", "PDFImageOrderStrokeJSON", "PDF Source")
            obj.PDFImageOrderStrokeJSON = json.dumps(image_order_strokes[source_order], sort_keys=True)
        if source_order in rect_order_by_seq:
            obj.addProperty("App::PropertyString", "PDFOpaqueRectSourceJSON", "PDF Source")
            obj.PDFOpaqueRectSourceJSON = json.dumps(rect_order_by_seq[source_order], sort_keys=True)

    # Seconds left on this page for painting self-crossing fills by their rule.
    winding_fill_page_left = [WINDING_FILL_PAGE_SECONDS]

    # ── Heavy-page detection ──
    # When a page has a huge number of drawing groups or path operations,
    # automatically engage
    # safe-mode behavior: larger compound batches, throttled progress updates,
    # and guarded arc fitting.  This keeps vector import fully intact but
    # stops FreeCAD from drowning in per-object GUI overhead.
    _drawing_items = _drawing_work_item_count(drawings)
    _is_heavy = _is_heavy_vector_page(drawings, opts.heavy_page_threshold)
    if _is_heavy and opts.verbose:
        _msg(
            f"Page {page_num}: heavy page detected "
            f"({n_drawings} groups, {_drawing_items} path operations; "
            f"threshold {opts.heavy_page_threshold}) — engaging safe-mode batching"
        )

    # ── Compound batching state ──
    # Collect shapes in memory and commit them as Part::Compound objects
    # instead of one Part::Feature per wire.  This reduces GDI handle count
    # by ~batch_size× while keeping every vector path in the document.
    _batch_size = opts.compound_batch_size if opts.compound_batch_size > 0 else 0
    # Heavy pages get a larger batch to further reduce object count
    if _is_heavy and _batch_size:
        _batch_size = max(_batch_size, 500)
    # Batch by (parent, color, width, dash_style) so styling is preserved
    _batch_shapes: Dict[str, List] = {}   # style_key → list of shapes
    _batch_parents: Dict[str, object] = {}  # style_key → parent object
    _batch_styles: Dict[str, Tuple] = {}   # style_key → (stroke_rgb, fill_rgb, width, dashes)
    _batch_idx: Dict[str, int] = {}        # parent_key → compound index

    def _flush_batch(style_key: str = None, force: bool = False):
        """Flush accumulated shapes into Part::Compound objects."""
        nonlocal obj_count
        keys = [style_key] if style_key else list(_batch_shapes.keys())
        for key in keys:
            shapes = _batch_shapes.get(key, [])
            if not shapes:
                continue
            if not force and len(shapes) < _batch_size:
                continue
            parent = _batch_parents[key]
            parent_name = parent.Name if hasattr(parent, 'Name') else str(id(parent))
            idx = _batch_idx.get(parent_name, 0) + 1
            _batch_idx[parent_name] = idx
            stroke_rgb, fill_rgb, width, dashes = _batch_styles.get(key, (None, None, None, None))
            try:
                compound = _require_valid_drawing_shape(Part.makeCompound(shapes), "compound batch")
                obj = fc_doc.addObject("Part::Feature", f"Batch_{idx}")
                obj.Shape = compound
                _require_valid_drawing_shape(obj.Shape, "stored compound batch")
                _apply_style(obj, stroke_rgb, fill_rgb, width, dashes, opts)
                parent.addObject(obj)
                obj_count += 1
            except (RuntimeError, ValueError, TypeError) as e:
                # Fallback: create individually if compound fails
                _warn(f"Compound batch failed ({len(shapes)} shapes): {e}")
                for shp in shapes:
                    try:
                        obj = fc_doc.addObject("Part::Feature", "Wire")
                        obj.Shape = shp
                        _require_valid_drawing_shape(obj.Shape, "stored batch member")
                        _apply_style(obj, stroke_rgb, fill_rgb, width, dashes, opts)
                        parent.addObject(obj)
                        obj_count += 1
                    except (RuntimeError, ValueError, TypeError):
                        pass
            _batch_shapes[key] = []

    def _add_to_batch(shape, parent, stroke_rgb, fill_rgb, width, dashes, *, validated=False):
        """Add a shape to the batch or create immediately if batching disabled."""
        nonlocal obj_count
        if not validated:
            _require_valid_drawing_shape(shape, "batch input")
        if not _batch_size or path_group.get("seqno") in image_order_strokes:
            # No batching — original behavior
            obj = fc_doc.addObject("Part::Feature", "Wire")
            obj.Shape = shape
            _require_valid_drawing_shape(obj.Shape, "stored drawing stroke")
            _bind_image_order_stroke(obj, path_group.get("seqno"))
            _apply_style(obj, stroke_rgb, fill_rgb, width, dashes, opts)
            parent.addObject(obj)
            obj_count += 1
            return
        parent_name = parent.Name if hasattr(parent, 'Name') else str(id(parent))
        # Build a style key so shapes with different visual styles stay separate
        dash_key = tuple(dashes) if dashes else ()
        style_key = f"{parent_name}|{stroke_rgb}|{fill_rgb}|{width}|{dash_key}"
        if style_key not in _batch_shapes:
            _batch_shapes[style_key] = []
            _batch_parents[style_key] = parent
            _batch_styles[style_key] = (stroke_rgb, fill_rgb, width, dashes)
        _batch_shapes[style_key].append(shape)
        if len(_batch_shapes[style_key]) >= _batch_size:
            _flush_batch(style_key, force=True)

    # ── One bad drawing item: step down, never lose the page ──
    # Only DrawingGeometryFailure raised for one item is contained here. Host
    # faults (RuntimeError/OSError outside these sites) still roll back the run.
    def _step_down_failed_drawing(edges, is_closed, parent, stroke_rgb, fill_rgb,
                                  width, dashes):
        """Deliver one drawing item this host could not build as plain lines.

        The line colour is the stroke's, or the fill's when the path has no
        stroke. Returns the new object's name, or None when even plain lines
        cannot be built (non-finite source points, or the outline is refused):
        the item is then left out. Never raises a geometry error.
        """
        nonlocal obj_count
        line_rgb = stroke_rgb if stroke_rgb is not None else fill_rgb
        created = []
        try:
            outline = [edge for edge in (edges or []) if edge is not None]
            if not outline or _edges_have_nonfinite_points(outline):
                return None
            if is_closed:
                closer = _outline_closing_edge(outline)
                if closer is not None:
                    outline.append(closer)
            shape = _require_valid_drawing_shape(Part.makeCompound(outline), "step-down outline")
            obj = fc_doc.addObject("Part::Feature", "StepDownOutline")
            created.append(obj)
            obj.Shape = shape
            _require_valid_drawing_shape(obj.Shape, "stored step-down outline")
            _bind_image_order_stroke(obj, path_group.get("seqno"))
            _apply_style(obj, line_rgb, None, width, dashes, opts)
            parent.addObject(obj)
        except (DrawingGeometryFailure, RuntimeError, ValueError, TypeError, AttributeError):
            _discard_host_objects(fc_doc, created, parent)
            return None
        obj_count += 1
        return obj.Name

    def _note_item_failure(record, kind, error):
        """Accumulate one failed part of the current drawing item."""
        if record is None:
            record = {"kind": kind, "reasons": [], "parts_failed": 0,
                      "parts_not_drawn": 0, "created": []}
        record["parts_failed"] += 1
        reason = _geometry_failure_reason(error)
        if reason not in record["reasons"]:
            record["reasons"].append(reason)
        return record

    def _step_down_item_part(record, kind, error, edges, is_closed, parent,
                             stroke_rgb, fill_rgb, width, dashes):
        """One part of the current item failed: draw it as plain lines, or note it."""
        record = _note_item_failure(record, kind, error)
        name = _step_down_failed_drawing(edges, is_closed, parent, stroke_rgb, fill_rgb,
                                         width, dashes)
        if name:
            record["created"].append(name)
        else:
            record["parts_not_drawn"] += 1
        return record

    def _finish_item_step_down(record):
        """List the current drawing item once, however many of its parts failed."""
        created = list(record["created"])
        if not created:
            delivered = "skipped"
        elif record["parts_not_drawn"]:
            delivered = "partial"
        else:
            delivered = "outline"
        _record_degraded_geometry_item(opts, {
            "page_number": int(page_num),
            "source_paint_order": _finite_json(path_group.get("seqno")),
            "kind": record["kind"],
            "reason": _bounded_report_text("; ".join(record["reasons"]), 600),
            "delivered": delivered,
            "created_entity_ids": created,
            "parts_failed": int(record["parts_failed"]),
        })

    # ── Progress update frequency ──
    # On heavy pages, throttle to every 500 paths instead of 100.
    # This alone prevents thousands of Qt timer allocations that cause
    # the GDI handle exhaustion.
    _progress_interval = 500 if _is_heavy else 100

    # Update progress range now that we know the geometry count.
    # Layout: 0-9 = pre-analysis, 10-79 = geometry, 80-89 = text,
    #         90-95 = batching/cleanup, 96-100 = final placement.
    if progress:
        progress.setMaximum(100)
    _progress_update(10, f"Processing geometry... 0/{n_drawings}", "geometry")

    try:
        from .PDFStrokeFootprint import short_round_stroke, unclipped_capsules, bind_similarity_strokes, native_face
    except ImportError:
        from PDFStrokeFootprint import short_round_stroke, unclipped_capsules, bind_similarity_strokes, native_face
    stroke_footprints = {}
    if opts.assign_linewidth and any(short_round_stroke(row) is not None for row in drawings):
        page_bounds = page.rect
        if int(getattr(page, "rotation", 0)):
            page_bounds = page_bounds * page.derotation_matrix
        try:
            source_strokes = page.get_drawings(extended=True)
            stroke_footprints = bind_similarity_strokes(
                unclipped_capsules(source_strokes, page_bounds), source_strokes,
                page.get_svg_image(text_as_path=True),
            )
        except (AttributeError, TypeError, RuntimeError, ValueError):
            # No clipping proof: preserve the ordinary source centerline only.
            stroke_footprints = {}

    for pg_idx, path_group in enumerate(drawings):
        # Throttled progress updates — every 500 on heavy pages, 100 otherwise.
        # Each processEvents() call allocates Qt timers; doing it 19k× is
        # what exhausts Windows GDI handles.
        if (progress or getattr(opts, "progress_callback", None)) and pg_idx % _progress_interval == 0:
            geo_pct = 10 + int(69 * pg_idx / max(n_drawings, 1))
            _progress_update(
                geo_pct,
                f"Processing geometry... {pg_idx}/{n_drawings}",
                "geometry",
            )

        if path_group.get("type") == "tiling":
            if opts.hatch_mode == "group":
                hatch_drawings.append(path_group)
            elif opts.hatch_mode != "skip":
                obj_count += _add_tiling_pattern(
                    path_group, fc_doc,
                    _parent_for, opts, page_num, page_h, scale)
            continue
        items = path_group.get("items", [])
        if not items:
            continue

        # PyMuPDF may include clip/group container entries in drawing streams.
        # These are not visible edges and should never become CAD geometry.
        grp_type = str(path_group.get("type", "") or "").lower()
        if grp_type in {"clip", "group"}:
            continue

        stroke = path_group.get("color") or path_group.get("stroke")
        stroke_rgb = _composite_alpha(_optional_color(stroke), path_group.get("stroke_opacity"))
        fill = path_group.get("fill")
        fill_rgb = _composite_alpha(_optional_color(fill), path_group.get("fill_opacity"))
        close_path = path_group.get("closePath", False)
        width = _as_float(path_group.get("width") or path_group.get("lineWidth"))
        dashes, dash_phase = _parse_dashes(path_group.get("dashes"))  # noqa: F841 — dash_phase stored for QA/adapter use; FC DrawStyle has no phase param
        layer_name = path_group.get("oc") or path_group.get("layer")

        # ── Skip invisible / clipping paths ──
        # Paths with no stroke AND no fill are PDF clipping boundaries — they
        # define mask regions, not visible geometry.  Drawing them produces
        # large arcs/rectangles that extend beyond the page and clutter the view.
        if stroke is None and fill is None:
            continue

        # A collinear fill has no painted interior. Do not manufacture its
        # outline or send a zero-area face to OCC. Any actual stroke continues
        # through the original stroke path with its original close/cap rules.
        zero_ink_fill = _source_collinear_zero_ink_fill(path_group)
        if zero_ink_fill is not None:
            report_extra = dict(getattr(opts, "_report_extra", {}) or {})
            receipt = dict(zero_ink_fill,
                source_pdf_sha256=source_sha,
                source_page=int(page_num), source_page_height=float(page_h),
                coordinate_scale=float(scale), page_rotation_matrix=list(_page_matrix_values(opts)),
                flip_y=bool(opts.flip_y), source_stroke_present=stroke is not None)
            report_extra["source_zero_ink_fills"] = list(
                report_extra.get("source_zero_ink_fills", [])) + [receipt]
            opts._report_extra = report_extra
            fill, fill_rgb = None, None
            if stroke is None:
                continue

        # Bounds cannot distinguish background paint from a border, diagonal,
        # or large filled feature. Preserve every visible source drawing here.
        parent = _parent_for(stroke_rgb or fill_rgb, layer_name,
                             bool(path_group.get(_markups.MARKUP_KEY)))

        if "bcs_clipped_stroke_polygon" in path_group:
            obj_count += _add_clipped_stroke(
                path_group, fc_doc, parent, opts, page_num, page_h, scale, stroke_rgb)
            continue

        if opts.assign_linewidth:
            # A near-zero centerline with round caps is still a full-size ink
            # mark. GPU line widths are screen pixels and cannot preserve it
            # when zooming. Add its analytic footprint at the source plane;
            # the ordinary editable centerline continues through the code below.
            capsule = short_round_stroke(path_group)
            proof = stroke_footprints.get(path_group.get("seqno"))
            if capsule is not None and proof is not None and capsule == proof["capsule"]:
                shape = native_face(
                    capsule, lambda point: _to_fc(point, page_h, opts, scale), Part
                )
                expected_area = capsule["area"] * scale * scale
                if not math.isclose(shape.Area, expected_area, rel_tol=1e-7, abs_tol=1e-8):
                    raise RuntimeError("Round-cap ink footprint differs from source area")
                obj = fc_doc.addObject("Part::Feature", "PDF_Stroke_Ink")
                obj.Shape = shape
                obj.addProperty("App::PropertyString", "PDFStrokeFootprintJSON", "PDF Source")
                obj.PDFStrokeFootprintJSON = json.dumps(dict(
                    capsule, schema="bcs.freecad.stroke-footprint/1", page=page_num,
                    source_paint_order=path_group.get("seqno"), source_line_cap=1,
                    source_opacity=path_group.get("stroke_opacity", 1),
                    source_geometry_z=0., native_area=expected_area,
                    source_clip_bounds=proof["clip_bounds"],
                    source_blend_modes=proof["source_blend_modes"],
                    source_svg_stroke=proof["source_svg_stroke"],
                    centerline_import_policy="unchanged",
                ), sort_keys=True)
                obj.addProperty("App::PropertyBool", "PDFDisplayOnlyGeometry", "PDF Source")
                obj.PDFDisplayOnlyGeometry = True
                _apply_style(obj, None, stroke_rgb, None, None, opts)
                if obj.ViewObject is not None:
                    obj.ViewObject.DisplayMode = "Shaded"
                parent.addObject(obj)
                obj_count += 1

        if path_group.get("bcs_compound_clip_fill"):
            # This is one painted mask with counter holes. Independent faces
            # would fill its holes; source outlines must also bypass cleanup.
            obj = None
            try:
                shape = _compound_clip_fill_shape(path_group, page_h, opts, scale)
                obj = fc_doc.addObject("Part::Feature", "ClippedFill")
                obj.Shape = shape
                obj.addProperty("App::PropertyString", "PDFClipFillGroupId", "PDF Source")
                obj.PDFClipFillGroupId = str(path_group["bcs_clip_fill_group_id"])
                _apply_style(obj, None, fill_rgb, width, dashes, opts)
                parent.addObject(obj)
                obj_count += 1
            except ImportCancelled:
                raise
            except Exception as exc:
                # One mask this host cannot build costs that one fill, never the
                # page: it is left out (never drawn unmasked) and reported.
                if obj is not None:
                    try:
                        fc_doc.removeObject(obj.Name)
                    except Exception:
                        pass
                # Counted once, as this host's drop: what the core recorded for
                # the same fill (cut exactly, or flattened) is taken back first.
                superseded = [issue for issue in page_clip_fill_issues
                              if issue.get("seqno") == path_group.get("seqno")]
                _record_clip_fill_issues(opts, page_num, superseded, step=-1)
                _record_clip_fill_issues(
                    opts, page_num, [_host_clip_fill_issue(path_group, exc, superseded)])
            continue

        # Ordinary compound fills are one source paint, even without a clip.
        # Filling each contour independently would erase even-odd counters and
        # misinterpret nonzero winding. Keep original fs stroke paint separate.
        compound_fill_delivered = False
        # A drawing item that steps down: its failed parts and what was drawn.
        item_degrade = None
        # The compound fill could not be built: draw its outline instead.
        compound_step_down = False
        if ((opts.hatch_to_faces or opts.make_faces) and fill is not None
                and path_group.get("seqno") not in image_order_strokes):
            try:
                from .PDFSourceFill import SourceFillError, source_contours, build_compound_fill
            except ImportError:
                from PDFSourceFill import SourceFillError, source_contours, build_compound_fill
            compound_owned = []
            compound_counted = 0
            try:
                contours = source_contours(path_group, _parse_rect)
                # A closepath often leaves a zero-length line beside the real
                # outline. That dot is not a second contour, and treating it
                # as one used to reject the whole fill (then step it down to
                # an outline).
                if contours:
                    contours = tuple(
                        contour for contour in contours
                        if any(
                            command[0] != "l" or command[1] != command[-1]
                            for command in contour
                        )
                    )
                if contours is not None and len(contours) > 1:
                    compound_checks = 0
                    def check_compound_cancel(paint_index=pg_idx, drawing_count=n_drawings):
                        nonlocal compound_checks
                        compound_checks += 1
                        if compound_checks == 1 or compound_checks % 32 == 0:
                            _progress_update(
                                10 + int(69 * paint_index / max(drawing_count, 1)),
                                "Processing compound source fill...", "geometry")
                        if _progress_check_cancel():
                            raise ImportCancelled("Compound source fill cancelled")

                    shape, fill_receipt = build_compound_fill(
                        contours, path_group["even_odd"], Part,
                        lambda point: _to_fc(point, page_h, opts, scale),
                        scale, check_compound_cancel,
                    )
                    fill_receipt.update(
                        source_pdf_sha256=source_sha, source_page=int(page_num),
                        source_paint_order=path_group.get("seqno"),
                        source_fill_rgb=list(fill), delivered_fill_rgb=list(fill_rgb),
                        coordinate_scale=float(scale), source_page_height=float(page_h),
                        page_rotation_matrix=list(_page_matrix_values(opts)), flip_y=bool(opts.flip_y),
                    )
                    fill_receipt["created_entity_ids"] = []
                    if shape is not None:
                        obj = fc_doc.addObject("Part::Feature", "SourceCompoundFill")
                        compound_owned.append(obj)
                        obj.Shape = shape
                        _require_valid_drawing_shape(obj.Shape, "stored source compound fill")
                        _apply_style(obj, None, fill_rgb, None, None, opts)
                        parent.addObject(obj)
                        fill_receipt["created_entity_ids"] = [obj.Name]
                        obj.addProperty("App::PropertyString", "PDFSourceCompoundFillJSON", "PDF Source")
                        obj.PDFSourceCompoundFillJSON = json.dumps(fill_receipt, sort_keys=True)
                        if json.loads(obj.PDFSourceCompoundFillJSON) != fill_receipt:
                            raise DrawingGeometryFailure("Compound fill provenance was not retained")
                        obj_count += 1
                        compound_counted += 1
                        if _model3d_should_extrude(
                                opts, is_closed=True, fill=fill,
                                face_area=float(shape.Area), page_area=page_area_units):
                            solid = fc_doc.addObject("Part::Feature", "PDF_3D_Solid")
                            compound_owned.append(solid)
                            solid.Shape = shape.copy()
                            if not _extrude_model3d_obj(solid, opts):
                                raise DrawingGeometryFailure("Compound source fill extrusion failed")
                            _apply_style(solid, None, fill_rgb, None, None, opts)
                            parent.addObject(solid)
                            obj_count += 1
                            compound_counted += 1
                            opts._model3d_solids = int(getattr(opts, "_model3d_solids", 0) or 0) + 1
                    report_extra = dict(getattr(opts, "_report_extra", {}) or {})
                    report_extra.setdefault("source_compound_fill_delivery", []).append(fill_receipt)
                    opts._report_extra = report_extra
                    compound_fill_delivered = True
                    if path_group.get("type") == "f":
                        continue
                    # Original source edges below retain stroke width, dashes,
                    # closure and paint. A compound fs fill is never repeated.
                    fill_rgb = None
            except (SourceFillError, DrawingGeometryFailure) as exc:
                # One compound fill this host cannot build costs its fill, not
                # the page: what it created is removed, no fill receipt is kept,
                # and the source edges below draw its outline instead.
                failure = exc
                if isinstance(exc, SourceFillError):
                    failure = DrawingGeometryFailure("Compound source fill delivery failed: %s" % exc)
                    failure.__cause__ = exc
                _discard_host_objects(fc_doc, compound_owned, parent)
                obj_count -= compound_counted
                compound_step_down = True
                item_degrade = _note_item_failure(item_degrade, "compound_fill", failure)
                if stroke_rgb is None:
                    # The outline carries the fill's colour as its line colour.
                    stroke_rgb = fill_rgb
                fill_rgb = None

        # Cancel only a proved zero-area retraced fill bridge. Keep the source
        # path dictionary intact and construct its retained boundary exactly.
        source_fill_proof = None
        source_open_stroke_edges = None
        source_open_stroke_items = None
        if (fill is not None and not compound_fill_delivered and not compound_step_down
                and (opts.hatch_to_faces or (opts.make_faces and close_path))
                and path_group.get("seqno") not in image_order_strokes):
            items, source_fill_proof = _source_fill_without_retraced_bridge(path_group)
            if source_fill_proof is None and opts.hatch_to_faces:
                items, source_fill_proof = _source_closed_fill_boundary(path_group)
                if source_fill_proof is None:
                    items, source_fill_proof = _source_implicit_fill_boundary(path_group)
                if (source_fill_proof is not None and path_group.get("type") == "fs"
                        and source_fill_proof["policy"] in {
                            "close_connected_pdf_fill", "retain_exact_closed_pdf_fill"}):
                    source_open_stroke_items = path_group["items"]
        source_quad_stroke = (fill is None and stroke is not None
                              and any(item[0] == "qu" for item in items))
        preserve_source_edges = bool(path_group.get("bcs_preserve_source_edges") or source_fill_proof
                                     or any(item[0] == "qu" for item in items))

        # Build edges per sub-path
        current_pt: Optional[Vector] = None
        sub_edges: List = []
        wires_edges: List[List] = []
        if source_fill_proof is not None:
            # Closure was proved in source space. Never invent a closing edge.
            try:
                fill_edges = _source_fill_boundary_edges(items, page_h, opts, scale)
                if source_open_stroke_items is not None:
                    source_open_stroke_edges = _source_fill_boundary_edges(
                        source_open_stroke_items, page_h, opts, scale)
            except DrawingGeometryFailure as exc:
                if source_fill_proof["policy"] != "retain_exact_closed_pdf_fill":
                    raise
                # A source proof authorizes a request, not a refused host edge.
                # Keep this one fill out of certification and retain whatever
                # original outline the normal item fallback can actually build.
                item_degrade = _note_item_failure(item_degrade, "fill", exc)
                compound_step_down = True
                if stroke_rgb is None:
                    stroke_rgb = fill_rgb
                fill_rgb = None
                source_fill_proof = None
                source_open_stroke_edges = None
            else:
                wires_edges.append((fill_edges, close_path))

        subpath_origin = None

        def flush_sub(close_flag: bool, _wires=wires_edges):
            nonlocal sub_edges, current_pt, subpath_origin
            if sub_edges:
                _wires.append((sub_edges[:], close_flag))
            sub_edges = []
            current_pt = None
            subpath_origin = None

        def begin_segment(start, previous_end):
            nonlocal subpath_origin
            if _disconnected_stroke_starts_new_subpath(previous_end, start):
                # Any real gap starts a new stroke, so a page-sized X is two
                # wires instead of one refusal. A ring that already returned
                # to its own start is closed, including a gap smaller than the
                # 0.01 mm ring check.
                should_flush, closed = _subpath_break(previous_end, start, subpath_origin)
                if not should_flush and subpath_origin is not None:
                    try:
                        closed = _len2d(previous_end, subpath_origin) <= SUBPATH_BREAK_MM
                    except (AttributeError, TypeError, ValueError):
                        closed = False
                flush_sub(closed)
                subpath_origin = start
            elif subpath_origin is None:
                subpath_origin = start

        for item in (() if source_fill_proof is not None else items):
            kind = item[0]
            data = item[1:]

            if kind == "m":  # moveto
                flush_sub(False)
                x, y = _parse_point(data)
                current_pt = _to_fc((x, y), page_h, opts, scale)
                subpath_origin = current_pt

            elif kind == "l":  # lineto
                # PyMuPDF may give ('l', start_pt, end_pt) with BOTH points,
                # or ('l', end_pt) with just the destination.
                if len(data) >= 2 and _is_point(data[0]) and _is_point(data[1]):
                    # Two-point format: self-contained line segment
                    x0, y0 = _xy(data[0])
                    x1, y1 = _xy(data[1])
                    p_start = _to_fc((x0, y0), page_h, opts, scale)
                    p_end   = _to_fc((x1, y1), page_h, opts, scale)
                    begin_segment(p_start, current_pt)
                    seg = _len2d(p_start, p_end)
                    if seg > max(ZERO_TOL, opts.min_seg_len):
                        e = _edge_line(p_start, p_end)
                        if e:
                            sub_edges.append(e)
                    current_pt = p_end
                else:
                    # Single-point format: line from current_pt to destination
                    if current_pt is None:
                        continue
                    x, y = _parse_point(data)
                    p = _to_fc((x, y), page_h, opts, scale)
                    seg = _len2d(current_pt, p)
                    if seg > max(ZERO_TOL, opts.min_seg_len):
                        e = _edge_line(current_pt, p)
                        if e:
                            sub_edges.append(e)
                    current_pt = p

            elif kind == "c":  # cubic Bezier
                # PyMuPDF may give ('c', P0, P1, P2, P3) with 4 points
                # or ('c', P1, P2, P3) with 3 control/end points + implicit start
                if len(data) == 4 and all(_is_point(d) for d in data):
                    # Four-point format: all points explicit
                    x0, y0 = _xy(data[0])
                    x1, y1 = _xy(data[1])
                    x2, y2 = _xy(data[2])
                    x3, y3 = _xy(data[3])
                    p0 = _to_fc((x0, y0), page_h, opts, scale)
                    p1 = _to_fc((x1, y1), page_h, opts, scale)
                    p2 = _to_fc((x2, y2), page_h, opts, scale)
                    p3 = _to_fc((x3, y3), page_h, opts, scale)
                    begin_segment(p0, current_pt)
                    current_pt = p0  # set current in case it was None
                else:
                    if current_pt is None:
                        continue
                    try:
                        (x1, y1), (x2, y2), (x3, y3) = _parse_cubic(data)
                    except (TypeError, ValueError, IndexError):
                        continue
                    p0 = current_pt
                    p1 = _to_fc((x1, y1), page_h, opts, scale)
                    p2 = _to_fc((x2, y2), page_h, opts, scale)
                    p3 = _to_fc((x3, y3), page_h, opts, scale)

                if preserve_source_edges:
                    # Outlines beside exact clip masks must retain their
                    # actual cubic boundary, rather than a fitted circle or
                    # tessellation that can expose slivers around the fill.
                    curve = Part.BezierCurve()
                    curve.setPoles([p0, p1, p2, p3])
                    sub_edges.append(curve.toShape())
                    current_pt = p3
                    continue

                # Try arc reconstruction first
                arc = _arc_from_cubic(p0, p1, p2, p3, opts)
                if arc is not None:
                    e = _edge_arc(*arc)
                    if e is not None:
                        sub_edges.append(e)
                        current_pt = p3
                        continue

                # Fallback: linearize the cubic
                chord = max(ZERO_TOL, _len2d(p0, p3))
                N = max(4, min(opts.max_bezier_segments,
                               int(math.ceil(chord / max(ZERO_TOL, opts.curve_step_mm)))))
                prev = p0
                for i in range(1, N + 1):
                    t = i / float(N)
                    q = _bezier_point(p0, p1, p2, p3, t)
                    if _len2d(prev, q) > max(ZERO_TOL, opts.min_seg_len):
                        e = _edge_line(prev, q)
                        if e:
                            sub_edges.append(e)
                    prev = q
                current_pt = p3

            elif kind == "v":  # quadratic Bezier  (PDF rare but possible)
                if current_pt is None:
                    continue
                try:
                    (cx, cy), (ex, ey) = _parse_quad(data)
                except (TypeError, ValueError, IndexError):
                    continue
                p0 = current_pt
                # Promote quadratic to cubic:  CP1 = P0 + 2/3*(C-P0),  CP2 = P + 2/3*(C-P)
                ctrl = _to_fc((cx, cy), page_h, opts, scale)
                end  = _to_fc((ex, ey), page_h, opts, scale)
                cp1 = p0 + (ctrl - p0) * (2.0 / 3.0)
                cp2 = end + (ctrl - end) * (2.0 / 3.0)
                # Reuse cubic logic
                chord = max(ZERO_TOL, _len2d(p0, end))
                N = max(4, min(opts.max_bezier_segments,
                               int(math.ceil(chord / max(ZERO_TOL, opts.curve_step_mm)))))
                prev = p0
                for i in range(1, N + 1):
                    t = i / float(N)
                    q = _bezier_point(p0, cp1, cp2, end, t)
                    if _len2d(prev, q) > max(ZERO_TOL, opts.min_seg_len):
                        e = _edge_line(prev, q)
                        if e:
                            sub_edges.append(e)
                    prev = q
                current_pt = end

            elif kind == "y":  # curveto with final point == control point 2
                if current_pt is None:
                    continue
                try:
                    (x1, y1), (x3, y3) = _parse_quad(data)
                except (TypeError, ValueError, IndexError):
                    continue
                p0 = current_pt
                p1 = _to_fc((x1, y1), page_h, opts, scale)
                p3 = _to_fc((x3, y3), page_h, opts, scale)
                p2 = p3  # control point 2 == endpoint for 'y' command
                chord = max(ZERO_TOL, _len2d(p0, p3))
                N = max(4, min(opts.max_bezier_segments,
                               int(math.ceil(chord / max(ZERO_TOL, opts.curve_step_mm)))))
                prev = p0
                for i in range(1, N + 1):
                    t = i / float(N)
                    q = _bezier_point(p0, p1, p2, p3, t)
                    if _len2d(prev, q) > max(ZERO_TOL, opts.min_seg_len):
                        e = _edge_line(prev, q)
                        if e:
                            sub_edges.append(e)
                    prev = q
                current_pt = p3

            elif kind == "qu":  # source quadrilateral, including optimized strokes
                flush_sub(False)
                try:
                    if len(data) != 1:
                        raise ValueError("Quadrilateral must have four source corners")
                    quad = data[0]
                    points = [_to_fc(_finite_source_tuple(point, 2, "drawing.quad"), page_h, opts, scale)
                              for point in (quad.ul, quad.ur, quad.lr, quad.ll)]
                    edges = [_edge_line(a, b) for a, b in zip(points, points[1:] + points[:1], strict=True)]
                    if any(edge is None for edge in edges):
                        raise ValueError("Quadrilateral source edge was not built")
                except (RuntimeError, AttributeError, TypeError, ValueError) as exc:
                    # A quadrilateral with unusable corners has nothing to draw
                    # as lines either: it is left out and listed, never invented.
                    failure = DrawingGeometryFailure("Native source quadrilateral construction failed")
                    failure.__cause__ = exc
                    item_degrade = _note_item_failure(item_degrade, "quad", failure)
                    item_degrade["parts_not_drawn"] += 1
                    continue
                wires_edges.append((edges, True))

            elif kind == "re":  # rectangle
                flush_sub(False)
                x, y, w, h = _parse_rect(data)
                if abs(w) < ZERO_TOL or abs(h) < ZERO_TOL:
                    continue
                c1 = _to_fc((x, y), page_h, opts, scale)
                c2 = _to_fc((x + w, y), page_h, opts, scale)
                c3 = _to_fc((x + w, y + h), page_h, opts, scale)
                c4 = _to_fc((x, y + h), page_h, opts, scale)
                edges = [_edge_line(c1, c2), _edge_line(c2, c3),
                         _edge_line(c3, c4), _edge_line(c4, c1)]
                edges = [e for e in edges if e is not None]
                wires_edges.append((edges, True))

            elif kind == "h":  # closePath
                flush_sub(True)
            # else: unknown command — silently skip

        # Flush any remaining sub-path. A PDF fill closes every subpath
        # implicitly; only the stroke depends on the explicit close flag.
        flush_sub(close_path or _fill_subpath_returns_to_start(
            fill_rgb, sub_edges, current_pt, subpath_origin))

        # Post-process: detect polyline arcs and replace with true Part::Arc.
        # On heavy pages, guard arc fitting — only attempt on candidate chains
        # with a reasonable edge count.  Giant polyline runs (>64 edges) on
        # monster PDFs are almost certainly contour lines or map features, not
        # arcs from a CAD exporter.  The arc fitter still runs; it just skips
        # chains that are obviously not arc candidates.
        if opts.detect_arcs and not preserve_source_edges:
            processed = []
            for edges, is_closed in wires_edges:
                if _is_heavy and len(edges) > 200:
                    # Heavy-page guard: skip arc fitting on very long chains.
                    # Raised from 64 to 200 to preserve arc accuracy on complex
                    # shop drawings while still protecting against map contours.
                    processed.append((edges, is_closed))
                else:
                    new_edges = _polyline_edges_to_arcs(edges, opts)
                    processed.append((new_edges, is_closed))
            wires_edges = processed

        # Create FreeCAD objects from collected edges
        for edges, is_closed in wires_edges:
            want_face = (source_fill_proof is not None
                         or (opts.hatch_to_faces and fill is not None)
                         or (opts.make_faces and is_closed))
            # An open stroke that also carries a fill is not a face. Forcing
            # one used to fail the item ("open boundary") and step it down
            # to an outline even though the line itself is fine.
            # The line is still delivered as itself, but the fill it carries
            # is not painted, so it is listed like any other stepped-down
            # item (deliver, step down, report).
            open_fill_unpainted = False
            if source_fill_proof is None and not is_closed:
                open_fill_unpainted = bool(want_face and fill is not None)
                want_face = False
            if compound_fill_delivered or source_quad_stroke or compound_step_down:
                want_face = False
                open_fill_unpainted = False
            if path_group.get("seqno") in image_order_strokes:
                # Source-qualified later paint is a stroke; an invisible fs
                # fill must not acquire an opaque native face above the image.
                want_face = False
                open_fill_unpainted = False
            if _batch_size and not want_face and not compound_step_down and not open_fill_unpainted:
                # Batch wires into compounds to reduce GDI handle count
                try:
                    try:
                        wire = Part.Wire(edges)
                        if is_closed and not wire.isClosed():
                            if wire.Vertexes:
                                p0 = wire.Vertexes[0].Point
                                pN = wire.Vertexes[-1].Point
                                if _len2d(_v(p0.x, p0.y), _v(pN.x, pN.y)) > ZERO_TOL:
                                    closer = Part.LineSegment(pN, p0).toShape()
                                    wire = Part.Wire(edges + [closer])
                    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                        raise DrawingGeometryFailure("Native drawing stroke construction failed") from exc
                    _require_valid_drawing_shape(wire, "batch input")
                except DrawingGeometryFailure as exc:
                    item_degrade = _step_down_item_part(
                        item_degrade, "stroke", exc, edges, is_closed, parent,
                        stroke_rgb, fill_rgb, width, dashes)
                    continue
                try:
                    _add_to_batch(wire, parent, stroke_rgb, fill_rgb, width, dashes, validated=True)
                except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    raise DrawingGeometryFailure("Native drawing stroke construction failed") from exc
            else:
                # Faces and non-batchable shapes: create individually. Every
                # object this item creates is owned, so a refused item leaves
                # nothing half-built behind before it steps down.
                owned = []
                owned_counted = 0
                winding_receipt = None
                visual_receipt, visual_reason = None, ""
                try:
                    try:
                        obj = _make_shape_obj(edges, False if source_fill_proof is not None else is_closed,
                                              make_face=want_face, fc_doc=fc_doc)
                    except DrawingGeometryFailure as face_failure:
                        # A closed fill boundary that crosses or retraces
                        # itself has no valid OCC face, but PDF still paints
                        # it by its fill rule. Anything else steps down.
                        if not (want_face and is_closed and source_fill_proof is None
                                and fill_rgb is not None
                                and type(path_group.get("even_odd")) is bool):
                            raise
                        winding_started = time.monotonic()
                        try:
                            try:
                                obj, winding_receipt = _make_winding_fill_obj(
                                    edges, path_group["even_odd"], fc_doc, face_failure, _progress_check_cancel,
                                    budget_s=min(WINDING_FILL_ITEM_SECONDS, winding_fill_page_left[0]))
                            finally:
                                winding_fill_page_left[0] -= time.monotonic() - winding_started
                        except DrawingGeometryFailure as winding_failure:
                            # Refused by the painter (work limits, or cells it
                            # cannot prove): a closed source curve is still drawn
                            # by its fill rule as a display-only polygonal fill,
                            # reported as a step-down. Built from the whole source
                            # paint, so only for its single subpath. Otherwise, or
                            # when that cannot be built, it steps down as before.
                            # It shares the page's self-crossing fill time: once
                            # that is used up, a heavy page steps the rest down
                            # rather than risk its import timeout.
                            if len(wires_edges) != 1 or not winding_fill_page_left[0] > 0:
                                raise
                            visual_started = time.monotonic()
                            try:
                                obj, visual_receipt = _make_visual_fill_obj(
                                    path_group, fc_doc, lambda point: _to_fc(point, page_h, opts, scale),
                                    scale, source_sha, page_num)
                            finally:
                                winding_fill_page_left[0] -= time.monotonic() - visual_started
                            if obj is None:
                                raise
                            visual_reason = _geometry_failure_reason(winding_failure)
                    if obj is not None:
                        owned.append(obj)
                        if source_fill_proof is not None:
                            _attach_source_fill_boundary(obj, source_fill_proof, page_num, page_h,
                                                         opts, scale, pdf_path)
                        _bind_image_order_stroke(obj, path_group.get("seqno"))
                        fill_only_boundary = winding_receipt is not None or visual_receipt is not None or (
                            source_fill_proof is not None
                            and source_fill_proof["policy"] in {
                                "close_connected_pdf_fill", "retain_exact_closed_pdf_fill"})
                        _apply_style(obj, None if fill_only_boundary else stroke_rgb, fill_rgb,
                                     None if fill_only_boundary else width, None if fill_only_boundary else dashes, opts)
                        parent.addObject(obj)
                        obj_count += 1
                        owned_counted += 1
                        if (winding_receipt is not None or visual_receipt is not None) and stroke_rgb is not None:
                            # The painted cells' (or polygons') outline is not
                            # the source path. The original edges stay the
                            # stroke, closed exactly as an ordinary stroke of
                            # this subpath.
                            stroke_obj = _make_shape_obj(edges, is_closed, False, fc_doc)
                            owned.append(stroke_obj)
                            _apply_style(stroke_obj, stroke_rgb, None, width, dashes, opts)
                            parent.addObject(stroke_obj)
                            obj_count += 1
                            owned_counted += 1
                        if source_open_stroke_edges is not None:
                            stroke_obj = _make_shape_obj(source_open_stroke_edges, False, False, fc_doc)
                            owned.append(stroke_obj)
                            stroke_proof = dict(source_fill_proof, policy="retain_open_pdf_stroke")
                            _attach_source_fill_boundary(stroke_obj, stroke_proof, page_num, page_h,
                                                         opts, scale, pdf_path)
                            _apply_style(stroke_obj, stroke_rgb, None, width, dashes, opts)
                            parent.addObject(stroke_obj)
                            obj_count += 1
                            owned_counted += 1
                        try:
                            face_area = float(getattr(obj.Shape, "Area", 0.0) or 0.0)
                        except (AttributeError, TypeError, ValueError):
                            face_area = 0.0
                        if (not compound_fill_delivered and not compound_step_down
                                and winding_receipt is None and visual_receipt is None and _model3d_should_extrude(
                            opts,
                            is_closed=is_closed,
                            fill=fill,
                            face_area=abs(face_area),
                            page_area=page_area_units,
                        )):
                            solid = _make_model3d_obj(edges, fc_doc=fc_doc)
                            if solid is not None and _extrude_model3d_obj(solid, opts):
                                _apply_style(solid, stroke_rgb, fill_rgb, width, dashes, opts)
                                parent.addObject(solid)
                                obj_count += 1
                                opts._model3d_solids = int(getattr(opts, "_model3d_solids", 0) or 0) + 1
                except DrawingGeometryFailure as exc:
                    _discard_host_objects(fc_doc, owned, parent)
                    obj_count -= owned_counted
                    kind = ("fill" if fill is not None else "face") if want_face else "stroke"
                    item_degrade = _step_down_item_part(
                        item_degrade, kind, exc, edges, is_closed, parent,
                        stroke_rgb, fill_rgb, width, dashes)
                else:
                    if winding_receipt is not None:
                        _record_winding_rule_fill(opts, page_num, path_group, obj, winding_receipt)
                    if visual_receipt is not None:
                        _record_degraded_geometry_item(opts, {
                            "page_number": int(page_num),
                            "source_paint_order": _finite_json(path_group.get("seqno")),
                            "kind": "fill",
                            "reason": _bounded_report_text(
                                "%s; original winding rule rendered with polygonal curves" % visual_reason, 600),
                            "delivered": "polygonal_fill",
                            "created_entity_ids": [obj.Name],
                            "parts_failed": 1,
                        })
                    if compound_step_down and obj is not None:
                        item_degrade["created"].append(obj.Name)
                    if open_fill_unpainted and obj is not None:
                        # Built on its own (not batched) so the report can
                        # name the line that stands in for the fill.
                        item_degrade = _note_item_failure(item_degrade, "fill", DrawingGeometryFailure(
                            "Native drawing fill boundary is not closed, so no face was built"))
                        item_degrade["created"].append(obj.Name)

        if item_degrade is not None:
            _finish_item_step_down(item_degrade)

    # ── Flush remaining batched shapes ──
    if _batch_size:
        total_pending = sum(len(v) for v in _batch_shapes.values())
        n_style_keys = len([k for k, v in _batch_shapes.items() if v])
        if total_pending > 0:
            _progress_update(80, f"Building compound 1/{n_style_keys}...", "geometry")
        _flush_idx = 0
        for _fk in list(_batch_shapes.keys()):
            if _batch_shapes.get(_fk):
                _flush_idx += 1
                if n_style_keys > 1:
                    _progress_update(
                        80 + int(5 * _flush_idx / max(n_style_keys, 1)),
                        f"Building compound {_flush_idx}/{n_style_keys}...",
                        "geometry",
                    )
                if _progress_check_cancel():
                    _recompute_page_if_needed(fc_doc, opts)
                    return top_group, None
                _flush_batch(_fk, force=True)
        if opts.verbose:
            total_batches = sum(_batch_idx.values())
            _msg(f"Page {page_num}: geometry batched into {total_batches} "
                 f"compound(s) (batch_size={_batch_size})")

    text_entity_info = None

    # ── Text import ──
    if opts.import_text and opts.text_mode != "none":
        _progress_update(86, "Importing text...", "text")

        if _progress_check_cancel():
            _recompute_page_if_needed(fc_doc, opts)
            return top_group, None
        text_group = _make_group(top_group or fc_doc, "Text", fc_doc)
        try:
            if raw_tdict is None:
                raw_tdict = _page_text_dict(page, opts)
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
            attempt = {
                "source_item_id": "p%d:page" % int(page_num),
                "requested_type": str(opts.text_mode),
                "attempted_type": str(opts.text_mode),
                "final_type": None,
                "outcome": "failed",
                "reason": "source_text_extraction_failed",
                "created_entity_ids": [],
                "removed_entity_ids": [],
                "cleanup_complete": True,
                "evidence": {
                    "exception": "%s: %s" % (exc.__class__.__name__, exc)
                },
            }
            opts.text_delivery_attempts.append(attempt)
            raise TextRepresentationFailure(
                "Source text extraction failed for page %d" % int(page_num),
                attempt,
            ) from exc

        pdf_sha256 = str(getattr(opts, "_pdf_sha256", "") or "")
        if re.fullmatch(r"[0-9a-f]{64}", pdf_sha256) is None:
            pdf_sha256 = _pdf_file_sha256(pdf_path)
            opts._pdf_sha256 = pdf_sha256
        text_entity_info = _render_canonical_text_items(
            pdf_doc=pdf_doc,
            page=page,
            pdf_path=pdf_path,
            page_num=int(page_num),
            page_h=float(page_h),
            page_w=float(page.rect.width),
            scale=float(scale),
            fc_doc=fc_doc,
            parent_group=text_group,
            opts=opts,
            pdf_sha256=pdf_sha256,
            raw_tdict=raw_tdict,
            markup_parent=_markup_parent if group_markups else None,
        )
        if int(text_entity_info.get("source_item_count", 0) or 0) <= 0:
            requested = _normalize_requested_text_type(str(opts.text_mode or ""))
            page_source_id = "p%d:page" % int(page_num)
            if full_page_raster_result is None:
                full_page_raster_result = _import_page_as_raster(
                    pdf_doc,
                    page,
                    page_num,
                    page_h,
                    opts,
                    scale,
                    text_group,
                    fc_doc,
                )
                placed_full_page_raster_background = True
            raster_ids = list(
                full_page_raster_result.get("created_entity_ids") or []
            )
            if not raster_ids:
                raise TextRepresentationFailure(
                    "Raster fallback produced no verified page entity",
                    {
                        "source_item_id": page_source_id,
                        "requested_type": requested,
                        "attempted_type": "raster",
                        "final_type": None,
                        "outcome": "failed",
                        "reason": "empty_verified_raster_result",
                        "created_entity_ids": [],
                        "removed_entity_ids": [],
                        "cleanup_complete": True,
                    },
                )
            if requested != "raster":
                proof = {
                    "item_specific_proven_impossible": True,
                    "importer_identity": FREECAD_TEXT_IMPORTER_IDENTITY,
                    "pdf_sha256": pdf_sha256,
                    "page_number": int(page_num),
                    "source_item_id": page_source_id,
                    "requested_type": requested,
                    "attempted_type": requested,
                    "reason_code": "no_source_text_items",
                    "evidence": {
                        "text_dictionary_present": isinstance(raw_tdict, dict),
                        "canonical_source_item_count": 0,
                    },
                    "attempted_types": [requested],
                    "attempted_source_results": [
                        {
                            "source": "pymupdf_text_dictionary",
                            "outcome": "not_found",
                            "pdf_sha256": pdf_sha256,
                            "page_number": int(page_num),
                        }
                    ],
                    "attempted_sources_complete": True,
                    "created_entity_ids": [],
                    "removed_entity_ids": [],
                    "cleanup_complete": True,
                }
                impossible_attempt = {
                    "source_item_id": page_source_id,
                    "requested_type": requested,
                    "attempted_type": requested,
                    "final_type": None,
                    "outcome": "proven_impossible",
                    "reason": "no_source_text_items",
                    "reason_code": "no_source_text_items",
                    "created_entity_ids": [],
                    "removed_entity_ids": [],
                    "cleanup_complete": True,
                    "proof": proof,
                }
                opts.text_delivery_attempts.append(impossible_attempt)
                _record_text_mode_fallback(
                    opts,
                    requested=requested,
                    delivered="raster",
                    reason="proof_gated:%s:no_source_text_items" % requested,
                    count=1,
                    source_item_id=page_source_id,
                    proof=proof,
                )
            verified_attempt = {
                "source_item_id": page_source_id,
                "requested_type": requested,
                "attempted_type": "raster",
                "final_type": "raster",
                "outcome": "verified",
                "reason": "verified full-page raster for page without source text items",
                "created_entity_ids": raster_ids,
                "removed_entity_ids": [],
                "cleanup_complete": True,
                "evidence": dict(full_page_raster_result.get("evidence") or {}),
            }
            opts.text_delivery_attempts.append(verified_attempt)
            _record_text_delivery(opts, "raster_text_patch", len(raster_ids))
            text_entity_info = {
                "entity_type": "raster",
                "count": len(raster_ids),
                "source_item_count": 0,
                "source_item_ids": [page_source_id],
                "font_rendered": False,
                "examples": [],
                "attempts": [verified_attempt],
            }
        obj_count += int(
            text_entity_info.get(
                "host_entity_count",
                text_entity_info.get("count", 0),
            )
            or 0
        )
        _progress_update(
            89,
            "Rendering %s (%d source items)..."
            % (opts.text_mode, text_entity_info["source_item_count"]),
        )

    # ── Build hatch group (if group mode) ──
    if hatch_drawings and opts.hatch_mode == "group":
        try:
            # Hatch-like rows a PDF markup painted keep the hidden Hatching
            # treatment, in a Hatching group inside PDF MARKUPS.
            hatch_groups = {False: _make_group(top_group or fc_doc, "Hatching", fc_doc)}
            for _pg_idx, path_group in enumerate(hatch_drawings):
                if path_group.get("type") == "tiling":
                    obj_count += _add_tiling_pattern(
                        path_group, fc_doc,
                        lambda color, layer: hatch_group, opts, page_num, page_h, scale)
                    continue
                items = path_group.get("items", [])
                if not items:
                    continue
                markup_hatch = bool(group_markups and path_group.get(_markups.MARKUP_KEY))
                if markup_hatch not in hatch_groups:
                    hatch_groups[markup_hatch] = _make_group(_markup_parent(), "Hatching", fc_doc)
                hatch_group = hatch_groups[markup_hatch]
                stroke = path_group.get("color") or path_group.get("stroke")
                stroke_rgb = _composite_alpha(_optional_color(stroke), path_group.get("stroke_opacity"))
                if "bcs_clipped_stroke_polygon" in path_group:
                    obj_count += _add_clipped_stroke(
                        path_group, fc_doc, hatch_group, opts, page_num, page_h, scale, stroke_rgb)
                    continue
                current_pt = None
                sub_edges = []
                for item in items:
                    kind = item[0]
                    data = item[1:]
                    if kind == "m":
                        if sub_edges:
                            try:
                                wire = Part.Wire(sub_edges)
                                obj = fc_doc.addObject("Part::Feature", "Hatch")
                                obj.Shape = wire
                                hatch_group.addObject(obj)
                                _apply_style(obj, stroke_rgb, None, None, None, opts)
                                obj_count += 1
                            except (RuntimeError, ValueError, TypeError, AttributeError):
                                pass
                            sub_edges = []
                        pt = data[0] if data else None
                        if pt and hasattr(pt, 'x'):
                            current_pt = _to_fc((pt.x, pt.y), page_h, opts, scale)
                    elif kind == "l":
                        if len(data) >= 2 and _is_point(data[0]) and _is_point(data[1]):
                            p_start = _to_fc((_xy(data[0])), page_h, opts, scale)
                            p_end = _to_fc((_xy(data[1])), page_h, opts, scale)
                        else:
                            pt = data[0] if data else None
                            if current_pt is not None and pt and hasattr(pt, 'x'):
                                p_start = current_pt
                                p_end = _to_fc((pt.x, pt.y), page_h, opts, scale)
                            else:
                                continue
                        seg = _len2d(p_start, p_end)
                        if seg > ZERO_TOL:
                            e = _edge_line(p_start, p_end)
                            if e:
                                sub_edges.append(e)
                        current_pt = p_end
                if sub_edges:
                    try:
                        wire = Part.Wire(sub_edges)
                        obj = fc_doc.addObject("Part::Feature", "Hatch")
                        obj.Shape = wire
                        hatch_group.addObject(obj)
                        _apply_style(obj, stroke_rgb, None, None, None, opts)
                        obj_count += 1
                    except (RuntimeError, ValueError, TypeError):
                        pass
            # Default hatching to hidden
            for hatch_group in hatch_groups.values():
                try:
                    if hasattr(hatch_group, "ViewObject"):
                        hatch_group.ViewObject.Visibility = False
                except (AttributeError, RuntimeError):
                    pass
            if opts.verbose:
                _msg(f"Page {page_num}: {len(hatch_drawings)} hatch lines → "
                     f"Hatching group (hidden)")
        except (RuntimeError, ValueError, TypeError, AttributeError, IndexError) as e:
            _warn(f"Hatch group creation failed: {e}")

    # ── Embedded images (one verified ImagePlane per image instance) ──
    if not opts.ignore_images and not placed_full_page_raster_background:
        try:
            obj_count += _import_embedded_images_as_planes(
                pdf_doc, page, page_num, page_h, opts, scale,
                top_group or fc_doc, fc_doc,
                markup_parent=_markup_parent if group_markups else None)
        except ImportCancelled:
            raise
        except (RuntimeError, OSError, ValueError, TypeError, AttributeError) as e:
            _warn(f"Image import failed: {e}")
            # Not only a console line: the report says pictures are missing.
            _record_degraded_picture_item(opts, {
                "page_number": int(page_num),
                "source_paint_order": None,
                "kind": "embedded_images",
                "delivered": "skipped",
                "reason": "pictures not delivered (some or all embedded pictures on "
                          "this page were not placed): %s: %s" % (type(e).__name__, e),
                "editable_geometry_kept": False,
            })

    if rect_order_plans:
        try:
            from .PDFOpaqueRectOrder import apply_rectangle_order
        except ImportError:
            from PDFOpaqueRectOrder import apply_rectangle_order
        rect_displays = apply_rectangle_order(
            page, rect_order_plans, pdf_path=pdf_path, source_sha256=source_sha,
            objects=[obj for obj in fc_doc.Objects if obj.Name not in page_existing_object_names],
            attempts=list(getattr(opts, "text_delivery_attempts", [])),
            mapper=lambda point: _to_fc(point, page_h, opts, scale),
        )
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        report_extra["source_opaque_rectangle_displays"] = list(
            report_extra.get("source_opaque_rectangle_displays", [])) + rect_displays
        opts._report_extra = report_extra

    if image_order_plans:
        try:
            from .PDFImagePaintOrder import apply_image_order
        except ImportError:
            from PDFImagePaintOrder import apply_image_order
        image_displays = apply_image_order(
            page, image_order_plans, pdf_path=pdf_path, source_sha256=source_sha,
            doc=fc_doc, objects=[obj for obj in fc_doc.Objects if obj.Name not in page_existing_object_names],
            attempts=list(getattr(opts, "text_delivery_attempts", [])),
            mapper=lambda point: _to_fc(point, page_h, opts, scale), fitz=fitz,
        )
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        report_extra["source_image_order_displays"] = list(
            report_extra.get("source_image_order_displays", [])
        ) + image_displays
        opts._report_extra = report_extra

    def _display_parent(source_paint_order):
        """A display-only overlay of a PDF markup sits in PDF MARKUPS with its source."""
        if group_markups and source_paint_order in markup_paint_orders:
            return _markup_parent()
        return top_group or fc_doc

    # Final source annotation paints belong above earlier native text. Their
    # display depth is independent of the preserved source-plane geometry.
    if not placed_full_page_raster_background and drawings:
        try:
            from .PDFLatePaint import apply_final_paints
        except ImportError:
            from PDFLatePaint import apply_final_paints
        late_paint = apply_final_paints(
            page, page_number=int(page_num), pdf_sha256=str(getattr(opts, "_pdf_sha256", "") or _pdf_file_sha256(pdf_path)),
            doc=fc_doc, parent=top_group or fc_doc,
            objects=[obj for obj in fc_doc.Objects if obj.Name not in page_existing_object_names],
            mapper=lambda point: _to_fc(point, page_h, opts, scale), scale=scale,
            parent_for=_display_parent,
        )
        opts._final_source_paint_displays = list(getattr(opts, "_final_source_paint_displays", [])) + late_paint

    if not placed_full_page_raster_background and stroke_footprints and opts.hatch_mode == "import":
        try:
            from .PDFNonTextComposite import apply_composites
            from .PDFNonTextCompositeProof import multiply_modes
        except ImportError:
            from PDFNonTextComposite import apply_composites
            from PDFNonTextCompositeProof import multiply_modes
        pictures_not_delivered: List[Dict[str, Any]] = []
        composite_displays = apply_composites(
            page, stroke_footprints, pdf_path=pdf_path,
            source_sha256=str(getattr(opts, "_pdf_sha256", "") or _pdf_file_sha256(pdf_path)),
            page_number=int(page_num), doc=fc_doc, parent=top_group or fc_doc,
            objects=[obj for obj in fc_doc.Objects if obj.Name not in page_existing_object_names],
            mapper=lambda point: _to_fc(point, page_h, opts, scale),
            asset_dir=_raster_asset_dir(), fitz=fitz,
            remaining_pixels=max(0, 64_000_000-int(getattr(opts, "_nontext_composite_pixels", 0))),
            undelivered=pictures_not_delivered,
            parent_for=_display_parent,
        )
        for picture in pictures_not_delivered:
            _record_degraded_picture_item(opts, picture)
        opts._nontext_composite_pixels = int(getattr(opts, "_nontext_composite_pixels", 0)) + sum(
            row["pixels"]["width"] * row["pixels"]["height"] for row in composite_displays
        )
        obj_count += len(composite_displays)
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        report_extra["nontext_source_composite_displays"] = list(
            report_extra.get("nontext_source_composite_displays", [])
        ) + composite_displays
        applied_orders = {row["recipe"]["source_paint_order"] for row in composite_displays}
        # A picture that was qualified but could not be placed is listed in
        # picture_items_degraded with its own reason, not as unsupported.
        applied_orders |= {row.get("source_paint_order") for row in pictures_not_delivered}
        unsupported = [seq for seq, proof in stroke_footprints.items()
                       if multiply_modes(proof.get("source_blend_modes")) and seq not in applied_orders]
        report_extra["unsupported_nontext_composites"] = list(
            report_extra.get("unsupported_nontext_composites", [])
        ) + ([{"page": int(page_num), "source_paint_orders": unsupported,
               "reason": "source qualification or exact pixel budget unavailable; editable source geometry retained"}]
             if unsupported else [])
        opts._report_extra = report_extra

    if not placed_full_page_raster_background and getattr(opts, "_pending_masked_images", None):
        obj_count += _add_masked_image_displays(
            page, opts, fc_doc, page_num=page_num, parent=top_group or fc_doc,
            objects=[obj for obj in fc_doc.Objects if obj.Name not in page_existing_object_names],
            mapper=lambda point: _to_fc(point, page_h, opts, scale), source_sha=source_sha)

    if not placed_full_page_raster_background:
        try:
            from .PDFPaperDisplay import create_paper
        except ImportError:
            from PDFPaperDisplay import create_paper
        create_paper(fc_doc, top_group or fc_doc, page_number=int(page_num),
            source_sha256=str(getattr(opts, "_pdf_sha256", "") or _pdf_file_sha256(pdf_path)),
            corners=[(0., 0., 0.), (page_w * scale, 0., 0.),
                     (page_w * scale, page_h * scale, 0.), (0., page_h * scale, 0.)])

    _record_page_markups(
        opts, page, page_num, grouped=group_markups,
        drawing_match=page_drawing_markups,
        drawing_items=0 if placed_full_page_raster_background else len(markup_paint_orders),
        text_items=int((text_entity_info or {}).get("markup_source_item_count", 0) or 0),
        drawings_in_page_raster=placed_full_page_raster_background)

    # ── Final cleanup / placement ──
    _progress_update(96, "Placing objects in document...")

    # Clean up empty groups (Text, Images, Color groups with no content)
    if top_group and hasattr(top_group, "Group"):
        for child in top_group.Group[:]:
            if (child.isDerivedFrom("App::DocumentObjectGroup")
                    and hasattr(child, "Group") and not child.Group):
                top_group.removeObject(child)
                fc_doc.removeObject(child.Name)

    _progress_update(98, "Placing objects in document...")

    # Close progress
    if progress:
        progress.setValue(100)
        progress.close()

    _recompute_page_if_needed(fc_doc, opts)
    elapsed_total = time.time() - _import_start
    _msg(f"Page {page_num}: {obj_count} objects created in {elapsed_total:.1f}s")
    return top_group, text_entity_info


# ──────────────────────────────────────────────────────────────────────
# Multi-page entry point
# ──────────────────────────────────────────────────────────────────────
def _normalize_page_arrangement(raw: str | None) -> str:
    key = (raw or "spread").strip().lower()
    if key in {"overlay", "touch", "compact", "spread"}:
        return key
    return "spread"


def _normalize_page_gap_ratio(raw: float | None) -> float:
    try:
        ratio = float(raw if raw is not None else 0.20)
    except (TypeError, ValueError):
        ratio = 0.20
    return max(0.0, min(1.0, ratio))


def _page_stack_step(page_height: float, arrangement: str, gap_ratio: float) -> float:
    h = page_height if page_height > 0 else 1.0
    if arrangement == "overlay":
        return 0.0
    if arrangement == "touch":
        return h
    if arrangement == "compact":
        return h * (1.0 + gap_ratio)
    # "spread" — use gap_ratio (default 0.20 = 20% gap) + fixed minimum
    # to prevent pages from overlapping on dense/large-format drawings.
    min_gap_mm = 10.0  # minimum 10mm gap regardless of page size
    return h + max(h * gap_ratio, min_gap_mm)


def _reset_import_run_state(opts: ImportOptions) -> None:
    """Clear output evidence from a prior run while preserving user choices."""
    global _RASTER_ASSET_DIR_CACHE
    opts.phase_timings_ms.clear()
    opts.shapestring_skips.clear()
    opts.text_mode_fallbacks.clear()
    opts.text_delivered_counts.clear()
    opts.text_delivery_attempts.clear()
    opts.raster_page_count = 0
    opts.raster_fallback_reasons.clear()
    opts.image_plane_count = 0
    opts.auto_resolved_mode = None
    opts.auto_reason = None
    opts.resolved_scale = None
    opts.scale_hints.clear()
    opts._page_rotation_matrix = None
    opts._font_stage_failures = []
    opts._shapestring_font_paths = {}
    opts._shapestring_font_staging_sessions = []
    opts._report_extra = {}
    opts._verified_source_zero_ink_controls = {}
    opts._verified_source_unpainted_text = {}
    opts._model3d_solids = 0
    opts._model3d_semantic_objects = 0
    opts._geometry_style_app_objects = 0
    opts._geometry_style_view_objects = 0
    opts._model3d_intent = None
    opts._model3d_intent_feasible = False
    opts._model3d_text_evidence = []
    opts._bootstrap_text_items = []
    opts._bootstrap_preflight_pages = set()
    opts._scale_cached_pages = set()
    opts._pdf_sha256 = ""
    opts._svg_source_snapshot_cache = {}
    opts._defer_page_recompute = False
    opts._native_text_object_index = None
    _RASTER_ASSET_DIR_CACHE = None
    opts._page_complexity_profiles = []
    opts._final_source_paint_displays = []
    opts._nontext_composite_pixels = 0
    opts._current_image_order_plans = []
    opts._active_page_index = 0
    opts._active_page_total = 0
    opts._active_page_profile = None
    opts.import_status = "running"


_PAGE_RESULT_TELEMETRY_FIELDS = (
    "phase_timings_ms",
    "shapestring_skips",
    "text_mode_fallbacks",
    "text_delivered_counts",
    "text_delivery_attempts",
    "raster_page_count",
    "raster_fallback_reasons",
    "image_plane_count",
    "auto_resolved_mode",
    "auto_reason",
    "resolved_scale",
    "scale_hints",
    "_font_stage_failures",
    "_shapestring_font_paths",
    "_shapestring_font_staging_sessions",
    "_report_extra",
    "_verified_source_zero_ink_controls",
    "_verified_source_unpainted_text",
    "_model3d_solids",
    "_geometry_style_app_objects",
    "_geometry_style_view_objects",
    "_scale_cached_pages",
    "wirestring_cache_stats",
    "text3d_outline_cache_stats",
    "_final_source_paint_displays",
    "_nontext_composite_pixels",
)


def _snapshot_page_result_telemetry(opts: ImportOptions) -> Dict[str, Any]:
    """Capture result evidence that must follow page transaction semantics."""
    return {
        field_name: copy.deepcopy(getattr(opts, field_name))
        for field_name in _PAGE_RESULT_TELEMETRY_FIELDS
        if hasattr(opts, field_name)
    }


def _restore_page_result_telemetry(
    opts: ImportOptions, snapshot: Dict[str, Any]
) -> None:
    """Remove evidence for host objects that cancellation or rollback removed."""
    for field_name, value in snapshot.items():
        setattr(opts, field_name, copy.deepcopy(value))
    # This cache contains host-object references. Rebuild it after any rollback
    # instead of retaining references to objects that no longer exist.
    opts._native_text_object_index = None


def _recompute_page_if_needed(fc_doc, opts: ImportOptions) -> bool:
    """Recompute now for direct page calls, or once after an orchestrated import."""
    if bool(getattr(opts, "_defer_page_recompute", False)):
        return False
    fc_doc.recompute()
    return True


def _should_defer_item_recompute(valid_page_count: int) -> bool:
    """Return whether import_pdf will finalize recompute after all pages."""
    return int(valid_page_count) > 0


_PROPERTY_OR_SHAPE_COMPLETE_TYPE_IDS = frozenset({
    "App::DocumentObjectGroup",
    "App::FeaturePython",
    "Image::ImagePlane",
    "Part::Feature",
})


def _create_semantic_model3d_members(fc_doc, opts: ImportOptions):
    """Create optional semantic members before the final recompute decision."""
    opts._model3d_semantic_objects = 0
    if not bool(getattr(opts, "model3d_semantic", False)):
        return None
    intent = getattr(opts, "_model3d_intent", None) or {}
    members = intent.get("members") if isinstance(intent, dict) else []
    if not members:
        return None
    try:
        from pdfcadcore.semantic_members import create_semantic_members

        semantic_report = create_semantic_members(list(members), doc=fc_doc)
        opts._model3d_semantic_objects = int(
            (semantic_report or {}).get("objects_created", 0) or 0
        )
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        model3d_extra = dict(report_extra.get("model_3d") or {})
        model3d_extra["semantic_members"] = semantic_report
        report_extra["model_3d"] = model3d_extra
        opts._report_extra = report_extra
        return semantic_report
    except (ImportError, RuntimeError, TypeError, ValueError) as exc:
        if opts.verbose:
            _warn(f"Semantic member generation skipped: {exc}")
        return None


def _verified_3d_text_target_ids(opts: ImportOptions) -> List[str]:
    """Return stable live-object ids owned by verified dependent 3D text."""
    target_ids: List[str] = []
    for attempt in (getattr(opts, "text_delivery_attempts", []) or []):
        evidence = attempt.get("evidence") if isinstance(attempt, dict) else {}
        if (
            not isinstance(attempt, dict)
            or attempt.get("outcome") != "verified"
            or attempt.get("final_type") != "3d_text"
            or attempt.get("cleanup_complete") is not True
            or not isinstance(evidence, dict)
            or evidence.get("implementation") != "parametric_shapestring_fallback_v1"
        ):
            continue
        removed = {
            str(entity_id)
            for entity_id in (attempt.get("removed_entity_ids") or [])
            if str(entity_id or "")
        }
        for field_name in ("support_entity_ids", "delivery_entity_ids"):
            for entity_id in (attempt.get(field_name) or []):
                stable_id = str(entity_id or "")
                if stable_id and stable_id not in removed and stable_id not in target_ids:
                    target_ids.append(stable_id)
    return target_ids


def _finalize_import_recompute(
    fc_doc,
    opts: ImportOptions,
    *,
    baseline_object_ids: set,
    baseline_object_names: set,
) -> Dict[str, Any]:
    """Recompute only when an imported representation proves that it needs it.

    Imported groups, native Text/Labels, ImagePlanes, and ``Part::Feature``
    objects already carry their authoritative properties or assigned Shapes.
    Parametric 3D text dependencies are recomputed by exact ledger-owned id.
    Model-3D objects and any unrecognized dynamic object retain the conservative
    whole-document path.
    """
    started = time.perf_counter()
    post_baseline = [
        host_obj
        for host_obj in _document_objects(fc_doc)
        if id(host_obj) not in baseline_object_ids
        and _host_object_id(host_obj) not in baseline_object_names
    ]
    post_by_name = {
        _host_object_id(host_obj): host_obj
        for host_obj in post_baseline
        if _host_object_id(host_obj)
    }
    type_counts: Dict[str, int] = {}
    for host_obj in post_baseline:
        type_id = str(getattr(host_obj, "TypeId", "") or "")
        type_counts[type_id] = type_counts.get(type_id, 0) + 1

    target_ids = _verified_3d_text_target_ids(opts)
    target_objects: List[Any] = []
    unresolved_target_ids: List[str] = []
    for entity_id in target_ids:
        host_obj = post_by_name.get(entity_id)
        try:
            resolved = fc_doc.getObject(entity_id)
        except (AttributeError, RuntimeError, TypeError):
            resolved = None
        if host_obj is None or resolved is not host_obj:
            unresolved_target_ids.append(entity_id)
        else:
            target_objects.append(host_obj)

    targeted_names = set(target_ids)
    unproven_type_ids = sorted({
        str(getattr(host_obj, "TypeId", "") or "")
        for host_obj in post_baseline
        if _host_object_id(host_obj) not in targeted_names
        and str(getattr(host_obj, "TypeId", "") or "")
        not in _PROPERTY_OR_SHAPE_COMPLETE_TYPE_IDS
    })
    model3d_object_count = (
        int(getattr(opts, "_model3d_solids", 0) or 0)
        + int(getattr(opts, "_model3d_semantic_objects", 0) or 0)
    )
    telemetry: Dict[str, Any] = {
        "schema": "bc.freecad.final-recompute.v1",
        "strategy": "skipped",
        "reason": "property_or_shape_complete",
        "post_baseline_object_count": len(post_baseline),
        "post_baseline_type_counts": dict(sorted(type_counts.items())),
        "target_entity_ids": list(target_ids),
        "unresolved_target_entity_ids": list(unresolved_target_ids),
        "unproven_type_ids": list(unproven_type_ids),
        "model3d_object_count": model3d_object_count,
        "fallback_full": False,
    }

    if model3d_object_count > 0:
        telemetry.update(strategy="full", reason="model3d_objects_created")
        fc_doc.recompute()
    elif unresolved_target_ids:
        telemetry.update(
            strategy="full",
            reason="unprovable_3d_text_targets",
            fallback_full=True,
        )
        fc_doc.recompute()
    elif unproven_type_ids:
        telemetry.update(
            strategy="full",
            reason="unproven_post_baseline_object_types",
        )
        fc_doc.recompute()
    elif target_objects:
        telemetry.update(strategy="targeted", reason="dependent_3d_text_objects")
        try:
            fc_doc.recompute(target_objects)
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            telemetry.update(
                strategy="full",
                reason="targeted_recompute_unavailable",
                fallback_full=True,
                targeted_error="%s: %s" % (exc.__class__.__name__, exc),
            )
            fc_doc.recompute()

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    telemetry["elapsed_ms"] = elapsed_ms
    opts.phase_timings_ms["final_recompute_ms"] = elapsed_ms
    report_extra = dict(getattr(opts, "_report_extra", {}) or {})
    report_extra["final_recompute"] = telemetry
    opts._report_extra = report_extra
    return telemetry


def _remove_post_baseline_document_objects(
    fc_doc,
    baseline_object_ids: set,
    baseline_object_names: set,
) -> Dict[str, Any]:
    """Remove every object created after the import snapshot and verify absence."""
    errors: List[str] = []
    try:
        before_cleanup = _document_objects(fc_doc, required=True)
    except (AttributeError, RuntimeError, TypeError) as exc:
        before_cleanup = []
        errors.append("objects before cleanup: %s" % exc)
    post_baseline = [
        host_obj
        for host_obj in before_cleanup
        if id(host_obj) not in baseline_object_ids
        and _host_object_id(host_obj) not in baseline_object_names
    ]
    created_ids = [_host_object_id(host_obj) for host_obj in post_baseline]
    removed_ids: List[str] = []
    for host_obj in reversed(post_baseline):
        entity_id = _host_object_id(host_obj)
        if not entity_id:
            errors.append("post-baseline object has no stable id")
            continue
        try:
            current = fc_doc.getObject(entity_id)
        except (AttributeError, RuntimeError, TypeError) as exc:
            current = None
            errors.append("getObject(%s): %s" % (entity_id, exc))
        if current is None:
            removed_ids.append(entity_id)
            continue
        if current is not host_obj:
            errors.append("post-baseline identity changed for %s" % entity_id)
            continue
        try:
            fc_doc.removeObject(entity_id)
            removed_ids.append(entity_id)
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            errors.append("removeObject(%s): %s" % (entity_id, exc))
    try:
        fc_doc.recompute()
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        errors.append("recompute: %s" % exc)
    try:
        after_cleanup = _document_objects(fc_doc, required=True)
    except (AttributeError, RuntimeError, TypeError) as exc:
        after_cleanup = []
        errors.append("objects after cleanup: %s" % exc)
    live_post_baseline_ids = [
        _host_object_id(host_obj)
        for host_obj in after_cleanup
        if id(host_obj) not in baseline_object_ids
        and _host_object_id(host_obj) not in baseline_object_names
    ]
    cleanup_complete = bool(
        not errors
        and not live_post_baseline_ids
        and set(created_ids).issubset(set(removed_ids))
    )
    return {
        "created_entity_ids": created_ids,
        "removed_entity_ids": list(dict.fromkeys(removed_ids)),
        "live_post_baseline_entity_ids": live_post_baseline_ids,
        "cleanup_errors": errors,
        "cleanup_complete": cleanup_complete,
    }


def _rollback_import_transaction(
    fc_doc,
    baseline_object_ids: set,
    baseline_object_names: set,
) -> Dict[str, Any]:
    """Attempt transaction abort, then always remove owned post-baseline objects."""
    abort_failure = None
    try:
        fc_doc.abortTransaction()
    except Exception as exc:
        abort_failure = {
            "type": exc.__class__.__name__,
            "message": str(exc),
        }
    rollback = _remove_post_baseline_document_objects(
        fc_doc, baseline_object_ids, baseline_object_names
    )
    if abort_failure is not None:
        # Object absence cannot prove that a failed transaction abort restored
        # document state. Keep the actual removal result separately and stop.
        rollback["owned_object_cleanup_complete"] = rollback["cleanup_complete"]
        rollback["transaction_abort_failure"] = abort_failure
        rollback["cleanup_complete"] = False
    return rollback


def estimate_import_work(pdf_path: str, opts: Optional[ImportOptions] = None) -> Dict[str, Any]:
    """Inspect selected pages and return transparent, content-derived work units."""
    from PDFImportSession import build_work_plan
    from pdfcadcore.fitz_loader import safe_open

    if opts is None:
        opts = ImportOptions(ignore_images=not _image_import_available())
    profiles: List[Dict[str, int]] = []
    with safe_open(pdf_path) as pdf_doc:
        total_pages = len(pdf_doc)
        pages = opts.pages or list(range(1, total_pages + 1))
        selected_pages = [
            int(page_number)
            for page_number in pages
            if 1 <= int(page_number) <= total_pages
        ]
        for page_index, page_number in enumerate(selected_pages, start=1):
            opts._active_page_index = page_index
            opts._active_page_total = len(selected_pages)
            _emit_progress(
                opts,
                page_number=page_number,
                stage="planning",
                label=(
                    f"Analyzing page {page_number} "
                    f"({page_index} of {len(selected_pages)})"
                ),
                page_percent=0,
                completed_units=0,
                total_units=0,
            )
            page = pdf_doc.load_page(page_number - 1)
            drawings, image_count = _page_visual_inventory(page, opts.import_mode)
            raw_text_dict = None
            if opts.import_text and opts.text_mode != "none":
                raw_text_dict = page.get_text("dict") or {}
            profile = _page_complexity_profile(drawings, image_count, raw_text_dict)
            profile["page_number"] = int(page_number)
            profiles.append(profile)
            _emit_progress(
                opts,
                page_number=page_number,
                stage="planning",
                label=(
                    f"Analyzed page {page_number}: "
                    f"{profile['total_units']} work units"
                ),
                page_percent=100,
                completed_units=int(profile["total_units"]),
                total_units=int(profile["total_units"]),
            )
    plan = build_work_plan(profiles)
    opts.work_plan = plan
    return plan


def _session_identity(pdf_path: str, opts: ImportOptions, pages: List[int]):
    from PDFImportSession import build_identity

    return build_identity(
        source_sha256=str(getattr(opts, "_pdf_sha256", "") or ""),
        source_name=os.path.basename(pdf_path),
        opts=opts,
        importer_version=_importer_version(),
        requested_pages=pages,
    )


def _session_state_payload(session_state: Dict[str, Any]) -> Dict[str, Any]:
    """Return the non-host portion of a session state for import-report evidence."""
    return {
        "schema": session_state["schema"],
        "source_sha256": session_state["source_sha256"],
        "options_sha256": session_state["options_sha256"],
        "importer_version": session_state["importer_version"],
        "importer_content_sha256": session_state["importer_content_sha256"],
        "requested_pages": list(session_state["requested_pages"]),
        "completed_pages": list(session_state["completed_pages"]),
        # Completed, so a resume will not redo them; never certified, so every
        # invocation that reports this session repeats it.
        "degraded_pages": list(session_state.get("degraded_pages") or []),
        "remaining_pages": [
            page
            for page in session_state["requested_pages"]
            if page not in set(session_state["completed_pages"])
        ],
        "page_groups": dict(session_state["page_groups"]),
        "status": session_state["status"],
        "session_object": str(getattr(session_state["host"], "Name", "")),
        "crash_recovery_claimed": False,
    }


def _representation_contract_scope(
    requested_pages: List[int],
    previously_certified_pages: List[int],
    evaluated_pages: List[int],
    current_invocation_completed_pages: List[int],
    session_completed_pages: List[int],
    rolled_back_pages: Optional[List[int]] = None,
    degraded_pages: Optional[List[int]] = None,
    previously_degraded_pages: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Describe exactly which pages the invocation-scoped proof telemetry covers."""
    prior = [int(page) for page in previously_certified_pages]
    prior_degraded = sorted({int(page) for page in (previously_degraded_pages or [])})
    # A page an earlier invocation left degraded was completed, so this
    # invocation does not re-evaluate it - but it was never certified, and
    # "previously certified" must not be what the report calls it.
    prior_certified = [page for page in prior if page not in set(prior_degraded)]
    excluded = sorted(set(prior) | set(prior_degraded))
    degraded = sorted(
        {int(page) for page in (degraded_pages or [])} | set(prior_degraded)
    )
    scope = {
        "schema": "bcs.representation_contract_scope/1.0",
        "scope": "current_invocation",
        "coverage_status": (
            "current_invocation_only" if excluded else "full_session_to_date"
        ),
        "requested_pages": [int(page) for page in requested_pages],
        "evaluated_pages": [int(page) for page in evaluated_pages],
        "current_invocation_completed_pages": [
            int(page) for page in current_invocation_completed_pages
        ],
        "rolled_back_pages": [int(page) for page in (rolled_back_pages or [])],
        "previously_certified_pages_excluded": prior_certified,
        "session_completed_pages": [int(page) for page in session_completed_pages],
        "complete_session_telemetry": not bool(excluded),
    }
    if prior_degraded:
        scope["previously_degraded_pages_excluded"] = prior_degraded
    if degraded:
        # Imported, so a resume will not redo it - but not certified, and said
        # so on every run that reports this session.
        scope["uncertified_degraded_pages"] = degraded
    return scope


def find_resumable_import_session(
    pdf_path: str,
    opts: ImportOptions,
    fc_doc=None,
) -> Optional[Dict[str, Any]]:
    """Find an exact persisted cancelled/running session for an explicit page request."""
    from PDFImportSession import find_matching_session, read_session_object
    from pdfcadcore.fitz_loader import safe_open

    document = fc_doc or _ensure_doc()
    source_sha256 = _pdf_file_sha256(pdf_path)
    with safe_open(pdf_path) as pdf_doc:
        total_pages = len(pdf_doc)
    pages = list(opts.pages or range(1, total_pages + 1))
    pages = [page for page in pages if 1 <= int(page) <= total_pages]
    previous_digest = getattr(opts, "_pdf_sha256", "")
    opts._pdf_sha256 = source_sha256
    try:
        identity = _session_identity(pdf_path, opts, pages)
    finally:
        opts._pdf_sha256 = previous_digest
    host = find_matching_session(document, identity)
    return read_session_object(host) if host is not None else None


def discard_import_session(
    session_state: Dict[str, Any],
    fc_doc=None,
) -> Dict[str, Any]:
    """Remove a stopped import's recorded page groups and its session object.

    Used by "Start over" on the resume prompt. Only the page groups the session
    itself recorded (with everything inside them) and the session object are
    removed, all in one undo step named "Start PDF import over".
    """
    host = session_state.get("host")
    document = fc_doc or getattr(host, "Document", None) or _ensure_doc()

    ordered: List[str] = []
    seen = set()

    def collect(obj):
        name = _host_object_id(obj)
        if not name or name in seen:
            return
        seen.add(name)
        try:
            is_group = bool(obj.isDerivedFrom("App::DocumentObjectGroup"))
        except (AttributeError, RuntimeError, TypeError):
            is_group = False
        if is_group:
            for child in list(getattr(obj, "Group", None) or []):
                collect(child)
        ordered.append(name)  # children before the group that holds them

    removed_groups: List[str] = []
    groups = session_state.get("page_groups") or {}
    for _page, group_name in sorted(groups.items(), key=lambda item: int(item[0])):
        group = document.getObject(str(group_name))
        if group is None:
            continue
        removed_groups.append(str(group_name))
        collect(group)
    host_name = _host_object_id(host) if host is not None else ""
    if host_name and host_name not in seen:
        ordered.append(host_name)

    document.openTransaction("Start PDF import over")
    try:
        removed = 0
        for name in ordered:
            if document.getObject(name) is not None:
                document.removeObject(name)
                removed += 1
    except Exception:
        document.abortTransaction()
        raise
    document.commitTransaction()
    return {"removed_objects": removed, "page_groups": removed_groups}


@_memoized_wirestrings
def import_pdf(pdf_path: str, opts: Optional[ImportOptions] = None):
    """Import one or more pages from a PDF file."""
    _cancel_import_view_reframe()
    fc_doc = _ensure_doc()
    if opts is None:
        opts = ImportOptions(ignore_images=not _image_import_available(fc_doc))
    t_import_start = time.perf_counter()
    _reset_import_run_state(opts)
    obj_count_before = len(fc_doc.Objects)
    baseline_objects = _document_objects(fc_doc)
    baseline_object_ids = {id(host_obj) for host_obj in baseline_objects}
    baseline_object_names = {_host_object_id(host_obj) for host_obj in baseline_objects}
    try:
        opts._pdf_sha256 = _pdf_file_sha256(pdf_path)
    except OSError as exc:
        _err("Cannot read PDF for source identity: %s" % exc)
        return

    # Reset ID counter once at the start of a multi-page import
    try:
        from pdfcadcore.primitives import reset_ids
        reset_ids()
    except ImportError:
        pass

    # Clean up temp raster images from previous imports
    cleanup_temp_files()

    # Open PDF once to gather page count and heights (avoids triple-open + handle leaks)
    _unit_scale = (MM_PER_PT if opts.scale_to_mm else 1.0) * opts.user_scale
    page_heights_scaled: Dict[int, float] = {}
    model3d_text_evidence: List[str] = []
    collect_model3d_text = bool(
        _normalize_model3d_mode(getattr(opts, "model3d_mode", "off")) != "off"
        or getattr(opts, "model3d_semantic", False)
    )
    t_phase = time.perf_counter()
    try:
        from pdfcadcore.fitz_loader import PdfOpenError, safe_open

        with safe_open(pdf_path) as pdoc:
            total_pages = len(pdoc)
            # Default to all pages when no explicit page list is provided
            pages = opts.pages or list(range(1, total_pages + 1))
            opts._defer_page_recompute = _should_defer_item_recompute(
                sum(1 for page_number in pages if 1 <= page_number <= total_pages)
            )
            for p in pages:
                if 1 <= p <= total_pages:
                    try:
                        _page_for_meta = pdoc.load_page(p - 1)
                        page_heights_scaled[p] = _page_for_meta.rect.height * _unit_scale
                        if collect_model3d_text:
                            try:
                                page_text = _page_for_meta.get_text("text") or ""
                                model3d_text_evidence.append(page_text)
                                opts._bootstrap_preflight_pages.add(int(p))
                                for line in page_text.splitlines():
                                    line = line.strip()
                                    if line:
                                        opts._bootstrap_text_items.append(
                                            {"text": line, "page": p}
                                        )
                            except (RuntimeError, ValueError, AttributeError):
                                pass
                    except (ValueError, RuntimeError):
                        pass
        opts.phase_timings_ms["open_pdf_ms"] = (time.perf_counter() - t_phase) * 1000.0
        if collect_model3d_text:
            try:
                from pdfcadcore.model3d_intent import analyze_model3d_intent

                intent = analyze_model3d_intent(
                    model3d_text_evidence,
                    host_supports_3d=True,
                )
                opts._model3d_intent = intent.to_dict()
                opts._model3d_intent_feasible = bool(intent.feasible)
                opts._model3d_text_evidence = list(model3d_text_evidence)
            except (ImportError, RuntimeError, TypeError, ValueError, AttributeError):
                opts._model3d_intent = {
                    "feasible": False,
                    "plates": [],
                    "members": [],
                    "skipped_reason": "3D intent analysis unavailable",
                }
                opts._model3d_intent_feasible = False
        else:
            opts._model3d_intent = {
                "feasible": False,
                "plates": [],
                "members": [],
                "skipped_reason": "option_off",
            }
            opts._model3d_intent_feasible = False
    except PdfOpenError as e:
        _err(str(e))
        return
    except (RuntimeError, OSError) as e:
        _err(f"Cannot open PDF: {e}")
        return

    try:
        pdf_doc_for_import = safe_open(pdf_path)
    except PdfOpenError as e:
        _err(str(e))
        return
    except (RuntimeError, OSError) as e:
        _err(f"Cannot open PDF: {e}")
        return

    from PDFImportSession import (
        create_session_object,
        page_stack_offsets,
        read_session_object,
        remaining_pages,
        update_session_object,
        validate_completed_page_groups,
    )

    valid_pages = [int(page) for page in pages if 1 <= int(page) <= total_pages]
    for page in pages:
        if int(page) not in valid_pages:
            _warn(f"Skipping out-of-range page {page} (PDF has {total_pages} pages)")
    if not valid_pages:
        pdf_doc_for_import.close()
        raise ValueError("No selected PDF pages are in range")

    identity = _session_identity(pdf_path, opts, valid_pages)
    imported_count = 0
    all_text_entity_info = None
    cancelled = False
    session_state = None
    session_host = None
    previously_certified_pages = []
    evaluated_pages = []
    current_invocation_completed_pages = []
    rolled_back_pages = []
    # Pages this session imported but never certified. ``resumed`` is what an
    # earlier invocation left behind; resume must not turn one of those into a
    # "previously certified" page or let the document report ready.
    resumed_degraded_pages: List[int] = []
    session_degraded_pages: List[int] = []
    invocation_telemetry_snapshot = _snapshot_page_result_telemetry(opts)
    active_page_telemetry_snapshot = invocation_telemetry_snapshot
    active_page_baseline_ids = set(baseline_object_ids)
    active_page_baseline_names = set(baseline_object_names)

    # Each invocation is one transaction. A user cancellation removes the
    # active page, records only certified pages, and commits that resumable state.
    fc_doc.openTransaction("Import PDF")
    t_phase = time.perf_counter()
    try:
        resume_name = str(getattr(opts, "resume_session_name", "") or "")
        if resume_name:
            session_host = fc_doc.getObject(resume_name)
            if session_host is None:
                raise ValueError(f"Resume session {resume_name!r} was not found")
            session_state = read_session_object(session_host)
            validate_completed_page_groups(fc_doc, session_state)
            if session_state["importer_content_sha256"] != identity["importer_content_sha256"]:
                raise ValueError(
                    "Importer code has changed since this checkpoint was created. "
                    "Start a new import or use its original importer; existing output is kept."
                )
            identity_fields = (
                "schema",
                "source_sha256",
                "options_json",
                "options_sha256",
                "importer_version",
                "importer_content_sha256",
                "requested_pages",
            )
            if any(session_state[field] != identity[field] for field in identity_fields):
                raise ValueError(
                    "Named resume session does not exactly match this PDF, options, "
                    "package version, and requested page order"
                )
            if session_state["status"] not in {"running", "cancelled"}:
                raise ValueError(
                    f"Named resume session is not resumable: {session_state['status']}"
                )
        else:
            session_host = create_session_object(fc_doc, identity)
            session_state = read_session_object(session_host)

        completed_pages = list(session_state["completed_pages"])
        # Completed by an earlier invocation but never certified: carried here
        # so a resume cannot describe it as certified or report the document
        # ready (owner directive 2026-09-19).
        resumed_degraded_pages = list(session_state.get("degraded_pages") or [])
        session_degraded_pages = list(resumed_degraded_pages)
        previously_certified_pages = list(completed_pages)
        page_groups = {
            int(page): str(group_name)
            for page, group_name in session_state["page_groups"].items()
        }
        pages_to_import = remaining_pages(session_state)
        imported_count = len(completed_pages)
        arrangement = _normalize_page_arrangement(
            getattr(opts, "page_arrangement", "spread")
        )
        gap_ratio = _normalize_page_gap_ratio(getattr(opts, "page_gap_ratio", 0.20))
        offsets = page_stack_offsets(
            valid_pages,
            page_heights_scaled,
            arrangement=arrangement,
            gap_ratio=gap_ratio,
        )
        plan_by_page = {
            int(profile["page_number"]): dict(profile)
            for profile in ((getattr(opts, "work_plan", None) or {}).get("pages", []))
        }
        invocation_telemetry_snapshot = _snapshot_page_result_telemetry(opts)

        for work_index, page_number in enumerate(pages_to_import, start=1):
            active_page_telemetry_snapshot = _snapshot_page_result_telemetry(opts)
            evaluated_pages.append(page_number)
            active_objects = _document_objects(fc_doc)
            active_page_baseline_ids = {id(host) for host in active_objects}
            active_page_baseline_names = {_host_object_id(host) for host in active_objects}
            opts._active_page_index = work_index
            opts._active_page_total = len(pages_to_import)
            opts._active_page_profile = plan_by_page.get(page_number)
            _emit_progress(
                opts,
                page_number=page_number,
                stage="page_start",
                label=(
                    f"Importing PDF page {page_number} "
                    f"({work_index} of {len(pages_to_import)})"
                ),
                page_percent=0,
                completed_units=0,
                total_units=int(
                    (opts._active_page_profile or {}).get("total_units", 0) or 0
                ),
            )
            _msg(
                f"Importing page {page_number}/{total_pages} "
                f"({work_index} of {len(pages_to_import)})..."
            )
            try:
                page_group, page_text_info = _import_pdf_page_inner(
                    pdf_doc_for_import,
                    pdf_path,
                    page_number,
                    opts,
                    fc_doc,
                )
            except TextRepresentationFailure:
                raise
            except ImportCancelled:
                raise
            except Exception as exc:
                _err(
                    f"Failed to import page {page_number}: {exc}\n"
                    f"{traceback.format_exc()}"
                )
                raise

            if page_text_info:
                all_text_entity_info = _merge_text_entity_info(
                    all_text_entity_info,
                    page_text_info,
                )

            if page_group is None:
                for host in reversed(_document_objects(fc_doc)):
                    if (
                        _host_object_id(host).startswith(f"PDF_Page_{page_number}")
                        and host.isDerivedFrom("App::DocumentObjectGroup")
                    ):
                        page_group = host
                        break
            y_shift = float(offsets.get(page_number, 0.0) or 0.0)
            if page_group is not None and y_shift and hasattr(page_group, "Group"):
                _msg(f"Offsetting {page_group.Name} by Y={y_shift:.1f}")
                for child in page_group.Group:
                    try:
                        if hasattr(child, "Placement"):
                            child.Placement.Base.y += y_shift
                        if hasattr(child, "Group") and child.Group is not None:
                            for sub in child.Group:
                                if hasattr(sub, "Placement"):
                                    sub.Placement.Base.y += y_shift
                    except (AttributeError, RuntimeError):
                        pass

            completed_pages.append(page_number)
            current_invocation_completed_pages.append(page_number)
            imported_count = len(completed_pages)
            if page_group is not None:
                page_groups[page_number] = _host_object_id(page_group)
            # The page is imported and will not be redone, but a degraded item
            # on it means it was never certified. That has to survive this
            # invocation or a resume re-certifies the document.
            degraded_block = (
                getattr(opts, "_report_extra", None) or {}
            ).get("text_items_degraded") or {}
            degraded_page_numbers = {
                int(page) for page in (degraded_block.get("pages") or [])
            } | set(_geometry_degraded_pages(opts))
            if (
                page_number in degraded_page_numbers
                and page_number not in session_degraded_pages
            ):
                session_degraded_pages.append(page_number)
            update_session_object(
                session_host,
                status="running",
                completed_pages=completed_pages,
                page_groups=page_groups,
                degraded_pages=session_degraded_pages,
            )

        update_session_object(
            session_host,
            status="complete",
            completed_pages=completed_pages,
            page_groups=page_groups,
            degraded_pages=session_degraded_pages,
        )
        session_state = read_session_object(session_host)
        fc_doc.commitTransaction()
        opts.import_status = "success"
        opts.phase_timings_ms["pages_import_ms"] = (
            time.perf_counter() - t_phase
        ) * 1000.0
    except ImportCancelled as cancel:
        _restore_page_result_telemetry(opts, active_page_telemetry_snapshot)
        rolled_back_pages = evaluated_pages[-1:]
        cleanup = _remove_post_baseline_document_objects(
            fc_doc,
            active_page_baseline_ids,
            active_page_baseline_names,
        )
        if not cleanup["cleanup_complete"]:
            rollback = _rollback_import_transaction(
                fc_doc, baseline_object_ids, baseline_object_names
            )
            _restore_page_result_telemetry(opts, invocation_telemetry_snapshot)
            opts.import_status = "failed"
            rolled_back_pages = list(evaluated_pages)
            report_extra = dict(getattr(opts, "_report_extra", {}) or {})
            report_extra["cancel_cleanup"] = cleanup
            report_extra["rollback"] = rollback
            report_extra["representation_contract_scope"] = _representation_contract_scope(
                valid_pages, previously_certified_pages, evaluated_pages, [],
                previously_certified_pages, rolled_back_pages=rolled_back_pages,
                previously_degraded_pages=resumed_degraded_pages,
            )
            report_extra["page_failure"] = {
                "schema": "bcs.freecad.page_failure/1",
                "requested_pages": list(valid_pages),
                "last_evaluated_page": evaluated_pages[-1] if evaluated_pages else None,
                "phase": "cancellation_cleanup",
                "type": cancel.__class__.__name__,
                "message": str(cancel),
                "rollback_cleanup_complete": rollback["cleanup_complete"],
            }
            opts._report_extra = report_extra
            opts.phase_timings_ms["pages_import_ms"] = (
                time.perf_counter() - t_phase
            ) * 1000.0
            cancel_report = ""
            try:
                cancel_report = _remember_import_report(opts, _write_terminal_representation_failure_report(
                    pdf_path=pdf_path, opts=opts, total_pages=total_pages,
                    pages_imported=len(previously_certified_pages),
                    elapsed_ms=(time.perf_counter() - t_import_start) * 1000.0,
                    failure=cancel,
                ), pdf_path)
            except (OSError, RuntimeError, TypeError, ValueError, ImportError) as report_error:
                _err("Terminal import failure report could not be written: %s" % report_error)
            cleanup_failure = RuntimeError(
                "Cancellation could not remove the incomplete active page: "
                f"cleanup={cleanup}, rollback={rollback}"
            )
            _attach_failure_location(
                cleanup_failure, cancel_report, evaluated_pages[-1] if evaluated_pages else None)
            raise cleanup_failure from cancel
        update_session_object(
            session_host,
            status="cancelled",
            completed_pages=completed_pages,
            page_groups=page_groups,
            degraded_pages=session_degraded_pages,
        )
        session_state = read_session_object(session_host)
        imported_count = len(session_state["completed_pages"])
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        report_extra["cancel_cleanup"] = cleanup
        opts._report_extra = report_extra
        fc_doc.commitTransaction()
        opts.import_status = "cancelled"
        opts.phase_timings_ms["pages_import_ms"] = (
            time.perf_counter() - t_phase
        ) * 1000.0
        cancelled = True
    except TextRepresentationFailure as failure:
        rollback = _rollback_import_transaction(
            fc_doc, baseline_object_ids, baseline_object_names
        )
        _restore_page_result_telemetry(opts, invocation_telemetry_snapshot)
        opts.import_status = "failed"
        if not rollback["cleanup_complete"]:
            failure.attempt["cleanup_complete"] = False
            failure.attempt["rollback"] = rollback
        _append_text_item_attempt(opts, dict(getattr(failure, "attempt", {}) or {}))
        rolled_back_pages = list(evaluated_pages)
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        report_extra["rollback"] = rollback
        report_extra["page_failure"] = {
            "schema": "bcs.freecad.page_failure/1",
            "requested_pages": list(valid_pages),
            "last_evaluated_page": evaluated_pages[-1] if evaluated_pages else None,
            "phase": "text_representation",
            "type": failure.__class__.__name__,
            "message": str(failure),
            "rollback_cleanup_complete": rollback["cleanup_complete"],
        }
        report_extra["representation_contract_scope"] = (
            _representation_contract_scope(
                valid_pages,
                previously_certified_pages,
                evaluated_pages,
                [],
                previously_certified_pages,
                rolled_back_pages=rolled_back_pages,
                previously_degraded_pages=resumed_degraded_pages,
            )
        )
        opts._report_extra = report_extra
        elapsed_ms = (time.perf_counter() - t_import_start) * 1000.0
        opts.phase_timings_ms["pages_import_ms"] = (
            time.perf_counter() - t_phase
        ) * 1000.0
        failed_page = evaluated_pages[-1] if evaluated_pages else None
        failure_report = ""
        try:
            failure_report = _remember_import_report(opts, _write_terminal_representation_failure_report(
                pdf_path=pdf_path,
                opts=opts,
                total_pages=total_pages,
                pages_imported=len(previously_certified_pages),
                elapsed_ms=elapsed_ms,
                failure=failure,
            ), pdf_path)
            _err(
                f"Import stopped because requested {opts.text_mode} could not be "
                f"delivered. Failure report: {failure_report}"
            )
        except (OSError, RuntimeError, TypeError, ValueError, ImportError) as report_error:
            _err(f"Terminal import failure report could not be written: {report_error}")
        _attach_failure_location(failure, failure_report, failed_page)
        raise
    except Exception as failure:
        rollback = _rollback_import_transaction(
            fc_doc, baseline_object_ids, baseline_object_names
        )
        _restore_page_result_telemetry(opts, invocation_telemetry_snapshot)
        opts.import_status = "failed"
        rolled_back_pages = list(evaluated_pages)
        report_extra = dict(getattr(opts, "_report_extra", {}) or {})
        report_extra["rollback"] = rollback
        report_extra["representation_contract_scope"] = _representation_contract_scope(
            valid_pages, previously_certified_pages, evaluated_pages, [],
            previously_certified_pages, rolled_back_pages=rolled_back_pages,
            previously_degraded_pages=resumed_degraded_pages,
        )
        report_extra["page_failure"] = {
            "schema": "bcs.freecad.page_failure/1",
            "requested_pages": list(valid_pages),
            "last_evaluated_page": evaluated_pages[-1] if evaluated_pages else None,
            "phase": "import_transaction",
            "type": failure.__class__.__name__,
            "message": str(failure),
            "rollback_cleanup_complete": rollback["cleanup_complete"],
        }
        opts._report_extra = report_extra
        failed_page = evaluated_pages[-1] if evaluated_pages else None
        failure_report = ""
        try:
            failure_report = _remember_import_report(opts, _write_terminal_representation_failure_report(
                pdf_path=pdf_path, opts=opts, total_pages=total_pages,
                pages_imported=len(previously_certified_pages),
                elapsed_ms=(time.perf_counter() - t_import_start) * 1000.0, failure=failure), pdf_path)
        except (OSError, RuntimeError, TypeError, ValueError, ImportError) as report_error:
            _err("Terminal import failure report could not be written: %s" % report_error)
        _err(
            "Import failed%s: %s. Report: %s"
            % (" on page %s" % failed_page if failed_page is not None else "",
               failure, failure_report or "not written")
        )
        _attach_failure_location(failure, failure_report, failed_page)
        if not rollback["cleanup_complete"]:
            incomplete = RuntimeError(
                "Import failed and rollback was incomplete: %s" % rollback
            )
            _attach_failure_location(incomplete, failure_report, failed_page)
            raise incomplete from failure
        raise
    finally:
        try:
            pdf_doc_for_import.close()
        except (RuntimeError, AttributeError):
            pass
        snapshot_cache = getattr(opts, "_svg_source_snapshot_cache", None)
        if isinstance(snapshot_cache, dict) and snapshot_cache:
            from PDFVectorImporter.src.PDFSvgTextRenderer import (
                cleanup_pdf_snapshot_cache,
                defer_pdf_snapshot_cleanup,
            )

            try:
                cleanup_pdf_snapshot_cache(snapshot_cache)
            except OSError as cleanup_error:
                retry_registered = defer_pdf_snapshot_cleanup(snapshot_cache)
                report_extra = dict(getattr(opts, "_report_extra", {}) or {})
                report_extra["svg_snapshot_cleanup"] = {
                    "status": "deferred",
                    "exception_type": cleanup_error.__class__.__name__,
                    "retry_registered": bool(retry_registered),
                }
                opts._report_extra = report_extra
                _err(
                    "Temporary PDF render snapshot cleanup was deferred until "
                    "application exit."
                )

    if not cancelled:
        t_phase = time.perf_counter()
        _create_semantic_model3d_members(fc_doc, opts)
        _finalize_import_recompute(
            fc_doc,
            opts,
            baseline_object_ids=baseline_object_ids,
            baseline_object_names=baseline_object_names,
        )
        _autofit_import_view(fc_doc)
        opts.phase_timings_ms["postprocess_ms"] = (
            time.perf_counter() - t_phase
        ) * 1000.0

    if opts.import_mode == "auto" and opts.auto_resolved_mode:
        _msg(
            f"Auto mode summary: {opts.auto_resolved_mode}"
            + (f" — {opts.auto_reason}" if opts.auto_reason else "")
        )

    # Round 5: merge per-page title-block scale into import_report (LC parity).
    try:
        from pdfcadcore.fitz_loader import safe_open as _scale_safe_open
        from pdfcadcore.resolved_scale import probe_page_scale

        uncached_scale_pages = [] if cancelled else [
            p
            for p in pages
            if 1 <= p <= total_pages
            and p not in set(getattr(opts, "_scale_cached_pages", set()) or set())
        ]
        if uncached_scale_pages:
            with _scale_safe_open(pdf_path) as scale_doc:
                for p in uncached_scale_pages:
                    _merge_page_scale_into_opts(
                        opts,
                        probe_page_scale(scale_doc.load_page(p - 1), p),
                    )
    except ImportError:
        pass
    except (RuntimeError, OSError, ValueError, TypeError) as e:
        if opts.verbose:
            _warn(f"Scale detection pass skipped: {e}")

    # One line per import, not per fill; silent when every fill resolved exactly.
    clip_fill_warning = _clip_fill_warning_line(opts)
    if clip_fill_warning:
        _warn(clip_fill_warning)

    # One line per import about text a font delivered as raw glyph codes.
    _emit_glyph_code_console_line(opts)

    # The per-item degrade lines are capped in the page loop; this closes them.
    text_degrade_overflow = _text_degrade_console_overflow_line(opts)
    if text_degrade_overflow:
        _warn(text_degrade_overflow)
    geometry_degrade_overflow = _geometry_degrade_console_overflow_line(opts)
    if geometry_degrade_overflow:
        _warn(geometry_degrade_overflow)

    try:
        report_path = opts.import_report_path or _default_import_report_path(pdf_path)
        fallback_used, fallback_reason = _report_fallback_state(opts)
        elapsed_ms = (time.perf_counter() - t_import_start) * 1000.0
        opts.phase_timings_ms["total_ms"] = elapsed_ms

        # Add text entity info to extra
        if not hasattr(opts, '_report_extra'):
            opts._report_extra = {}
        if all_text_entity_info:
            opts._report_extra['actual_text_entity_types'] = all_text_entity_info
        # P1-5 (SU parity): declared-vs-achieved text size telemetry.
        opts._report_extra.update(_build_text_size_crosschecks(opts))
        opts._report_extra["result_status"] = (
            "cancelled" if cancelled else "success"
        )
        # Geometry look is App-side metadata in every host; a GUI view was
        # styled only when one existed. Headless runs must say so.
        opts._report_extra["geometry_style"] = _geometry_style_report_payload(opts)
        opts._report_extra["final_source_paint_displays"] = list(getattr(opts, "_final_source_paint_displays", []))
        if session_state is not None:
            opts._report_extra["import_session"] = _session_state_payload(
                session_state
            )
            opts._report_extra["representation_contract_scope"] = (
                _representation_contract_scope(
                    valid_pages,
                    previously_certified_pages,
                    evaluated_pages,
                    current_invocation_completed_pages,
                    list(session_state["completed_pages"]),
                    rolled_back_pages=rolled_back_pages,
                    degraded_pages=list(
                        (
                            opts._report_extra.get("text_items_degraded") or {}
                        ).get("pages")
                        or []
                    ) + _geometry_degraded_pages(opts),
                    previously_degraded_pages=resumed_degraded_pages,
                )
            )
        if resumed_degraded_pages:
            # This invocation did not degrade those pages, but the session it
            # is reporting never certified them, so the report must not either.
            opts._report_extra["session_text_items_degraded"] = {
                "schema": "bcs.session_text_items_degraded/1.0",
                "scope": "session",
                "pages": sorted({int(page) for page in resumed_degraded_pages}),
                "note": (
                    "an earlier invocation of this import session left text "
                    "items degraded on these pages; the document is not "
                    "certified"
                ),
            }
        opts._report_extra.pop("terminal_failure", None)
        active_outline_memo = _ACTIVE_TEXT3D_OUTLINE_MEMO
        if active_outline_memo is not None:
            outline_stats = active_outline_memo.snapshot_stats()
            opts.text3d_outline_cache_stats = outline_stats
            opts._report_extra["text3d_outline_cache_stats"] = outline_stats

        write_import_report(
            pdf_path=pdf_path,
            output_path=report_path,
            opts=opts,
            pages_imported=imported_count,
            total_pages=total_pages,
            primitive_count=max(0, len(fc_doc.Objects) - obj_count_before),
            text_count=int(
                (all_text_entity_info or {}).get("count", 0) or 0
            ),
            elapsed_ms=elapsed_ms,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
        )
        _msg(f"Import report: {_remember_import_report(opts, report_path, pdf_path)}")
    except (OSError, RuntimeError, TypeError, ValueError, ImportError) as e:
        _warn(f"Import report write failed: {e}")

    return not cancelled
