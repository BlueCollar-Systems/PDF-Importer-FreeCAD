# Installing PDF Vector Importer (FreeCAD)

**Version:** see `PDFVectorImporter/package.xml`  
**Tested:** on FreeCAD **1.1.4** on Windows, including desktop and headless checks. Needs a FreeCAD with Python 3.10 or newer (FreeCAD 1.0+).

**Not listed in FreeCAD's Addon Manager yet:** install with Setup.exe (Windows) or copy the folder by hand, as below.

## Before you import (text modes & scale)

Professional import — maximum fidelity; Auto picks vector, raster, or hybrid per page.

- **Labels** / **Text** = editable FreeCAD text.
- **3D Text** = solid letter shapes, not editable as words (the default; closest look to the PDF).
- **Glyphs** / **Geometry** = exact letter outlines, not editable as words.
- **Raster** = one picture patch per text item, not editable.
- Scale is detected from title blocks when possible. If `import_report.json` shows a **scale note** in `human_summary` or `extra.scale_crosscheck`, verify one known dimension before takeoff.

**Offline install:** The Windows installer EXE works without internet after download when FreeCAD embeds CPython 3.10, 3.11, or 3.13. It bundles PyMuPDF once and fontTools for each of those ABIs. Other Python versions need compatible system/user packages.

## Upgrading / skipping versions

Close FreeCAD and run the versioned `FreeCAD-PDF-Importer-Setup_vX.Y.Z.exe` from Releases. You can skip versions. Restart FreeCAD, choose **PDF Vector Importer** and check that the **PDF Import** toolbar appears.

FreeCAD 1.1 uses a versioned user profile. Use the Mod folder for your FreeCAD version.

| FreeCAD | Mod folder (Windows) |
|---------|----------------------|
| **26.x** | `%APPDATA%\FreeCAD\v26-3\Mod\PDFVectorImporter` (the installer picks the highest `vMAJOR-MINOR` profile) |
| **1.1.x** | `%APPDATA%\FreeCAD\v1-1\Mod\PDFVectorImporter` |
| 0.21 / older | `%APPDATA%\FreeCAD\Mod\PDFVectorImporter` |

If the workbench was only under `FreeCAD\Mod\` (or the folder was deleted), FreeCAD 1.1 will not load it. The workbench code is fine; the install path must match `FreeCAD.getUserAppDataDir()`.

## One-click dev install (recommended for this repo)

From a PowerShell prompt in the repo root:

```powershell
.\installer\install-dev.ps1
```

This script:

1. Runs `FreeCADCmd` to resolve the correct `Mod` path for your FreeCAD version.
2. Creates a **directory junction** from that path to `PDFVectorImporter` in the repo (live edits, no copy).

Then **restart FreeCAD**. Select workbench **PDF Vector Importer** from the workbench dropdown.

Optional: point at a different FreeCAD binary:

```powershell
$env:FREECAD_CMD = "D:\FreeCAD 1.1\bin\FreeCADCmd.exe"
.\installer\install-dev.ps1
```

## Manual install (copy)

1. Close FreeCAD.
2. Find your profile Mod directory:
   - **FreeCAD 1.1:** `%APPDATA%\FreeCAD\v1-1\Mod\`
   - **FreeCAD 0.21:** `%APPDATA%\FreeCAD\Mod\`
3. Copy the entire `PDFVectorImporter` folder from this repo into that `Mod` folder.
4. Restart FreeCAD.

## Windows Setup.exe (release build)

1. Download `FreeCAD-PDF-Importer-Setup_vX.Y.Z.exe` from [Releases](https://github.com/BlueCollar-Systems/PDF-Importer-FreeCAD/releases).
2. Close FreeCAD.
3. Run the installer (no admin required). If Windows SmartScreen shows **"Windows protected your PC"**, click **More info**, then **Run anyway**.
4. Restart FreeCAD.

Reproduce the release toolchain and build locally:

```powershell
.\scripts\install_inno_toolchain.ps1 -Destination C:\TMP\inno-6.7.1
python build_windows_installer.py `
  --iscc C:\TMP\inno-6.7.1\ISCC.exe `
  --toolchain-manifest installer\inno-toolchain-6.7.1.json
