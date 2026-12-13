from __future__ import annotations

import subprocess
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
            # Review the same Git symlink entry even on Windows hosts without
            # the privilege to create a link in the working tree.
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
    read = gate._git

    def unreadable(repo, *args, **kwargs):
        if args == ("cat-file", "blob", f"{report}:{path}"):
            raise gate.AdmissionError("filename too long")
        return read(repo, *args, **kwargs)

    monkeypatch.setattr(gate, "_git", unreadable)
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
