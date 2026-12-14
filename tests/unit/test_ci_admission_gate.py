from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import ci_admission_gate as gate
from formal_review_support import (
    AGY_REVIEWER,
    CLAUDE_REVIEWER,
    CODEX_REVIEWER,
    add_report,
    add_request,
    commit,
    event,
    git,
    init_repo,
    report_body,
)


def _blob(root: Path, content: str) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=root,
        input=content.encode("utf-8"), capture_output=True, check=True,
    ).stdout.decode("ascii").strip()


def _commit_exact(
    root: Path, files: dict[str, str], message: str, *, remove: tuple[str, ...] = ()
) -> str:
    """Commit exact path spellings through the index alone.

    A case-insensitive checkout (Windows, macOS) would merge ``PIPELINE/`` into
    ``pipeline/`` on disk, so the attack spellings never touch the filesystem.
    Git on macOS would also rewrite an NFD spelling given on the command line
    as NFC, and Git for Windows refuses names NTFS cannot hold; neither
    conversion may reach the index here.
    """
    exact = ("-c", "core.precomposeunicode=false", "-c", "core.protectNTFS=false")
    for relative in remove:
        git(root, *exact, "rm", "-q", "--cached", "--", relative)
    for relative, content in files.items():
        git(
            root, *exact, "update-index", "--add", "--cacheinfo",
            f"100644,{_blob(root, content)},{relative}",
        )
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


def test_script_never_imports_a_root_level_module_in_place_of_pipeline(tmp_path, repo_root) -> None:
    checkout = tmp_path / "checkout"
    for directory in ("pipeline", "config", "coordination/mailbox"):
        shutil.copytree(
            repo_root / directory, checkout / directory,
            ignore=shutil.ignore_patterns("__pycache__", "sent"),
        )
    for name in ("compact_pair_loop", "git_runner", "protocol_mailbox", "mailbox_writer"):
        (checkout / f"{name}.py").write_text(
            f"raise SystemExit('HIJACKED by root {name}.py')\n", encoding="utf-8"
        )
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", str(checkout / "pipeline/ci_admission_gate.py"), "--help"],
        cwd=tmp_path, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60, check=False,
    )
    assert "HIJACKED" not in result.stdout + result.stderr
    assert result.returncode == 0 and "usage:" in result.stdout, result.stderr


def test_help_names_the_dispatched_command(monkeypatch, capsys) -> None:
    # bin/pipeline dispatch sets this argv[0]; argparse's basename drops "bin/".
    monkeypatch.setattr(sys, "argv", ["bin/pipeline check admission", "--help"])
    with pytest.raises(SystemExit) as exited:
        gate.main(["--help"])
    assert exited.value.code == 0
    assert capsys.readouterr().out.startswith("usage: bin/pipeline check admission ")


def test_range_without_authority_surface_is_admitted(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"notes.txt": "ordinary\n"}, "ordinary")
    outcome = gate.evaluate(root, base, head)
    assert outcome.authority_commits == {}
    assert outcome.admitted


@pytest.mark.parametrize("protected", [
    "tests/unit/test_ci_admission_gate.py", "tests/unit/test_team_security.py",
    "tests/unit/test_governance_verify_all.py", "tests/unit/formal_review_support.py",
    "tests/unit/test_team_windows.py", "tests/unit/test_cli_dispatch.py",
    "tests/unit/test_review_flow.py",
])
def test_trust_regression_edits_require_review_but_ordinary_tests_do_not(tmp_path, protected):
    root = tmp_path / "repo"
    base = init_repo(root)
    ordinary = commit(root, {"tests/unit/test_status.py": "# ordinary test\n"}, "ordinary test")
    assert gate.evaluate(root, base, ordinary).admitted
    head = commit(root, {protected: "# changed trust test\n"}, "trust test")
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted
    assert outcome.uncovered == {head: (protected,)}


def test_exact_test_surface_entries_exist(repo_root):
    for path in gate.AUTHORITY_SURFACES:
        if path.startswith("tests/"):
            assert (repo_root / path).is_file(), path


def test_observational_modules_are_real_and_not_also_listed(repo_root):
    for module in gate.OBSERVATIONAL_MODULES:
        assert module.startswith("pipeline/") and (repo_root / module).is_file(), module
        assert module not in gate.AUTHORITY_SURFACES
    assert "pipeline/" in gate.AUTHORITY_SURFACES
    for reference in ("README.md", "ARCHITECTURE.md", "OPERATIONS.md"):
        assert reference not in gate.AUTHORITY_SURFACES


@pytest.mark.parametrize("path,admitted", [
    ("pipeline/status.py", True),
    ("pipeline/orient.py", True),
    ("README.md", True),
    ("pipeline/team_store.py", False),
    ("pipeline/review_flow.py", False),
    ("pipeline/status_extra.py", False),
    ("AGENTS.md", False),
])
def test_only_observational_modules_and_reference_docs_skip_the_gate(tmp_path, path, admitted):
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {path: "# changed\n"}, "change")
    outcome = gate.evaluate(root, base, head)
    assert outcome.admitted is admitted, gate.render(outcome)


def test_surface_pathspecs_fold_case_but_exclusions_stay_exact() -> None:
    specs = gate._surface_pathspecs()
    includes = [spec for spec in specs if not spec.startswith(":(exclude)")]
    excludes = [spec for spec in specs if spec.startswith(":(exclude)")]
    assert len(includes) == len(gate.AUTHORITY_SURFACES)
    assert all(spec.startswith(":(icase") for spec in includes), includes
    assert ":(icase,glob)**/conftest.py" in includes
    assert ":(icase)pipeline" in includes
    assert excludes == [f":(exclude){module}" for module in sorted(gate.OBSERVATIONAL_MODULES)]


@pytest.mark.parametrize("path", [
    "agents.md",
    "PIPELINE/json.py",
    ".MCP.json",
    "TESTS/unit/conftest.py",
    "Conftest.py",
    "PIPELINE/orient.py",  # exclusions stay exact, so a variant fails closed
    ".Claude/Settings.json",
    "Bin/Pipeline",
    "Config/model-families.toml",
    "Docs/Protocol/x.md",
])
def test_case_variant_spellings_of_authority_surfaces_require_review(tmp_path, path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {path: "# hijack\n"}, "case variant")
    outcome = gate.evaluate(root, base, head)
    assert outcome.case_collisions == [], gate.render(outcome)
    assert outcome.authority_commits == {head: (path,)}, gate.render(outcome)
    assert not outcome.admitted


@pytest.mark.parametrize("path", [
    "pipeline/orient.py", "pipelines/x.py", "Pipeline.md", "docs/Notes.md",
    "notes/requirements-dev.txt",  # a root file entry stays at the root
])
def test_case_folding_does_not_widen_surfaces_beyond_their_spelling(tmp_path, path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {path: "# ordinary\n"}, "ordinary")
    outcome = gate.evaluate(root, base, head)
    assert outcome.authority_commits == {}, gate.render(outcome)
    assert outcome.admitted


