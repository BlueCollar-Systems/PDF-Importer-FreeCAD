# -*- coding: utf-8 -*-
# PDFScaleTool.py — SketchUp-style "Measure & Scale" tool
# BlueCollar-Systems — BUILT. NOT BOUGHT.
"""
Scale imported PDF geometry by picking two reference points and typing the
known real-world dimension.  Works like SketchUp's tape-measure scale:

  Method 1 (Selection-based):
    1. Select two vertices or edge endpoints in the 3D view
    2. Click "Scale by Reference..."
    3. Dialog shows measured distance — type the real dimension
    4. Everything scales

  Method 2 (Dialog-based):
    1. Click "Scale by Reference..." with nothing selected
    2. Enter coordinates of two known points manually
    3. Type the real dimension
    4. Everything scales

Accepts unit suffixes: mm, cm, m, in, ft, ', "
Accepts compound: 5'-6" or 5' 6 1/2"
"""
from __future__ import annotations

import json
import math
import re

try:
    import FreeCAD
    import FreeCADGui
    import Part
    from FreeCAD import Vector
except ImportError:
    FreeCAD = FreeCADGui = Part = Vector = None

try:
    from PySide6 import QtWidgets, QtCore, QtGui
except ImportError:
    try:
        from PySide2 import QtWidgets, QtCore, QtGui
    except ImportError:
        QtWidgets = QtCore = QtGui = None

from pdfcadcore.length_reader import NOT_ONE_LENGTH, plain_marks, read_bare, read_length


# ──────────────────────────────────────────────────────────────────────
# Unit parsing — proper sequential parser, not one monster regex
# ──────────────────────────────────────────────────────────────────────
def parse_dimension_mm(text: str) -> float:
    """Parse a typed dimension into millimeters.

    Every spelling that Tag Logic and Steel Logic read is read the same here:
    5'-6"  5ft - 6 1/2in  5'-6-1/2"  3-1/2"  2.5 ft  3,200 mm  25,4 mm.
    A number with no unit is millimeters. Text that could mean two lengths
    raises ValueError with the reason.
    """
    text = str(text or "").strip()
    if not text:
        raise ValueError("Empty dimension")
    reading = read_length(text)
    if reading.ok:
        return reading.inches * 25.4
    bare = read_bare(text)
    if bare.ok:
        return bare.inches
    unit = re.fullmatch(r"[\d\s./-]+([a-zA-Z\"'][^\d]*)", text)
    if unit and reading.reason == NOT_ONE_LENGTH:
        raise ValueError(f"Unknown unit: '{unit.group(1)}'")
    reason = reading.reason if bare.reason == NOT_ONE_LENGTH else bare.reason
    raise ValueError(f"'{text}'. {reason}")


# ──────────────────────────────────────────────────────────────────────
# Drawing scale (title block) parsing for Quick Scale
# ──────────────────────────────────────────────────────────────────────
# Title-block scales a shop drawing uses. Each one enlarges the imported
# sheet (paper size) to full size: 1:50 -> 50x, 1/4"=1'-0" -> 48x.
DRAWING_SCALE_PRESETS = (
    "1:1", "1:2", "1:5", "1:10", "1:20", "1:25", "1:50", "1:100", "1:200",
    "3\"=1'-0\"", "1-1/2\"=1'-0\"", "1\"=1'-0\"", "3/4\"=1'-0\"",
    "1/2\"=1'-0\"", "3/8\"=1'-0\"", "1/4\"=1'-0\"", "3/16\"=1'-0\"",
    "1/8\"=1'-0\"",
)

_SCALE_HELP = (
    "Type a drawing scale like 1:50 or 1/4\"=1'-0\", "
    "or a number like 2 to double the size."
)

_RE_RATIO = re.compile(r"^\s*(\d*\.?\d+)\s*:\s*(\d*\.?\d+)\s*$")


def _arch_factor(text: str):
    """1/4"=1'-0" -> 48. None when the text is not paper = real."""
    sides = text.split("=")
    if len(sides) != 2:
        return None
    paper, real = read_length(sides[0]), read_length(sides[1])
    if not paper.ok or not real.ok or paper.inches <= 0:
        return None
    return real.inches / paper.inches


