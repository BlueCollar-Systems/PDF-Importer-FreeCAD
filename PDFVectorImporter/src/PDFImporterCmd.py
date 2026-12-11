# -*- coding: utf-8 -*-
# PDFImporterCmd.py — GUI command to import PDF with options dialog
# BlueCollar-Systems — BUILT. NOT BOUGHT.
#
# BCS-ARCH-001 Rule 5 sweep: this dialog exposes only the user-facing
# controls — Mode, Text rendering, Import text — plus legitimate workflow
# controls (pages, scale, grouping, page arrangement). Every quality-tier
# dial (arc_mode, cleanup_level, lineweight_mode, hatch_mode, raster_dpi,
# bezier_segments, merge_tolerance, detect_arcs, make_faces, map_dashes,
# strict_text_fidelity, force_raster, raster_fallback) is removed. Internal
# defaults from ImportConfig apply universally.
from __future__ import annotations

import os
import sys

_addon_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _addon_root not in sys.path:
    sys.path.insert(0, _addon_root)
try:
    from PDFVectorImporter.runtime_paths import activate_bundled_runtime_if_available
except ModuleNotFoundError as exc:
    if exc.name not in {"PDFVectorImporter", "PDFVectorImporter.runtime_paths"}:
        raise
    from runtime_paths import activate_bundled_runtime_if_available

activate_bundled_runtime_if_available(_addon_root)

from PDFVectorImporter.pdfcadcore.fitz_loader import PdfOpenError, safe_open

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24 preferred name
except ImportError:
    try:
        import fitz  # Legacy fallback
    except ImportError:
        fitz = None

# Shelved 2026-07-06: closed-region shape extrusion deferred; code retained.
SHAPE_EXTRUSION_UI_ENABLED = False

try:
    from PySide6 import QtWidgets
except ImportError:
    from PySide2 import QtWidgets

import FreeCAD


def format_import_work_summary(plan):
    """Format the transparent preflight units shown before host creation."""
    pages = list((plan or {}).get("pages", []) or [])
    drawing = sum(int(page.get("drawing_operations", 0) or 0) for page in pages)
    text = sum(int(page.get("text_characters", 0) or 0) for page in pages)
    images = sum(int(page.get("image_instances", 0) or 0) for page in pages)
    risk = str((plan or {}).get("highest_risk", "normal") or "normal").replace(
        "_", " "
    )
    return (
        f"{len(pages)} selected page(s)\n"
        f"{drawing:,} drawing operations\n"
        f"{text:,} text characters\n"
        f"{images:,} image instances\n"
        f"{int((plan or {}).get('total_units', 0) or 0):,} total work units\n"
        f"Complexity risk: {risk}"
    )


class ImportProgressController:
    """Translate core progress events into one cancellable whole-import dialog."""

    def __init__(self, parent=None):
        self.dialog = QtWidgets.QProgressDialog(
            "Analyzing selected PDF pages...", "Cancel", 0, 1000, parent
        )
        self.dialog.setWindowTitle("PDF Vector Importer")
        self.dialog.setMinimumDuration(0)
        self.dialog.setValue(0)
        self._page_prefix_units = {}
        self._total_units = 0

    def set_plan(self, plan):
        running = 0
        self._page_prefix_units = {}
        for page in (plan or {}).get("pages", []) or []:
            page_number = int(page["page_number"])
            self._page_prefix_units[page_number] = running
            running += int(page.get("total_units", 0) or 0)
        self._total_units = running

    def __call__(self, event):
        page_number = int(event.get("page_number", 0) or 0)
        completed = int(event.get("completed_units", 0) or 0)
        if self._total_units > 0:
            overall = self._page_prefix_units.get(page_number, 0) + completed
            value = int(1000 * min(overall, self._total_units) / self._total_units)
        else:
            page_index = max(1, int(event.get("page_index", 1) or 1))
            page_total = max(1, int(event.get("total_pages", 1) or 1))
            page_fraction = int(event.get("page_percent", 0) or 0) / 100.0
            value = int(1000 * ((page_index - 1) + page_fraction) / page_total)
        unit_detail = ""
        page_units = int(event.get("total_units", 0) or 0)
        if page_units:
            unit_detail = f" — {completed:,}/{page_units:,} work units"
        self.dialog.setValue(max(0, min(1000, value)))
        self.dialog.setLabelText(
            f"{event.get('label', 'Importing PDF')}{unit_detail}"
        )
        try:
            QtWidgets.QApplication.processEvents()
        except (AttributeError, RuntimeError):
            pass
        return not self.dialog.wasCanceled()

    def close(self):
        self.dialog.close()