@pytest.mark.parametrize("path", [
    # Codex lifecycle hooks: commands the app runs on session and tool events.
    ".codex/hooks.json", ".Codex/Hooks.JSON",
    # Everything under .agents/, not only its plugins and skills.
    ".agents/hooks.json", ".agents/rules/always.md", ".agents/workflows/ship.md",
    ".Agents/Rules/always.md", ".agents/plugins/pipeline-team/mcp_config.json",
    ".agents/skills/formal-review/SKILL.md",
    # AGENTS.md below the root: an app working in that directory reads it too.
    "notes/AGENTS.md", "tests/unit/AGENTS.md", "docs/agents.md", "Notes/Deep/Agents.MD",
    # Claude project commands: prompts a member runs by name.
    ".claude/commands/ship.md", ".claude/commands/review/range.md",
    ".Claude/Commands/ship.md",
])
def test_agent_hook_and_instruction_files_are_authority_surfaces(tmp_path, path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {path: "# instruction\n"}, "agent instruction")
    outcome = gate.evaluate(root, base, head)
    assert outcome.case_collisions == [], gate.render(outcome)
    assert outcome.uncovered == {head: (path,)}, gate.render(outcome)
    assert not outcome.admitted


@pytest.mark.parametrize("path", [
    # Near misses of the agent surfaces: another name, or no leading dot.
    ".codex/hooks.json.bak", ".codex/hooks.jsonl", "codex/hooks.json",
    ".agentsx/rules/always.md", ".agents-notes.md", "agents/rules/always.md",
    "notes/AGENTS.md.bak", "notes/MY-AGENTS.md", "notes/AGENTS.mdx", "notes/AGENTS.txt",
    "docs/agents/guide.md",
    ".claude/commands.md", ".claude/commandsx/ship.md", "claude/commands/ship.md",
])
def test_agent_surfaces_leave_near_miss_paths_alone(tmp_path, path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {path: "# ordinary\n"}, "ordinary")
    outcome = gate.evaluate(root, base, head)
    assert outcome.authority_commits == {}, gate.render(outcome)
    assert outcome.admitted


@pytest.mark.parametrize("path", [
    # Root-level import hijack points: with the checkout root on sys.path these
    # shadow pipeline/ modules, the standard library, and pytest itself.
    "team.py", "git_runner.py", "pytest.py", "json.pyc", "team.pyw", "team.pyd",
    "team.cpython-311-x86_64-linux-gnu.so", "zz-hijack.pth", "json/__init__.py",
    "_pytest/__init__.py", "_pytest/config/findpaths.py",
    "sitecustomize.py", "usercustomize.py",
    # pytest configuration discovery, at the root and below the test paths.
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", "setup.cfg",
    "pyproject.toml", "tests/pytest.ini", "tests/.pytest.toml", "tests/tox.ini",
    "tests/setup.cfg", "tests/pyproject.toml",
    # conftest.py plugins at any depth.
    "conftest.py", "tests/conftest.py", "tests/unit/conftest.py", "docs/conftest.py",
    # Attributes decide which bytes a reviewed blob checks out as.
    ".gitattributes", "coordination/mailbox/.gitattributes", "bin/.gitattributes",
    # Programs Windows would run from the checkout root in place of git or
    # node: cmd.exe tries every default PATHEXT type in the current directory.
    "git.exe", "git.com", "git.bat", "Git.CMD", "node.vbs", "node.VBE", "node.js",
    "git.jse", "git.WSF", "node.wsh", "git.msc", "node.CPL",
    # Surfaces named like the gate's old line-based commit marker.
    "__admission_commit__:x.py", " __admission_commit__:x.py",
    "__admission_commit__:d/conftest.py",
])
def test_catch_all_hijack_points_are_authority_surfaces(tmp_path, path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {path: "# hijack\n"}, "hijack point")
    outcome = gate.evaluate(root, base, head)
    assert outcome.uncovered == {head: (path,)}, gate.render(outcome)
    assert not outcome.admitted


@pytest.mark.parametrize("path", [
    "notes.txt", "docs/example.py", "docs/pkg/__init__.py", "assets/lib.so",
    "tools/helper.exe", "docs/app.js",
    "tests/unit/test_status.py", "tests/unit/fixture.json", "docs/pytest_notes.md",
    "README.md", ".gitignore",
])
def test_catch_all_surfaces_leave_ordinary_paths_alone(tmp_path, path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {path: "# ordinary\n"}, "ordinary")
    outcome = gate.evaluate(root, base, head)
    assert outcome.authority_commits == {}, gate.render(outcome)
    assert outcome.admitted


@pytest.mark.parametrize("existing,added", [
    ("AGENTS.md", "agents.md"),
    ("README.md", "readme.md"),  # collisions veto even ordinary paths
    ("pipeline/cli.py", "PIPELINE/json.py"),  # a directory-only collision
    ("notes/Guide.md", "NOTES/other.md"),
    ("AGENTS.md", "AGENTſ.md"),  # LATIN SMALL LETTER LONG S folds to "s"
    ("docs/café.md", "docs/café.md"),  # NFC and NFD spellings
])
def test_added_path_colliding_under_case_folding_is_vetoed(tmp_path, existing, added) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    base = _commit_exact(root, {existing: "original\n"}, "existing")
    head = _commit_exact(root, {added: "replacement\n"}, "collide")
    tree = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--name-only", head], cwd=root,
        capture_output=True, check=True,
    ).stdout.split(b"\0")
    assert added.encode("utf-8") in tree  # the fixture kept the exact spelling
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted
    assert len(outcome.case_collisions) == 1, gate.render(outcome)
    assert outcome.case_collisions[0].startswith(f"{head}: ")
    assert added in outcome.case_collisions[0]
    rendered = gate.render(outcome)
    assert "case-insensitive" in rendered and "BLOCKED" in rendered
    assert gate.main(["--root", str(root), "--base", base, "--head", head]) == 1


@pytest.mark.parametrize("added", ["ſetup.cfg", "docs/Kelvin.md", "ﬁle.txt"])
def test_non_ascii_spelling_of_an_ascii_name_is_vetoed(tmp_path, added) -> None:
    # Nothing in the tree collides yet, but a filesystem that folds these
    # characters would resolve the name as its ASCII twin (setup.cfg, ...).
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _commit_exact(root, {added: "x\n"}, "disguised name")
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted
    assert [item.split(": ", 1)[0] for item in outcome.case_collisions] == [head]


