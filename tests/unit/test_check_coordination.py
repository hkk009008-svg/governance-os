from __future__ import annotations

import subprocess

import pytest

import check_coordination as coordination
import codex_protocol_model
from formal_review_support import (
    CLAUDE_REVIEWER,
    add_report,
    add_request,
    commit,
    event,
    git,
    init_repo,
    report_body,
    request_body,
)


def test_one_inspection_reuses_requests_but_next_inspection_reads_worktree(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    base = init_repo(root)
    candidate = commit(root, {"notes.txt": "change\n"}, "candidate")
    path, trigger = add_request(root, base, candidate)
    add_report(root, path, trigger)
    pair = coordination.compact_pair_loop
    real = pair.parse_verify_request_structure
    calls = []
    def read(*args):
        calls.append(args)
        return real(*args)
    monkeypatch.setattr(pair, "parse_verify_request_structure", read)
    assert coordination.inspect_verify_review_state(root).problem is None
    assert len(calls) == 1
    (root / path).write_text("tampered\n")
    state = coordination.inspect_verify_review_state(root)
    assert not state.pending[0].valid
    assert "differs from committed HEAD" in state.pending[0].problem
    assert len(calls) == 2


def test_empty_current_mailbox_is_clean(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    state = coordination.inspect_verify_review_state(root)
    assert state.pending == ()
    assert state.failed == ()
    assert coordination.run(root / "coordination") == []


@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="known defect older than PR #77, deferred: with a repository-local "
    "core.quotePath=false, git ls-tree prints a committed mailbox name that is not "
    "UTF-8 as raw bytes, and inspect_verify_review_state decodes them strictly, so "
    "status and orient raise instead of reporting the entry",
)
def test_a_committed_non_utf8_mailbox_name_does_not_crash_the_inspection(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=root, input=b"x\n",
        capture_output=True, check=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "update-index", "--index-info"], cwd=root,
        input=b"100644 " + blob + b"\tcoordination/mailbox/sent/caf\xe9.md\n",
        capture_output=True, check=True,
    )
    git(root, "commit", "-q", "-m", "a name in a legacy encoding")
    try:  # control: Git's default quoting turns the byte into an ASCII escape
        coordination.inspect_verify_review_state(root)
    except UnicodeDecodeError as exc:
        pytest.fail(f"the default-quoting control already raised: {exc}")
    git(root, "config", "core.quotePath", "false")
    coordination.inspect_verify_review_state(root)


def test_unknown_current_mailbox_entry_is_fatal(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    extra = root / "coordination/mailbox/sent/note.txt"
    extra.write_text("not a formal artifact\n", encoding="utf-8")
    state = coordination.inspect_verify_review_state(root)
    assert "unsupported current mailbox entry" in state.problem


def test_committed_request_is_pending_until_report(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, _ = add_request(root, base, head)
    state = coordination.inspect_verify_review_state(root)
    assert [item.path for item in state.pending] == [request_path]
    assert state.pending[0].reviewed_head == head


def test_go_closes_pending_request(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, head)
    add_report(root, request_path, request_commit)
    state = coordination.inspect_verify_review_state(root)
    assert state.pending == () and state.failed == () and state.problem is None


def test_go_without_supersedes_does_not_hide_sibling_fail(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, head)
    fail, fail_commit = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "checkout", "-qb", "second-opinion", request_commit)
    add_report(root, request, request_commit, stamp="2026-09-02T10-02-00Z")
    git(root, "merge", "-q", "--no-ff", fail_commit, "-m", "combine opinions")
    state = coordination.inspect_verify_review_state(root)
    assert [item.report_path for item in state.failed] == [fail]


def test_uncommitted_deletion_is_not_historical_cleanup(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"notes.txt": "candidate\n"}, "candidate")
    request, _ = add_request(root, base, head)
    (root / request).unlink()
    state = coordination.inspect_verify_review_state(root)
    assert "missing from worktree" in (state.problem or "")


