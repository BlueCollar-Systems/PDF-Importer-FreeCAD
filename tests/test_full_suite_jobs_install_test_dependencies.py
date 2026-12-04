"""Every workflow job that runs the whole ``pytest tests/`` suite must install
the development packages that the suite imports while pytest collects it.

The release gate in auto-release.yml installed only ``--editable . pytest``
while tests/test_drawing_page_contract.py imports jsonschema at module level,
so the next release build would have stopped at collection (exit 2) before a
single test ran. The push/PR CI job had the package; the release gate did not.

This is a source scan, so it runs everywhere without network access.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

# A run of the whole suite, not of named files such as tests/test_x.py.
FULL_SUITE_RUN = re.compile(r"python -m pytest tests/?(?=[\s\"']|$)", re.M)
JOB_HEADER = re.compile(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*$")


def _dev_requirements() -> dict[str, str]:
    """Import name -> requirement line, from requirements-dev.txt."""
    specs: dict[str, str] = {}
    text = (REPO_ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        match = re.match(r"[A-Za-z0-9_.-]+", line)
        if match:
            specs[match.group(0).lower().replace("-", "_")] = line
    return specs


def _collection_time_dev_packages() -> dict[str, tuple[str, str]]:
    """Dev packages imported unguarded at the top level of a test module."""
    specs = _dev_requirements()
    needed: dict[str, tuple[str, str]] = {}
    for path in sorted(TESTS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in tree.body:  # try/except-guarded imports are not in body
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".", 1)[0].lower()
                if top in specs:
                    needed.setdefault(top, (specs[top], path.name))
    return needed


def _jobs(workflow_text: str) -> dict[str, str]:
    if "\njobs:" not in workflow_text:
        return {}
    body = workflow_text.split("\njobs:", 1)[1]
    headers = list(JOB_HEADER.finditer(body))
    jobs = {}
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(body)
        jobs[header.group(1)] = body[header.start():end]
    return jobs


def _full_suite_jobs():
    for workflow in sorted(WORKFLOWS_DIR.glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        for name, job in _jobs(text).items():
            run = FULL_SUITE_RUN.search(job)
            if run:
                installs = [
                    line.strip()
                    for line in job[: run.start()].splitlines()
                    if "pip install" in line
                ]
                yield "%s:%s" % (workflow.name, name), installs


def test_release_gate_is_one_of_the_scanned_full_suite_jobs():
    jobs = dict(_full_suite_jobs())
    assert "auto-release.yml:version-build-release" in jobs, sorted(jobs)
    assert "fc-pdfimporter-ci.yml:syntax-check" in jobs, sorted(jobs)


def test_drawing_contract_dependency_is_detected_at_collection_time():
    needed = _collection_time_dev_packages()
    if (TESTS_DIR / "test_drawing_page_contract.py").is_file():
        assert needed.get("jsonschema", ("", ""))[0] == "jsonschema>=4,<5", needed


def test_every_full_suite_job_installs_collection_time_dev_packages():
    needed = _collection_time_dev_packages()
    missing = []
    for job, installs in _full_suite_jobs():
        for package, (spec, test_file) in sorted(needed.items()):
            if not any(spec in line for line in installs):
                missing.append(
                    "%s runs pytest tests/ without installing %r (imported by %s)"
                    % (job, spec, test_file)
                )
    assert not missing, "\n".join(missing)