def _ask_resume_choice(parent, prompt, complete):
    """Ask Resume / Start over / Cancel for a stopped import. Returns the choice."""
    box = QtWidgets.QMessageBox(parent)
    box.setWindowTitle("Resume PDF Import")
    box.setText(prompt)
    box.setIcon(QtWidgets.QMessageBox.Question)
    pages = "1 page" if complete == 1 else f"{complete} pages"
    resume_btn = box.addButton(
        "Resume remaining pages", QtWidgets.QMessageBox.AcceptRole)
    restart_btn = box.addButton(
        f"Start over (replace the {pages} already imported)",
        QtWidgets.QMessageBox.DestructiveRole)
    cancel_btn = box.addButton("Cancel", QtWidgets.QMessageBox.RejectRole)
    box.setDefaultButton(resume_btn)
    box.setEscapeButton(cancel_btn)
    exec_fn = getattr(box, "exec", None) or getattr(box, "exec_", None)
    exec_fn()
    clicked = box.clickedButton()
    if clicked is resume_btn:
        return "resume"
    if clicked is restart_btn:
        return "start_over"
    return "cancel"


def run_interactive_import(core, pdf_path, opts, parent=None):
    """Plan, confirm, run, and report an interactive import truthfully."""
    progress = ImportProgressController(parent)
    opts.progress_callback = progress
    try:
        plan = core.estimate_import_work(pdf_path, opts)
        progress.set_plan(plan)
        resumable = core.find_resumable_import_session(pdf_path, opts)
        summary = format_import_work_summary(plan)
        if resumable:
            complete = len(resumable["completed_pages"])
            requested = len(resumable["requested_pages"])
            prompt = (
                f"{summary}\n\nThis PDF was imported into this document before "
                f"and stopped with {complete} of {requested} pages done.\n"
                "Resume the remaining pages, or start over and replace the "
                "pages already imported?"
            )
            choice = _ask_resume_choice(parent, prompt, complete)
        else:
            prompt = f"{summary}\n\nStart this import?"
            title = "PDF Import Work Estimate"
            buttons = QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.Cancel
            answer = QtWidgets.QMessageBox.question(
                parent, title, prompt, buttons, QtWidgets.QMessageBox.Yes
            )
            choice = "start" if answer == QtWidgets.QMessageBox.Yes else "cancel"
        if choice == "cancel":
            opts.import_status = "cancelled"
            FreeCAD.Console.PrintMessage("PDF import cancelled before model changes.\n")
            return False
        if choice == "resume":
            opts.resume_session_name = resumable["host"].Name
        elif choice == "start_over":
            # One undo step removes only the pages that session recorded (and
            # the session itself); then a fresh import runs as usual.
            discarded = core.discard_import_session(resumable)
            FreeCAD.Console.PrintMessage(
                f"Removed the {len(discarded.get('page_groups', []))} page(s) from the "
                "earlier stopped import; Edit > Undo 'Start PDF import over' "
                "brings them back.\n"
            )
            opts.resume_session_name = None
        completed = bool(core.import_pdf(pdf_path, opts))
        if not completed:
            session_info = (getattr(opts, "_report_extra", {}) or {}).get(
                "import_session", {}
            )
            done = len(session_info.get("completed_pages", []) or [])
            requested = len(session_info.get("requested_pages", []) or [])
            FreeCAD.Console.PrintMessage(
                f"PDF import cancelled after {done} of {requested} pages. "
                "Completed pages are kept; save the FreeCAD document to resume later.\n"
            )
        return completed
    except core.ImportCancelled:
        opts.import_status = "cancelled"
        FreeCAD.Console.PrintMessage("PDF import cancelled before model changes.\n")
        return False
    finally:
        opts.progress_callback = None
        progress.close()


# ──────────────────────────────────────────────────────────────────────
# Import outcome: every import ends with a plain message
# ──────────────────────────────────────────────────────────────────────
# A failed import always shows one box with the reason, the page and where the
# report is. A finished import shows one warning box only when something was
# stepped down or left out; a clean import shows none (the drawing appearing
# is the feedback). With quiet=True, or with no GUI, nothing pops up: the
# same sentences go to the Report view only (batch and headless runs).

def _is_quiet(quiet):
    if quiet is not None:
        return bool(quiet)
    return not bool(getattr(FreeCAD, "GuiUp", False))


def _report_extra(opts):
    extra = getattr(opts, "_report_extra", None)
    return extra if isinstance(extra, dict) else {}


def _report_folder(report_path):
    path = str(report_path or "")
    if not path or not os.path.isfile(path):
        return ""
    return os.path.dirname(os.path.abspath(path))


def _open_report_folder(folder):
    """Open the report folder in the system file browser; never raises."""
    try:
        try:
            from PySide6 import QtCore, QtGui
        except ImportError:
            from PySide2 import QtCore, QtGui
        if QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(folder)):
            return True
    except Exception:
        pass
    try:
        if hasattr(os, "startfile"):
            os.startfile(folder)  # noqa: S606 - a local folder the importer wrote
            return True
    except OSError:
        pass
    return False


def _message_enum(name, scope):
    box = QtWidgets.QMessageBox
    value = getattr(box, name, None)
    if value is None:
        value = getattr(getattr(box, scope), name)
    return value