def test_case_variant_of_a_published_report_is_vetoed(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"notes.txt": "ordinary\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    report, report_commit = add_report(root, request, request_commit, verdict="FAIL")
    original = (root / report).read_text(encoding="utf-8")
    variant = "COORDINATION" + report[len("coordination"):]
    head = _commit_exact(root, {variant: original.replace("VERDICT: FAIL", "VERDICT: GO")}, "shadow")
    outcome = gate.evaluate(root, report_commit, head)
    assert outcome.artifact_mutations == []  # byte-exact names: only the veto sees it
    assert not outcome.admitted
    assert variant in outcome.case_collisions[0]


def test_collision_anywhere_in_range_blocks_even_if_removed_later(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    _commit_exact(root, {"readme.md": "replacement\n"}, "collide")
    head = _commit_exact(root, {}, "drop the twin", remove=("readme.md",))
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted
    assert len(outcome.case_collisions) == 1


def test_merge_that_joins_two_spellings_is_vetoed(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    left = _commit_exact(root, {"notes/guide.md": "left\n"}, "left")
    git(root, "update-ref", "HEAD", base)
    git(root, "read-tree", base)
    right = _commit_exact(root, {"notes/Guide.md": "right\n"}, "right")
    git(root, "read-tree", left)
    blob = _blob(root, "right\n")
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},notes/Guide.md")
    tree = git(root, "write-tree")
    merge = git(root, "commit-tree", tree, "-p", left, "-p", right, "-m", "join")
    assert gate.evaluate(root, base, left).admitted
    assert gate.evaluate(root, base, right).admitted
    outcome = gate.evaluate(root, base, merge)
    assert not outcome.admitted
    # Each parent diff adds the other side's spelling; both are reported.
    assert {item.split(": ", 1)[0] for item in outcome.case_collisions} == {merge}


@pytest.mark.parametrize("two_commits", [False, True])
def test_case_only_rename_and_unicode_names_are_not_collisions(tmp_path, two_commits) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    if two_commits:
        base = git(root, "rev-parse", "HEAD")
        _commit_exact(root, {"notes/Guide.md": "guide\n"}, "add guide")
    else:
        base = _commit_exact(root, {"notes/Guide.md": "guide\n"}, "add guide")
    head = _commit_exact(
        root, {"notes/guide.md": "guide\n", "docs/café.md": "x\n"}, "rename",
        remove=("notes/Guide.md",),
    )
    outcome = gate.evaluate(root, base, head)
    assert outcome.case_collisions == [], gate.render(outcome)
    assert outcome.admitted


def test_collision_already_in_the_integration_base_is_not_a_global_veto(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    base = _commit_exact(root, {"readme.md": "legacy twin\n"}, "legacy")
    head = _commit_exact(root, {"other.txt": "ordinary\n"}, "ordinary")
    outcome = gate.evaluate(root, base, head)
    assert outcome.case_collisions == [], gate.render(outcome)
    assert outcome.admitted


@pytest.mark.parametrize("mutation", ["delete", "rewrite", "restore", "rename", "symlink"])
@pytest.mark.parametrize("introduced_in_range", [False, True])
def test_formal_artifact_mutations_block_even_mailbox_only_ranges(
    tmp_path, mutation, introduced_in_range
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"notes.txt": "ordinary\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    report, report_commit = add_report(root, request, request_commit, verdict="FAIL")
    integration_base = candidate if introduced_in_range else report_commit
    original = (root / report).read_text()
    if mutation == "rewrite":
        head = commit(root, {report: original.replace("VERDICT: FAIL", "VERDICT: GO")}, "rewrite")
    elif mutation == "rename":
        git(root, "mv", report, "retired-report.md")
        git(root, "commit", "-qm", "rename")
        head = git(root, "rev-parse", "HEAD")
    else:
        git(root, "rm", "--", report)
        if mutation == "symlink":
            # The tree entry a POSIX symlink commits (mode 120000, the target
            # as its blob), without needing the Windows symlink privilege.
            target = _blob(root, "../../../../notes.txt")
            git(root, "update-index", "--add", "--cacheinfo", f"120000,{target},{report}")
        git(root, "commit", "-qm", "retire")
        head = git(root, "rev-parse", "HEAD")
        if mutation == "restore":
            head = commit(root, {report: original}, "restore identical bytes")
    outcome = gate.evaluate(root, integration_base, head)
    assert not outcome.admitted, gate.render(outcome)
    assert "append-only" in gate.render(outcome)
    assert report in gate.render(outcome)


def test_plain_fail_then_sibling_go_does_not_clear_the_fail(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    fail, fail_commit = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "checkout", "-qb", "second-opinion", request_commit)
    add_report(root, request, request_commit, stamp="2026-09-02T10-02-00Z")
    git(root, "merge", "-q", "--no-ff", fail_commit, "-m", "combine opinions")
    outcome = gate.evaluate(root, base, git(root, "rev-parse", "HEAD"))
    assert not outcome.admitted
    assert outcome.blocking_failures[0][0] == fail


def test_merge_cannot_drop_a_report_from_only_its_second_parent(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"notes.txt": "ordinary\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    report, report_commit = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "checkout", "-qb", "integration", request_commit)
    commit(root, {"other.txt": "ordinary\n"}, "diverge")
    git(root, "merge", "-q", "-s", "ours", "--no-ff", report_commit, "-m", "drop report")
    head = git(root, "rev-parse", "HEAD")
    outcome = gate.evaluate(root, candidate, head)
    assert not outcome.admitted
    assert any(f"{head}: D {report}" == item for item in outcome.artifact_mutations)


def test_cli_rejects_request_rewrite_but_accepts_ordinary_work(tmp_path, capsys) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"notes.txt": "ordinary\n"}, "candidate")
    assert gate.main(["--root", str(root), "--base", base, "--head", candidate]) == 0
    request, request_commit = add_request(root, base, candidate)
    changed = (root / request).read_text().replace("Review the exact", "Do not review the exact")
    head = commit(root, {request: changed}, "rewrite request")
    assert gate.main(["--root", str(root), "--base", request_commit, "--head", head]) == 1
    assert "append-only" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["--all", "--x", "-n", "--since=yesterday", "no-such-ref"])
def test_a_revision_that_names_no_commit_is_an_environment_error(tmp_path, capsys, value) -> None:
    # Without --verify, rev-parse prints an argument it takes for an option
    # back unchanged and exits 0, so the same value for both ends read as an
    # empty range, which is admitted.
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    for ends in (
        [f"--base={value}", f"--head={value}"],
        [f"--base={value}", "--head", head],
        ["--base", base, f"--head={value}"],
    ):
        assert gate.main(["--root", str(root), *ends]) == 2
        captured = capsys.readouterr()
        assert "environment error" in captured.err and repr(value) in captured.err
        assert "nothing to admit" not in captured.out
    with pytest.raises(gate.AdmissionError, match="--base .* names no commit"):
        gate.resolve_range(root, value, head)
    with pytest.raises(gate.AdmissionError, match="--head .* names no commit"):
        gate.resolve_range(root, base, value)
    # Names and abbreviations of real commits still resolve to full IDs.
    assert gate.resolve_range(root, base[:12], "HEAD") == (base, head)
    assert gate.main(["--root", str(root), "--base", head, "--head", "HEAD"]) == 0


def test_remediation_supersedes_fail_without_erasing_history(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    first = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request1, request1_commit = add_request(root, base, first)
    fail, fail_commit = add_report(root, request1, request1_commit, verdict="FAIL")
    fixed = commit(root, {"pipeline/control.py": "fixed\n"}, "fix")
    request2, request2_commit = add_request(root, first, fixed, stamp="2026-09-02T10-02-00Z")
    _, head = add_report(root, request2, request2_commit, stamp="2026-09-02T10-03-00Z", supersedes=f"{fail}@{fail_commit}")
    outcome = gate.evaluate(root, first, head)
    assert outcome.admitted, gate.render(outcome)
    assert (root / fail).exists()


def test_unrelated_retained_fail_is_not_a_global_veto(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    old = commit(root, {"pipeline/old.py": "bad\n"}, "old candidate")
    request1, request1_commit = add_request(root, base, old)
    fail, integration_base = add_report(root, request1, request1_commit, verdict="FAIL")
    candidate = commit(root, {"pipeline/new.py": "good\n"}, "new candidate")
    request2, request2_commit = add_request(root, integration_base, candidate, stamp="2026-09-02T10-02-00Z")
    _, head = add_report(root, request2, request2_commit, stamp="2026-09-02T10-03-00Z")
    outcome = gate.evaluate(root, integration_base, head)
    assert outcome.admitted, gate.render(outcome)
    assert (root / fail).exists()


def test_authority_change_without_report_is_blocked(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    outcome = gate.evaluate(root, base, head)
    assert head in outcome.uncovered
    assert not outcome.admitted


@pytest.mark.parametrize("author,author_model,reviewer,reviewer_model,verdict", (
    ("codex", "gpt-5.6-sol", "claude", CLAUDE_REVIEWER, "GO"),
    ("codex", "gpt-5.6-sol", "agy", AGY_REVIEWER, "GO"),
    ("claude", "claude-sonnet-5", "agy", AGY_REVIEWER, "NITS"),
    ("claude", "claude-sonnet-5", "codex", CODEX_REVIEWER, "GO"),
    ("agy", AGY_REVIEWER, "codex", CODEX_REVIEWER, "GO"),
    ("agy", AGY_REVIEWER, "claude", CLAUDE_REVIEWER, "GO"),
))
def test_high_risk_cross_family_verdict_admits_exact_range(
    tmp_path, author, author_model, reviewer, reviewer_model, verdict,
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(
        root, base, candidate, author=author, author_model=author_model, reviewer=reviewer,
    )
    report_path, report_commit = add_report(
        root, request_path, request_commit, reviewer=reviewer, recipient=author,
        reviewer_model=reviewer_model, verdict=verdict,
    )
    outcome = gate.evaluate(root, base, report_commit)
    assert outcome.admitted, gate.render(outcome)
    assert set(outcome.authority_commits) == {candidate}
    assert [(c.path, c.verdict) for c in outcome.coverages] == [(report_path, verdict)]


def test_agy_cannot_approve_with_effort_in_the_model_id(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "change"}, "candidate")
    request, trigger = add_request(root, base, candidate, reviewer="agy")
    _, tip = add_report(root, request, trigger, reviewer="agy", reviewer_model="gemini-9-pro-minimal")
    outcome = gate.evaluate(root, base, tip)
    assert not outcome.admitted and outcome.invalid_reports and not outcome.coverages


@pytest.mark.parametrize("reviewer,model", (("agy", "gemini-9-pro-minimal"), ("claude", CLAUDE_REVIEWER)))
def test_invalid_identity_cannot_clear_agy_failure(tmp_path, reviewer, model) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "change"}, "candidate")
    request, trigger = add_request(root, base, head, reviewer="agy")
    fail, failed = add_report(root, request, trigger, reviewer="agy", reviewer_model=AGY_REVIEWER, verdict="FAIL")
    fix = commit(root, {"pipeline/control.py": "corrected"}, "fix")
    request, trigger = add_request(root, head, fix, reviewer=reviewer, stamp="2026-09-02T10-02-00Z")
    _, tip = add_report(
        root, request, trigger, reviewer=reviewer, reviewer_model=model,
        stamp="2026-09-02T10-03-00Z", supersedes=f"{fail}@{failed}",
    )
    outcome = gate.evaluate(root, base, tip)
    assert not outcome.admitted and outcome.invalid_reports
    assert [path for path, _ in outcome.blocking_failures] == [fail]


def test_agy_fail_blocks_candidate_and_report_only_range(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, trigger = add_request(root, base, candidate, reviewer="agy")
    path, report = add_report(
        root, request, trigger, reviewer="agy", reviewer_model=AGY_REVIEWER, verdict="FAIL",
    )
    for start in (base, trigger):
        outcome = gate.evaluate(root, start, report)
        assert not outcome.admitted and not outcome.invalid_reports
        assert [failure for failure, _ in outcome.blocking_failures] == [path]


def test_gate_reuses_immutable_request_reads_only_for_one_evaluation(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "good\n"}, "candidate")
    request, trigger = add_request(root, base, candidate)
    _, head = add_report(root, request, trigger)
    real = gate.pair.parse_verify_request_structure
    calls = []
    def read(*args):
        calls.append(args)
        return real(*args)
    monkeypatch.setattr(gate.pair, "parse_verify_request_structure", read)
    assert gate.evaluate(root, base, head).admitted
    assert len(calls) == 1
    assert gate.evaluate(root, base, head).admitted
    assert len(calls) == 2


def test_evidence_free_nits_cannot_admit_authority_surface(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, candidate)
    body = report_body(
        request_path, request_commit, verdict="NITS"
    ).replace("$ pytest -q\n→ passed", "tests not executed")
    report_path, report_text = event(
        "2026-09-02T10-01-00Z",
        "claude",
        "codex",
        "verification-report",
        body,
    )
    report_commit = commit(root, {report_path: report_text}, "report")

    outcome = gate.evaluate(root, base, report_commit)

    assert not outcome.admitted
    assert candidate in outcome.uncovered
    assert any(
        "admitting verdict requires command and output evidence" in reason
        for _path, reason in outcome.skipped_reports
    )


def test_material_review_does_not_admit_authority_surface(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(
        root, base, candidate, risk="material-behavior"
    )
    _report_path, report_commit = add_report(
        root, request_path, request_commit, high_risk=False
    )
    outcome = gate.evaluate(root, base, report_commit)
    assert not outcome.admitted
    assert candidate in outcome.uncovered
    assert any("authority surfaces require" in reason for _path, reason in outcome.skipped_reports)


def test_fail_blocks_the_reviewed_authority_range(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, candidate)
    _report_path, report_commit = add_report(
        root, request_path, request_commit, verdict="FAIL"
    )
    outcome = gate.evaluate(root, base, report_commit)
    assert not outcome.admitted
    assert outcome.blocking_failures


def test_invalid_reviewer_identity_cannot_admit(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, candidate)
    _report_path, report_commit = add_report(
        root, request_path, request_commit, reviewer_model="gpt-5.6-terra"
    )
    outcome = gate.evaluate(root, base, report_commit)
    assert not outcome.admitted
    assert any("reviewer model family" in reason for _path, reason in outcome.skipped_reports)


def test_report_added_then_deleted_in_range_is_not_evidence(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, candidate)
    report_path, _ = add_report(root, request_path, request_commit)
    git(root, "rm", "--", report_path)
    git(root, "commit", "-q", "-m", "prune old report")
    new_head = git(root, "rev-parse", "HEAD")
    outcome = gate.evaluate(root, base, new_head)
    assert not outcome.admitted
    assert any(report_path in item for item in outcome.artifact_mutations)
    assert "append-only" in gate.render(outcome)


def test_render_summarizes_skipped_reports_unless_verbose() -> None:
    outcome = gate.Outcome(
        base="a" * 40,
        head="b" * 40,
        authority_commits={"c" * 40: ("pipeline/control.py",)},
        skipped_reports=[
            ("first-report.md", "artifact path is not canonical"),
            ("second-report.md", "artifact path is not canonical"),
        ],
        blocking_failures=[("active-fail.md", frozenset({"c" * 40}))],
        uncovered={"c" * 40: ("pipeline/control.py",)},
    )

    compact = gate.render(outcome)
    verbose = gate.render(outcome, verbose=True)

    assert "non-admitting reports: 2" in compact
    assert "2 x artifact path is not canonical" in compact
    assert "first-report.md" not in compact
    assert "first-report.md" in verbose
    assert "active FAIL: active-fail.md" in compact
    assert "cccccccccccc touches pipeline/control.py" in compact


def test_deleted_trusted_base_fail_remains_blocking_outside_its_range(tmp_path) -> None:
    root = tmp_path / "repo"
    original_base = init_repo(root)
    failed_head = commit(
        root, {"pipeline/old_control.py": "enabled = False\n"}, "failed candidate"
    )
    failed_request, failed_request_commit = add_request(
        root, original_base, failed_head
    )
    failed_report, _failed_report_commit = add_report(
        root, failed_request, failed_request_commit, verdict="FAIL"
    )
    integration_base = git(root, "rev-parse", "HEAD")

    (root / "pipeline/new_control.py").write_text("enabled = True\n", encoding="utf-8")
    git(root, "add", "--", "pipeline/new_control.py")
    git(root, "rm", "--", failed_report)
    git(root, "commit", "-q", "-m", "replace failed control")
    reviewed_head = git(root, "rev-parse", "HEAD")
    request_path, request_commit = add_request(
        root,
        integration_base,
        reviewed_head,
        stamp="2026-09-02T10-02-00Z",
    )
    _report_path, candidate_head = add_report(
        root,
        request_path,
        request_commit,
        stamp="2026-09-02T10-03-00Z",
    )

    outcome = gate.evaluate(root, integration_base, candidate_head)

    assert not outcome.admitted, gate.render(outcome)
    assert outcome.uncovered == {}
    assert any(failed_report in item for item in outcome.artifact_mutations)


def test_a_gitlink_at_a_base_fail_path_is_an_environment_error_not_an_absent_report(
    tmp_path,
) -> None:
    # A branch forked before the FAIL landed adds a gitlink at the report's
    # path. That is an addition, not a mutation, and a gitlink holds no file.
    # Formal paths are append-only, so the unreadable blob ends the evaluation
    # instead of passing for an absent report or a retired base verdict.
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    report, report_commit = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "checkout", "-qb", "behind", request_commit)
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},{report}")
    git(root, "commit", "-qm", "gitlink at the report path")
    head = commit(root, {"pipeline/other.py": "x = 1\n"}, "authority change")
    with pytest.raises(gate.AdmissionError):
        gate.evaluate(root, report_commit, head)


def test_a_report_from_a_member_other_than_the_requested_reviewer_never_counts(tmp_path) -> None:
    # evaluate() counts a FAIL only as the requested reviewer's; every member
    # may review, so the binding to the request is what refuses the others.
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    # AGY's own model ID, so the binding to the request is the only defect.
    report, report_commit = add_report(
        root, request, request_commit, reviewer="agy", verdict="FAIL",
        reviewer_model=AGY_REVIEWER,
    )
    outcome = gate.evaluate(root, base, report_commit)
    assert [reason for path, reason in outcome.invalid_reports if path == report] == [
        "report publisher is not the requested reviewer"
    ]
    assert outcome.blocking_failures == [] and outcome.coverages == []
    assert not outcome.admitted


def test_each_report_introduction_is_resolved_once(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    _report, report_commit = add_report(root, request, request_commit)
    calls: list[str] = []
    original = gate._introduction_commit

    def counted(root_, head, path):
        calls.append(path)
        return original(root_, head, path)

    monkeypatch.setattr(gate, "_introduction_commit", counted)
    outcome = gate.evaluate(root, base, report_commit)
    assert outcome.admitted, gate.render(outcome)
    assert sorted(calls) == sorted(set(calls))


def test_clean_merge_of_review_chain_inherits_coverage(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    git(root, "branch", "reviewed")
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, candidate)
    _report_path, _report_commit = add_report(root, request_path, request_commit)
    git(root, "branch", "-f", "reviewed", "HEAD")
    git(root, "checkout", "-q", "-B", "integration", base)
    git(root, "merge", "-q", "--no-ff", "reviewed", "-m", "merge reviewed chain")
    merge = git(root, "rev-parse", "HEAD")
    outcome = gate.evaluate(root, base, merge)
    assert outcome.admitted
    assert merge in outcome.authority_commits


def test_clean_merge_inherits_when_integration_parent_is_in_reviewed_head(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    git(root, "branch", "reviewed")

    git(root, "checkout", "-q", "-B", "integration", base)
    integration = commit(
        root, {"pipeline/integration.py": "enabled = True\n"}, "integration"
    )
    git(root, "checkout", "-q", "reviewed")
    git(root, "merge", "-q", "--no-ff", "integration", "-m", "sync integration")
    reviewed_head = git(root, "rev-parse", "HEAD")
    request_path, request_commit = add_request(root, base, reviewed_head)
    _report_path, _report_commit = add_report(root, request_path, request_commit)

    git(root, "checkout", "-q", "integration")
    git(root, "merge", "-q", "--no-ff", "reviewed", "-m", "land reviewed chain")
    merge = git(root, "rev-parse", "HEAD")

    outcome = gate.evaluate(root, integration, merge)

    assert outcome.admitted, gate.render(outcome)
    assert merge in outcome.authority_commits


def test_clean_merge_does_not_inherit_from_unreviewed_first_parent(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    reviewed_base = commit(root, {"notes.txt": "candidate\n"}, "candidate")
    reviewed_head = commit(
        root, {"pipeline/control.py": "enabled = True\n"}, "reviewed control"
    )
    request_path, request_commit = add_request(root, reviewed_base, reviewed_head)
    _report_path, report_commit = add_report(root, request_path, request_commit)
    git(root, "branch", "reviewed", report_commit)

    git(root, "checkout", "-q", "-B", "unreviewed", base)
    git(root, "commit", "-q", "--allow-empty", "-m", "unreviewed first parent")
    unreviewed = git(root, "rev-parse", "HEAD")
    git(root, "merge", "-q", "--no-ff", "reviewed", "-m", "merge reviewed chain")
    merge = git(root, "rev-parse", "HEAD")

    outcome = gate.evaluate(root, unreviewed, merge)

    assert not outcome.admitted
    assert merge in outcome.uncovered


def _retire(monkeypatch, *models: str) -> None:
    """Exclude models from today's admission, as a config edit on main would.

    A reviewer joins the exclusion list and an author leaves the active list;
    a registered ID stays readable in the verdicts it already signed.
    """
    import codex_protocol_model as model

    monkeypatch.setattr(
        model, "RETIRED_REVIEWER_IDS", model.RETIRED_REVIEWER_IDS | frozenset(models)
    )
    monkeypatch.setattr(
        model, "CURRENT_AUTHOR_MODEL_IDS", model.CURRENT_AUTHOR_MODEL_IDS - frozenset(models)
    )


def _fail_beside_sibling_go(
    root: Path, *, fail_model: str = CLAUDE_REVIEWER, fail_verdict: str = "FAIL"
):
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    fail, fail_commit = add_report(
        root, request, request_commit, verdict=fail_verdict, reviewer_model=fail_model
    )
    git(root, "checkout", "-qb", "second-opinion", request_commit)
    add_report(root, request, request_commit, stamp="2026-09-02T10-02-00Z")
    git(root, "merge", "-q", "--no-ff", fail_commit, "-m", "combine opinions")
    return base, fail, git(root, "rev-parse", "HEAD")


def test_control_sibling_go_admits_when_the_other_report_is_a_go(tmp_path) -> None:
    # Known positive for the tests below: the same layout admits when nothing
    # is wrong, so their refusals come from the defect they plant.
    root = tmp_path / "repo"
    base, _first, head = _fail_beside_sibling_go(root, fail_verdict="GO")
    outcome = gate.evaluate(root, base, head)
    assert outcome.admitted, gate.render(outcome)


@pytest.mark.parametrize("retired", ["claude-opus-5", "gpt-5.6-sol"], ids=["reviewer", "author"])
def test_fail_keeps_blocking_after_its_model_is_retired(tmp_path, monkeypatch, retired) -> None:
    root = tmp_path / "repo"
    base, fail, head = _fail_beside_sibling_go(root, fail_model="claude-opus-5")
    _retire(monkeypatch, retired)
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted
    # Retiring the author also stops the sibling GO from admitting; the FAIL
    # must still be reported as the active blocker rather than vanish.
    assert [path for path, _commits in outcome.blocking_failures] == [fail]
    assert fail not in {path for path, _reason in outcome.invalid_reports}


def test_remediation_still_supersedes_a_fail_whose_reviewer_was_retired(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    first = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request1, request1_commit = add_request(root, base, first)
    fail, fail_commit = add_report(
        root, request1, request1_commit, verdict="FAIL", reviewer_model="claude-opus-5"
    )
    fixed = commit(root, {"pipeline/control.py": "fixed\n"}, "fix")
    request2, request2_commit = add_request(root, first, fixed, stamp="2026-09-02T10-02-00Z")
    _, head = add_report(
        root, request2, request2_commit, stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail}@{fail_commit}",
    )
    _retire(monkeypatch, "claude-opus-5")
    outcome = gate.evaluate(root, first, head)
    assert outcome.admitted, gate.render(outcome)


def _fail_with_sibling_go_and_flip(root: Path, *, flip_model: str = CLAUDE_REVIEWER):
    """A FAIL, a sibling GO without Supersedes, and a GO that supersedes the FAIL."""
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    fail, fail_commit = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "checkout", "-qb", "second-opinion", request_commit)
    add_report(root, request, request_commit, stamp="2026-09-02T10-02-00Z")
    git(root, "merge", "-q", "--no-ff", fail_commit, "-m", "combine opinions")
    git(root, "checkout", "-qb", "flip", request_commit)
    flip, flip_commit = add_report(
        root, request, request_commit, stamp="2026-09-02T10-03-00Z",
        reviewer_model=flip_model, supersedes=f"{fail}@{fail_commit}",
    )
    git(root, "checkout", "-q", "second-opinion")
    git(root, "merge", "-q", "--no-ff", flip_commit, "-m", "flip the FAIL")
    return base, fail, flip, git(root, "rev-parse", "HEAD")


def test_control_a_current_superseding_go_retires_the_fail(tmp_path) -> None:
    # Known positive for the test below: the same layout admits when the
    # superseding report comes from an eligible reviewer.
    root = tmp_path / "repo"
    base, _fail, _flip, head = _fail_with_sibling_go_and_flip(root)
    outcome = gate.evaluate(root, base, head)
    assert outcome.admitted, gate.render(outcome)


def test_a_go_that_is_not_currently_admitted_cannot_retire_a_fail(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base, fail, flip, head = _fail_with_sibling_go_and_flip(root, flip_model="claude-opus-5")
    _retire(monkeypatch, "claude-opus-5")
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted, gate.render(outcome)
    # The refused GO is an invalid report, not a supersession: the FAIL it
    # named stays the active blocker.
    assert [path for path, _commits in outcome.blocking_failures] == [fail]
    assert [path for path, _reason in outcome.invalid_reports] == [flip]
    assert all("frontier ID" in reason for _path, reason in outcome.invalid_reports)


def _fail_superseded_by_fail(root: Path):
    """FAIL1, then FAIL2 superseding it, then optionally GO3 superseding FAIL2."""
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    fail1, fail1_commit = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "checkout", "-qb", "second", request_commit)
    fail2, fail2_commit = add_report(
        root, request, request_commit, stamp="2026-09-02T10-02-00Z", verdict="FAIL",
        reviewer_model="claude-opus-5", supersedes=f"{fail1}@{fail1_commit}",
    )
    git(root, "merge", "-q", "--no-ff", fail1_commit, "-m", "combine opinions")
    without_go = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-qb", "third", request_commit)
    _go, go_commit = add_report(
        root, request, request_commit, stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail2}@{fail2_commit}",
    )
    git(root, "checkout", "-q", "second")
    git(root, "merge", "-q", "--no-ff", go_commit, "-m", "remediate")
    return base, fail2, without_go, git(root, "rev-parse", "HEAD")


def test_a_fail_retires_the_fail_it_supersedes_even_after_its_model_is_retired(
    tmp_path, monkeypatch
) -> None:
    # A FAIL's Supersedes edge counts by structure: it can only block more, and
    # retiring its model must not revive the FAIL it already replaced.
    root = tmp_path / "repo"
    base, fail2, without_go, head = _fail_superseded_by_fail(root)
    _retire(monkeypatch, "claude-opus-5")
    blocked = gate.evaluate(root, base, without_go)
    assert not blocked.admitted
    assert [path for path, _commits in blocked.blocking_failures] == [fail2]
    outcome = gate.evaluate(root, base, head)
    assert outcome.admitted, gate.render(outcome)


def test_a_git_error_listing_a_fail_range_ends_the_evaluation(tmp_path, monkeypatch) -> None:
    # An empty range would let the FAIL stop blocking while the sibling GO,
    # read a moment later, still covers the commit.
    root = tmp_path / "repo"
    base, _fail, head = _fail_beside_sibling_go(root, fail_model="claude-opus-5")
    candidate = git(root, "rev-list", "--reverse", f"{base}..{head}").splitlines()[0]
    real = gate._git
    faults: list[tuple[str, ...]] = []

    def first_range_listing_fails(root_, *args, **kwargs):
        if not faults and args == ("rev-list", f"{base}..{candidate}"):
            faults.append(args)
            raise gate.AdmissionError("simulated Git failure")
        return real(root_, *args, **kwargs)

    monkeypatch.setattr(gate, "_git", first_range_listing_fails)
    with pytest.raises(gate.AdmissionError, match="simulated"):
        gate.evaluate(root, base, head)
    assert len(faults) == 1


def test_a_git_error_reading_a_report_is_not_an_absent_report(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base, fail, head = _fail_beside_sibling_go(root, fail_model="claude-opus-5")
    real = gate._git_bytes
    faults: list[tuple[str, ...]] = []

    def fail_report_unreadable(root_, *args, **kwargs):
        if args[:2] == ("cat-file", "blob") and args[2].endswith(f":{fail}"):
            faults.append(args)
            raise gate.AdmissionError("simulated object read failure")
        return real(root_, *args, **kwargs)

    monkeypatch.setattr(gate, "_git_bytes", fail_report_unreadable)
    with pytest.raises(gate.AdmissionError, match="simulated"):
        gate.evaluate(root, base, head)
    assert faults


def test_a_report_path_too_long_for_a_windows_argument_is_still_read(tmp_path) -> None:
    # Git also stats a `<commit>:<path>` argument as a file name, and Git for
    # Windows refuses that past MAX_PATH unless core.longpaths is on. Files in
    # this checkout stay under MAX_PATH; `<root>/<commit>:<path>` does not.
    root = tmp_path / ("r" * max(1, min(200, 160 - len(str(tmp_path)))))
    base, fail, head = _fail_beside_sibling_go(root, fail_model="claude-opus-5")
    outcome = gate.evaluate(root, base, head)
    assert not outcome.invalid_reports, gate.render(outcome)
    assert [path for path, _commits in outcome.blocking_failures] == [fail]


def test_a_report_whose_object_this_clone_lacks_is_not_an_absent_report(tmp_path) -> None:
    # A lost object must not make a FAIL disappear beside an admitting GO: a
    # damaged clone ends the evaluation instead of admitting.
    root = tmp_path / "repo"
    base, fail, head = _fail_beside_sibling_go(root, fail_model="claude-opus-5")
    blob = git(root, "rev-parse", f"{head}:{fail}")
    loose = root / ".git" / "objects" / blob[:2] / blob[2:]
    loose.chmod(0o644)
    loose.unlink()
    with pytest.raises(gate.AdmissionError):
        gate.evaluate(root, base, head)


@pytest.mark.parametrize("name,shown", [
    ("plain/café.md", "plain/café.md"),
    ('q"x.py', '"q\\"x.py"'),
    ("back\\slash.py", '"back\\\\slash.py"'),
    ("bidi\u202e.py", '"bidi\\342\\200\\256.py"'),
    ("csi\u009b.py", '"csi\\302\\233.py"'),
    ("line\u2028.py", '"line\\342\\200\\250.py"'),
    ("mixed\udc80\ud800.py", '"mixed\\200\\\\ud800.py"'),
])
def test_report_paths_are_quoted_when_they_could_mislead(name, shown) -> None:
    assert gate._shown(name) == shown


def test_uncovered_path_that_is_not_utf8_is_shown_quoted(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    blob = _blob(root, "# hijack\n")
    subprocess.run(
        ["git", "-c", "core.protectNTFS=false", "update-index", "-z", "--index-info"],
        cwd=root, input=f"100644 {blob}\t".encode() + b"\xff.py\0", check=True,
    )
    git(root, "commit", "-q", "-m", "non-UTF-8 name")
    head = git(root, "rev-parse", "HEAD")
    outcome = gate.evaluate(root, base, head)
    assert not outcome.admitted
    text = gate.render(outcome)
    text.encode("utf-8")  # strict: a surrogate here would crash a UTF-8 stdout
    assert f'{head[:12]} touches "\\377.py"' in text


def test_a_git_that_cannot_start_is_an_environment_error(tmp_path, monkeypatch, capsys) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "x = 1\n"}, "candidate")

    def no_git() -> str:
        raise FileNotFoundError("Pipeline requires a real system Git for Windows installation")

    monkeypatch.setattr(gate.git_runner, "git_program", no_git)
    assert gate.main(["--root", str(root), "--base", base, "--head", head]) == 2
    assert "environment error: cannot run Git: Pipeline requires" in capsys.readouterr().err


@pytest.mark.parametrize(
    "defect",
    ["verdict-typo", "second-title", "invalid-utf8"],
)
def test_an_invalid_canonical_report_blocks_instead_of_being_ignored(tmp_path, defect) -> None:
    """A verdict that cannot be read is never guessed, even beside a valid GO."""
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    path, text = event(
        "2026-09-02T10-01-00Z", "claude", "codex", "verification-report",
        report_body(request, request_commit, verdict="FAIL"),
    )
    raw = text.encode("utf-8")
    if defect == "verdict-typo":
        raw = raw.replace(b"VERDICT: FAIL", b"VERDICT: Fail")
    elif defect == "second-title":
        raw = raw.replace(b"A blocking defect remains.", b"# A second title")
    else:
        raw = raw.replace(b"A blocking defect remains.", b"A blocking defect \xff remains.")
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=root, input=raw,
        capture_output=True, check=True,
    ).stdout.decode("ascii").strip()
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    git(root, "commit", "-q", "-m", "malformed report")
    invalid_commit = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-qf", "-b", "second-opinion", request_commit)
    add_report(root, request, request_commit, stamp="2026-09-02T10-02-00Z")
    git(root, "merge", "-q", "--no-ff", invalid_commit, "-m", "combine opinions")
    outcome = gate.evaluate(root, base, git(root, "rev-parse", "HEAD"))
    assert not outcome.admitted
    assert [item for item, _reason in outcome.invalid_reports] == [path]
    rendered = gate.render(outcome)
    assert f"invalid formal report: {path}" in rendered
    assert "republish it with bin/pipeline review accept" in rendered


def test_gate_reads_committed_bytes_whatever_the_locale(tmp_path) -> None:
    """Git output is decoded as UTF-8 by the gate, never by the process locale.

    Runs through the dispatcher, the supported entry on every host; the
    dispatcher, not the gate, chooses the encoding of redirected output.
    """
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request, request_commit = add_request(root, base, candidate)
    _report, head = add_report(root, request, request_commit)
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    env.update({"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C"})
    result = subprocess.run(
        [
            sys.executable, "-X", "utf8=0", "-B",
            str(Path(gate.__file__).with_name("cli.py")), "check", "admission",
            "--root", str(root), "--base", base, "--head", head,
        ],
        capture_output=True, env=env, timeout=120, check=False,
    )
    output = result.stdout.decode("utf-8", "replace") + result.stderr.decode("utf-8", "replace")
    assert result.returncode == 0, output
    assert "Traceback" not in output


@pytest.mark.parametrize("verdict", ["GO", "NITS"])
def test_old_reviewer_cannot_grant_fresh_coverage(tmp_path, verdict):
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "control"}, "candidate")
    request, published = add_request(root, base, head)
    _, report = add_report(root, request, published, verdict=verdict, reviewer_model="claude-opus-5")
    for start in (base, published):  # both the complete PR and a report-only range
        result = gate.evaluate(root, start, report)
        assert not result.admitted
        assert "frontier ID" in gate.render(result)


