#!/usr/bin/env python3
"""Install the locked Windows wheels for this interpreter and import them.

The release ZIP is built on a Windows runner that has every shipped CPython.
This check is the smaller gate: one official CPython, the shared PyMuPDF
stable-ABI wheel, and the fontTools wheel locked for that exact ABI.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PDFVectorImporter.runtime_paths import (  # noqa: E402
    EXPECTED_RUNTIME_WHEELS,
    RUNTIME_MANIFEST_SCHEMA,
    SUPPORTED_RUNTIME_TAGS,
    activate_bundled_runtime_if_available,
)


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
    with tempfile.TemporaryDirectory(prefix="fc_locked_runtime_") as tmp:
        addon = Path(tmp) / "PDFVectorImporter"
        lib_root = addon / "src" / "lib"
        common_dir = lib_root / "common"
        abi_dir = lib_root / runtime_tag
        _install(common_lock, common_dir)
        _install(abi_lock, abi_dir)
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
        runtime = activate_bundled_runtime_if_available(
            addon,
            python_version=version,
            platform_name="win32",
            machine="AMD64",
        )
        if runtime is None or runtime.runtime_tag != runtime_tag:
            raise SystemExit(f"{runtime_tag} runtime was not activated")
        import fontTools
        import pymupdf as fitz

        if str(getattr(fitz, "__version__", "") or getattr(fitz, "VersionBind", "")) != "1.28.2":
            raise SystemExit("Locked PyMuPDF version is not 1.28.2")
        if str(getattr(fontTools, "__version__", "") or getattr(fontTools, "version", "")) != "4.63.0":
            raise SystemExit("Locked fontTools version is not 4.63.0")
        with fitz.open() as document:
            page = document.new_page()
            page.insert_text((72, 72), "SYNTHETIC-RUNTIME")
            if len(page.get_texttrace()) != 1:
                raise SystemExit("Locked PyMuPDF did not return the synthetic span")
        print(f"Locked {runtime_tag} runtime import passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
