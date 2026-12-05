# Contributing — PDF Vector Importer for FreeCAD

Import PDF vector drawings as **native FreeCAD objects**. Accuracy over speed hacks; no dropped geometry. FreeCAD (with Blender) is the unique 3D CAD win. Do not drop this host or merge it into another importer runtime.

This repository is [BlueCollar-Systems/PDF-Importer-FreeCAD](https://github.com/BlueCollar-Systems/PDF-Importer-FreeCAD). Local folder: `C:\1PDF-Importer-FreeCAD`. Org: **BlueCollar-Systems** (this repo, and the private BlueCollar Tag Logic repo, a separate product).

Read **[AGENTS.md](AGENTS.md)** for worktree, text-mode fidelity, release, and privacy rules.

## Full private pack (not in git)

The authoritative handoff is `MASTER_HANDOFF_ALL_7_REPOS_2026-10-27.md` in the owner's Desktop `PDFTest Files\Q&A` folder. Read newer owner instructions and the latest entries in `Q&A\Achived Q&A\WORKER_STATUS_LOG.md` before claiming a task. Older `START_HERE.md`, `ONBOARDING.md`, and `COMMUNICATION.md` are archived there.

Ask the owner for the hub and Desktop `PDFTest Files` (import outputs live there, e.g. `FC_<sheet>_Imports`). **Do not copy shop PDFs into git.** Communicate in the Q&A hub and with GitHub PRs/issues on this repo. No Slack/Discord.

## Standing rules

- Requested text mode is the deliverable. Wrong position/angle/size is an in-mode transform bug — do not switch representation to hide it. Read `README.md`, `COMPATIBILITY.md`, and `AGENTS.md`.
- Website badges = **GitHub Releases**, not feature branches.
- Branding: **BlueCollar Systems**. On the shop machine, if `C:\BlueCollar-Shared\bin\bc_lock.py` exists, take the shared `native-cad` lock with it before native CAD runs; otherwise run only one heavy job at a time. Do not kill another worker's host.
- Default: no commit/push/release without owner **GO** in the Q&A hub.

```powershell
python -m pytest tests/ -v
python -m pytest PDFVectorImporter/tests -v
```
