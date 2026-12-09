# PDF Vector Importer for FreeCAD

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Version: 4.0.121](https://img.shields.io/badge/Version-4.0.121-green.svg)
![Platform: FreeCAD 1.0+ (Python 3.10+)](https://img.shields.io/badge/Platform-FreeCAD%201.0%2B%20%28Python%203.10%2B%29-orange.svg)

**Import vector geometry, text, and images from PDF files into FreeCAD as editable Part objects.**

Arc reconstruction, dash mapping, color grouping, OCG layer support, and reference-based scaling -- all powered by pure-Python PDF parsing via PyMuPDF.

> **BlueCollar-Systems** -- BUILT. NOT BOUGHT.

---

## Candidate fixes (v4.0.119)

- Register the Windows image rendering guard at GUI startup and attach it before native image visibility or display mode restoration. Only importer raster images on affected Coin runtimes receive the callback; the deferred display restoration remains available as a fallback.
- The v4.0.118 normal desktop open and save passed, but fresh reopen still showed the graphics error before the later image guard was observed. Earlier attachment addresses that timing gap without changing pixels, user display settings or editable geometry. Exact v4.0.119 desktop save and fresh reopen acceptance remains pending before release.

## Earlier candidate fixes (v4.0.118)

- Restore the paper's native view when FreeCAD deserializes a Python proxy without its runtime attachment. Initialize an empty paper display mode, reuse a surviving paper node and preserve visibility, material and nonempty user modes.
- The exact v4.0.117 desktop test displayed and saved the dense drawing without the prior visible graphics warning, then correctly failed the separate paper attachment check. That partial test does not certify save/reopen acceptance; the updated package requires a fresh complete check before release.

## Earlier candidate fixes (v4.0.117)

- Native PDF images synchronize pending graphics work before texture rendering on Windows with Coin older than 4.0.8, working around the reported Intel graphics fault. New imports and restored documents retain their original pixels, geometry and user styles. Fixed Coin versions and other platforms keep their existing rendering path.
- The callback covers later image uploads as well as first display and is removed when its image or document closes. Older hosts without the required Qt APIs retain native rendering and receive a compatibility note.

The controlled full-sheet first display and zoom test passed without the reported errors. Exact-package desktop import, save and reopen acceptance remains pending before release.

## Earlier candidate fixes (v4.0.116)

- Headless-saved imports wait for application-wide restoration to finish before restoring PDF styles and visibility.
- View fitting temporarily disables animation on the current view and restores its original setting afterward, without changing preferences or source geometry.
- Qualified rectangle display restoration avoids exporting unused geometry while retaining its placement, text identity and source checks.

Source regression checks and a controlled native restore diagnostic pass. Normal desktop import, save and reopen acceptance remains pending for the updated package.

## Earlier candidate fixes (v4.0.115)

- Filled paths that return exactly to their source starting point retain editable faces. Their original strokes keep their own width, dashes and closing behavior.
- Proven nonpainting line fills are recorded without adding visible outlines. Failed item cleanup must be verified before an outline fallback is delivered.
- Inferred word gaps can use a verified empty space glyph from the PDF's original embedded font.

Source regression checks pass. Native desktop import, save and reopen acceptance remains pending for this candidate.

## Changes prepared for v4.0.107

- Qualified round-cap ink, dash-dot dots, opaque image paint order, and source-bound Multiply display from the Codex draft now ship on this cut. Text modes stay in-mode; unproven appearance cases are reported.

## Changes prepared for v4.0.106

- The import dialog now keeps source hatching visible. It previously selected hidden hatch groups without exposing that choice. Explicit scripted `group` and `skip` settings remain available and retain their existing behavior.
- Glyphs and Geometry retry the original page with MuPDF when Cairo's SVG has no usable glyph placements. The requested representation and exact source-item ownership remain unchanged.
- Verified short round-cap strokes retain analytic editable footprints. For qualified Multiply regions containing no text or images, a separate embedded 600 DPI source display plane preserves the original composited colors. Hide that labeled plane to edit the underlying source geometry. Pixel budgets and unsupported clipping or transparency cases are reported without reducing resolution.
- Qualified opaque images retain their original pixels and affine placement above earlier paint. Later source strokes and verified native text keep their own geometry and requested text representation, with persistent display ordering after save/reopen.

These are bounded source-proven repairs, not a general PDF transparency compositor. Native lineweight display and finite-resolution display planes retain their existing zoom limits.

## Recent fixes (v4.0.105)

- Native Text and Labels preserve the original PDF character positions and baseline, including after save/reopen, while remaining editable.
- 3D Text uses filled source-colored display. Glyphs and Geometry retain editable source outlines with a thinner source-colored display.
- Verified final rectangle highlights preserve source transparency and physical border widths. A toggleable white paper display keeps dark ink readable without changing the application theme.
- Headless documents restore their saved visibility and display nodes when opened in the GUI. Concurrent imports use separate report folders.
- Original renderer character quads and expanded Raster coverage prevent false glyph shear and cropped letter edges. Wholly off-page paints are removed only when complete renderer bounds prove they are invisible.

Native wire outlines and general vector lineweights remain screen-dependent; Raster text has finite resolution. Final rectangle highlights are handled only when their complete source paint contract is verified.

## Recent fixes (v4.0.86)

- 3D Text now recognizes a font missing from a completed embedded-font
  inventory as proven absence and continues through the bounded fallback ladder.
- Runtime staging faults remain terminal, while regression fixtures avoid
  private corpus identifiers.

## Recent fixes (v4.0.85)

- Mixed text delivery now requires a one-to-one match between every exact
  fallback source item and its proof-gated fallback record. Reports fail closed
  if their terminal item ledger is missing, duplicated, internally conflicting,
  or inconsistent with the delivered representation buckets.
- Multi-page source rosters are preserved and checked against verified terminal
  host evidence for mixed and homogeneous fallbacks, including page-level raster
  items where the PDF contains no source text objects.
- Resumed-import reports explicitly scope representation proof telemetry to the
  pages evaluated by the current invocation and list prior certified pages that
  are excluded from that telemetry.
- Cancelled and failed pages no longer leave delivery counts, fallback proofs,
  or report extras for host objects removed by cleanup or transaction rollback.

## Recent fixes (v4.0.84)

- Import reports reconcile every concrete type inside aggregate `mixed` text
  delivery. Requested types and item-proven fallbacks pass; an unproven subtype
  still fails closed instead of being hidden by the aggregate.

## Recent fixes (v4.0.83)

- Exact 3D Text preserves leading/trailing whitespace with FreeCAD-native pen
  advance and ink-origin verification, and exhausts both same-mode construction
  paths before an evidence-backed cross-mode fallback.
- Glyphs now stores ordered per-character subshapes inside one source-item
  compound with glyph identity metadata, avoiding oversized FCStd archives;
  per-glyph editing moves from tree objects to compound subshapes.
- SVG conversion renders every selected page from one verified immutable
  import-run PDF snapshot.
- Windows releases select exact CPython 3.10/3.11 fontTools payloads beside one
  shared PyMuPDF runtime.
- `HEAD`-bound packaging fails closed on private paths, generated artifacts,
  and project identifiers supplied only through the masked external denylist.
- Import reports always publish a validated `ok` or `warn` scale evaluation;
  missing or malformed evaluations remain fail closed for consumers.

## Recent fixes (v4.0.82)

- Unique staged-font recovery is restricted to MuPDF's measured 24-character
  span-name truncation boundary. Longer names remain exact-match only, while a
  genuine unique truncation resolves through completed font staging before 3D
  text delivery.

## Recent fixes (v4.0.81)

- Exact staged-font matching now accepts a 24-character MuPDF-truncated span
  name only when it uniquely extends to one staged font. Ambiguous and normal
  short prefixes remain terminal, preventing wrong-font substitution while
  restoring affected Noto symbol text.

## Recent fixes (v4.0.80)

- Interactive imports preflight transparent work units and report real page,
  geometry, text, and image progress through one responsive Cancel control.
- Cancel removes the incomplete active page and persists completed-page state
  in the FreeCAD document. After saving/reopening, an exact matching PDF,
  options, package version, and page order resumes only the unfinished pages.
- Windows releases use a hash- and Authenticode-pinned Inno Setup 6.7.1 tree,
  prove two Setup.exe builds byte-identical, and publish a deterministic
  ZIP/Setup/toolchain attestation without tag rewriting or asset clobbering.

## Recent fixes (v4.0.79)

- Type3 font-program absence is now an exact item-level fallback condition;
  unrelated page text remains importable while malformed font inventory still
  fails closed.
- Unicode PDF paths use bounded header validation and path-based PyMuPDF open,
  avoiding an unnecessary full-file memory copy.
- Heavy-page acceptance adds pre-host complexity limits and source-bound page
  checkpoints with explicit remaining-page reporting.
- Packaging rejects private or dirty inputs and builds a fresh hash-locked
  runtime in isolation instead of reusing stale local dependency bytes.

## Recent fixes (v4.0.78)

- Windows `/SILENT` and `/VERYSILENT` installs terminate unattended; the
  completion notice is retained for interactive installs only.

- The canonical ZIP and Windows Setup.exe now publish in one atomic release,
  so immutable release protection can lock both assets together.

- Release archives are reproducible and no longer contain unused
  build-machine-bound Python console launchers or their wheel records.

- Exact 3D-text font staging and hybrid raster assets now fall back
  automatically to a writable temporary cache when the FreeCAD user Mod
  directory is unavailable or locked down.

## Key Features

| Category | Capability |
|---|---|
| **PDF Parsing** | PyMuPDF-powered vector extraction with full path, text, and image support |
| **Import Modes** | Auto (default), Vector, Raster, Hybrid — every mode targets maximum fidelity (BCS-ARCH-001) |
| **Text Rendering** | Text, Labels, 3D Text (default), Glyphs, Geometry, Raster — orthogonal to mode |
| **Arc Reconstruction** | Kasa algebraic circle fit converts polyline segments back to true arcs |
| **Layer Support** | OCG layers (PDF Optional Content Groups) map to FreeCAD groups |
| **Color Grouping** | Geometry automatically organized by stroke/fill color |
| **Dash Patterns** | Hidden, center, and phantom line types mapped from PDF dash arrays |
| **Scale by Reference** | Pick two points on a known dimension, type the real-world value; pictures and the paper sheet scale with the lines |
| **Quick Scale** | Pick or type the drawing scale from the title block (1:50, 1/4"=1'-0") to enlarge the drawing to full size, or type a plain factor (2 = double); asks first, one Undo puts it back |
| **Text Import** | Editable Text and Labels, 3D Text (solid letter shapes, not re-typeable), and vector glyph/geometry via pdftocairo or bundled PyMuPDF fallback |
| **Raster Fallback** | Scanned pages imported as positioned images when no vectors are found |
| **Image Extraction** | Embedded images extracted and placed in the model |
| **Batch Import** | Select several PDFs in File > Import; each one opens its own options dialog |
| **Auto View** | Orthographic top-down view set automatically after import |

---

## Installation

On Windows the easy way is `FreeCAD-PDF-Importer-Setup_vX.Y.Z.exe` from the
[Releases page](https://github.com/BlueCollar-Systems/PDF-Importer-FreeCAD/releases):
close FreeCAD, run it normally (not as administrator), start FreeCAD again.
This importer is not listed in FreeCAD's Addon Manager yet. To install by hand:

1. Copy the `PDFVectorImporter` folder into your FreeCAD `Mod` directory:

   | OS | Typical Path |
   |---|---|
   | **Windows (FreeCAD 1.1)** | `%APPDATA%\FreeCAD\v1-1\Mod\` |
   | **Windows (older profile folder)** | `%APPDATA%\FreeCAD\Mod\` |
   | **macOS** | `~/Library/Application Support/FreeCAD/Mod/` |
   | **Linux** | `~/.FreeCAD/Mod/` |

2. Restart FreeCAD.
3. Switch to the **PDF Vector Importer** workbench from the workbench selector.
4. Release ZIP/Setup installs include shared PyMuPDF under `src/lib/common` and exact CPython 3.10/3.11/3.13 fontTools payloads under `src/lib/cp310`, `src/lib/cp311`, and `src/lib/cp313`. FreeCAD selects only its matching ABI tree. If PyMuPDF or fontTools is missing (for example in a source checkout), switching to the workbench offers to install them for the current user. (You can also run it any time from **PDF Vector Importer > Tools > Install / Update PDF Dependencies**.)

---

## Requirements

| Dependency | Required | Notes |
|---|---|---|
| **FreeCAD** | 1.0+ (Python 3.10+) | Offline bundle supports embedded CPython 3.10, 3.11, and 3.13; tested by hand on 1.1.4 |
| **PyMuPDF** | Yes | Version 1.28.2 bundled once in the shared stable-ABI tree |
| **fontTools** | Yes | Version 4.63.0 bundled separately for cp310, cp311, and cp313 to preserve embedded fonts and Unicode mappings |
| **pdftocairo** | Optional | Preferred SVG renderer for text-as-geometry; bundled PyMuPDF is used when Poppler is absent |

---

## Architecture

```
PDFVectorImporter/
|-- Init.py                     # FreeCAD workbench registration
|-- InitGui.py                  # GUI commands and menus
|-- PDFImportHandler.py         # Top-level import orchestration
|-- PDFTools.py                 # Utility commands: Check Environment and dependency install (Tools menu); Batch Import (not on a menu)
|-- src/
|   |-- PDFImporterCore.py      # Central import pipeline
|   |-- PDFStyleRestore.py      # Re-applies PDF* App metadata to view providers on GUI open
|   |-- PDFImporterCmd.py       # FreeCAD command wrappers
|   |-- PDFScaleTool.py         # Scale by Reference and Quick Scale
|   |-- PDFHatchDetector.py     # Hatch region detection engine
|   |-- PDFSvgTextRenderer.py   # SVG/text rendering pipeline
```

### Headless (FreeCADCmd) saves keep their look

FreeCAD stores colours, line widths, dash styles, font sizes and visibility on
the ViewObject (`GuiDocument.xml`), which a FreeCADCmd import never has. The
importer therefore persists the intended style on the App object as well
(`PDFTextFontName` / `PDFTextFontSize` / `PDFTextColorRGB` /
`PDFTextJustification` for text; `PDFStrokeRGB` / `PDFFillRGB` /
`PDFLineWidthPt` / `PDFDashPattern` for geometry), and `InitGui.py` registers
`PDFStyleRestore` at GUI startup: when such a document opens in the GUI the
App metadata is re-applied to the view providers (visibility, Draft text style,
no Label arrow marker, geometry colour / width / dash) and the view is
re-fitted. The restore only runs for files that really lack GUI state (an
`.FCStd` whose zip has no `GuiDocument.xml`); a GUI-saved document -- including
a headless import that was opened once and saved -- keeps its own view state,
so user edits are never reverted and nothing is marked Modified on open. The import report's
`geometry_style` block and each text item's `style_verification` say
`headless_app_metadata` when no GUI view existed, and
`gui_view_and_app_metadata` only when one was really styled.

---

## QA and Testing

The project includes a dedicated test runner system for automated validation.

**Test Runner:** `run_pdf_vector_importer_tests.py`

The test harness supports multiple target platforms through an adapter pattern:

| Adapter | Target | Description |
|---|---|---|
| **FreeCAD** | FreeCAD 1.x | Full integration tests against live FreeCAD |
| **SketchUp** | SketchUp | Cross-platform validation via SketchUp adapter |
| **Blender** | Blender 3.6+ | Headless CLI validation via Blender importer adapter |
| **LibreCAD** | LibreCAD (DXF flow) | PDF-to-DXF validation via LibreCAD adapter |

**Test artifacts:**
- `qa_config_*.json` -- test suite configuration files
- `qa_results_*.json` / `*.csv` -- machine-readable test results
- Test PDFs in the project root for validation against known inputs

Run the full suite:

```bash
python run_pdf_vector_importer_tests.py --workbook path/to/your_workbook.xlsx --config qa_config_local_full.json
```

Run a smoke test:

```bash
python run_pdf_vector_importer_tests.py --workbook path/to/your_workbook.xlsx --config qa_config_local_smoke.json
```

Run platform-specific smoke tests:

```bash
python run_pdf_vector_importer_tests.py --workbook qa_workbook.xlsx --config qa_config.json --platform BL --automation AUTO
python run_pdf_vector_importer_tests.py --workbook qa_workbook.xlsx --config qa_config.json --platform LC --automation AUTO
```

Workbook platform sheet names are:
`SketchUp Tests`, `FreeCAD Tests`, `Blender Tests`, and `LibreCAD Tests`.

Bootstrap a starter workbook on a fresh clone:

```bash
python run_pdf_vector_importer_tests.py --init-workbook qa_workbook.xlsx
```

---

## Usage

1. Open FreeCAD and switch to the **PDF Vector Importer** workbench.
2. Click **Import PDF Vector…** (or use **File → Import**) and choose the PDF.
3. Pick a **Text Mode**: 3D Text (the default) looks closest to the PDF but the words cannot be re-typed; Text or Labels keep the words editable.
4. Leave the import strategy on **Auto** for most files (tick **Advanced** to force Vector, Raster or Hybrid), then click **OK**.
5. Geometry appears as editable Part objects, grouped by page (other grouping choices are in the dialog).
6. Use **Scale by Reference** to calibrate to real-world dimensions.

---

## License

MIT License. See [LICENSE](LICENSE) for details.

Copyright (c) 2024-2026 BlueCollar-Systems