def parse_drawing_scale(text: str) -> float:
    """Return the factor that takes a drawing at this scale to full size.

    1:50 -> 50 (enlarge 50 times), 2:1 -> 0.5, 1/4"=1'-0" -> 48,
    1-1/2"=1'-0" -> 8. A plain number is a custom factor (2 = double).
    Zero, negative or unreadable entries raise ValueError in plain words.
    """
    raw = str(text or "")
    t = plain_marks(raw)
    factor = None
    try:
        ratio = _RE_RATIO.match(t)
        arch = _arch_factor(t)
        if ratio:
            paper, real = float(ratio.group(1)), float(ratio.group(2))
            if paper > 0 and real > 0:
                factor = real / paper
        elif arch is not None:
            factor = arch
        elif re.fullmatch(r"\d*\.?\d+", t):
            factor = float(t)
    except (ValueError, ZeroDivisionError):
        factor = None
    if factor is None or not math.isfinite(factor) or factor <= 0:
        raise ValueError(f"'{raw.strip()}' is not a drawing scale. {_SCALE_HELP}")
    return factor


def quick_scale_question(text: str, factor: float) -> str:
    """The plain-English confirmation shown before Quick Scale changes anything."""
    label = str(text or "").strip()
    plain = plain_marks(label)
    is_scale = bool(_RE_RATIO.match(plain)) or _arch_factor(plain) is not None
    if factor > 1:
        how = f"Enlarge the drawing {factor:g}x"
    else:
        how = f"Shrink the drawing to {factor:g}x"
    if is_scale:
        return f"{how} ({label} to full size)?"
    return f"{how} (custom factor {label})?"


# ──────────────────────────────────────────────────────────────────────
# Get selected points from FreeCAD selection
# ──────────────────────────────────────────────────────────────────────
def _get_selected_points() -> list:
    """Extract 3D points from the current FreeCAD selection.
    
    Tries multiple strategies:
    1. Sub-element vertices (user clicked a specific vertex)
    2. Edge endpoints (user clicked a line/wire)
    3. Picked points on faces/edges (click position on geometry)
    4. Shape bounding box centers (user selected whole objects)
    """
    points = []
    sel = FreeCADGui.Selection.getSelectionEx()

    for selobj in sel:
        # Strategy 1 & 2: Sub-element selections
        for sub in selobj.SubObjects:
            if hasattr(sub, "Point"):
                points.append(sub.Point)
            elif hasattr(sub, "Vertexes") and sub.Vertexes:
                for v in sub.Vertexes:
                    points.append(v.Point)

        # Strategy 3: Picked points (where the user actually clicked)
        if hasattr(selobj, "PickedPoints") and selobj.PickedPoints:
            for pp in selobj.PickedPoints:
                points.append(pp)

        # Strategy 4: If we still have nothing, try the object's shape
        if not points and selobj.Object:
            obj = selobj.Object
            if hasattr(obj, "Shape") and hasattr(obj.Shape, "Vertexes"):
                verts = obj.Shape.Vertexes
                if verts:
                    # Use first and last vertex of the shape
                    points.append(verts[0].Point)
                    if len(verts) > 1:
                        points.append(verts[-1].Point)
            elif hasattr(obj, "Placement"):
                points.append(obj.Placement.Base)

    # Deduplicate very close points
    if len(points) > 2:
        unique = [points[0]]
        for p in points[1:]:
            if all(math.hypot(p.x - u.x, p.y - u.y) > 0.001 for u in unique):
                unique.append(p)
        points = unique

    return points



def _collect_scale_targets(objects):
    """Flatten groups and filter duplicate children so objects are only scaled once."""
    seen = set()
    out = []

    def walk(obj):
        if obj is None:
            return
        name = getattr(obj, "Name", None)
        if name and name in seen:
            return
        if name:
            seen.add(name)
        if hasattr(obj, "Group") and obj.isDerivedFrom("App::DocumentObjectGroup"):
            for child in obj.Group:
                walk(child)
            return
        out.append(obj)

    for obj in objects or []:
        walk(obj)
    return out


def _transform_shape_about_origin(shape, factor: float, origin: "Vector"):
    """Scale a FreeCAD shape about an arbitrary origin without double-moving it."""
    if shape is None or shape.isNull():
        return shape
    mat = FreeCAD.Matrix()
    mat.move(-origin)
    mat.scale(factor, factor, factor)
    mat.move(origin)
    return shape.transformGeometry(mat)


