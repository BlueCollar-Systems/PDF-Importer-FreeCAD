from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path

import pytest

import build_windows_installer


TOOLCHAIN_MANIFEST = (
    Path(build_windows_installer.REPO_ROOT)
    / "installer"
    / "inno-toolchain-6.7.1.json"
)


def _write_release_zip(path: Path, *, package_version: str = "4.0.72") -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "PDFVectorImporter/package.xml",
            f"<package><version>{package_version}</version></package>",
        )
        archive.writestr("PDFVectorImporter/payload.bin", b"canonical-release-bytes")


def test_stage_release_uses_canonical_zip_without_rebuilding(monkeypatch, tmp_path):
    version = "4.0.72"
    dist_dir = tmp_path / "dist"
    stage_dir = dist_dir / "installer_stage"
    source_zip = dist_dir / f"FreeCAD-PDF-Importer_v{version}.zip"
    dist_dir.mkdir()
    _write_release_zip(source_zip)
    source_hash_before = source_zip.read_bytes()

    monkeypatch.setattr(build_windows_installer, "DIST_DIR", dist_dir)
    monkeypatch.setattr(build_windows_installer, "STAGE_DIR", stage_dir)
    monkeypatch.setattr(build_windows_installer, "read_version", lambda: version)

    def fail_rebuild(*_args, **_kwargs):
        raise AssertionError("canonical release ZIP must not be rebuilt")

    monkeypatch.setattr(build_windows_installer.build_release, "build", fail_rebuild)

    actual_version, source_dir, actual_zip = (
        build_windows_installer.stage_release(source_zip)
    )

    assert actual_version == version
    assert actual_zip == source_zip.resolve()
    assert source_zip.read_bytes() == source_hash_before
    assert (source_dir / "payload.bin").read_bytes() == b"canonical-release-bytes"


def test_stage_release_rejects_payload_with_wrong_package_version(
    monkeypatch, tmp_path
):
    version = "4.0.72"
    source_zip = tmp_path / f"FreeCAD-PDF-Importer_v{version}.zip"
    _write_release_zip(source_zip, package_version="4.0.71")
    monkeypatch.setattr(build_windows_installer, "DIST_DIR", tmp_path / "dist")
    monkeypatch.setattr(
        build_windows_installer,
        "STAGE_DIR",
        tmp_path / "dist" / "installer_stage",
    )
    monkeypatch.setattr(build_windows_installer, "read_version", lambda: version)

    with pytest.raises(RuntimeError, match="Staged package version mismatch"):
        build_windows_installer.stage_release(source_zip)


def test_auto_release_publishes_zip_and_installer_atomically():
    workflow = (
        Path(build_windows_installer.REPO_ROOT)
        / ".github"
        / "workflows"
        / "auto-release.yml"
    ).read_text(encoding="utf-8")

    install_inno = workflow.index("- name: Install pinned Inno Setup toolchain")
    build_installer = workflow.index("build_windows_installer.py")
    publish = workflow.index("publish_release.py")
    assert install_inno < build_installer < publish
    assert 'SETUP="dist/FreeCAD-PDF-Importer-Setup_v' in workflow
    assert 'ATTESTATION="dist/FreeCAD-PDF-Importer-Setup_v' in workflow
    assert '--asset "${ZIP}" --asset "${SETUP}" --asset "${ATTESTATION}"' in workflow
    assert "gh workflow run windows-release.yml" not in workflow


def test_inno_toolchain_manifest_pins_vendor_distribution_and_full_tree():
    manifest = json.loads(TOOLCHAIN_MANIFEST.read_text(encoding="utf-8"))
    assert manifest["schema"] == "bcs.inno_toolchain/1.0"
    assert manifest["version"] == "6.7.1"
    assert manifest["source_url"] == (
        "https://github.com/jrsoftware/issrc/releases/download/"
        "is-6_7_1/innosetup-6.7.1.exe"
    )
    assert manifest["source_sha256"] == (
        "4d11e8050b6185e0d49bd9e8cc661a7a59f44959a621d31d11033124c4e8a7b0"
    )
    assert manifest["source_authenticode_subject"].startswith("CN=Pyrsys B.V.")
    assert manifest["source_authenticode_thumbprint"] == (
        "e0ab19c8d38cbf9c44709925122a7a02f8c70cb7"
    )
    files = manifest["files"]
    assert len(files) >= 40, "the complete portable compiler tree must be attested"
    names = [item["path"] for item in files]
    assert len(names) == len(set(names))
    assert {"ISCC.exe", "ISCmplr.dll", "ISPP.dll", "Setup.e32", "SetupLdr.e32"} <= set(names)
    assert all(re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) for item in files)


