from __future__ import annotations

from pathlib import Path
import io

import pytest


def test_request_reads_are_reused_only_in_one_scope(tmp_path, monkeypatch):
    from formal_review_support import init_repo, commit, add_request
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"notes.txt": "change\n"}, "candidate")
    path, trigger = add_request(root, base, head)
    real = pair.parse_verify_request_structure
    calls = []
    def read(*args):
        calls.append(args)
        return real(*args)
    monkeypatch.setattr(pair, "parse_verify_request_structure", read)
    with pair.request_read_scope():
        first = pair.parse_verify_request(root, path, trigger)
        assert pair.parse_verify_request(root, path, trigger) == first
        assert len(calls) == 1
        # Identical path and SHA in another repository must not reuse this result.
        other = tmp_path / "other"
        init_repo(other)
        with pytest.raises(pair.CompactPairError):
            pair.parse_verify_request(other, path, trigger)
        assert len(calls) == 2
    pair.parse_verify_request(root, path, trigger)
    assert len(calls) == 3


def test_request_scope_does_not_reuse_failures_or_survive_exceptions(tmp_path, monkeypatch):
    from formal_review_support import init_repo, commit, add_request
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"notes.txt": "change\n"}, "candidate")
    path, trigger = add_request(root, base, head)
    with pytest.raises(RuntimeError, match="abort"):
        with pair.request_read_scope():
            pair.parse_verify_request(root, path, trigger)
            raise RuntimeError("abort")
    real = pair.parse_verify_request_structure
    calls = []
    def unavailable(*args):
        calls.append(args)
        raise pair.CompactPairError("unavailable")
    monkeypatch.setattr(pair, "parse_verify_request_structure", unavailable)
    with pair.request_read_scope():
        for _ in range(2):
            with pytest.raises(pair.CompactPairError, match="unavailable"):
                pair.parse_verify_request(root, path, trigger)
        assert len(calls) == 2
        monkeypatch.setattr(pair, "parse_verify_request_structure", real)
        assert pair.parse_verify_request(root, path, trigger).trigger_commit == trigger

import compact_pair_loop as pair
from formal_review_support import (
    CLAUDE_REVIEWER,
    CODEX_REVIEWER,
    add_report,
    add_request,
    commit,
    event,
    git,
    init_repo,
    report_body,
    request_body,
)


def _reviewed_change(root: Path, base: str, name: str = "pipeline/control.py") -> str:
    return commit(root, {name: "enabled = True\n"}, "candidate")