# The white paper sheet stores its corners (relative to its Placement) here.
_PAPER_PROPERTY = "PDFPaperDisplayJSON"


def _scale_point(point, factor: float, origin: "Vector"):
    return origin + (point - origin) * factor


def _scale_placement_base(obj, factor: float, origin: "Vector"):
    """Move an object's position about the origin (rotation is kept)."""
    if not hasattr(obj, "Placement"):
        return
    placement = obj.Placement
    placement.Base = _scale_point(placement.Base, factor, origin)
    obj.Placement = placement


def _scale_image_plane(obj, factor: float, origin: "Vector"):
    """Pictures are centred on their Placement: move the centre, resize the sheet."""
    _scale_placement_base(obj, factor, origin)
    obj.XSize = float(obj.XSize) * abs(factor)
    obj.YSize = float(obj.YSize) * abs(factor)


def _scale_paper(obj, factor: float, origin: "Vector"):
    """Grow the white paper sheet with the drawing that sits on it."""
    try:
        from .PDFPaperDisplay import validate
    except ImportError:
        from PDFPaperDisplay import validate
    data = json.loads(getattr(obj, _PAPER_PROPERTY))
    data["corners_mm"] = [
        [float(x) * factor, float(y) * factor, float(z)]
        for x, y, z in data.get("corners_mm", ())
    ]
    validate(data)
    _scale_placement_base(obj, factor, origin)
    setattr(obj, _PAPER_PROPERTY, json.dumps(data, sort_keys=True))


def _is_draft_label(obj) -> bool:
    return getattr(getattr(obj, "Proxy", None), "Type", None) == "Label"


def _scale_label_leader(obj, factor: float, origin: "Vector"):
    """Keep a Draft Label's (hidden) leader pointing at the scaled drawing."""
    if hasattr(obj, "TargetPoint"):
        obj.TargetPoint = _scale_point(obj.TargetPoint, factor, origin)
    points = getattr(obj, "Points", None)
    if points:
        obj.Points = [_scale_point(p, factor, origin) for p in points]


