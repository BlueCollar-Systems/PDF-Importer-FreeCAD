#!/usr/bin/env python3
"""Install the locked Windows wheels for this interpreter and import them.

The release ZIP is built on a Windows runner that has every shipped CPython.
This check is the smaller gate: one official CPython, the shared PyMuPDF
stable-ABI wheel, and the fontTools wheel locked for that exact ABI.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PDFVectorImporter.runtime_paths import (  # noqa: E402
    EXPECTED_RUNTIME_WHEELS,
    RUNTIME_MANIFEST_SCHEMA,
    SUPPORTED_RUNTIME_TAGS,
)

# Import in a child process. Loading pymupdf in this process keeps
# mupdfcpp64.dll mapped, and Windows then refuses to delete the temp tree.
_CHILD = """
import importlib.util
import pathlib
import sys

addon = pathlib.Path(sys.argv[1])
expected = sys.argv[2]
version = tuple(int(part) for part in sys.argv[3].split("."))
runtime_paths_file = pathlib.Path(sys.argv[4])
spec = importlib.util.spec_from_file_location(
    "bundled_runtime_paths", runtime_paths_file
)
module = importlib.util.module_from_spec(spec)
# Python 3.13 dataclasses look the class module up in sys.modules while
# the class body is still running. Register the module before executing it.
sys.modules[spec.name] = module
spec.loader.exec_module(module)
runtime = module.activate_bundled_runtime_if_available(
    addon,
    python_version=version,
    platform_name="win32",
    machine="AMD64",
)
if runtime is None or runtime.runtime_tag != expected:
    raise SystemExit(2)
import fontTools
import pymupdf as fitz

def under(module, root):
    pathlib.Path(module.__file__).resolve().relative_to(root.resolve())

lib_root = addon / "src" / "lib"
under(fitz, lib_root / "common")
under(fontTools, lib_root / expected)
fitz_version = str(
    getattr(fitz, "__version__", "") or getattr(fitz, "VersionBind", "")
)
font_version = str(
    getattr(fontTools, "__version__", "") or getattr(fontTools, "version", "")
)
if fitz_version != "1.28.2":
    raise SystemExit(4)
if font_version != "4.63.0":
    raise SystemExit(5)
with fitz.open() as document:
    page = document.new_page()
    for row in range(10):
        page.insert_text((72, 72 + 20 * row), "Release runtime span %d" % row)
    for _ in range(2048):
        spans = page.get_texttrace()
        if len(spans) != 10:
            raise SystemExit(6)
        del spans
print("OK")
"""


def _install(lock_path: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--require-hashes",
            "--no-deps",
            "--only-binary",
            ":all:",
            "--target",
            str(target),
            "--requirement",
            str(lock_path),
        ],
        check=True,
    )


def _remove_tree(path: Path) -> None:
    """Delete a tree after the child has released its native libraries."""
    last_error: Exception | None = None
    for attempt in range(8):
        try:
            shutil.rmtree(path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.25 * (attempt + 1))
    if last_error is not None:
        raise last_error


def _exercise(addon: Path, runtime_tag: str, version: tuple[int, int]) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _CHILD,
            str(addon),
            runtime_tag,
            "%d.%d" % version,
            str(REPO_ROOT / "PDFVectorImporter" / "runtime_paths.py"),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0 or proc.stdout.strip() != "OK":
        detail = (proc.stderr or proc.stdout or "").strip()
        raise SystemExit(
            f"{runtime_tag} bundled runtime import failed ({proc.returncode}): {detail}"
        )


def main() -> int:
    if sys.platform != "win32":
        raise SystemExit("Locked Windows runtime import requires Windows.")
    version = (sys.version_info.major, sys.version_info.minor)
    runtime_tag = SUPPORTED_RUNTIME_TAGS.get(version)
    if runtime_tag is None:
        raise SystemExit(
            "This interpreter is not a shipped Windows runtime: %d.%d" % version
        )
    common_lock = REPO_ROOT / "requirements-release-common.lock"
    abi_lock = REPO_ROOT / f"requirements-release-{runtime_tag}.lock"
    tmp = Path(tempfile.mkdtemp(prefix="fc_locked_runtime_"))
    try:
        addon = tmp / "PDFVectorImporter"
        lib_root = addon / "src" / "lib"
        _install(common_lock, lib_root / "common")
        _install(abi_lock, lib_root / runtime_tag)
        manifest = {
            "schema": RUNTIME_MANIFEST_SCHEMA,
            "platform": "win_amd64",
            "common": {
                "path": "common",
                "wheel": EXPECTED_RUNTIME_WHEELS["common"],
                "wheel_tag": "cp310-abi3-win_amd64",
            },
            "runtimes": {
                tag: {
                    "path": tag,
                    "wheel": EXPECTED_RUNTIME_WHEELS[tag],
                    "wheel_tag": f"{tag}-{tag}-win_amd64",
                }
                for tag in SUPPORTED_RUNTIME_TAGS.values()
            },
        }
        (lib_root / "runtime-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _exercise(addon, runtime_tag, version)
    finally:
        _remove_tree(tmp)
    print(f"Locked {runtime_tag} runtime import passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