def _show_outcome_box(kind, title, text, report_path=None, parent=None):
    """One message box with an 'Open report folder' button when there is one."""
    box = QtWidgets.QMessageBox(parent)
    box.setIcon(_message_enum("Critical" if kind == "critical" else "Warning", "Icon"))
    box.setWindowTitle(title)
    box.setText(text)
    folder = _report_folder(report_path)
    open_button = None
    if folder:
        open_button = box.addButton("Open report folder", _message_enum("ActionRole", "ButtonRole"))
    box.addButton(_message_enum("Ok", "StandardButton"))
    exec_fn = getattr(box, "exec", None) or getattr(box, "exec_", None)
    exec_fn()
    if open_button is not None and box.clickedButton() == open_button:
        _open_report_folder(folder)
    return box


def _failed_page(exc, opts):
    for source in (exc, getattr(exc, "__cause__", None)):
        page = getattr(source, "bcs_failed_page", None)
        if page is not None:
            return page
    failure = _report_extra(opts).get("page_failure")
    if isinstance(failure, dict):
        return failure.get("last_evaluated_page")
    return None


def _failure_report_path(exc, opts):
    for source in (exc, getattr(exc, "__cause__", None)):
        path = getattr(source, "bcs_report_path", None)
        if path:
            return str(path)
    return str(getattr(opts, "_last_import_report_path", "") or "")


def show_import_failure(exc, opts, parent=None, *, title="Import Failed", quiet=None):
    """Tell the user plainly that the import failed, why, where, and what is left.

    Returns the message text. Shows one critical box unless quiet (or no GUI).
    """
    extra = _report_extra(opts)
    rollback = extra.get("rollback") if isinstance(extra.get("rollback"), dict) else {}
    if rollback.get("cleanup_complete") is False:
        lead = ("This PDF could not be imported, and the importer could not remove "
                "everything it had started. Check the drawing before you save it.")
    else:
        lead = "This PDF could not be imported. Nothing was added to your drawing."
    try:
        reason = str(exc) or type(exc).__name__
    except Exception:
        reason = type(exc).__name__
    lines = [lead, "", "Reason: %s" % reason]
    page = _failed_page(exc, opts)
    if page is not None:
        lines.append("Page: %s" % page)
    report_path = _failure_report_path(exc, opts)
    if report_path:
        lines.append("Details: %s" % report_path)
    text = "\n".join(lines)
    import traceback
    details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    FreeCAD.Console.PrintError(
        "Import failed: %s%s. Report: %s\n%s"
        % (reason, " (page %s)" % page if page is not None else "",
           report_path or "not written", details)
    )
    if not _is_quiet(quiet):
        _show_outcome_box("critical", title, text, report_path, parent)
    return text


def _plural(count, word):
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def _pages_text(pages):
    pages = sorted({int(page) for page in (pages or [])})
    if not pages:
        return ""
    return " (page%s %s)" % ("" if len(pages) == 1 else "s", ", ".join(str(p) for p in pages))


def _degrade_sentences(extra):
    """One plain sentence per *_items_degraded block that has items in it.

    A damaged PDF that had to be repaired to open comes first: the import went
    ahead, but part of the drawing may be missing from every page.
    """
    sentences = []
    repair_note = str(extra.get("pdf_repair_note") or "").strip()
    if repair_note:
        sentences.append(repair_note)
    text = extra.get("text_items_degraded")
    if isinstance(text, dict) and int(text.get("total", 0) or 0) > 0:
        total = int(text.get("total", 0) or 0)
        lowered = int(text.get("delivered_at_lower_rung", 0) or 0)
        dropped = int(text.get("dropped", 0) or 0)
        sentences.append(
            "%s could not be drawn as requested%s: %d drawn as outlines or "
            "pictures instead, %d left out."
            % (_plural(total, "text item"), _pages_text(text.get("pages")), lowered, dropped))
    geometry = extra.get("geometry_items_degraded")
    if isinstance(geometry, dict) and int(geometry.get("total", 0) or 0) > 0:
        total = int(geometry.get("total", 0) or 0)
        outlined = int(geometry.get("delivered_as_outline", 0) or 0)
        partial = int(geometry.get("partly_delivered", 0) or 0)
        skipped = int(geometry.get("skipped", 0) or 0)
        polygonal = int(geometry.get("delivered_as_polygonal_fill", 0) or 0)
        sentences.append(
            "%s could not be built as requested%s: %d drawn as plain lines instead%s%s, "
            "%d left out."
            % (_plural(total, "drawing item"), _pages_text(geometry.get("pages")), outlined,
               ", %d drawn as polygonal fills" % polygonal if polygonal else "",
               ", %d only partly drawn" % partial if partial else "", skipped))
    pictures = extra.get("picture_items_degraded")
    if isinstance(pictures, dict) and int(pictures.get("total", 0) or 0) > 0:
        total = int(pictures.get("total", 0) or 0)
        sentences.append(
            "%s could not be placed%s and %s left out."
            % (_plural(total, "picture"), _pages_text(pictures.get("pages")),
               "was" if total == 1 else "were"))
    known = {"text_items_degraded", "geometry_items_degraded", "picture_items_degraded"}
    for key, block in sorted(extra.items()):
        if (key.endswith("_items_degraded") and key not in known
                and isinstance(block, dict) and int(block.get("total", 0) or 0) > 0):
            sentences.append(
                "%s could not be delivered as requested%s."
                % (_plural(int(block["total"]), key[: -len("_items_degraded")].replace("_", " ") + " item"),
                   _pages_text(block.get("pages"))))
    crosscheck = extra.get("scale_crosscheck")
    if isinstance(crosscheck, dict) and crosscheck.get("level") == "warn":
        # "No scale found" is the normal state of most PDFs, not a step-down.
        reasons = [reason for reason in (crosscheck.get("reasons") or []) if reason != "no_scale_detected"]
        banner = str(crosscheck.get("banner") or crosscheck.get("user_message") or "").strip()
        if reasons and banner:
            sentences.append("Scale note: %s" % banner)
    return sentences