# ──────────────────────────────────────────────────────────────────────
# Scale Dialog
# ──────────────────────────────────────────────────────────────────────
class ScaleDialog(QtWidgets.QDialog):
    """Shows measured distance and asks for the real-world dimension."""

    def __init__(self, measured_mm: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Scale by Reference — BlueCollar-Systems")
        self.setMinimumWidth(440)

        self._measured = measured_mm
        self._result_mm = None

        measured_in = measured_mm / 25.4

        lbl_info = QtWidgets.QLabel(
            f"Measured distance between your two picks:\n"
            f"  {measured_mm:.4f} mm   ({measured_in:.4f} in)")
        lbl_info.setStyleSheet("font-weight: bold; font-size: 11pt;")

        lbl_prompt = QtWidgets.QLabel(
            "Enter the REAL dimension this distance should be:\n"
            "  Examples:  120 mm  ·  4.92 in  ·  5'-6\"  ·  1/2 in  ·  3.5 ft")

        self.dim_edit = QtWidgets.QLineEdit()
        self.dim_edit.setPlaceholderText("e.g. 1'-4  or  16 in  or  406.4 mm")
        self.dim_edit.setStyleSheet("font-size: 14pt; padding: 4px;")
        self.dim_edit.setFocus()
        self.dim_edit.textChanged.connect(self._update_preview)

        self.preview_label = QtWidgets.QLabel("")

        # Target group selector
        self.group_combo = QtWidgets.QComboBox()
        self._populate_groups()

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        btns.accepted.connect(self._on_ok)
        btns.rejected.connect(self.reject)

        form = QtWidgets.QFormLayout()
        form.addRow(lbl_info)
        form.addRow(lbl_prompt)
        form.addRow("Real dimension:", self.dim_edit)
        form.addRow(self.preview_label)
        form.addRow("Scale target:", self.group_combo)

        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(btns)

    def _populate_groups(self):
        self.group_combo.addItem("Entire document", None)
        doc = FreeCAD.ActiveDocument
        if doc:
            for obj in doc.Objects:
                if obj.isDerivedFrom("App::DocumentObjectGroup"):
                    self.group_combo.addItem(obj.Label, obj.Name)

    def _update_preview(self, text):
        try:
            real = parse_dimension_mm(text)
            ratio = real / self._measured
            self.preview_label.setText(
                f"Scale factor: {ratio:.6f}  ({real:.2f} mm)")
            self.preview_label.setStyleSheet("color: green; font-weight: bold;")
        except (ValueError, ZeroDivisionError):
            self.preview_label.setText("(enter a valid dimension)")
            self.preview_label.setStyleSheet("color: gray;")

    def _on_ok(self):
        try:
            self._result_mm = parse_dimension_mm(self.dim_edit.text())
            self.accept()
        except (ValueError, ZeroDivisionError) as e:
            QtWidgets.QMessageBox.warning(
                self, "Invalid Input", f"Cannot parse dimension:\n{e}")

    @property
    def real_mm(self) -> float:
        return self._result_mm or self._measured

    @property
    def target_group_name(self) -> str:
        return self.group_combo.currentData()


# ──────────────────────────────────────────────────────────────────────
# Manual Point Entry Dialog (fallback when nothing is selected)
# ──────────────────────────────────────────────────────────────────────
class PointEntryDialog(QtWidgets.QDialog):
    """Enter two reference point coordinates manually."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Scale by Reference — Pick Two Points")
        self.setMinimumWidth(400)

        info = QtWidgets.QLabel(
            "Enter coordinates of two points on a known dimension.\n\n"
            "TIP: Hover over vertices in FreeCAD — the coordinates\n"
            "show in the status bar at the bottom of the window.\n"
            "Or select two vertices/edges BEFORE clicking this button.")
        info.setStyleSheet("font-size: 10pt;")

        self.x1 = self._spin(); self.y1 = self._spin()
        self.x2 = self._spin(); self.y2 = self._spin()

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)

        form = QtWidgets.QFormLayout()
        form.addRow(info)
        form.addRow("Point 1 — X:", self.x1)
        form.addRow("Point 1 — Y:", self.y1)
        form.addRow("", QtWidgets.QLabel(""))
        form.addRow("Point 2 — X:", self.x2)
        form.addRow("Point 2 — Y:", self.y2)

        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(btns)

    def _spin(self):
        s = QtWidgets.QDoubleSpinBox()
        s.setRange(-1e9, 1e9)
        s.setDecimals(4)
        s.setSuffix(" mm")
        return s

    def get_points(self):
        return (Vector(self.x1.value(), self.y1.value(), 0),
                Vector(self.x2.value(), self.y2.value(), 0))


# ──────────────────────────────────────────────────────────────────────
# Scaling logic
# ──────────────────────────────────────────────────────────────────────
def _scale_objects(objects, factor: float, origin: "Vector"):
    """Scale a list of FreeCAD objects uniformly about an origin point.
    
    Uses direct shape transformation instead of Draft.scale() for speed.
    Draft.scale() copies/recreates each object individually — painfully slow
    for 6000+ objects. Direct transform modifies geometry in-place.
    """
    n = len(objects)
    progress = None

    if FreeCAD.GuiUp and QtWidgets and n > 20:
        try:
            progress = QtWidgets.QProgressDialog(
                "Scaling geometry...", "Cancel", 0, n)
            progress.setWindowTitle("Scale by Reference")
            progress.setMinimumDuration(300)
            progress.setWindowModality(QtCore.Qt.WindowModal)
        except (AttributeError, RuntimeError):
            progress = None

    if origin is None:
        origin = Vector(0, 0, 0)
    # Build a scale matrix once when scaling about global zero
    mat = None
    if abs(origin.x) < 1e-12 and abs(origin.y) < 1e-12 and abs(origin.z) < 1e-12:
        mat = FreeCAD.Matrix()
        mat.scale(factor, factor, factor)

    scaled = 0
    not_scaled = []
    for i, obj in enumerate(objects):
        if progress and i % 200 == 0:
            progress.setValue(i)
            progress.setLabelText(f"Scaling... {i}/{n}")
            if progress.wasCanceled():
                FreeCAD.Console.PrintWarning("Scale cancelled.\n")
                break
            try:
                QtWidgets.QApplication.processEvents()
            except (AttributeError, RuntimeError):
                pass

        try:
            if getattr(obj, "TypeId", "") == "Image::ImagePlane":
                # Pictures (scanned pages, embedded images, raster text) have
                # no Shape: resize the picture itself, not just its position.
                _scale_image_plane(obj, factor, origin)
                scaled += 1
                continue
            if getattr(obj, _PAPER_PROPERTY, None):
                _scale_paper(obj, factor, origin)
                scaled += 1
                continue

            has_shape = hasattr(obj, "Shape") and not obj.Shape.isNull()
            has_font = (hasattr(obj, "ViewObject")
                        and hasattr(obj.ViewObject, "FontSize"))

            if has_shape:
                # Shape objects: transformGeometry handles all coordinates
                # Do NOT also move Placement — that would double-move
                obj.Shape = _transform_shape_about_origin(obj.Shape, factor, origin) if mat is None else obj.Shape.transformGeometry(mat)
                scaled += 1
            elif has_font:
                # Text/annotation objects: scale position + font size
                _scale_placement_base(obj, factor, origin)
                try:
                    obj.ViewObject.FontSize = obj.ViewObject.FontSize * factor
                except (AttributeError, TypeError):
                    pass
                scaled += 1
            else:
                # Other objects (groups, etc.): just scale placement
                _scale_placement_base(obj, factor, origin)
            if _is_draft_label(obj):
                _scale_label_leader(obj, factor, origin)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            not_scaled.append(str(getattr(obj, "Label", "") or getattr(obj, "Name", "")))

    if progress:
        progress.setValue(n)
        progress.close()

    FreeCAD.Console.PrintMessage(f"Transformed {scaled} shapes.\n")
    if not_scaled:
        FreeCAD.Console.PrintWarning(
            f"Scale: {len(not_scaled)} object(s) could not be scaled and kept "
            f"their size: {', '.join(not_scaled[:10])}"
            f"{' ...' if len(not_scaled) > 10 else ''}\n")


def apply_scale(measured_mm: float, real_mm: float, target_group_name=None, origin=None):
    """Scale geometry by ratio real/measured about the picked origin."""
    if measured_mm <= 0:
        return
    factor = real_mm / measured_mm
    doc = FreeCAD.ActiveDocument
    if not doc:
        return

    if target_group_name:
        grp = doc.getObject(target_group_name)
        if grp and hasattr(grp, "Group"):
            objects = _collect_scale_targets(grp.Group[:])
        else:
            objects = _collect_scale_targets(doc.Objects[:])
    else:
        objects = _collect_scale_targets(doc.Objects[:])

    FreeCAD.Console.PrintMessage(
        f"Scaling {len(objects)} objects by {factor:.6f}...\n")

    # Wrap in undo transaction so the user can Ctrl+Z to undo the scale
    doc.openTransaction("Scale by Reference")

    try:
        if origin is None:
            origin = Vector(0, 0, 0)
        _scale_objects(objects, factor, origin)
        doc.recompute()
    except Exception:
        doc.abortTransaction()
        raise
    doc.commitTransaction()

    # Fit view to new extents
    try:
        FreeCADGui.ActiveDocument.ActiveView.fitAll()
    except (AttributeError, RuntimeError):
        pass

    FreeCAD.Console.PrintMessage(
        f"Scaled by {factor:.6f}  ({real_mm:.2f} mm / {measured_mm:.2f} mm)\n")


# ──────────────────────────────────────────────────────────────────────
# FreeCAD Commands
# ──────────────────────────────────────────────────────────────────────
class ScaleByReferenceCommand:
    """Scale by picking two reference points on a known dimension."""

    def GetResources(self):
        return {
            "Pixmap": "",
            "MenuText": "Scale by Reference…",
            "ToolTip": ("Select two vertices or an edge, then click this.\n"
                        "Type the real-world measurement and everything scales.\n"
                        "Like SketchUp's tape-measure scale."),
        }

    def IsActive(self):
        return FreeCAD.ActiveDocument is not None

    def Activated(self):
        # Try to get points from the current selection first
        points = _get_selected_points()

        if len(points) >= 2:
            p1, p2 = points[0], points[1]
            measured = math.hypot(p2.x - p1.x, p2.y - p1.y)
            if measured < 1e-9:
                QtWidgets.QMessageBox.warning(
                    None, "Scale Tool",
                    "Selected points are identical — cannot measure distance.")
                return
            FreeCAD.Console.PrintMessage(
                f"Scale Tool: measured {measured:.4f} mm between selected points\n")
            self._show_scale_dialog(measured, points[0])
        else:
            # Nothing useful selected — guide the user
            reply = QtWidgets.QMessageBox.question(
                None, "Scale by Reference",
                "No geometry selected.\n\n"
                "To use this tool:\n"
                "  1. Click on a LINE (wire edge) with a known length\n"
                "  2. Then click 'Scale by Reference' again\n\n"
                "Or click 'Yes' to enter coordinates manually.",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                QtWidgets.QMessageBox.No)

            if reply == QtWidgets.QMessageBox.Yes:
                dlg = PointEntryDialog()
                exec_fn = getattr(dlg, "exec", None) or getattr(dlg, "exec_", None)
                if exec_fn and exec_fn() == QtWidgets.QDialog.Accepted:
                    p1, p2 = dlg.get_points()
                    measured = math.hypot(p2.x - p1.x, p2.y - p1.y)
                    if measured < 1e-9:
                        QtWidgets.QMessageBox.warning(
                            None, "Scale Tool", "Points are identical.")
                        return
                    self._show_scale_dialog(measured, p1)

    def _show_scale_dialog(self, measured_mm: float, origin=None):
        dlg = ScaleDialog(measured_mm)
        exec_fn = getattr(dlg, "exec", None) or getattr(dlg, "exec_", None)
        if exec_fn and exec_fn() == QtWidgets.QDialog.Accepted:
            apply_scale(measured_mm, dlg.real_mm, dlg.target_group_name, origin=origin)


class QuickScaleCommand:
    """Enlarge the drawing to full size from its title-block scale."""

    def GetResources(self):
        return {
            "Pixmap": "",
            "MenuText": "Quick Scale (drawing scale)…",
            "ToolTip": ("Enlarge the drawing to full size from the scale in its title block\n"
                        "(1:50 makes it 50 times bigger; 1/4\"=1'-0\" makes it 48 times bigger).\n"
                        "Or type a number as a custom factor (2 = double, 0.5 = half).\n"
                        "Scales the selected objects, or the whole drawing when nothing\n"
                        "is selected. Edit > Undo puts it back."),
        }

    def IsActive(self):
        return FreeCAD.ActiveDocument is not None

    def Activated(self):
        text, ok = QtWidgets.QInputDialog.getItem(
            None,
            "Drawing scale (from the title block) - enlarges the drawing to full size",
            "Pick or type the drawing scale printed in the title block.\n"
            "1:50 makes the drawing 50 times bigger, 1/4\"=1'-0\" makes it 48 times bigger.\n"
            "Or type a number as a custom factor (2 = double, 0.5 = half).",
            list(DRAWING_SCALE_PRESETS), 0, True)
        if not ok or not str(text).strip():
            return
        text = str(text).strip()
        try:
            factor = parse_drawing_scale(text)
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(None, "Quick Scale", str(exc))
            return
        if abs(factor - 1.0) < 1e-12:
            QtWidgets.QMessageBox.information(
                None, "Quick Scale",
                f"{text} is already full size. Nothing was changed.")
            return

        doc = FreeCAD.ActiveDocument
        sel = FreeCADGui.Selection.getSelection()
        objects = sel if sel else doc.Objects
        what = (f"This scales the {len(sel)} selected object(s)." if sel
                else "This scales the whole drawing.")
        answer = QtWidgets.QMessageBox.question(
            None, "Quick Scale",
            f"{quick_scale_question(text, factor)}\n\n{what}\n"
            "Edit > Undo puts it back.",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.Yes)
        if answer != QtWidgets.QMessageBox.Yes:
            return

        # One undo step, like Scale by Reference.
        doc.openTransaction("Quick Scale")
        try:
            _scale_objects(_collect_scale_targets(list(objects)), factor, Vector(0, 0, 0))
            doc.recompute()
        except Exception:
            doc.abortTransaction()
            raise
        doc.commitTransaction()

        try:
            FreeCADGui.ActiveDocument.ActiveView.fitAll()
        except (AttributeError, RuntimeError):
            pass

        FreeCAD.Console.PrintMessage(f"Quick scaled by {factor:.6f} ({text})\n")