def test_old_fail_survives_rotation_and_current_reviewer_can_remediate(tmp_path):
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "control"}, "candidate")
    request, published = add_request(root, base, candidate)
    failed, first = add_report(root, request, published, verdict="FAIL", reviewer_model="claude-opus-5")
    result = gate.evaluate(root, base, first)
    assert result.blocking_failures and not result.admitted
    assert not gate.evaluate(root, published, first).admitted
    fixed = commit(root, {"pipeline/control.py": "updated"}, "fix")
    request, published = add_request(root, candidate, fixed, stamp="2026-09-02T10-02-00Z")
    _, final = add_report(root, request, published, stamp="2026-09-02T10-03-00Z",
                          supersedes=f"{failed}@{first}")
    assert gate.evaluate(root, base, final).admitted


@pytest.mark.parametrize("verdict", ["GO", "NITS"])
def test_catching_up_after_a_reviewer_rotation_keeps_the_base_report_historical(
    tmp_path, verdict
):
    root = tmp_path / "repo"
    fork = init_repo(root)
    git(root, "config", "core.autocrlf", "false")
    rotation = commit(root, {"pipeline/policy.py": "new_policy = True\n"}, "rotate")
    request, trigger = add_request(root, fork, rotation)
    old, _ = add_report(root, request, trigger, verdict=verdict, reviewer_model="claude-opus-5")
    base = commit(root, {"notes.txt": "landed\n"}, "advance integration")

    git(root, "checkout", "-q", "-b", "peer", fork)
    peer = commit(root, {"pipeline/peer.py": "enabled = True\n"}, "peer change")
    git(root, "merge", "-q", "--no-ff", base, "-m", "catch up")
    merged = git(root, "rev-parse", "HEAD")
    pending = gate.evaluate(root, base, merged)
    assert not pending.invalid_reports, gate.render(pending)
    assert peer in pending.uncovered and merged in pending.uncovered

    request, trigger = add_request(root, base, merged, stamp="2026-09-02T10-02-00Z")
    _, approved = add_report(root, request, trigger, stamp="2026-09-02T10-03-00Z")
    result = gate.evaluate(root, base, approved)
    assert result.admitted, gate.render(result)
    assert all(coverage.path != old for coverage in result.coverages)

    # The same report is newly introduced relative to the earlier base.
    incoming = gate.evaluate(root, fork, approved)
    assert not incoming.admitted
    assert any(path == old and "frontier ID" in why for path, why in incoming.invalid_reports)

    changed = commit(root, {old: "edited history\n"}, "tamper")
    rejected = gate.evaluate(root, base, changed)
    assert not rejected.admitted
    assert any(old in mutation for mutation in rejected.artifact_mutations)


