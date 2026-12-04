# Human Verification — PDF Vector Importer (FreeCAD)

Use **your own shop PDFs** for sign-off. There is no fixed public test matrix.

## Before you start

1. Download and run the latest **Setup EXE** from GitHub Releases; follow
   [the installation instructions](INSTALL.md) without administrator mode.
2. Restart FreeCAD, then choose **PDF Vector Importer** from the workbench
   selector. This workbench is not listed in the Addon Manager.

## Checklist

For each representative shop drawing you import:

| Check | Pass |
|-------|------|
| **3D Text default** — BOM, dimensions, notes, rotation, and scale visually match the PDF at the same zoom | ☐ |
| **Labels** — editable text remains readable when selected | ☐ |
| **Glyphs/Outlines** — linework and text outlines faithful to the PDF when selected | ☐ |
| Scale plausible vs the source drawing | ☐ |
| Multi-page import behaves as expected | ☐ |

## After each import

- Save the import report: the Report view prints `Import report: <path>`, and a copy is kept in the
  FreeCAD user data folder under `PDF Import Reports` (the warning or failure box has an
  **Open report folder** button)
- If something looks wrong: use [Report Doctor](https://bluecollar-systems.com/report-doctor) or the [Feedback page](https://bluecollar-systems.com/feedback) (email or a GitHub issue) with screenshots and your report JSON

## Sign-off

| Role | Name | Date | Result |
|------|------|------|--------|
| Shop tester | | | |
| Engineering | | | |

BUILT. NOT BOUGHT.