```

The bootstrap accepts only the committed official distribution SHA-256 and
pinned valid Authenticode signer, then verifies every file in the portable
compiler tree. A merely installed or same-version `ISCC.exe` is not accepted.

### Installer error 448 (untrusted mount point)

Windows blocks **elevated** processes from traversing junctions/symlinks created by a normal user (NTSTATUS `0xC00004BE`). This often appears after:

- `.\installer\install-dev.ps1` (creates a Mod junction to the repo), or
- cleanup of `1PDF-Importer-*` / dev junction folders under `%APPDATA%\FreeCAD\...\Mod\`.

**Fix (try in order):**

1. **Do not** use "Run as administrator" on the Setup.exe - the installer is built for `PrivilegesRequired=lowest`.
2. Remove any dev junction at your Mod path, then rerun Setup:
   ```powershell
   cmd /c rmdir "%APPDATA%\FreeCAD\v1-1\Mod\PDFVectorImporter"
   cmd /c rmdir "%APPDATA%\FreeCAD\Mod\PDFVectorImporter"
   ```
3. **Manual ZIP install:** download `FreeCAD-PDF-Importer_vX.Y.Z.zip`, extract `PDFVectorImporter` into `%APPDATA%\FreeCAD\v1-1\Mod\` (or `FreeCAD\Mod\` for 0.21).
4. **Developer Mode** (Settings -> Privacy & security -> For developers) can reduce symlink restrictions for dev workflows; release users should prefer a real folder copy under Mod.

Setup builds from this repo resolve/remove Mod junctions before copying files and store uninstall metadata outside the Mod tree.

## PDF runtime dependencies

Release ZIPs and `FreeCAD-PDF-Importer-Setup_vX.Y.Z.exe` are built with a
private ABI-selected runtime under:

`…\Mod\PDFVectorImporter\src\lib\common` (PyMuPDF 1.28.2)

`…\Mod\PDFVectorImporter\src\lib\cp310`, `cp311`, or `cp313` (fontTools 4.63.0)

That means release users do not need system Python, pip, or any operating
system Python packages on CPython 3.10, 3.11, or 3.13. For a source/dev install without
that runtime, switching to the **PDF Vector Importer** workbench offers to
install compatible packages into FreeCAD's user site (the **PDF Vector Importer > Tools > Install / Update PDF Dependencies**
menu item does the same). Release builds
intentionally reject `--no-vendor-deps`: ignored local `src/lib` bytes are not
commit-bound, so the release builder regenerates them from the hashed release locks.

Manual fallback install:

```powershell
& "C:\Program Files\FreeCAD 1.1\bin\python.exe" -m pip install --user "PyMuPDF>=1.28.2,<2.0" "fonttools>=4.50,<5.0"
```

(Adjust `python.exe` for your FreeCAD version.)

## Optional preflight for source checkouts

Run these commands from the repository root. The diagnostics check uses the checkout’s bundled runtime for the Python interpreter running the script.

```powershell
python preflight_check.py
python preflight_check.py --diagnostics
```

Prints shared text-mode and scale-trust guidance from `pdfcadcore/preflight_copy.py`. See [COMPATIBILITY.md](COMPATIBILITY.md) for host version matrix.

## Verify installation

```powershell
& "C:\Program Files\FreeCAD 1.1\bin\FreeCADCmd.exe" -c "import FreeCAD, os; p=os.path.join(FreeCAD.getUserAppDataDir(),'Mod','PDFVectorImporter'); print('exists:', os.path.isdir(p), p)"
```

Expected: `exists: True` and a path ending in `v1-1\Mod\PDFVectorImporter` on FreeCAD 1.1.

In the GUI: workbench list should include **PDF Vector Importer**; toolbar **PDF Import**.

## Import report / scale trust

Each import can emit `import_report.json` (`bcs.import_report/1.1`) with `extra.resolved_scale`.

- Use `factor` for scaling **only when** `confidence >= 0.70` **and** `fallback_reason` is not `no_scale_detected`.
- Otherwise treat scale as unknown and set scale manually in FreeCAD.

## Bad-PDF open gate

FreeCAD refuses empty, non-PDF, and password-locked files at open time (**fail closed**).
A PDF that needs a password to open gets this message: open it in a PDF reader, save an
unlocked copy, then import that copy. A PDF with only an owner (permissions) password opens
without one, so it imports normally.

A damaged or cut-off (truncated) PDF is **not** refused when PyMuPDF can repair it: it
imports, and FreeCAD shows a warning that parts of the drawing may be missing. The import
report records `extra.pdf_repaired` and `extra.pdf_repair_note` and counts it in
`result.warnings`. Check the result against the PDF, or re-save the PDF from the program
that made it.

SketchUp shows the same messages but may **fail open** if the gate check itself errors.
Message parity is intentional; detection parity is not complete across hosts.

## Uninstall

- **Junction (dev):** `Remove-Item "$env:APPDATA\FreeCAD\v1-1\Mod\PDFVectorImporter"` (removes link only, not the repo).
- **Copy / installer:** delete the `PDFVectorImporter` folder under your profile `Mod` directory.
