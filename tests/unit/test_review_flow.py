"""One-command review publication refuses at the wrong HEAD and lands cleanly."""
from __future__ import annotations

import io
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import ci_admission_gate as gate
import mailbox_writer
import review_flow
from formal_review_support import CLAUDE_REVIEWER, add_request, commit, frontier_line, git, init_repo


def _candidate(tmp_path: Path) -> tuple[Path, str, str]:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    return root, base, head


def _publish(root: Path, base: str, head: str = "HEAD") -> tuple[str, str]:
    return review_flow.publish_request(
        root, author="codex", author_model="gpt-5.6-sol", reviewer="claude",
        risk_class="high-risk-control", base=base, head=head,
        outcome="Review the exact range.", subject="control change",
        abuse_classes=("Gate bypass",),
    )


def _evidence(reviewer_model: str) -> str:
    today = datetime.now(timezone.utc).date().isoformat()
    return frontier_line(reviewer_model, today) + "\n$ pytest -q\n→ passed\n"


def _accept(root: Path, **overrides) -> tuple[str, str]:
    model = overrides.pop("reviewer_model", CLAUDE_REVIEWER)
    arguments = dict(
        reviewer="claude", reviewer_model=model, verdict="GO",
        findings="The reviewed range is acceptable.",
        evidence=_evidence(model), subject="GO on the control change",
    )
    arguments.update(overrides)
    return review_flow.accept_request(root, **arguments)


def test_publish_then_accept_yields_an_admissible_landable_chain(tmp_path: Path) -> None:
    root, base, head = _candidate(tmp_path)
    request_path, request_commit = _publish(root, base)
    assert git(root, "rev-parse", "HEAD") == request_commit
    assert git(root, "rev-parse", "HEAD^") == head
    assert git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", request_commit) == request_path
    assert git(root, "status", "--porcelain") == ""

    report_path, report_commit = _accept(root)
    assert git(root, "rev-parse", "HEAD") == report_commit
    assert git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", report_commit) == report_path
    text = (root / report_path).read_text(encoding="utf-8")
    assert f"Verification request: {request_path}@{request_commit}" in text
    assert "Abuse Class Assessment: bound-to-request" in text

    assert gate.evaluate(root, base, report_commit).admitted
    ready, rendered = review_flow.land_check(root, base=base, head=report_commit)
    assert ready and "READY TO LAND" in rendered and "Never squash" in rendered


def test_publish_refuses_unless_head_is_the_reviewed_head(tmp_path: Path) -> None:
    root, base, head = _candidate(tmp_path)
    commit(root, {"notes.txt": "later\n"}, "later")
    with pytest.raises(review_flow.ReviewFlowError, match="not the reviewed head"):
        _publish(root, base, head=head)
    assert list((root / "coordination/mailbox/sent").glob("*verify-request.md")) == []


def test_accept_refuses_without_a_request_commit_at_head(tmp_path: Path) -> None:
    root, base, _head = _candidate(tmp_path)
    with pytest.raises(review_flow.ReviewFlowError, match="request commit"):
        _accept(root)
    _publish(root, base)
    commit(root, {"notes.txt": "interleaved\n"}, "interleaved")
    with pytest.raises(review_flow.ReviewFlowError, match="request commit"):
        _accept(root)
    assert list((root / "coordination/mailbox/sent").glob("*verification-report.md")) == []


def test_accept_refuses_a_different_reviewer_and_a_same_family_model(tmp_path: Path) -> None:
    root, base, _head = _candidate(tmp_path)
    _publish(root, base)
    with pytest.raises(review_flow.ReviewFlowError, match="names claude as reviewer"):
        _accept(root, reviewer="codex")
    with pytest.raises(Exception, match="model family"):
        _accept(root, reviewer_model="gpt-5.6-terra")
    assert git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").endswith(
        "verify-request.md"
    )


def test_accept_writes_the_request_in_its_canonical_spelling(tmp_path: Path) -> None:
    """An absolute or host-separator --request must not reach the report bytes."""
    root, base, _head = _candidate(tmp_path)
    request_path, request_commit = _publish(root, base)
    report_path, report_commit = _accept(root, request_path=str(root / request_path))
    text = (root / report_path).read_bytes().decode("utf-8")
    assert f"Verification request: {request_path}@{request_commit}\n" in text
    assert gate.evaluate(root, base, report_commit).admitted