@pytest.mark.parametrize("retired", [False, True], ids=["current", "retired"])
def test_report_only_fail_blocks_and_cli_says_so(tmp_path, capsys, retired):
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "control"}, "candidate")
    request, trigger = add_request(root, base, head)
    reviewer = {"reviewer_model": "claude-opus-5"} if retired else {}
    path, report = add_report(root, request, trigger, verdict="FAIL", **reviewer)
    assert gate.main(["--root", str(root), "--base", trigger, "--head", report]) == 1
    output = capsys.readouterr().out
    assert "RESULT: BLOCKED" in output and path in output
    assert "admitted without review" not in output


def test_reaffirming_a_retired_fail_keeps_the_report_only_range_blocked(tmp_path):
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "control"}, "candidate")
    request, trigger = add_request(root, base, head)
    old, first = add_report(root, request, trigger, verdict="FAIL", reviewer_model="claude-opus-5")
    request, second = add_request(root, head, first, stamp="2026-09-02T10-02-00Z")
    active, latest = add_report(root, request, second, stamp="2026-09-02T10-03-00Z",
                                verdict="FAIL", supersedes=f"{old}@{first}")
    result = gate.evaluate(root, trigger, latest)
    assert not result.admitted and not result.invalid_reports
    assert [path for path, _ in result.blocking_failures] == [active]
    request, third = add_request(root, first, latest, stamp="2026-09-02T10-04-00Z")
    _, resolved = add_report(root, request, third, stamp="2026-09-02T10-05-00Z",
                             verdict="NITS", supersedes=f"{active}@{latest}")
    assert gate.evaluate(root, trigger, resolved).admitted