def _written_report(opts):
    path = str(getattr(opts, "_last_import_report_path", "") or "")
    if path and os.path.isfile(path):
        try:
            import json

            with open(path, "r", encoding="utf-8") as handle:
                report = json.load(handle)
            if isinstance(report, dict):
                return report, path
        except (OSError, ValueError):
            pass
    return None, path


def show_import_result(opts, parent=None, *, quiet=None):
    """After a finished import: one warning box only when something stepped down.

    Returns the message text, or "" for a clean import (no box at all).
    """
    report, report_path = _written_report(opts)
    if report is not None:
        extra = report.get("extra") if isinstance(report.get("extra"), dict) else {}
        pages = (report.get("input") or {}).get("pages")
    else:
        extra = _report_extra(opts)
        pages = len(((extra.get("import_session") or {}).get("completed_pages")) or [])
    sentences = _degrade_sentences(extra)
    if not sentences:
        return ""
    head = "Imported %s." % _plural(int(pages or 0), "page") if pages else "Import finished."
    text = " ".join([head] + sentences)
    if report_path:
        text += " Details: %s" % report_path
    FreeCAD.Console.PrintWarning("PDF import: %s\n" % text)
    if not _is_quiet(quiet):
        _show_outcome_box("warning", "PDF Import Finished With Warnings", text, report_path, parent)
    return text