def test_supersedes_reference_is_canonicalized_or_refused(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    commit_id = "a" * 40
    relative = "coordination/mailbox/sent/x-verification-report.md"
    assert review_flow._canonical_reference(
        root, f"{root / relative}@{commit_id}", "--supersedes"
    ) == f"{relative}@{commit_id}"
    for bad in (relative, f"@{commit_id}", f"../{relative}@{commit_id}"):
        with pytest.raises(review_flow.ReviewFlowError, match="--supersedes"):
            review_flow._canonical_reference(root, bad, "--supersedes")


def test_land_check_reports_a_moved_base_as_not_ready(tmp_path: Path) -> None:
    root, base, _head = _candidate(tmp_path)
    _publish(root, base)
    _report_path, report_commit = _accept(root)
    git(root, "checkout", "-q", "-B", "integration", base)
    moved = commit(root, {"other.txt": "moved on\n"}, "integration moved")
    ready, rendered = review_flow.land_check(root, base=moved, head=report_commit)
    assert not ready and "has moved past" in rendered and "NOT READY" in rendered


def _chain_on_a_candidate_branch(tmp_path: Path) -> tuple[Path, str, str]:
    """A reviewed chain on `candidate`, with `main` left at the base."""
    root = tmp_path / "repo"
    base = init_repo(root)
    git(root, "checkout", "-q", "-B", "candidate")
    git(root, "branch", "-f", "main", base)
    commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    _publish(root, base)
    _report_path, report_commit = _accept(root)
    return root, base, report_commit


def _advance(root: Path, ref: str, parent: str) -> str:
    """Move an integration ref past ``parent`` without touching the checkout."""
    tree = git(root, "rev-parse", f"{parent}^{{tree}}")
    moved = git(root, "commit-tree", tree, "-p", parent, "-m", "integration moved")
    git(root, "update-ref", ref, moved)
    return moved


def test_land_check_without_base_uses_the_integration_tip(tmp_path: Path, capsys) -> None:
    root, base, report_commit = _chain_on_a_candidate_branch(tmp_path)
    ready, rendered = review_flow.land_check(root, base=None, head=None)
    assert ready, rendered
    assert f"{base[:12]} is an ancestor of {report_commit[:12]}" in rendered

    moved = _advance(root, "refs/heads/main", base)
    ready, rendered = review_flow.land_check(root, base=None, head=None)
    assert not ready
    assert f"{moved[:12]} has moved past the reviewed chain" in rendered
    assert review_flow.land_check_main(["--repo-root", str(root)]) == 1
    assert "NOT READY TO LAND" in capsys.readouterr().out


def test_land_check_prefers_the_remote_tracking_integration_tip(tmp_path: Path) -> None:
    root, base, _report_commit = _chain_on_a_candidate_branch(tmp_path)
    moved = _advance(root, "refs/remotes/origin/main", base)
    ready, rendered = review_flow.land_check(root, base=None, head=None)
    assert not ready
    assert f"{moved[:12]} has moved past" in rendered


def test_land_check_without_any_integration_ref_is_an_error(tmp_path: Path) -> None:
    root, _base, _report_commit = _chain_on_a_candidate_branch(tmp_path)
    git(root, "branch", "-D", "main")
    with pytest.raises(review_flow.ReviewFlowError, match="pass --base"):
        review_flow.land_check(root, base=None, head=None)


@pytest.mark.parametrize("step", ("publish", "accept"))
def test_commit_must_hold_the_validated_artifact_bytes(tmp_path: Path, step: str) -> None:
    # `git commit --only -- path` re-reads the worktree through clean filters;
    # `ident` collapses "$Id: ... $" so the committed blob differs from the
    # blob the writer validated and staged.
    root, base, _head = _candidate(tmp_path)
    attributes = root / ".git/info/attributes"
    if step == "accept":
        _publish(root, base)
    attributes.parent.mkdir(parents=True, exist_ok=True)
    attributes.write_text("*.md ident\n", encoding="utf-8")
    with pytest.raises(review_flow.ReviewFlowError, match="validated"):
        if step == "publish":
            review_flow.publish_request(
                root, author="codex", author_model="gpt-5.6-sol", reviewer="claude",
                risk_class="high-risk-control", base=base, head="HEAD",
                outcome="Review the exact range. $Id: keep these bytes $",
                subject="control change", abuse_classes=("Gate bypass",),
            )
        else:
            _accept(root, findings="Acceptable. $Id: keep these bytes $")


def _refuse_commits(root: Path) -> None:
    """Make every commit in ``root`` fail in its pre-commit hook.

    The hook directory is named in the repository's own configuration, so a
    developer's global core.hooksPath cannot stand in for it.
    """
    hooks = root / ".git" / "refusing-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\necho 'refused by hook' >&2\nexit 1\n")
    hook.chmod(0o755)
    git(root, "config", "core.hooksPath", hooks.as_posix())