def test_exact_request_and_cross_family_go_validate(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    report_path, _ = add_report(root, request_path, request_commit)

    request = pair.parse_verify_request(root, request_path, request_commit)
    report = pair.parse_verification_report(root, report_path)
    assert request.reviewed_base == base
    assert request.reviewed_head == head
    assert pair.validate_report(root, report) == []


def test_request_must_be_added_after_reviewed_head(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    path, text = event(
        "2026-09-02T10-00-00Z",
        "codex",
        "claude",
        "verify-request",
        request_body(base, base),
    )
    request_commit = commit(root, {path: text}, "request")
    with pytest.raises(pair.CompactPairError, match="strict ancestor"):
        pair.parse_verify_request(root, path, request_commit)


def test_request_commit_cannot_hide_another_change(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path, text = event(
        "2026-09-02T10-00-00Z",
        "codex",
        "claude",
        "verify-request",
        request_body(base, head),
    )
    request_commit = commit(root, {path: text, "extra.txt": "hidden\n"}, "mixed request")
    with pytest.raises(pair.CompactPairError, match="only change"):
        pair.parse_verify_request(root, path, request_commit)


def test_high_risk_request_requires_abuse_assessment(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path, text = event(
        "2026-09-02T10-00-00Z",
        "codex",
        "claude",
        "verify-request",
        request_body(base, head).split("\n\n## Abuse Class Assessment", 1)[0],
    )
    with pytest.raises(pair.CompactPairError, match="Abuse Class Assessment"):
        pair._parse_request_bytes(root, path, text.encode(), "")


def test_material_request_refuses_high_risk_abuse_field(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    with pytest.raises(pair.CompactPairError, match="only valid"):
        pair.compose_request(
            root,
            author_member="codex",
            author_model="gpt-5.6-sol",
            reviewer_member="claude",
            risk_class="material-behavior",
            base_rev=base,
            head_rev=head,
            outcome="Review this range.",
            abuse_assessments=("irrelevant",),
        )


def test_author_model_must_match_member(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path, text = event(
        "2026-09-02T10-00-00Z",
        "codex",
        "claude",
        "verify-request",
        request_body(base, head, author_model="claude-sonnet-5"),
    )
    request = pair._parse_request_bytes(root, path, text.encode(), "")
    assert "author model family does not match author member" in pair.validate_request_candidate(root, request)


def test_agy_may_author_but_cannot_request_self_review(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    body = request_body(base, head, author_model="gemini-3.8-flash-high")
    path, text = event("2026-09-02T10-00-00Z", "agy", "claude", "verify-request", body)
    request = pair._parse_request_bytes(root, path, text.encode(), "")
    assert pair.validate_request_candidate(root, request) == []
    path, text = event("2026-09-02T10-00-00Z", "agy", "agy", "verify-request", body)
    with pytest.raises(pair.CompactPairError, match="self-addressed"):
        pair._parse_request_bytes(root, path, text.encode(), "")


@pytest.mark.parametrize("reviewer", ("claude", "agy"))
def test_report_rejects_reviewer_model_laundering(tmp_path, reviewer) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head, reviewer=reviewer)
    report_path, _ = add_report(
        root,
        request_path,
        request_commit,
        reviewer=reviewer,
        reviewer_model=CODEX_REVIEWER,
    )
    report = pair.parse_verification_report(root, report_path)
    violations = pair.validate_report(root, report)
    assert "reviewer model family does not match reviewer member" in violations
    assert any("different admitted model families" in item for item in violations)


@pytest.mark.parametrize("verdict", ("GO", "NITS"))
def test_admitting_verdict_requires_executed_evidence(
    tmp_path, verdict: str
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    body = report_body(
        request_path, request_commit, verdict=verdict
    ).replace("$ pytest -q\n→ passed", "tests passed")
    path, text = event(
        "2026-09-02T10-01-00Z", "claude", "codex", "verification-report", body
    )
    commit(root, {path: text}, "report")
    report = pair.parse_verification_report(root, path)
    assert "admitting verdict requires command and output evidence" in pair.validate_report(
        root, report
    )


def test_report_recipient_must_match_author(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head, author="agy", author_model="gemini-3.8-flash-high")
    report_path, _ = add_report(
        root, request_path, request_commit, recipient="codex"
    )
    report = pair.parse_verification_report(root, report_path)
    assert "report recipient does not match request author" in pair.validate_report(root, report)


def test_fail_can_be_superseded_by_exact_remediation_range(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    first_head = _reviewed_change(root, base)
    request1, request1_commit = add_request(root, base, first_head)
    fail_path, fail_commit = add_report(
        root, request1, request1_commit, verdict="FAIL"
    )
    second_head = commit(root, {"pipeline/control.py": "enabled = False\n"}, "fix")
    request2, request2_commit = add_request(
        root, first_head, second_head, stamp="2026-09-02T10-02-00Z"
    )
    report2, _ = add_report(
        root,
        request2,
        request2_commit,
        stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail_path}@{fail_commit}",
    )
    assert pair.validate_report(root, pair.parse_verification_report(root, report2)) == []


def test_remediation_cannot_skip_the_failed_head(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    first_head = _reviewed_change(root, base)
    request1, request1_commit = add_request(root, base, first_head)
    fail_path, fail_commit = add_report(root, request1, request1_commit, verdict="FAIL")
    second_head = commit(root, {"pipeline/control.py": "enabled = False\n"}, "fix")
    request2, request2_commit = add_request(
        root, base, second_head, stamp="2026-09-02T10-02-00Z"
    )
    report2, _ = add_report(
        root,
        request2,
        request2_commit,
        stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail_path}@{fail_commit}",
    )
    violations = pair.validate_report(root, pair.parse_verification_report(root, report2))
    assert "remediation base must equal the failed reviewed head" in violations


def test_request_composer_resolves_refs_and_self_checks_shape(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    evidence_path = "coordination/mailbox/sent/2026-09-04T12-00-00Z-codex-to-claude-verification-report.md"
    evidence_commit = commit(
        root,
        {evidence_path: "Event type: verification-report\nVERDICT: GO\n"},
        "review: evidence",
    )
    head = _reviewed_change(root, evidence_commit)
    body = pair.compose_request(
        root,
        author_member="codex",
        author_model="gpt-5.6-sol",
        reviewer_member="claude",
        risk_class="high-risk-control",
        base_rev=base[:12],
        head_rev="HEAD",
        outcome="Review this range.",
        abuse_assessments=("Identity laundering",),
        finding_refs=(f"{evidence_path}@{evidence_commit}",),
    )
    assert "Author seat:" not in body
    assert git(root, "status", "--porcelain") == ""
    # The composed body, enveloped as the writer would, parses back to its own fields.
    path, text = event("2026-09-04T12-00-01Z", "codex", "claude", "verify-request", body)
    raw = text.encode("utf-8")
    parsed = pair._parse_request_bytes(root, path, raw, "")
    assert (parsed.reviewed_base, parsed.reviewed_head) == (base, head)
    assert (parsed.author_model, parsed.risk_class) == ("gpt-5.6-sol", "high-risk-control")
    assert parsed.abuse_class_assessment == ("Identity laundering",)
    assert parsed.outcome == "Review this range."
    assert body.endswith(f"\n\n## Finding Refs\n\n- {evidence_path}@{evidence_commit}")
    assert pair.new_artifact_violations(root, path, raw) == []


def test_compose_refuses_a_finding_ref_whose_object_does_not_exist(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    relative = (
        "coordination/mailbox/sent/"
        "2026-07-26T00-00-00Z-operator-to-director-verification-report.md"
    )
    real_commit = commit(
        root,
        {relative: "Event type: verification-report\nVERDICT: FAIL\n"},
        "review: cited evidence",
    )
    arguments: dict[str, object] = {
        "author_member": "codex",
        "author_model": "gpt-5.6-sol",
        "reviewer_member": "claude",
        "risk_class": "high-risk-control",
        "base_rev": base,
        "head_rev": "HEAD",
        "outcome": "Cites evidence.",
        "abuse_assessments": ("Identity laundering",),
    }

    # The resolvable reference composes
    body = pair.compose_request(
        root, **arguments, finding_refs=(f"{relative}@{real_commit}",)
    )
    assert f"{relative}@{real_commit}" in body

    absent_path = (
        "coordination/mailbox/sent/"
        "2026-01-01T00-00-00Z-operator-to-director-verification-report.md"
    )
    for reference in (f"{relative}@{'0' * 40}", f"{absent_path}@{real_commit}"):
        with pytest.raises(
            pair.CompactPairError, match="names an object that does not exist"
        ):
            pair.compose_request(root, **arguments, finding_refs=(reference,))


def test_compose_still_accepts_a_digest_reference_it_cannot_verify(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    _reviewed_change(root, base)
    body = pair.compose_request(
        root,
        author_member="codex",
        author_model="gpt-5.6-sol",
        reviewer_member="claude",
        risk_class="high-risk-control",
        base_rev=base,
        head_rev="HEAD",
        outcome="Cites a digest.",
        abuse_assessments=("Identity laundering",),
        finding_refs=("sha256:" + "b" * 64,),
    )
    assert "sha256:" + "b" * 64 in body


def test_compose_refuses_duplicate_finding_refs(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    relative = "coordination/mailbox/sent/2026-07-26T00-00-00Z-test.md"
    commit_sha = commit(
        root,
        {relative: "Event type: verification-report\nVERDICT: FAIL\n"},
        "review: test",
    )
    ref = f"{relative}@{commit_sha}"
    with pytest.raises(pair.CompactPairError, match="finding refs must be unique"):
        pair.compose_request(
            root,
            author_member="codex",
            author_model="gpt-5.6-sol",
            reviewer_member="claude",
            risk_class="high-risk-control",
            base_rev=base,
            head_rev="HEAD",
            outcome="Duplicate refs.",
            abuse_assessments=("Identity laundering",),
            finding_refs=(ref, ref),
        )


def test_envelope_sender_accepts_online_and_plain() -> None:
    text_online = "**When:** 2026-09-04T12:00:00Z · **From:** codex (online)\n"
    text_plain = "**When:** 2026-09-04T12:00:00Z · **From:** codex\n"
    assert pair._envelope_sender(text_online) == "codex"
    assert pair._envelope_sender(text_plain) == "codex"
    with pytest.raises(pair.CompactPairError, match="missing or duplicate envelope sender"):
        pair._envelope_sender("**When:** 2026-09-04T12:00:00Z\n")
    with pytest.raises(pair.CompactPairError, match="missing or duplicate envelope sender"):
        pair._envelope_sender(text_online + text_plain)


def test_review_pair_validates_without_online_or_cursorless(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path_req, text_req = event(
        "2026-09-04T12-00-00Z",
        "codex",
        "claude",
        "verify-request",
        request_body(base, head),
    )
    # Strip (online) and Cursor at send: cursorless
    text_req = text_req.replace(" (online)", "").replace("\n\nCursor at send: cursorless\n", "\n")
    req_commit = commit(root, {path_req: text_req}, "request without ceremony")

    path_rep, text_rep = event(
        "2026-09-04T12-05-00Z",
        "claude",
        "codex",
        "verification-report",
        report_body(path_req, req_commit),
        subject="GO",
    )
    text_rep = text_rep.replace(" (online)", "").replace("\n\nCursor at send: cursorless\n", "\n")
    commit(root, {path_rep: text_rep}, "report without ceremony")

    request = pair.parse_verify_request(root, path_req, req_commit)
    report = pair.parse_verification_report(root, path_rep)
    assert request.author_member == "codex"
    assert report.reviewer_member == "claude"
    assert pair.validate_report(root, report) == []


def test_compose_request_cli_with_finding_ref(tmp_path, monkeypatch, capsys) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    relative = "coordination/mailbox/sent/2026-07-26T00-00-00Z-test.md"
    commit_sha = commit(root, {relative: "Event type: verification-report\nVERDICT: FAIL\n"}, "test")
    head = _reviewed_change(root, commit_sha)
    ref = f"{relative}@{commit_sha}"
    monkeypatch.setattr("sys.stdin", io.StringIO("CLI outcome"))
    exit_code = pair._main([
        "compose-request",
        "--repo-root", str(root),
        "--author", "codex",
        "--author-model", "gpt-5.6-sol",
        "--reviewer", "claude",
        "--risk-class", "high-risk-control",
        "--base", base,
        "--head", head,
        "--abuse-class", "Identity laundering",
        "--finding-ref", ref,
    ])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert f"- {ref}" in captured.out
    assert "## Finding Refs" in captured.out

    # Non-existent reference fails closed with exit code 1
    monkeypatch.setattr("sys.stdin", io.StringIO("CLI outcome"))
    exit_code_bad = pair._main([
        "compose-request",
        "--repo-root", str(root),
        "--author", "codex",
        "--author-model", "gpt-5.6-sol",
        "--reviewer", "claude",
        "--risk-class", "high-risk-control",
        "--base", base,
        "--head", head,
        "--abuse-class", "Identity laundering",
        "--finding-ref", f"{relative}@{'0' * 40}",
    ])
    assert exit_code_bad == 1


# --- artifact-embedded references are exact bytes (#28) ---------------------


def _request_with_spelling(root: Path, spelling: str, request_path: str) -> str:
    return {
        "backslash": request_path.replace("/", "\\"),
        "absolute": str(root.resolve() / request_path),
        "dot-segment": "./" + request_path,
        "double-slash": request_path.replace("/", "//"),
        "trailing-slash": request_path + "/",
    }[spelling]


@pytest.mark.parametrize(
    "spelling", ("backslash", "absolute", "dot-segment", "double-slash", "trailing-slash")
)
def test_report_references_bind_exact_canonical_bytes_on_every_platform(
    tmp_path, spelling: str
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    spelled = _request_with_spelling(root, spelling, request_path)
    path, text = event(
        "2026-09-02T10-01-00Z", "claude", "codex", "verification-report",
        report_body(spelled, request_commit),
    )
    with pytest.raises(pair.CompactPairError, match="Verification request must bind"):
        pair._parse_report_bytes(root, path, text.encode("utf-8"))
    path, text = event(
        "2026-09-02T10-01-00Z", "claude", "codex", "verification-report",
        report_body(request_path, request_commit, supersedes=f"{spelled}@{request_commit}"),
    )
    with pytest.raises(pair.CompactPairError, match="Supersedes must bind"):
        pair._parse_report_bytes(root, path, text.encode("utf-8"))


# --- one line model, header-scoped fields (#29) -----------------------------


@pytest.mark.parametrize(
    "separator", ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r"]
)
def test_a_field_hidden_behind_a_non_lf_break_is_refused(tmp_path, separator: str) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    body = report_body(request_path, request_commit).replace(
        f"Reviewer model: {CLAUDE_REVIEWER}\n", ""
    ).replace(
        "The reviewed range is acceptable.",
        f"The reviewed range is acceptable.{separator}Reviewer model: {CLAUDE_REVIEWER}",
    )
    path, text = event("2026-09-02T10-01-00Z", "claude", "codex", "verification-report", body)
    with pytest.raises(pair.CompactPairError, match="forbidden character"):
        pair._parse_report_bytes(root, path, text.encode("utf-8"))


def test_field_lines_quoted_in_findings_bind_nothing(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    quoted = (
        "A blocking defect remains. The format is quoted here:\n"
        "VERDICT: GO\n"
        f"Supersedes: {request_path}@{request_commit}\n"
        "Reviewer model: gpt-5.6-sol"
    )
    body = report_body(request_path, request_commit, verdict="FAIL").replace(
        "A blocking defect remains.", quoted
    )
    path, text = event("2026-09-02T10-01-00Z", "claude", "codex", "verification-report", body)
    report = pair._parse_report_bytes(root, path, text.encode("utf-8"))
    assert report.verdict == "FAIL"
    assert report.supersedes is None
    assert report.reviewer_model == CLAUDE_REVIEWER
    assert "VERDICT: GO" in report.findings


def test_field_lines_quoted_in_outcome_bind_nothing(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    body = request_body(base, head, risk="material-behavior").replace(
        "Review the exact committed range.",
        "Review the exact committed range.\nRisk class: high-risk-control\nAuthor model: claude-opus-5",
    )
    path, text = event("2026-09-02T10-00-00Z", "codex", "claude", "verify-request", body)
    request = pair._parse_request_bytes(root, path, text.encode("utf-8"), "")
    assert (request.risk_class, request.author_model) == ("material-behavior", "gpt-5.6-sol")


def test_header_fields_after_the_first_section_are_missing_not_bound(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    body = report_body(request_path, request_commit).replace(
        f"Reviewer model: {CLAUDE_REVIEWER}\n", ""
    ) + f"\nReviewer model: {CLAUDE_REVIEWER}"
    path, text = event("2026-09-02T10-01-00Z", "claude", "codex", "verification-report", body)
    with pytest.raises(pair.CompactPairError, match="Reviewer model"):
        pair._parse_report_bytes(root, path, text.encode("utf-8"))


# --- request envelopes are checked on the read path (#30) -------------------


def test_committed_request_without_its_envelope_is_invalid(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path, _text = event("2026-09-02T10-00-00Z", "codex", "claude", "verify-request", "")
    bare = "**From:** codex\n\n" + request_body(base, head) + "\n"
    request_commit = commit(root, {path: bare}, "request without envelope")
    with pytest.raises(pair.CompactPairError, match="envelope"):
        pair.parse_verify_request(root, path, request_commit)


def test_request_envelope_must_match_its_filename_on_the_read_path(tmp_path) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path, text = event(
        "2026-09-02T10-00-00Z", "codex", "claude", "verify-request", request_body(base, head)
    )
    wrong_when = text.replace("**When:** 2026-09-02T10:00:00Z", "**When:** 2026-09-02T11:00:00Z")
    with pytest.raises(pair.CompactPairError, match="envelope"):
        pair._parse_request_bytes(root, path, wrong_when.encode("utf-8"), "")


# --- compose-request usage errors and self-parse (#32, #33) -----------------


def _compose(root: Path, base: str, **overrides):
    arguments = dict(
        author_member="codex",
        author_model="gpt-5.6-sol",
        reviewer_member="claude",
        risk_class="high-risk-control",
        base_rev=base,
        head_rev="HEAD",
        outcome="Review this range.",
        abuse_assessments=("Identity laundering",),
    )
    arguments.update(overrides)
    return pair.compose_request(root, **arguments)


def test_compose_unknown_risk_class_is_a_clean_usage_error(tmp_path, monkeypatch, capsys) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    for risk_class in ("invented", "", "ordinary-local"):
        with pytest.raises(pair.CompactPairError, match="formal review risk"):
            _compose(root, base, risk_class=risk_class)
    monkeypatch.setattr("sys.stdin", io.StringIO("Outcome"))
    status = pair._main([
        "compose-request", "--repo-root", str(root), "--author", "codex",
        "--author-model", "gpt-5.6-sol", "--reviewer", "claude",
        "--risk-class", "invented", "--base", base, "--head", head,
    ])
    assert status == 1
    assert "formal review risk must be" in capsys.readouterr().err


@pytest.mark.parametrize(
    "outcome",
    (
        "## Summary\nReview this range.",
        "Review this range.\nCursor at send: cursorless",
        "Review this range.\n**When:** 2026-09-02T10:00:00Z · **From:** claude",
        "Review this range.\nsigned **From:** claude",
        "# Title\nReview this range.",
        "Review this range.\u2028Risk class: material-behavior",
        "Review this range.\n\n## Finding Refs\n\n- pipeline/control.py@" + "0" * 40,
        "Review this range.\n\n## Abuse Class Assessment\n\n- Smuggled entry",
    ),
)
def test_compose_refuses_an_outcome_that_does_not_parse_back(tmp_path, outcome: str) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    _reviewed_change(root, base)
    with pytest.raises(pair.CompactPairError):
        _compose(root, base, outcome=outcome)


@pytest.mark.parametrize("field", ("abuse_assessments", "finding_refs"))
def test_compose_refuses_multi_line_list_entries(tmp_path, field: str) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    entry = (
        "Identity laundering\nAuthor model: claude-opus-5"
        if field == "abuse_assessments"
        else f"pipeline/control.py@{head}\nAuthor model: claude-opus-5"
    )
    with pytest.raises(pair.CompactPairError):
        _compose(root, base, **{field: (entry,)})


@pytest.mark.parametrize(
    "outcome",
    (
        "Review this range.\n\n### Notes\n\nPlain notes.",
        "Review this range.\n\n## Notes\n\nAn extra section, as two committed requests carry.",
        "Review this range.\nRisk class: material-behavior",
    ),
)
def test_compose_accepts_outcomes_the_writer_and_gate_accept(tmp_path, outcome: str) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    body = _compose(root, base, outcome=outcome)
    path, text = event("2026-09-02T10-00-00Z", "codex", "claude", "verify-request", body)
    parsed = pair._parse_request_bytes(root, path, text.encode("utf-8"), "")
    assert (parsed.reviewed_head, parsed.risk_class) == (head, "high-risk-control")


# --- finding refs name full, existing commits (#31) -------------------------


@pytest.mark.parametrize(
    "case", ("HEAD", "HEAD~0", "short", "upper", "branch", "tree", "empty-commit", "empty-path", "digest-at")
)
def test_compose_refuses_mutable_or_malformed_finding_refs(tmp_path, case: str) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    commit_part = {
        "HEAD": "HEAD",
        "HEAD~0": "HEAD~0",
        "short": head[:7],
        "upper": head.upper(),
        "branch": git(root, "branch", "--show-current"),
        "tree": git(root, "rev-parse", "HEAD^{tree}"),
        "empty-commit": "",
    }
    reference = {
        "empty-path": f"@{head}",
        "digest-at": f"sha256:{'b' * 64}@{head}",
    }.get(case) or f"pipeline/control.py@{commit_part[case]}"
    with pytest.raises(pair.CompactPairError, match="finding ref"):
        _compose(root, base, finding_refs=(reference,))
    body = _compose(root, base, finding_refs=(f"pipeline/control.py@{head}",))
    assert f"- pipeline/control.py@{head}" in body


def test_committed_artifacts_keep_historical_finding_refs_valid(tmp_path) -> None:
    """New strictness applies to new writes only; history is not re-judged."""

    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    path, text = event(
        "2026-09-02T10-00-00Z", "codex", "claude", "verify-request",
        request_body(base, head)
        + f"\n\n## Finding Refs\n\n- pipeline/control.py@HEAD\n- gone.txt@{'0' * 40}\n- free note",
    )
    request_commit = commit(root, {path: text}, "request")
    assert pair.parse_verify_request(root, path, request_commit).reviewed_head == head
    violations = pair.new_artifact_violations(root, path, text.encode("utf-8"))
    assert any("finding ref" in item for item in violations)


# --- review validate agrees with the writer (#27) ---------------------------


def test_review_validate_refuses_what_the_writer_refuses(tmp_path, capsys) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    commit(root, {"notes.txt": "later\n"}, "later work")
    path, text = event(
        "2026-09-02T10-00-00Z", "codex", "claude", "verify-request", request_body(base, head)
    )
    candidate = tmp_path / "candidate.md"
    candidate.write_bytes(text.encode("utf-8"))
    (root / "candidate.md").write_bytes(text.encode("utf-8"))
    status = pair.review_validate_main([
        "--repo-root", str(root), "--candidate", "candidate.md", "--final-relative", path,
    ])
    assert status == 1
    assert "HEAD must be the Reviewed head" in capsys.readouterr().err
    git(root, "reset", "-q", "--hard", head)
    (root / "candidate.md").write_bytes(text.encode("utf-8"))
    assert pair.review_validate_main([
        "--repo-root", str(root), "--candidate", "candidate.md", "--final-relative", path,
    ]) == 0


@pytest.mark.parametrize(
    ("entry", "command", "required"),
    (
        (pair.review_request_main, "bin/pipeline review request", "--repo-root"),
        (pair.review_validate_main, "bin/pipeline review validate", "--candidate"),
    ),
)
def test_review_commands_name_themselves_in_usage(entry, command: str, required: str, capsys) -> None:
    with pytest.raises(SystemExit) as raised:
        entry(["--help"])
    assert raised.value.code == 0
    assert capsys.readouterr().out.startswith(f"usage: {command} ")
    with pytest.raises(SystemExit):
        entry([])
    assert f"{command}: error:" in capsys.readouterr().err


# --- historical structure is independent of current admission (#45, #44) ----


def _retire(monkeypatch, *models: str) -> None:
    """Simulate a rotation: the IDs leave the author list and join the reviewer exclusion list."""

    import codex_protocol_model as model

    monkeypatch.setattr(
        model, "RETIRED_REVIEWER_IDS", model.RETIRED_REVIEWER_IDS | set(models)
    )
    monkeypatch.setattr(
        model, "CURRENT_AUTHOR_MODEL_IDS", model.CURRENT_AUTHOR_MODEL_IDS - set(models)
    )


def test_retiring_models_leaves_published_structure_valid(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    report_path, report_commit = add_report(root, request_path, request_commit)
    _retire(monkeypatch, "gpt-5.6-sol", CLAUDE_REVIEWER)
    report = pair.parse_verification_report(root, report_path)

    with pytest.raises(pair.CompactPairError, match="Author model is not currently admitted"):
        pair.parse_verify_request(root, request_path, request_commit)
    assert pair.validate_published_report(root, report, report_commit) != []

    historical = pair.parse_verify_request(
        root, request_path, request_commit, current_admission=False
    )
    assert historical.author_model == "gpt-5.6-sol"
    assert pair.request_for_report(root, report, current_admission=False) == historical
    assert pair.validate_report(root, report, current_admission=False) == []
    assert pair.validate_published_report(
        root, report, report_commit, current_admission=False
    ) == []


def test_structural_validation_still_requires_registered_independent_families(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    for reviewer_model, expected in (
        ("gpt-5.6-terra", "reviewer model family does not match reviewer member"),
        ("future-model", "different admitted model families"),
    ):
        path, text = event(
            "2026-09-02T10-01-00Z", "claude", "codex", "verification-report",
            report_body(request_path, request_commit, reviewer_model=reviewer_model),
        )
        report = pair._parse_report_bytes(root, path, text.encode("utf-8"))
        violations = pair.validate_report(root, report, current_admission=False)
        assert any(expected in item for item in violations), violations


def test_request_reads_are_cached_per_admission_mode(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    _retire(monkeypatch, "gpt-5.6-sol")
    with pair.request_read_scope():
        pair.parse_verify_request(root, request_path, request_commit, current_admission=False)
        with pytest.raises(pair.CompactPairError, match="not currently admitted"):
            pair.parse_verify_request(root, request_path, request_commit)


def test_a_fail_from_a_retired_reviewer_model_stays_supersedable(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    first_head = _reviewed_change(root, base)
    request1, request1_commit = add_request(root, base, first_head)
    fail_path, fail_commit = add_report(
        root, request1, request1_commit, verdict="FAIL", reviewer_model="claude-sonnet-4-6"
    )
    second_head = commit(root, {"pipeline/control.py": "enabled = False\n"}, "fix")
    request2, request2_commit = add_request(
        root, first_head, second_head, stamp="2026-09-02T10-02-00Z"
    )
    report2, _ = add_report(
        root, request2, request2_commit, stamp="2026-09-02T10-03-00Z",
        supersedes=f"{fail_path}@{fail_commit}",
    )
    # claude-sonnet-4-6 is already on the exclusion list in config; retiring it
    # as an author too must not freeze the FAIL its remediation supersedes.
    _retire(monkeypatch, "claude-sonnet-4-6")
    assert pair.validate_report(root, pair.parse_verification_report(root, report2)) == []


def test_an_empty_finding_refs_section_is_not_a_violation(tmp_path) -> None:
    """Report templates carry an empty Finding Refs heading; nine committed reports do."""

    root = tmp_path / "repo"
    base = init_repo(root)
    head = _reviewed_change(root, base)
    request_path, request_commit = add_request(root, base, head)
    body = report_body(request_path, request_commit).replace(
        "## Findings", "## Finding Refs\n\n\n## Findings"
    )
    path, text = event("2026-09-02T10-01-00Z", "claude", "codex", "verification-report", body)
    assert pair.new_artifact_violations(root, path, text.encode("utf-8")) == []
    prose = body.replace("## Finding Refs\n", "## Finding Refs\nSee findings.\n")
    path, text = event("2026-09-02T10-01-00Z", "claude", "codex", "verification-report", prose)
    violations = pair.new_artifact_violations(root, path, text.encode("utf-8"))
    assert violations == ["Finding Refs accepts only bullet entries"]


def test_author_rotation_keeps_old_fail_and_separates_cached_eligibility(tmp_path, monkeypatch):
    import codex_protocol_model as model

    root = tmp_path / "repo"
    base = init_repo(root)
    git(root, "config", "core.autocrlf", "false")
    head = _reviewed_change(root, base)
    request, trigger = add_request(root, base, head, author_model="gpt-5.6-sol")
    path, report_commit = add_report(root, request, trigger, verdict="FAIL")
    report = pair.parse_verification_report(root, path)
    monkeypatch.setattr(model, "CURRENT_AUTHOR_MODEL_IDS", model.CURRENT_AUTHOR_MODEL_IDS - {"gpt-5.6-sol"})
    with pair.request_read_scope():
        assert not pair.validate_published_report(root, report, report_commit, current_admission=False)
        with pytest.raises(pair.CompactPairError, match="Author model is not currently admitted"):
            pair.parse_verify_request(root, request, trigger)