def test_toolchain_verification_is_exact_and_fails_closed(tmp_path):
    root = tmp_path / "inno"
    root.mkdir()
    files = {
        "ISCC.exe": b"compiler",
        "ISCmplr.dll": b"engine",
        "Setup.e32": b"stub",
    }
    entries = []
    for name, payload in files.items():
        (root / name).write_bytes(payload)
        entries.append(
            {
                "path": name,
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema": "bcs.inno_toolchain/1.0",
                "name": "Inno Setup",
                "version": "test",
                "source_url": "https://example.invalid/inno.exe",
                "source_sha256": "0" * 64,
                "files": entries,
            }
        ),
        encoding="utf-8",
    )

    identity = build_windows_installer.verify_inno_toolchain(
        root / "ISCC.exe", manifest_path
    )
    assert identity["version"] == "test"
    assert re.fullmatch(r"[0-9a-f]{64}", identity["tree_sha256"])

    (root / "ISCmplr.dll").write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="toolchain .* mismatch"):
        build_windows_installer.verify_inno_toolchain(root / "ISCC.exe", manifest_path)


def test_attestation_is_canonical_and_binds_zip_setup_toolchain(tmp_path):
    release_zip = tmp_path / "payload.zip"
    setup = tmp_path / "setup.exe"
    release_zip.write_bytes(b"zip")
    setup.write_bytes(b"setup")
    identity = {
        "name": "Inno Setup",
        "version": "6.7.1",
        "source_sha256": "a" * 64,
        "manifest_sha256": "b" * 64,
        "tree_sha256": "c" * 64,
    }
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"

    build_windows_installer.write_attestation(
        first,
        release_zip=release_zip,
        installer_exe=setup,
        toolchain_identity=identity,
        source_commit="d" * 40,
    )
    build_windows_installer.write_attestation(
        second,
        release_zip=release_zip,
        installer_exe=setup,
        toolchain_identity=identity,
        source_commit="d" * 40,
    )

    assert first.read_bytes() == second.read_bytes()
    payload = json.loads(first.read_text(encoding="utf-8"))
    assert payload["schema"] == "bcs.freecad_installer_attestation/1.0"
    assert payload["source_zip"]["sha256"] == hashlib.sha256(b"zip").hexdigest()
    assert payload["installer"]["sha256"] == hashlib.sha256(b"setup").hexdigest()
    assert payload["toolchain"] == identity


def test_workflow_bootstraps_exact_toolchain_and_compares_two_builds():
    workflow = (
        Path(build_windows_installer.REPO_ROOT)
        / ".github"
        / "workflows"
        / "auto-release.yml"
    ).read_text(encoding="utf-8")
    assert "choco install innosetup" not in workflow
    assert "scripts/install_inno_toolchain.ps1" in workflow
    assert "installer/inno-toolchain-6.7.1.json" in workflow
    install_script = (
        Path(build_windows_installer.REPO_ROOT)
        / "scripts"
        / "install_inno_toolchain.ps1"
    ).read_text(encoding="utf-8")
    assert "Get-AuthenticodeSignature" in install_script
    assert "source_authenticode_thumbprint" in install_script
    assert workflow.count("build_windows_installer.py") >= 2
    assert "Compare-Object" in workflow or "Get-FileHash" in workflow
    compare_at = max(workflow.index("Compare-Object") if "Compare-Object" in workflow else 0,
                     workflow.index("Get-FileHash") if "Get-FileHash" in workflow else 0)
    publish_at = workflow.index("publish_release.py")
    assert compare_at < publish_at