@pytest.mark.parametrize("step", ("publish", "accept"))
def test_a_failed_artifact_commit_leaves_nothing_staged(tmp_path: Path, step: str) -> None:
    # The fixed writer stages the artifact before the commit. Left staged
    # after that commit fails, the next commit of anything else publishes it.
    root, base, _head = _candidate(tmp_path)
    if step == "accept":
        _publish(root, base)
    head = git(root, "rev-parse", "HEAD")
    _refuse_commits(root)
    with pytest.raises(review_flow.ReviewFlowError, match="refused by hook") as refused:
        if step == "publish":
            _publish(root, base)
        else:
            _accept(root)
    kind = "verify-request" if step == "publish" else "verification-report"
    [artifact] = (root / "coordination/mailbox/sent").glob(f"*-{kind}.md")
    relative = artifact.relative_to(root).as_posix()
    assert f"{relative} was unstaged and left in the working tree" in str(refused.value)
    assert git(root, "rev-parse", "HEAD") == head
    assert git(root, "diff", "--cached", "--name-only") == ""
    assert git(root, "ls-files", "--", relative) == ""
    assert artifact.read_bytes().startswith(b"# ")  # the text is kept for the author

    git(root, "config", "--unset", "core.hooksPath")
    later = commit(root, {"notes.txt": "unrelated\n"}, "unrelated work")
    assert git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", later) == "notes.txt"


def test_a_failed_artifact_commit_keeps_other_staged_work(tmp_path: Path) -> None:
    root, base, _head = _candidate(tmp_path)
    (root / "notes.txt").write_bytes(b"the author's own staged work\n")
    git(root, "add", "--", "notes.txt")
    _refuse_commits(root)
    with pytest.raises(review_flow.ReviewFlowError, match="refused by hook"):
        _publish(root, base)
    assert git(root, "diff", "--cached", "--name-only") == "notes.txt"


def test_an_artifact_that_cannot_be_unstaged_names_the_command_to_run(
    tmp_path: Path, monkeypatch
) -> None:
    root, base, _head = _candidate(tmp_path)
    _refuse_commits(root)
    run_git = review_flow._git

    def git_without_reset(repository: Path, *arguments: str, **options) -> str:
        if "reset" in arguments:
            raise review_flow.ReviewFlowError("the index is locked")
        return run_git(repository, *arguments, **options)

    monkeypatch.setattr(review_flow, "_git", git_without_reset)
    with pytest.raises(review_flow.ReviewFlowError, match="refused by hook") as refused:
        _publish(root, base)
    [artifact] = (root / "coordination/mailbox/sent").glob("*-verify-request.md")
    relative = artifact.relative_to(root).as_posix()
    message = str(refused.value)
    assert f"{relative} is still staged" in message and "the index is locked" in message
    assert f"git reset -- {relative}" in message
    assert git(root, "diff", "--cached", "--name-only") == relative


