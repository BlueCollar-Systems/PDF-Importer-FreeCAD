"""Compare the fresh Windows install to every file in the canonical add-on ZIP."""

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile


def verify(archive_path, addon_dir):
    expected = {}
    with ZipFile(archive_path) as archive:
        for item in archive.infolist():
            if item.is_dir():
                continue
            prefix = "PDFVectorImporter/"
            if not item.filename.startswith(prefix):
                raise ValueError(f"File outside add-on directory: {item.filename}")
            name = item.filename[len(prefix):]
            if name in expected:
                raise ValueError(f"Duplicate ZIP member: {name}")
            expected[name] = hashlib.sha256(archive.read(item)).hexdigest()
    if "package.xml" not in expected:
        raise ValueError("Missing add-on package.xml in ZIP")
    installed = {path.relative_to(addon_dir).as_posix(): path
                 for path in addon_dir.rglob("*") if path.is_file()}
    if expected.keys() != installed.keys():
        raise ValueError(f"Missing files: {sorted(expected.keys() - installed.keys())}; "
                         f"extra files: {sorted(installed.keys() - expected.keys())}")
    for name, path in installed.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected[name]:
            raise ValueError(f"Installed file differs from ZIP: {name}")
    return len(expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", required=True, type=Path)
    parser.add_argument("--installed", required=True, type=Path)
    parser.add_argument("--installer", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args()
    receipt = {
        "verified_installed_files": verify(args.zip, args.installed),
        "installer_filename": args.installer.name,
        "installer_sha256": hashlib.sha256(args.installer.read_bytes()).hexdigest(),
        "zip_sha256": hashlib.sha256(args.zip.read_bytes()).hexdigest(),
    }
    args.receipt.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