# ──────────────────────────────────────────────────────────────────────
# Options dialog
# ──────────────────────────────────────────────────────────────────────
class ImportPDFDialog(QtWidgets.QDialog):
    """Professional single-flow import dialog (BCS-ARCH-001).

    Default path always uses Auto internally. Vector/Raster/Hybrid appear
    only when the user expands Advanced.
    """

    # Four modes only per BCS-ARCH-001. No presets. Auto is default.
    # Per-parameter tuning comes from ImportConfig classmethods, not
    # dialog-level tuples. Every mode targets identical quality —
    # modes differ by strategy for different input types, not quality tier.
    MODES = {
        "Auto":   {"label": "Auto",   "tooltip": "Analyze and pick Vector/Raster/Hybrid automatically"},
        "Vector": {"label": "Vector", "tooltip": "Extract all vector geometry faithfully"},
        "Raster": {"label": "Raster", "tooltip": "Place as high-DPI image (scanned PDFs)"},
        "Hybrid": {"label": "Hybrid", "tooltip": "Vectors where clean, raster where lossy"},
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Import PDF — BlueCollar-Systems")
        self.setMinimumWidth(420)
        self._page_count = None

        # ── File row ──
        self.file_edit = QtWidgets.QLineEdit()
        self.file_edit.setPlaceholderText("Choose a PDF file…")
        self.file_edit.textChanged.connect(self._on_file_changed)
        browse_btn = QtWidgets.QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse)
        file_row = QtWidgets.QHBoxLayout()
        file_row.addWidget(self.file_edit, 1)
        file_row.addWidget(browse_btn, 0)

        self.tagline_label = QtWidgets.QLabel(
            "Professional import — maximum fidelity; Auto picks vector, "
            "raster, or hybrid per page."
        )
        self.tagline_label.setWordWrap(True)

        # ── Mode (Advanced only — BCS-ARCH-001) ──
        self.mode_combo = QtWidgets.QComboBox()
        for key, meta in self.MODES.items():
            self.mode_combo.addItem(meta["label"], userData=key)
        self.mode_combo.setCurrentText("Auto")
        self.mode_combo.setToolTip(
            "Every strategy targets maximum fidelity (indistinguishable from the source).\n"
            + "\n".join(f"{k} — {v['tooltip']}" for k, v in self.MODES.items())
        )
        self.advanced_group = QtWidgets.QGroupBox("Advanced")
        self.advanced_group.setCheckable(True)
        self.advanced_group.setChecked(False)
        self.advanced_group.setToolTip(
            "Optional: override Auto with Vector, Raster, or Hybrid for all pages."
        )
        advanced_form = QtWidgets.QFormLayout(self.advanced_group)
        advanced_form.addRow("Import strategy:", self.mode_combo)

        # ── Pages ──
        self.page_edit = QtWidgets.QLineEdit("All")
        self.page_edit.setToolTip("1, 1-5, 1,3,7, or All")

        # ── Scale ──
        self.scale_spin = QtWidgets.QDoubleSpinBox()
        self.scale_spin.setDecimals(6)
        self.scale_spin.setRange(1e-6, 100000.0)
        self.scale_spin.setValue(25.4 / 72.0)
        self.scale_spin.setToolTip("Default converts PDF points to mm (25.4/72)")

        # ── Import Text toggle ──
        self.import_text_chk = QtWidgets.QCheckBox("Import text")
        self.import_text_chk.setChecked(True)
        self.import_text_chk.setToolTip(
            "When unchecked, text is not imported at all (equivalent to the\n"
            "old 'No text' option). When checked, the text mode below\n"
            "controls how text is rendered.")

        # ── Text Mode (orthogonal selector — BCS-ARCH-001) ──
        self.text_combo = QtWidgets.QComboBox()
        self.text_combo.addItems(
            ["Text", "Labels", "3D Text", "Glyphs", "Geometry", "Raster"]
        )
        self.text_combo.setCurrentText("3D Text")
        self.text_combo.setToolTip(
            "How text is rendered when Import text is enabled:\n"
            "Text — native FreeCAD annotation text, editable\n"
            "Labels — FreeCAD Draft labels, editable\n"
            "3D Text — solid letter shapes that match the PDF look "
            "(cannot be retyped; choose Text or Labels to edit words)\n"
            "Glyphs — exact glyph geometry from the PDF font\n"
            "Geometry — raw text-outline edges grouped per source text item\n"
            "Raster — one visually exact raster patch per source text item")

        # Enable/disable text mode based on the toggle.
        self.import_text_chk.toggled.connect(self.text_combo.setEnabled)

        # ── Grouping (workflow — kept) ──
        # Every label is a grouping the core really builds (see
        # _GROUPING_LAYER_MODE); the list order matches that table.
        self.grouping_combo = QtWidgets.QComboBox()
        self.grouping_combo.addItems([
            "Page > PDF layers, else colors (recommended)",
            "Page > colors",
            "Page > PDF layers",
            "Page only (no layer or color sub-groups)",
        ])
        self.grouping_combo.setCurrentText(self._GROUPING_DEFAULT)
        self.grouping_combo.setToolTip(
            "How imported lines are grouped in the model tree. Every page gets\n"
            "its own group; this choice sets the sub-groups inside each page:\n"
            "Page > PDF layers, else colors = one sub-group per PDF layer when\n"
            "    the PDF has layers, otherwise one per line color\n"
            "Page > colors = one sub-group per line color\n"
            "Page > PDF layers = one sub-group per PDF layer.\n"
            "    A PDF without layers gets no layer sub-groups.\n"
            "Page only = lines go straight into the page group\n"
            "Text, pictures and hatching keep their own sub-groups in every choice.\n"
            "Markups added in a PDF viewer (clouds, callouts, text boxes, ink,\n"
            "    stamps) go in a PDF MARKUPS sub-group, except with Page only.")

        # ── Page arrangement (workflow — kept) ──
        self.page_arrangement_combo = QtWidgets.QComboBox()
        self.page_arrangement_combo.addItems([
            "Spread (20% gap)",
            "Compact gap",
            "Touching pages",
            "Overlay pages",
        ])
        self.page_arrangement_combo.setCurrentText("Spread (20% gap)")
        self.page_arrangement_combo.setToolTip(
            "How multi-page imports are laid out in model space.\n"
            "Spread (20% gap) keeps pages readable by default.")

        # ── Optional 3D model generation ──
        self.model3d_combo = QtWidgets.QComboBox()
        self.model3d_combo.addItems([
            "Off",
            "Auto (if drawing has 3D evidence)",
            "Extrude closed shapes",
        ])
        self.model3d_combo.setCurrentText("Off")
        self.model3d_combo.setToolTip(
            "Optional 3D model generation for capable hosts.\n"
            "Auto only extrudes when text evidence (plate thickness or member designations) "
            "makes a 3D result honest.\n"
            "Extrude closed shapes is explicit and still skips page-background fills.")

        self.model3d_depth_spin = QtWidgets.QDoubleSpinBox()
        self.model3d_depth_spin.setRange(0.01, 100000.0)
        self.model3d_depth_spin.setDecimals(3)
        self.model3d_depth_spin.setSingleStep(1.0)
        self.model3d_depth_spin.setValue(3.175)
        self.model3d_depth_spin.setSuffix(" mm")
        self.model3d_depth_spin.setToolTip("Extrusion depth for generated solids.")

        # ── Restore last-used settings ──
        self._restore_settings()

        # ── Layout ──
        form = QtWidgets.QFormLayout()
        form.addRow("PDF file:", file_row)
        form.addRow("", self.tagline_label)
        form.addRow("Pages:", self.page_edit)
        form.addRow("Scale (mm/pt):", self.scale_spin)
        form.addRow("", self.import_text_chk)
        form.addRow("Text Mode:", self.text_combo)
        form.addRow("Grouping:", self.grouping_combo)
        form.addRow("Page Layout:", self.page_arrangement_combo)
        if SHAPE_EXTRUSION_UI_ENABLED:
            form.addRow("3D Model:", self.model3d_combo)
            form.addRow("3D Depth:", self.model3d_depth_spin)
        form.addRow(self.advanced_group)

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        btns.accepted.connect(self._validate_and_accept)
        btns.rejected.connect(self.reject)

        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(btns)

    def _browse(self):
        # Remember last folder across sessions
        try:
            grp = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/PDFVectorImporter")
            last_dir = grp.GetString("LastImportDir", "")
        except (AttributeError, RuntimeError, ValueError):
            last_dir = ""

        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Select PDF File", last_dir, "PDF Files (*.pdf)")
        if path:
            # Save this folder for next time
            try:
                grp = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/PDFVectorImporter")
                grp.SetString("LastImportDir", os.path.dirname(path))
            except (AttributeError, RuntimeError, ValueError):
                pass
            self.file_edit.setText(path)
            try:
                self._refresh_page_count(path)
            except (PdfOpenError, ImportError, RuntimeError, OSError, ValueError) as exc:
                QtWidgets.QMessageBox.warning(self, "PDF Import", str(exc))

    def _on_file_changed(self, _text):
        """Page metadata belongs to the selected PDF, never the previous file."""
        self._page_count = None
        self.page_edit.setPlaceholderText("All pages")

    def _refresh_page_count(self, path):
        self._page_count = None
        with safe_open(path) as document:
            self._page_count = document.page_count
        self.page_edit.setPlaceholderText(
            f"1-{self._page_count}  (PDF has {self._page_count} pages)")

    _PARAM_PATH = "User parameter:BaseApp/Preferences/Mod/PDFVectorImporter"

    def _restore_settings(self):
        """Load last-used dialog settings from FreeCAD preferences."""
        try:
            grp = FreeCAD.ParamGet(self._PARAM_PATH)
            mode = grp.GetString("LastMode", "")
            if mode and mode in self.MODES:
                self.mode_combo.setCurrentText(mode)
            # The strategy combo only applies while Advanced is checked.
            # Remember that checkbox, or a saved Vector/Raster choice silently
            # imports as Auto the next time.
            self.advanced_group.setChecked(bool(grp.GetBool("LastAdvanced", False)))
            text_mode = grp.GetString("LastTextMode", "")
            if text_mode == "Labels" and not grp.GetBool("TextDefaultMigratedV407", False):
                text_mode = "3D Text"
                grp.SetString("LastTextMode", text_mode)
                grp.SetBool("TextDefaultMigratedV407", True)
            if text_mode and text_mode in (
                "Text", "Labels", "3D Text", "Glyphs", "Geometry", "Raster"
            ):
                self.text_combo.setCurrentText(text_mode)
            # Import-text toggle is a separate pref (BCS-ARCH-001 orthogonal control).
            import_text = grp.GetBool("LastImportText", True)
            self.import_text_chk.setChecked(bool(import_text))
            self.text_combo.setEnabled(self.import_text_chk.isChecked())
            scale = grp.GetFloat("LastScale", 0.0)
            if scale > 0:
                self.scale_spin.setValue(scale)
            self.grouping_combo.setCurrentText(
                self._grouping_label_for_saved(grp.GetString("LastGroupingMode", ""))
            )
            page_arrangement = grp.GetString("LastPageArrangement", "")
            if page_arrangement:
                self.page_arrangement_combo.setCurrentText(page_arrangement)
            model3d_mode = grp.GetString("LastModel3DMode", "")
            if model3d_mode:
                self.model3d_combo.setCurrentText(model3d_mode)
            depth = grp.GetFloat("LastModel3DDepthMm", 0.0)
            if depth > 0:
                self.model3d_depth_spin.setValue(depth)
        except (AttributeError, RuntimeError, ValueError):
            pass  # First run or corrupted prefs — use defaults

    def _save_settings(self):
        """Persist current dialog settings to FreeCAD preferences."""
        try:
            grp = FreeCAD.ParamGet(self._PARAM_PATH)
            grp.SetString("LastMode", self.mode_combo.currentText())
            grp.SetBool("LastAdvanced", self.advanced_group.isChecked())
            grp.SetString("LastTextMode", self.text_combo.currentText())
            grp.SetBool("LastImportText", self.import_text_chk.isChecked())
            grp.SetFloat("LastScale", self.scale_spin.value())
            grp.SetString("LastGroupingMode", self.grouping_combo.currentText())
            grp.SetString("LastPageArrangement", self.page_arrangement_combo.currentText())
            grp.SetString("LastModel3DMode", self.model3d_combo.currentText())
            grp.SetFloat("LastModel3DDepthMm", self.model3d_depth_spin.value())
        except (AttributeError, RuntimeError, ValueError):
            pass

    # Grouping label -> core ImportOptions.layer_mode. Only groupings the core
    # builds are offered. "Everything in one group" is not: create_top_group
    # False cannot place layer/color sub-groups, and no lineweight grouping
    # exists in the core.
    _GROUPING_DEFAULT = "Page > PDF layers, else colors (recommended)"
    _GROUPING_LAYER_MODE = {
        "Page > PDF layers, else colors (recommended)": "auto",
        "Page > colors": "color",
        "Page > PDF layers": "ocg",
        "Page only (no layer or color sub-groups)": "none",
    }
    # Labels saved by earlier versions (whose choices all built the
    # recommended tree) -> the label that now builds what they asked for.
    _LEGACY_GROUPING_LABELS = {
        "Per Color": "Page > colors",
        "Per Layer": "Page > PDF layers",
        "Nested Page>Layer": "Page > PDF layers",
    }

    @classmethod
    def _grouping_label_for_saved(cls, saved):
        """Return the dropdown label for a saved (possibly older) grouping."""
        saved = str(saved or "")
        if saved in cls._GROUPING_LAYER_MODE:
            return saved
        return cls._LEGACY_GROUPING_LABELS.get(saved, cls._GROUPING_DEFAULT)

    # Mapping tables for combo dropdowns (internal value -> UI label)
    _PAGE_ARRANGEMENT_MAP = {
        "spread": "Spread (20% gap)",
        "compact": "Compact gap",
        "touch": "Touching pages",
        "overlay": "Overlay pages",
    }
    _MODEL3D_MAP = {
        "off": "Off",
        "auto": "Auto (if drawing has 3D evidence)",
        "extrude": "Extrude closed shapes",
    }

    # UI label -> canonical BCS-ARCH-001 mode value.
    _MODE_VALUE_MAP = {
        "Auto":   "auto",
        "Vector": "vector",
        "Raster": "raster",
        "Hybrid": "hybrid",
    }

    def _validate_and_accept(self):
        path = self.file_edit.text().strip()
        if not path or not os.path.isfile(path):
            QtWidgets.QMessageBox.warning(
                self, "Missing File", "Please select a valid PDF file.")
            return
        # Reopen the currently selected path once before validation. Typing a
        # path, replacing a file, and choosing another PDF after drag/drop must
        # all use this document's page count.
        try:
            self._refresh_page_count(path)
        except (PdfOpenError, ImportError, RuntimeError, OSError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, "PDF Import", str(exc))
            return
        try:
            self._parse_pages()
        except ValueError as e:
            QtWidgets.QMessageBox.warning(
                self, "Invalid Page Selection", str(e))
            return
        self._save_settings()
        self.accept()

    # ── Parse page specification ──
    def _parse_pages(self) -> list:
        text = self.page_edit.text().strip().lower()
        if not text or text in ("all", "*"):
            if self._page_count:
                return list(range(1, self._page_count + 1))
            # An empty selection tells the core to resolve every page.
            return []

        pages = set()
        bad_parts = []
        for raw_part in text.split(','):
            part = raw_part.strip()
            if not part:
                continue
            if '-' in part:
                a_s, b_s = part.split('-', 1)
                if not (a_s.strip().isdigit() and b_s.strip().isdigit()):
                    bad_parts.append(part)
                    continue
                a = int(a_s)
                b = int(b_s)
                if a <= 0 or b <= 0:
                    bad_parts.append(part)
                    continue
                start, end = sorted((a, b))
                if self._page_count and end > self._page_count:
                    raise ValueError(
                        f"Page range out of range for this PDF: {part}. "
                        f"This file has {self._page_count} page(s)."
                    )
                for p in range(start, end + 1):
                    pages.add(p)
            elif part.isdigit():
                p = int(part)
                if p <= 0:
                    bad_parts.append(part)
                    continue
                pages.add(p)
            else:
                bad_parts.append(part)

        if bad_parts:
            raise ValueError(
                "Invalid page entry: {}\nUse examples like 1, 1-5, 1,3,7, or all.".format(
                    ", ".join(bad_parts)
                )
            )
        if not pages:
            raise ValueError("No valid pages selected.")
        if self._page_count:
            over = [p for p in sorted(pages) if p > self._page_count]
            if over:
                raise ValueError(
                    f"Page(s) out of range for this PDF: {', '.join(map(str, over))}. "
                    f"This file has {self._page_count} page(s)."
                )
        return sorted(pages)

    # ── Build ImportOptions from dialog state ──
    def build_options(self):
        import PDFVectorImporter.src.PDFImporterCore as core

        # BCS-ARCH-001: default GUI path is Auto; Advanced exposes explicit strategy.
        if self.advanced_group.isChecked():
            mode_label = self.mode_combo.currentText()
            import_mode = self._MODE_VALUE_MAP.get(mode_label, "auto")
        else:
            import_mode = "auto"

        # Text controls (orthogonal per BCS-ARCH-001).
        import_text = self.import_text_chk.isChecked()
        text_ui = self.text_combo.currentText()
        # Map every first-class requested text representation to its internal value.
        text_mode_map = {
            "Text":     "text",
            "Labels":   "labels",
            "3D Text":  "3d_text",
            "Glyphs":   "glyphs",
            "Geometry": "geometry",
            "Raster":   "raster",
        }
        text_mode = text_mode_map.get(text_ui, "3d_text")
        if not import_text:
            # Orthogonal toggle takes precedence — text_mode is irrelevant
            # when text is off.
            text_mode = "none"

        # Reverse-map UI labels to internal values for workflow controls
        _arr_rev = {v: k for k, v in self._PAGE_ARRANGEMENT_MAP.items()}
        layer_mode = self._GROUPING_LAYER_MODE.get(
            self.grouping_combo.currentText(), "auto")

        # Consolidated defaults per BCS-ARCH-001 parameter table.
        # Quality-tier dials are hardcoded — no UI exposure.
        # Preserve visible source hatching. The programmatic "group" option
        # deliberately hides detected hatches; the dialog has no such control
        # or saved preference and must not silently remove their visible paint.
        # Raster DPI is always 300. Strict text fidelity is always True.
        # Lineweight handling is always "preserve". Arc reconstruction
        # is always enabled in non-raster modes via the Auto cleanup level.
        opts = core.ImportOptions(
            pages=self._parse_pages(),
            scale_to_mm=False,
            user_scale=float(self.scale_spin.value()),
            flip_y=True,
            join_tol=0.05,
            curve_step_mm=0.2,
            make_faces=(import_mode != "raster"),
            import_text=import_text,
            text_mode=text_mode,
            strict_text_fidelity=True,
            hatch_mode="import",
            group_by_color=True,
            layer_mode=layer_mode,
            assign_linewidth=True,
            map_dashes=(import_mode != "raster"),
            detect_arcs=(import_mode != "raster"),
            ignore_images=(import_mode == "raster"),
            raster_fallback=(import_mode in ("auto", "hybrid")),
            raster_dpi=300,
            import_mode=import_mode,
            create_top_group=True,
            verbose=True,
            page_arrangement=_arr_rev.get(self.page_arrangement_combo.currentText(), "spread"),
            page_gap_ratio=0.20,
        )

        # Workflow / consolidated quality dials attached as extra attrs.
        opts.arc_mode = "auto"
        opts.cleanup_level = "balanced"
        opts.lineweight_mode = "preserve"
        if SHAPE_EXTRUSION_UI_ENABLED:
            _m3d_rev = {v: k for k, v in self._MODEL3D_MAP.items()}
            opts.model3d_mode = _m3d_rev.get(self.model3d_combo.currentText(), "off")
            opts.model3d_depth_mm = float(self.model3d_depth_spin.value())
        else:
            opts.model3d_mode = "off"
            opts.model3d_depth_mm = 3.175

        return opts


