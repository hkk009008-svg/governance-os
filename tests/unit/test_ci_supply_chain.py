from __future__ import annotations

import re
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


CHECKOUT_SHA = "d23441a48e516b6c34aea4fa41551a30e30af803"
SETUP_PYTHON_SHA = "ece7cb06caefa5fff74198d8649806c4678c61a1"


def _read(root: Path, name: str) -> str:
    return (root / ".github/workflows" / name).read_text(encoding="utf-8")


def test_actions_are_pinned_and_permissions_are_read_only(repo_root) -> None:
    workflows = _read(repo_root, "ci.yml") + _read(repo_root, "admission.yml")
    assert f"actions/checkout@{CHECKOUT_SHA}" in workflows
    assert f"actions/setup-python@{SETUP_PYTHON_SHA}" in workflows
    assert not re.search(r"uses:\s+[^\s]+@(?![0-9a-f]{40}\b)", workflows)
    assert "contents: write" not in workflows
    assert "persist-credentials: true" not in workflows


def test_ci_produces_every_protected_context_without_advisory_greenwashing(
    repo_root,
) -> None:
    workflow = _read(repo_root, "ci.yml")
    assert workflow.count("runs-on:") == 3
    assert "continue-on-error" not in workflow
    assert "|| true" not in workflow
    assert "name: ci_smoke (governance gates + runtime invariants)" in workflow
    assert "name: pytest tests (Python ${{ matrix.python-version }})" in workflow
    assert "name: windows (preflight + pytest, Python 3.13)" in workflow
    assert "python-version: ['3.11', '3.12', '3.13']" in workflow
    assert "bin/pipeline check --fast" in workflow
    # -P keeps the checkout root off sys.path, as `bin/pipeline check` does.
    assert workflow.count("python -P -m pytest tests --tb=short -q") == 2
    assert "python -m pytest" not in workflow


def test_ci_keeps_one_macos_job_and_runs_the_matrix_on_linux(repo_root) -> None:
    workflow = _read(repo_root, "ci.yml")
    assert workflow.count("runs-on: macos-latest") == 1
    assert workflow.count("runs-on: ubuntu-latest") == 1
    assert workflow.count("PIPELINE_REQUIRE_EXECUTED_TEST: '1'") == 3
    assert "bin/pipeline preflight --no-desktop" in workflow
    assert "runs-on: ubuntu-latest" in _read(repo_root, "admission.yml")


def test_ci_runs_preflight_and_the_suite_once_on_windows(repo_root) -> None:
    workflow = _read(repo_root, "ci.yml")
    assert workflow.count("runs-on: windows-latest") == 1
    windows = workflow[workflow.index("runs-on: windows-latest"):]
    assert "python-version: '3.13'" in windows
    assert "pip install --require-hashes -r requirements-dev.txt" in windows
    assert "python -X utf8 pipeline/cli.py preflight --no-desktop" in windows
    assert "python -X utf8 -P -m pytest tests --tb=short -q" in windows


def test_ci_installs_only_hash_locked_test_dependencies(repo_root) -> None:
    workflow = _read(repo_root, "ci.yml")
    assert workflow.count("pip install --require-hashes -r requirements-dev.txt") == 3
    assert "pip install" not in workflow.replace(
        "pip install --require-hashes -r requirements-dev.txt", ""
    )
    locked = _locked(repo_root)
    assert "pytest" in locked
    for name, (requirement, hashes) in locked.items():
        assert len(requirement.specifier) == 1, name
        assert next(iter(requirement.specifier)).operator == "==", name
        assert hashes and all(re.fullmatch(r"sha256:[0-9a-f]{64}", item) for item in hashes), name


def _locked(repo_root: Path) -> dict[str, tuple[Requirement, list[str]]]:
    """Parse the uv lock: one pinned requirement and its hashes per entry."""
    text = (repo_root / "requirements-dev.txt").read_text(encoding="utf-8")
    entries: dict[str, tuple[Requirement, list[str]]] = {}
    for line in text.replace("\\\n", " ").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        specification, *hashes = line.split(" --hash=")
        requirement = Requirement(specification)
        name = canonicalize_name(requirement.name)
        assert name not in entries, name
        entries[name] = requirement, [item.strip() for item in hashes]
    return entries


_CI_PLATFORMS = {
    "linux": ("posix", "Linux"),
    "darwin": ("posix", "Darwin"),
    "win32": ("nt", "Windows"),
}


@pytest.mark.parametrize("sys_platform", sorted(_CI_PLATFORMS))
@pytest.mark.parametrize("python_version", ("3.11", "3.12", "3.13"))
def test_lock_pins_every_dependency_each_ci_platform_installs(
    repo_root, sys_platform, python_version,
) -> None:
    # pip --require-hashes aborts on any dependency the lock leaves unpinned,
    # so a lock resolved on one platform must still cover the others.
    os_name, platform_system = _CI_PLATFORMS[sys_platform]
    environment = {
        "sys_platform": sys_platform, "os_name": os_name, "platform_system": platform_system,
        "python_version": python_version, "python_full_version": f"{python_version}.0",
        "extra": "",
    }
    locked = _locked(repo_root)
    checked = 0
    for name, (requirement, _hashes) in locked.items():
        if requirement.marker is not None and not requirement.marker.evaluate(environment):
            continue
        try:
            declared = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            continue  # not installable on this host, so its metadata is absent
        checked += 1
        for item in declared:
            dependency = Requirement(item)
            if dependency.marker is not None and not dependency.marker.evaluate(environment):
                continue
            pinned = locked.get(canonicalize_name(dependency.name))
            assert pinned is not None, f"{name} needs {item} on {sys_platform} {python_version}"
            version = next(iter(pinned[0].specifier)).version
            assert dependency.specifier.contains(version, prereleases=True), item
    assert checked, "no locked distribution is installed here"


def test_trusted_admission_never_executes_candidate_code(repo_root) -> None:
    workflow = _read(repo_root, "admission.yml")
    assert "pull_request_target:" in workflow
    assert "path: trusted" in workflow and "path: candidate" in workflow
    assert "python trusted/pipeline/ci_admission_gate.py" in workflow
    assert "python candidate/" not in workflow
    assert "pip install" not in workflow


def test_trusted_admission_reruns_on_retarget_and_pins_the_default_branch(repo_root) -> None:
    workflow = _read(repo_root, "admission.yml")
    # A base change arrives as `edited`; the default types omit it.
    assert "types: [opened, synchronize, reopened, edited]" in workflow
    # Gate code and range base both come from the default branch, never from
    # whatever branch the pull request happens to target.
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert 'BASE_SHA=$(git -C trusted rev-parse HEAD)' in workflow
    assert "pull_request.base" not in workflow
    assert 'test "${#BASE_SHA}" -eq 40' in workflow
    assert 'test "${#HEAD_SHA}" -eq 40' in workflow
    assert "--base \"$BASE_SHA\" --head \"$HEAD_SHA\"" in workflow