def test_preexisting_orphan_fail_is_visible_without_global_veto(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request, request_commit = add_request(root, base, head)
    fail, _ = add_report(root, request, request_commit, verdict="FAIL")
    git(root, "rm", "--", request)
    git(root, "commit", "-qm", "historical prune predating append-only rule")
    state = coordination.inspect_verify_review_state(root)
    assert state.failed == ()
    assert [item.report_path for item in state.historical_failed] == [fail]
    issues = coordination.run(root / "coordination", review_state=state)
    assert [(item.kind, item.severity) for item in issues] == [("historical_fail", "ADVISORY")]


def test_report_commit_cannot_hide_another_change(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, head)
    report_path, text = event(
        "2026-09-02T10-01-00Z",
        "claude",
        "codex",
        "verification-report",
        report_body(request_path, request_commit),
    )
    commit(root, {report_path: text, "extra.txt": "hidden\n"}, "mixed report")
    state = coordination.inspect_verify_review_state(root)
    assert "only change" in state.problem


def test_fail_is_an_explicit_blocker(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, head)
    report_path, _ = add_report(root, request_path, request_commit, verdict="FAIL")
    state = coordination.inspect_verify_review_state(root)
    assert state.pending == ()
    assert state.failed[0].report_path == report_path
    assert coordination.run(root / "coordination")[0].kind == "failed_review"


def test_exact_remediation_supersedes_fail(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    first_head = commit(root, {"pipeline/control.py": "bad\n"}, "candidate")
    request1, request1_commit = add_request(root, base, first_head)
    fail_path, fail_commit = add_report(root, request1, request1_commit, verdict="FAIL")
    second_head = commit(root, {"pipeline/control.py": "fixed\n"}, "fix")
    request2, request2_commit = add_request(
        root, first_head, second_head, stamp="2026-09-02T10-02-00Z"
    )
    add_report(
        root,
        request2,
        request2_commit,
        stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail_path}@{fail_commit}",
    )
    state = coordination.inspect_verify_review_state(root)
    assert state.pending == () and state.failed == () and state.problem is None


def test_modified_published_request_is_fatal(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, _ = add_request(root, base, head)
    (root / request_path).write_text("changed\n", encoding="utf-8")
    state = coordination.inspect_verify_review_state(root)
    assert not state.pending[0].valid
    assert "differs from committed HEAD" in str(state.pending[0].problem)
    assert coordination.run(root / "coordination")[0].severity == "FATAL"


def test_crlf_copy_of_a_published_request_is_fatal_and_names_the_refresh(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, _ = add_request(root, base, head)
    published = (root / request_path).read_bytes()
    (root / request_path).write_bytes(published.replace(b"\n", b"\r\n"))
    state = coordination.inspect_verify_review_state(root)
    assert not state.pending[0].valid
    problem = str(state.pending[0].problem)
    assert "differs from committed HEAD only by CRLF" in problem
    assert "git checkout HEAD -- coordination/mailbox/sent" in problem
    assert coordination.run(root / "coordination")[0].severity == "FATAL"


def test_uncommitted_request_is_visible_and_invalid(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    path, text = event(
        "2026-09-02T10-00-00Z",
        "codex",
        "claude",
        "verify-request",
        request_body(base, head),
    )
    (root / path).write_text(text, encoding="utf-8")
    state = coordination.inspect_verify_review_state(root)
    assert state.pending[0].problem == "request is not committed"


def _retire(monkeypatch, *models: str) -> None:
    """Simulate a rotation: the IDs stop authoring and join the reviewer exclusion list."""
    monkeypatch.setattr(
        codex_protocol_model,
        "CURRENT_AUTHOR_MODEL_IDS",
        codex_protocol_model.CURRENT_AUTHOR_MODEL_IDS - set(models),
    )
    monkeypatch.setattr(
        codex_protocol_model,
        "RETIRED_REVIEWER_IDS",
        codex_protocol_model.RETIRED_REVIEWER_IDS | set(models),
    )


def test_retiring_models_does_not_corrupt_published_state(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, head)
    _report_path, report_commit = add_report(root, request_path, request_commit)
    # Only the published history on the integration line is judged by
    # structure alone; an approval still incoming must be eligible today.
    git(root, "update-ref", "refs/remotes/origin/main", report_commit)
    _retire(monkeypatch, "gpt-5.6-sol", CLAUDE_REVIEWER)
    state = coordination.inspect_verify_review_state(root)
    assert (state.pending, state.failed, state.problem) == ((), (), None)
    assert state.unverified_approvals == ()
    assert coordination.run(root / "coordination") == []


def test_a_fail_by_a_retired_reviewer_model_stays_visible(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_commit = add_request(root, base, head)
    fail_path, _ = add_report(
        root, request_path, request_commit, verdict="FAIL", reviewer_model=CLAUDE_REVIEWER
    )
    _retire(monkeypatch, CLAUDE_REVIEWER)
    state = coordination.inspect_verify_review_state(root)
    assert state.problem is None
    assert [item.report_path for item in state.failed] == [fail_path]
    assert [issue.kind for issue in coordination.run(root / "coordination")] == ["failed_review"]


def test_cli_takes_the_repository_or_its_coordination_directory(tmp_path, capsys) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    add_request(root, base, head)
    for argv in (["--repo-root", str(root)], ["--root", str(root / "coordination")]):
        assert coordination.main(argv) == 0
        assert "PASS: current formal state valid" in capsys.readouterr().out
    (root / "coordination/mailbox/sent/unexpected.md").write_bytes(b"x\n")
    assert coordination.main(["--repo-root", str(root)]) == 1
    assert "unsupported current mailbox entry" in capsys.readouterr().out


@pytest.mark.parametrize("wrong", ("repository", "missing", "file"))
def test_a_root_that_is_not_a_coordination_directory_is_fatal(tmp_path, wrong, capsys) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    (root / "coordination/mailbox/sent/unexpected.md").write_bytes(b"x\n")
    (tmp_path / "coordination").write_bytes(b"")
    target = {
        "repository": root,
        "missing": root / "elsewhere/coordination",
        "file": tmp_path / "coordination",
    }[wrong]
    assert [issue.kind for issue in coordination.run(target)] == ["invalid_coordination_root"]
    assert coordination.main(["--root", str(target)]) == 1
    assert "FAIL: 1 fatal" in capsys.readouterr().out


def test_cli_names_itself_and_refuses_both_locations(tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as raised:
        coordination.main(["--help"])
    assert raised.value.code == 0
    assert capsys.readouterr().out.startswith("usage: bin/pipeline check coordination ")
    with pytest.raises(SystemExit) as raised:
        coordination.main(["--repo-root", str(tmp_path), "--root", str(tmp_path)])
    assert raised.value.code == 2
    assert "bin/pipeline check coordination: error:" in capsys.readouterr().err


def test_stale_supersession_cannot_clear_an_open_fail(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    git(root, "config", "core.autocrlf", "false")
    first = commit(root, {"pipeline/control.py": "initial"}, "candidate")
    request, trigger = add_request(root, base, first)
    fail, original = add_report(root, request, trigger, verdict="FAIL", reviewer_model="claude-opus-5")
    fix = commit(root, {"pipeline/control.py": "corrected"}, "fix")
    second, publish = add_request(root, first, fix, stamp="2026-09-02T10-02-00Z")
    path, stale = add_report(
        root, second, publish, stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail}@{original}", reviewer_model="claude-opus-5",
    )
    # Only the published history on the integration line is historical.
    git(root, "update-ref", "refs/remotes/origin/main", original)
    state = coordination.inspect_verify_review_state(root)
    assert [item.report_path for item in state.failed] == [fail]
    assert [item.path for item in state.pending] == [second]
    assert "frontier ID" in (state.problem or "")
    assert "different admitted model families" not in state.problem
    # Advancing the integration reference leaves HEAD and the report bytes unchanged.
    git(root, "update-ref", "refs/remotes/origin/main", stale)
    historical = coordination.inspect_verify_review_state(root)
    assert not historical.pending and not historical.failed and historical.problem is None


def test_retired_approval_without_integration_ref_is_unverified(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    git(root, "config", "core.autocrlf", "false")
    git(root, "branch", "-M", "isolated")
    head = commit(root, {"pipeline/control.py": "example"}, "change")
    request, trigger = add_request(root, base, head)
    path, _ = add_report(root, request, trigger, reviewer_model="claude-opus-5")
    state = coordination.inspect_verify_review_state(root)
    issues = coordination.run(root / "coordination", review_state=state)
    assert not state.problem
    assert any(i.kind == "admission_unverified" and path in i.message for i in issues)


def test_only_trusted_predecessor_can_admit_a_policy_transition(tmp_path) -> None:
    import ci_admission_gate as gate

    root = tmp_path / "repo"
    init_repo(root)
    git(root, "config", "core.autocrlf", "false")
    policy = "config/model-families.toml"
    previous = '[review_admission]\nactive_reviewer_models = ["claude-fable-5-1"]\n'
    base = commit(root, {policy: previous}, "previous reviewer policy")
    git(root, "update-ref", "refs/remotes/origin/main", base)
    head = commit(root, {policy: "[review_admission]\n"}, "replace reviewer policy")
    request, trigger = add_request(root, base, head)
    path, tip = add_report(root, request, trigger, reviewer_model="claude-fable-5-1")
    state = coordination.inspect_verify_review_state(root)
    assert state.problem is None and state.unverified_approvals == (path,)
    issues = coordination.run(root / "coordination", review_state=state)
    assert [(i.kind, i.severity) for i in issues] == [("admission_unverified", "ADVISORY")]
    # The dashboard cannot issue an approval on the candidate's own authority.
    assert not gate.evaluate(root, base, tip).admitted

    git(root, "checkout", "-qb", "unlisted-reviewer", trigger)
    add_report(root, request, trigger, reviewer_model="claude-opus-5")
    rejected = coordination.inspect_verify_review_state(root)
    assert "frontier ID" in (rejected.problem or "")
    assert not rejected.unverified_approvals
