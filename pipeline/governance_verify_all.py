#!/usr/bin/env python3
"""Run the small set of checks that protect Pipeline's supported surface."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Only pipeline/ goes on sys.path: with the checkout root there, a root-level
# module named like a pipeline/ or standard-library module would replace it.
_PIPELINE_DIR = str(ROOT / "pipeline")
if _PIPELINE_DIR not in sys.path:
    sys.path.insert(0, _PIPELINE_DIR)

def _project_smoke() -> int:
    failures: list[str] = []
    try:
        import team
        if tuple(team.MEMBERS) != ("codex", "claude", "agy"):
            failures.append(f"unexpected team members: {team.MEMBERS!r}")
        if set(team.RECIPIENTS) != {*team.MEMBERS, "all"}:
            failures.append(f"unexpected recipients: {team.RECIPIENTS!r}")
    except Exception as exc:
        failures.append(f"team import failed: {exc}")
    try:
        import harness_preflight
        failures.extend(
            result.detail
            for result in harness_preflight.check_team_configs(ROOT)
            if not result.ok
        )
    except Exception as exc:
        failures.append(f"desktop config check failed: {exc}")
    try:
        import codex_protocol_model
        import protocol_mailbox
        if set(codex_protocol_model.MEMBER_MODEL_FAMILIES) != protocol_mailbox.FORMAL_REVIEWERS:
            failures.append("review routes and member model families must agree")
    except Exception as exc:
        failures.append(f"review policy import failed: {exc}")
    if failures:
        print("PROJECT SMOKE — FAIL")
        for failure in failures:
            print(f"  ! {failure}")
        return 1
    print("PROJECT SMOKE — OK")
    return 0


def _coordination_check(verbose: bool = False) -> int:
    import check_coordination
    issues = check_coordination.run(ROOT / "coordination")
    fatal = [item for item in issues if item.severity == "FATAL"]
    advisory = [item for item in issues if item.severity != "FATAL"]
    for item in issues:
        if item.severity == "FATAL" or verbose:
            print(f"COORDINATION {item.severity} [{item.kind}] {item.path} — {item.message}")
    if fatal:
        return 1
    summary = "COORDINATION — OK"
    if advisory and not verbose:
        summary += f" ({len(advisory)} advisory; details: check --verbose)"
    print(summary)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        print("usage: bin/pipeline check [--fast] [--verbose]")
        return 0
    unknown = [arg for arg in args if arg not in {"--fast", "--verbose"}]
    if unknown:
        print("unknown option: " + " ".join(unknown), file=sys.stderr)
        return 2
    if _project_smoke() or _coordination_check(verbose="--verbose" in args):
        return 1
    if "--fast" in args:
        print("FAST CHECK — PASS")
        return 0
    sys.stdout.flush()
    environment = os.environ.copy()
    environment.pop("GIT_INDEX_FILE", None)
    # Full check has fixed options, not ad-hoc pytest options or injected plugins.
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_PLUGINS", None)
    # Nor inherited import paths: a PYTHONPATH sitecustomize runs after the
    # removals above and can restore them, and a PYTHONPATH `pytest` replaces
    # pytest itself. -P (Python 3.11+) likewise keeps the working directory,
    # the checkout root, off sys.path, so a root-level pytest.py cannot.
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONSTARTUP", None)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PIPELINE_REQUIRE_EXECUTED_TEST"] = "1"
    result = subprocess.run(
        [sys.executable, "-P", "-m", "pytest", "-q"],
        cwd=ROOT,
        env=environment,
        check=False,
    )
    if result.returncode:
        return result.returncode
    print("FULL CHECK — PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