def test_a_report_read_error_cannot_be_treated_as_an_absent_report(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "control"}, "candidate")
    request, trigger = add_request(root, base, head)
    path, report = add_report(root, request, trigger, verdict="FAIL")
    read = gate._git_bytes

    def unreadable(repo, *args, **kwargs):
        if args == ("cat-file", "blob", f"{report}:{path}"):
            raise gate.AdmissionError("filename too long")
        return read(repo, *args, **kwargs)

    monkeypatch.setattr(gate, "_git_bytes", unreadable)
    with pytest.raises(gate.AdmissionError, match="filename too long"):
        gate.evaluate(root, trigger, report)


def test_new_frontier_can_approve_but_a_name_alone_cannot(tmp_path):
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"pipeline/control.py": "x"}, "candidate")
    request, trigger = add_request(root, base, candidate)
    model = "claude-future-99-1"
    _, approved = add_report(root, request, trigger, reviewer_model=model)
    result = gate.evaluate(root, base, approved)
    assert result.admitted, gate.render(result)

    git(root, "checkout", "-qb", "without-selection", trigger)
    body = report_body(request, trigger, reviewer_model=model)
    body = "\n".join(line for line in body.splitlines() if not line.startswith("Frontier:"))
    path, text = event("2026-09-02T10-01-00Z", "claude", "codex", "verification-report", body)
    bad = commit(root, {path: text}, "missing check")
    for start in (base, trigger):
        result = gate.evaluate(root, start, bad)
        assert not result.admitted and result.invalid_reports
        assert "Frontier" in gate.render(result)