def test_git_timeouts_are_review_flow_errors(tmp_path: Path, monkeypatch, capsys) -> None:
    root, base, report_commit = _chain_on_a_candidate_branch(tmp_path)

    def stalled(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["git", "rev-list"], 120)

    monkeypatch.setattr(review_flow.git_runner, "run_git", stalled)
    with pytest.raises(review_flow.ReviewFlowError, match="did not answer"):
        review_flow.land_check(root, base=base, head=report_commit)
    assert review_flow.land_check_main(["--repo-root", str(root), "--base", base]) == 2
    assert "did not answer" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("Review the exact range."))
    assert review_flow.publish_main([
        "--repo-root", str(root), "--author", "codex", "--author-model", "gpt-5.6-sol",
        "--reviewer", "claude", "--risk-class", "high-risk-control", "--base", base,
        "--subject", "stalled",
    ]) == 1
    assert "did not answer" in capsys.readouterr().err


@pytest.mark.parametrize("entry,prog", (
    (review_flow.publish_main, "bin/pipeline review publish"),
    (review_flow.accept_main, "bin/pipeline review accept"),
    (review_flow.land_check_main, "bin/pipeline review land-check"),
))
def test_help_names_the_dispatched_command(entry, prog, capsys) -> None:
    with pytest.raises(SystemExit) as exited:
        entry(["--help"])
    assert exited.value.code == 0
    assert capsys.readouterr().out.startswith(f"usage: {prog} ")


def test_cli_entry_points_round_trip(tmp_path: Path, monkeypatch, capsys) -> None:
    root, base, _head = _candidate(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("Review the exact range."))
    assert review_flow.publish_main([
        "--repo-root", str(root), "--author", "codex", "--author-model", "gpt-5.6-sol",
        "--reviewer", "claude", "--risk-class", "high-risk-control", "--base", base,
        "--subject", "control change", "--abuse-class", "Gate bypass",
    ]) == 0
    assert "published coordination/mailbox/sent/" in capsys.readouterr().out
    evidence = tmp_path / "evidence.txt"
    evidence.write_text(_evidence(CLAUDE_REVIEWER), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO("Acceptable."))
    assert review_flow.accept_main([
        "--repo-root", str(root), "--reviewer", "claude", "--reviewer-model",
        CLAUDE_REVIEWER, "--verdict", "GO", "--subject", "GO", "--evidence-file", str(evidence),
    ]) == 0
    assert review_flow.land_check_main(["--repo-root", str(root), "--base", base]) == 0
    assert "READY TO LAND" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO("Again."))
    assert review_flow.publish_main([
        "--repo-root", str(root), "--author", "codex", "--author-model", "gpt-5.6-sol",
        "--reviewer", "claude", "--risk-class", "high-risk-control", "--base", base,
        "--head", base, "--subject", "wrong head",
    ]) == 1
    assert "not the reviewed head" in capsys.readouterr().err


def test_piped_text_drops_every_leading_byte_order_mark(monkeypatch) -> None:
    monkeypatch.setattr(review_flow.sys, "stdin", io.StringIO("\ufeff\ufeffbody\ufeff"))
    assert review_flow._read_text("-") == "body\ufeff"


def test_land_check_reports_a_git_that_cannot_start_as_an_environment_error(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    def no_git(*_args, **_kwargs):
        raise FileNotFoundError("Pipeline requires a real system Git for Windows installation")

    monkeypatch.setattr(review_flow, "land_check", no_git)
    assert review_flow.land_check_main(["--repo-root", str(tmp_path), "--base", "main"]) == 2
    assert "review land-check failed: Pipeline requires" in capsys.readouterr().err


def test_text_files_drop_a_leading_byte_order_mark(tmp_path: Path) -> None:
    """Set-Content -Encoding UTF8 in Windows PowerShell 5.1 writes one."""
    findings = tmp_path / "findings.md"
    findings.write_bytes(b"\xef\xbb\xbfNo blocking findings.\n")
    assert review_flow._read_text(str(findings)) == "No blocking findings.\n"


def test_nonfrontier_reviewer_refused_before_publication(tmp_path: Path) -> None:
    root, base, head = _candidate(tmp_path)
    _, request = add_request(root, base, head)
    with pytest.raises(mailbox_writer.MailboxWriterError, match="frontier ID"):
        _accept(root, reviewer_model="claude-sonnet-5")
    assert git(root, "rev-parse", "HEAD") == request
    assert git(root, "status", "--porcelain") == ""
