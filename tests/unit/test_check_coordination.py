from __future__ import annotations

import check_coordination as coordination
from formal_review_support import (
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


def test_one_correction_closes_only_earlier_requests_for_the_same_finding(tmp_path):
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "bad"}, "candidate")
    req, trigger = add_request(root, base, head)
    fail, first = add_report(root, req, trigger, verdict="FAIL")
    ref = f"{fail}@{first}"
    fix = commit(root, {"pipeline/control.py": "fixed"}, "fix")
    other, unrelated = add_request(root, head, fix, stamp="2026-09-02T10-02-00Z")

    def correction(stamp, tip):
        body = request_body(head, tip) + f"\n\n## Finding Refs\n\n- {ref}"
        path, text = event(stamp, "codex", "claude", "verify-request", body)
        return path, commit(root, {path: text}, "request correction")

    _, earlier = correction("2026-09-02T10-03-00Z", unrelated)
    latest, trigger = correction("2026-09-02T10-04-00Z", earlier)
    assert len(coordination.inspect_verify_review_state(root).pending) == 3
    add_report(root, latest, trigger, stamp="2026-09-02T10-05-00Z", supersedes=ref)
    state = coordination.inspect_verify_review_state(root)
    assert not state.failed and not state.problem
    assert [item.path for item in state.pending] == [other]