def test_obsolete_second_stage_windows_release_workflow_is_removed():
    workflow = (
        Path(build_windows_installer.REPO_ROOT)
        / ".github"
        / "workflows"
        / "windows-release.yml"
    )
    assert not workflow.exists(), (
        "Setup.exe is published atomically by auto-release; a second-stage "
        "publisher is redundant and incompatible with immutable releases"
    )

    readme = (Path(build_windows_installer.REPO_ROOT) / "README.md").read_text(
        encoding="utf-8"
    )
    assert "workflow `windows-release`" not in readme
    assert "`auto-release` workflow builds and publishes both artifacts" in readme


def test_completion_message_never_blocks_silent_installers():
    script = (
        Path(build_windows_installer.REPO_ROOT)
        / "installer"
        / "PDFVectorImporter.iss"
    ).read_text(encoding="utf-8")
    event = re.search(
        r"procedure\s+CurStepChanged\s*\([^)]*\);(?P<body>.*?)\nend;",
        script,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert event is not None, "installer completion event is missing"
    body = event.group("body")
    completion_condition = re.search(
        r"if\s*\(\s*CurStep\s*=\s*ssPostInstall\s*\)\s*"
        r"and\s*\(?\s*not\s+WizardSilent\s*\)?\s*then",
        body,
        flags=re.IGNORECASE,
    )
    assert completion_condition is not None, (
        "interactive completion UI must be gated by not WizardSilent so "
        "/SILENT and /VERYSILENT installs can terminate unattended"
    )
    assert body.count("MsgBox(") == 1
    prompt_offset = body.index("MsgBox(")
    assert completion_condition.end() < prompt_offset, (
        "the scripted completion prompt must remain inside the non-silent gate"
    )


def test_installer_payload_does_not_embed_staging_timestamps():
    script = (
        Path(build_windows_installer.REPO_ROOT)
        / "installer"
        / "PDFVectorImporter.iss"
    ).read_text(encoding="utf-8")
    payload_entry = next(
        line
        for line in script.splitlines()
        if line.startswith('Source: "{#SourceDir}\\*";')
    )
    flags = payload_entry.split("Flags:", 1)[1].split()
    assert "notimestamp" in flags, (
        "installer payload entries must omit extraction-time metadata so two "
        "canonical ZIP stages compile to identical Setup.exe bytes"
    )


def _extract_pascal_function(script: str, name: str) -> str:
    match = re.search(
        rf"function\s+{re.escape(name)}\s*\([^)]*\)\s*:\s*[^;]+;"
        rf"(?P<body>.*?)\nend;",
        script,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match is not None, f"Pascal Script function {name} is missing"
    return match.group(0)


def test_detect_freecad_mod_dir_dynamically_scans_versioned_profiles():
    script = (
        Path(build_windows_installer.REPO_ROOT)
        / "installer"
        / "PDFVectorImporter.iss"
    ).read_text(encoding="utf-8")

    parse_int_fn = _extract_pascal_function(script, "TryParseNonNegInt")
    parse_ver_fn = _extract_pascal_function(script, "TryParseFreeCadVersionDir")
    detect_fn = _extract_pascal_function(script, "DetectFreeCadModDir")

    # Digit-only parser prevents StrToIntDef hex/sign surprises or 32-bit overflow
    assert "Length(S) > 9" in parse_int_fn
    assert "(Ch < '0') or (Ch > '9')" in parse_int_fn

    # Version folder parser accepts v<major>-<minor> (case-insensitive v)
    assert "(DirName[1] <> 'v') and (DirName[1] <> 'V')" in parse_ver_fn
    assert "Pos('-', DirName)" in parse_ver_fn
    assert "TryParseNonNegInt(MajorStr, Major)" in parse_ver_fn
    assert "TryParseNonNegInt(MinorStr, Minor)" in parse_ver_fn

    # Dynamic scan of {userappdata}\FreeCAD\v*-* with FindFirst/FindNext/FindClose
    assert "ExpandConstant('{userappdata}\\FreeCAD')" in detect_fn
    assert "FindFirst(FreeCadRoot + '\\v*-*', FindRec)" in detect_fn
    assert "FILE_ATTRIBUTE_DIRECTORY" in detect_fn
    assert "TryParseFreeCadVersionDir(FindRec.Name, Major, Minor)" in detect_fn
    assert "until not FindNext(FindRec);" in detect_fn
    assert "FindClose(FindRec);" in detect_fn

    # Numeric (Major, Minor) ordering (so v1-10 > v1-2 and v2-0 > v1-1)
    assert "(Major > BestMajor)" in detect_fn
    assert "(Major = BestMajor) and (Minor > BestMinor)" in detect_fn

    # Priority: highest versioned profile -> legacy FreeCAD\Mod -> fallback v1-1\Mod
    found_idx = detect_fn.index("if FoundVersioned then")
    legacy_idx = detect_fn.index("else if DirExists(LegacyMod) then")
    fallback_idx = detect_fn.index("Result := FallbackMod;")
    assert found_idx < legacy_idx < fallback_idx
    assert "FreeCadRoot + '\\' + BestDir + '\\Mod'" in detect_fn
    assert "LegacyMod := FreeCadRoot + '\\Mod';" in detect_fn
    assert "FallbackMod := FreeCadRoot + '\\v1-1\\Mod';" in detect_fn


def test_installer_pascal_code_section_has_balanced_block_delimiters():
    script = (
        Path(build_windows_installer.REPO_ROOT)
        / "installer"
        / "PDFVectorImporter.iss"
    ).read_text(encoding="utf-8")
    code_section = script.split("[Code]", 1)[1]
    # Strip single-quoted string literals and // comments before tokenizing
    stripped = re.sub(r"'[^']*'", "''", code_section)
    stripped = re.sub(r"//.*", "", stripped)
    tokens = re.findall(r"\b(?:begin|try|end|repeat|until)\b", stripped, flags=re.IGNORECASE)
    lowered = [t.lower() for t in tokens]
    assert lowered.count("begin") + lowered.count("try") == lowered.count("end")
    assert lowered.count("repeat") == lowered.count("until")


@pytest.mark.parametrize(
    "entries,expected_rel",
    [
        # FreeCAD 1.1 only
        ([("v1-1", True)], "v1-1\\Mod"),
        # FreeCAD 1.0 versioned profile only
        ([("v1-0", True)], "v1-0\\Mod"),
        # Multiple versioned profiles: picks highest numerically
        ([("v1-0", True), ("v1-1", True), ("v1-2", True)], "v1-2\\Mod"),
        # Multi-digit minor (v1-10 beats v1-2 numerically)
        ([("v1-2", True), ("v1-10", True)], "v1-10\\Mod"),
        # Calendar/major jump (v26-0 beats v1-2)
        ([("v1-1", True), ("v1-2", True), ("v26-0", True)], "v26-0\\Mod"),
        # Case-insensitive V prefix preserved
        ([("V1-2", True), ("v1-1", True)], "V1-2\\Mod"),
        # Files and non-version folders matching v*-* are ignored
        (
            [
                ("v9-9", False),
                ("v2-0-backup", True),
                ("v-1", True),
                ("v1-", True),
                ("v9999999999-1", True),
                ("v1-1", True),
            ],
            "v1-1\\Mod",
        ),
        # Upgraded user with both legacy Mod and v1-2 chooses v1-2
        ([("Mod", True), ("v1-2", True)], "v1-2\\Mod"),
        # Legacy FreeCAD 1.0 install with only Mod directory
        ([("Mod", True)], "Mod"),
        # Empty/uninstalled FreeCAD falls back to v1-1\Mod
        ([], "v1-1\\Mod"),
    ],
)
def test_detect_freecad_mod_dir_version_selection_contract(tmp_path, entries, expected_rel):
    """Verify the exact version-selection algorithm mirrored from DetectFreeCadModDir."""
    freecad_root = tmp_path / "FreeCAD"
    freecad_root.mkdir()
    for name, is_dir in entries:
        target = freecad_root / name
        if is_dir:
            target.mkdir()
        else:
            target.write_text("not a dir", encoding="utf-8")

    def try_parse_non_neg_int(s: str) -> int | None:
        if not s or len(s) > 9 or not all("0" <= ch <= "9" for ch in s):
            return None
        val = 0
        for ch in s:
            val = val * 10 + (ord(ch) - ord("0"))
        return val

    def try_parse_version_dir(dirname: str) -> tuple[int, int] | None:
        if len(dirname) < 4 or dirname[0] not in ("v", "V"):
            return None
        dash = dirname.find("-")
        if dash <= 1 or dash >= len(dirname) - 1:
            return None
        major = try_parse_non_neg_int(dirname[1:dash])
        minor = try_parse_non_neg_int(dirname[dash + 1 :])
        if major is None or minor is None:
            return None
        return major, minor

    best_dir = ""
    best_ver: tuple[int, int] | None = None
    for child in freecad_root.iterdir():
        if not child.is_dir():
            continue
        if not (child.name.lower().startswith("v") and "-" in child.name):
            continue
        parsed = try_parse_version_dir(child.name)
        if parsed is not None and (best_ver is None or parsed > best_ver):
            best_ver = parsed
            best_dir = child.name

    if best_ver is not None:
        selected = f"{best_dir}\\Mod"
    elif (freecad_root / "Mod").is_dir():
        selected = "Mod"
    else:
        selected = "v1-1\\Mod"

    assert selected == expected_rel


def _extract_pascal_procedure(script: str, name: str) -> str:
    match = re.search(
        rf"procedure\s+{re.escape(name)}\s*\([^)]*\);(?P<body>.*?)\nend;",
        script,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match is not None, f"Pascal Script procedure {name} is missing"
    return match.group(0)


def test_installer_mirrors_all_freecad_profiles_and_reports_targets():
    script = (
        Path(build_windows_installer.REPO_ROOT)
        / "installer"
        / "PDFVectorImporter.iss"
    ).read_text(encoding="utf-8")

    collect_fn = _extract_pascal_function(script, "CollectAdditionalFreeCadModDirs")
    sync_proc = _extract_pascal_procedure(script, "SyncAdditionalFreeCadInstallDirs")
    ready_fn = _extract_pascal_function(script, "UpdateReadyMemo")
    step_proc = _extract_pascal_procedure(script, "CurStepChanged")
    uninstall_proc = _extract_pascal_procedure(script, "CurUninstallStepChanged")

    # Collects every other versioned v*-*\Mod plus existing legacy FreeCAD\Mod
    assert "FindFirst(FreeCadRoot + '\\v*-*', FindRec)" in collect_fn
    assert "TryParseFreeCadVersionDir(FindRec.Name, Major, Minor)" in collect_fn
    assert "LegacyMod := FreeCadRoot + '\\Mod';" in collect_fn
    assert "CompareText(CandidateMod, PrimaryModDir) <> 0" in collect_fn

    # Silent installs check reparse points without showing interactive dialogs
    assert "if WizardSilent then" in sync_proc
    assert "HasReparsePointUpToFreeCadRoot(ExtraInstallDir)" in sync_proc
    assert "CopyDirectoryTreeSafe(PrimaryAppDir, ExtraInstallDir)" in sync_proc
    assert "SaveStringsToFile(ExtraInstallRecordPath(), ExtraInstalledDirs, False)" in sync_proc

    # Ready page and completion message disclose every target folder
    assert "CollectAdditionalFreeCadModDirs(PrimaryModDir)" in ready_fn
    assert "FreeCAD install folder(s):" in ready_fn
    assert "SyncAdditionalFreeCadInstallDirs();" in step_proc
    assert "FormatInstalledTargetList(ExpandConstant('{app}'), ExtraInstalledDirs)" in step_proc

    # Uninstall cleans recorded extra directories safely under {userappdata}\FreeCAD\
    assert "LoadStringsFromFile(RecordPath, SavedDirs)" in uninstall_proc
    assert "FreeCadPrefix := ExpandConstant('{userappdata}\\FreeCAD\\');" in uninstall_proc
    assert "CompareText(ExtractFileName(TargetDir), 'PDFVectorImporter') = 0" in uninstall_proc
    assert "not HasReparsePointUpToFreeCadRoot(TargetDir)" in uninstall_proc
    assert "DelTree(TargetDir, True, True, True);" in uninstall_proc


def test_uninstall_path_never_calls_setuponly_externals():
    script = (
        Path(build_windows_installer.REPO_ROOT)
        / "installer"
        / "PDFVectorImporter.iss"
    ).read_text(encoding="utf-8")

    # Find all external functions tagged `setuponly`
    setuponly_fns = re.findall(
        r"function\s+(\w+)\s*\([^)]*\)\s*:[^;]+;\s*external\s+'[^']*\bsetuponly\b[^']*';",
        script,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert setuponly_fns, "expected existing setuponly external declarations"
    assert "GetFileAttributesW" not in setuponly_fns, (
        "GetFileAttributesW must not be setuponly because uninstall calls IsReparsePoint"
    )

    uninstall_call_tree = "\n".join(
        [
            _extract_pascal_procedure(script, "CurUninstallStepChanged"),
            _extract_pascal_function(script, "ExtraInstallRecordPath"),
            _extract_pascal_function(script, "HasReparsePointUpToFreeCadRoot"),
            _extract_pascal_function(script, "IsReparsePoint"),
        ]
    )
    for fn_name in setuponly_fns:
        assert not re.search(rf"\b{re.escape(fn_name)}\s*\(", uninstall_call_tree, re.IGNORECASE), (
            f"Uninstall call tree must not invoke setuponly external {fn_name}"
        )


@pytest.mark.parametrize(
    "entries,expected_primary,expected_additional",
    [
        # User runs FreeCAD 1.1 but has a leftover v1-2 dev build folder: both receive the add-on
        (
            [("v1-1", True), ("v1-2", True)],
            "v1-2\\Mod",
            ["v1-1\\Mod"],
        ),
        # Multiple versioned folders plus legacy FreeCAD\Mod: all other Mod targets mirrored
        (
            [("Mod", True), ("v1-0", True), ("v1-1", True), ("v1-2", True)],
            "v1-2\\Mod",
            ["Mod", "v1-0\\Mod", "v1-1\\Mod"],
        ),
        # Single versioned profile: no additional folders
        (
            [("v1-1", True)],
            "v1-1\\Mod",
            [],
        ),
        # Legacy FreeCAD 1.0 only: no additional folders
        (
            [("Mod", True)],
            "Mod",
            [],
        ),
        # Non-version folders and files are excluded from additional targets
        (
            [("v1-1", True), ("v2-0-backup", True), ("v9-9", False), ("v1-0", True)],
            "v1-1\\Mod",
            ["v1-0\\Mod"],
        ),
    ],
)
def test_collect_additional_freecad_mod_dirs_contract(
    tmp_path, entries, expected_primary, expected_additional
):
    """Verify multi-profile target collection mirrored from CollectAdditionalFreeCadModDirs."""
    freecad_root = tmp_path / "FreeCAD"
    freecad_root.mkdir()
    for name, is_dir in entries:
        target = freecad_root / name
        if is_dir:
            target.mkdir()
        else:
            target.write_text("not a dir", encoding="utf-8")

    def parse_ver(dirname: str) -> tuple[int, int] | None:
        if len(dirname) < 4 or dirname[0] not in ("v", "V") or "-" not in dirname:
            return None
        major_s, minor_s = dirname[1:].split("-", 1)
        if not (major_s.isdigit() and minor_s.isdigit() and len(major_s) <= 9 and len(minor_s) <= 9):
            return None
        return int(major_s), int(minor_s)

    versioned = [
        (parse_ver(child.name), f"{child.name}\\Mod")
        for child in freecad_root.iterdir()
        if child.is_dir() and parse_ver(child.name) is not None
    ]
    if versioned:
        primary = max(versioned, key=lambda item: item[0])[1]
    elif (freecad_root / "Mod").is_dir():
        primary = "Mod"
    else:
        primary = "v1-1\\Mod"

    additional = [rel for _, rel in versioned if rel.lower() != primary.lower()]
    if (freecad_root / "Mod").is_dir() and primary.lower() != "mod":
        additional.append("Mod")
    additional.sort(key=str.lower)

    assert primary == expected_primary
    assert additional == expected_additional