# ──────────────────────────────────────────────────────────────────────
# FreeCAD Command
# ──────────────────────────────────────────────────────────────────────
class ImportPDFVectorCommand:
    """FreeCAD GUI command: Import PDF Vector…"""

    def GetResources(self):
        icon_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "resources", "ImportPDFVector.svg")
        return {
            "Pixmap": icon_path if os.path.exists(icon_path) else "",
            "MenuText": "Import PDF Vector…",
            "ToolTip": "Import vector geometry, text, and images from a PDF file.",
        }

    def IsActive(self):
        return True

    def Activated(self):
        # Re-check for fitz each time (may have been installed mid-session)
        try:
            try:
                import pymupdf as fitz  # noqa: F811, F401  # PyMuPDF >= 1.24 preferred name
            except ImportError:
                import fitz  # noqa: F811, F401  # Legacy fallback
        except ImportError:
            QtWidgets.QMessageBox.warning(
                None, "PyMuPDF Not Found",
                "PyMuPDF is not installed yet.\n\n"
                "Switch to the PDF Vector Importer workbench — it will\n"
                "offer to install it automatically.")
            return

        dlg = ImportPDFDialog()
        exec_fn = getattr(dlg, "exec", None) or getattr(dlg, "exec_", None)
        if exec_fn is None or exec_fn() != QtWidgets.QDialog.Accepted:
            return

        pdf_path = dlg.file_edit.text().strip()
        opts = dlg.build_options()

        import PDFVectorImporter.src.PDFImporterCore as core
        try:
            completed = run_interactive_import(core, pdf_path, opts)
        except Exception as e:  # the outermost UI layer: every failure gets one plain box
            show_import_failure(e, opts)
            return
        if not completed:
            return
        if opts.import_mode == "auto" and getattr(opts, "auto_resolved_mode", None):
            reason = getattr(opts, "auto_reason", "") or ""
            detail = f" ({reason})" if reason else ""
            FreeCAD.Console.PrintMessage(
                f"PDF import complete. Auto mode used "
                f"{opts.auto_resolved_mode} strategy{detail}.\n"
            )
        else:
            FreeCAD.Console.PrintMessage("PDF import complete.\n")
        # Something stepped down or left out: say so once, with the report.
        show_import_result(opts)

        # The core frames the complete batch in top orthographic view.
        # Do not replace that imported-sheet framing with a document fitAll.
