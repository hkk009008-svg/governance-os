from __future__ import annotations

import ast
import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import mailbox_writer
from formal_review_support import (
    AGY_REVIEWER, CLAUDE_REVIEWER, CODEX_REVIEWER, commit, event, git, init_repo,
    report_body, request_body,
)


class _FixedDateTime:
    day = "2026-09-02"

    @classmethod
    def now(cls, _timezone):
        from datetime import datetime

        return datetime.fromisoformat(f"{cls.day}T10:00:00+00:00")


def _blob(root: Path, revision: str) -> bytes:
    """Object bytes read with the ambient Git, independent of the writer."""

    return subprocess.run(
        ["git", "-C", str(root), "cat-file", "blob", revision],
        capture_output=True,
        check=True,
    ).stdout


def _sent(root: Path) -> list[str]:
    return sorted(
        path.name
        for path in (root / "coordination/mailbox/sent").iterdir()
        if path.name != ".gitkeep"
    )


def test_writer_publishes_and_stages_exact_request(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    path = mailbox_writer.publish(
        root,
        sender="codex",
        recipient="claude",
        kind="verify-request",
        subject="review control",
        body=request_body(base, head),
    )
    assert git(root, "diff", "--cached", "--name-only") == path
    assert (root / path).read_bytes() == mailbox_writer._git(root, "show", f":{path}")
    if os.name != "nt":  # Windows access is governed by inherited ACLs, not mode bits.
        assert os.stat(root / path).st_mode & 0o777 == 0o600


@pytest.mark.parametrize("autocrlf", ("false", "true"))
def test_published_bytes_are_the_staged_and_committed_bytes(
    tmp_path, monkeypatch, autocrlf: str
) -> None:
    """The worktree file, the staged blob and the committed blob are one byte string.

    A text-mode descriptor on Windows used to write CRLF to disk while the
    LF bytes were staged; ``git commit --only`` then re-read the disk file.
    """

    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    git(root, "config", "core.autocrlf", autocrlf)
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    body = request_body(base, head)
    path = mailbox_writer.publish(
        root,
        sender="codex",
        recipient="claude",
        kind="verify-request",
        subject="review control",
        body=body,
    )
    expected = mailbox_writer.protocol_mailbox.event_bytes(
        "2026-09-02T10-00-00Z", "codex", "claude", "review control", body
    )
    assert b"\r" not in expected
    assert (root / path).read_bytes() == expected
    assert _blob(root, f":{path}") == expected
    assert git(root, "status", "--porcelain", "--", path) == f"A  {path}"
    git(root, "commit", "-q", "--only", "-m", "request", "--", path)
    assert _blob(root, f"HEAD:{path}") == expected
    assert git(root, "status", "--porcelain") == ""


def test_writer_never_overwrites_existing_path(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    arguments = dict(
        sender="codex",
        recipient="claude",
        kind="verify-request",
        subject="review",
        body=request_body(base, head),
    )
    path = mailbox_writer.publish(root, **arguments)
    original = (root / path).read_bytes()
    with pytest.raises(mailbox_writer.MailboxWriterError, match="already exists"):
        mailbox_writer.publish(root, **arguments)
    assert (root / path).read_bytes() == original


def test_two_writers_serialize_on_one_lock_in_the_git_common_dir(tmp_path) -> None:
    """A second writer process, even in a linked worktree, waits for the first."""

    root = tmp_path / "repo"
    init_repo(root)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", "--detach", str(linked))
    child_code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import mailbox_writer\n"
        "print('ready', flush=True)\n"
        "sys.stdin.readline()\n"
        "with mailbox_writer.writer_fence(sys.argv[2]):\n"
        "    print('entered', flush=True)\n"
    )
    pipeline = Path(mailbox_writer.__file__).resolve().parent
    lines: queue.Queue[str] = queue.Queue()
    with subprocess.Popen(
        [sys.executable, "-c", child_code, str(pipeline), str(linked)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        reader = threading.Thread(
            target=lambda: [lines.put(line.strip()) for line in child.stdout], daemon=True
        )
        reader.start()
        try:
            assert lines.get(timeout=60) == "ready"
            with mailbox_writer.writer_fence(root):
                child.stdin.write("go\n")
                child.stdin.flush()
                with pytest.raises(queue.Empty):
                    lines.get(timeout=1.5)  # blocked while this process holds the lock
            assert lines.get(timeout=60) == "entered"
            assert child.wait(timeout=60) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            reader.join(timeout=60)


def test_writer_git_keeps_literal_pathspecs_and_ignores_ambient_retargeting(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    assert mailbox_writer._git(root, "ls-files", "--", "*.md") == b""
    assert b"README.md" in mailbox_writer._git(root, "ls-files", "--", "README.md")
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "foreign-index"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "foreign-dir"))
    assert b"README.md" in mailbox_writer._git(root, "ls-files", "--", "README.md")


def test_writer_git_failures_and_timeouts_are_writer_errors(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    with pytest.raises(mailbox_writer.MailboxWriterError):
        mailbox_writer._git(root, "rev-parse", "--verify", "no-such-ref^{commit}")

    def hang(*_arguments, **_keywords):
        raise subprocess.TimeoutExpired(cmd="git", timeout=120)

    monkeypatch.setattr(mailbox_writer.git_runner, "run_git", hang)
    with pytest.raises(mailbox_writer.MailboxWriterError, match="timed out"):
        mailbox_writer._git(root, "status")


def test_writer_has_no_posix_only_calls() -> None:
    """Linux CI cannot run the Windows branch, so pin the portability seam in source."""

    source = Path(mailbox_writer.__file__).read_text(encoding="utf-8")
    imported = {
        alias.name
        for node in ast.parse(source).body
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "fcntl" not in imported and "msvcrt" not in imported
    for posix_only in ("os.fchmod", "/usr/bin/git", "/dev/null", "fcntl."):
        assert posix_only not in source, posix_only
    assert not hasattr(mailbox_writer, "sanitized_git_environment")


@pytest.mark.parametrize("kind", ["findings", "decision", "status"])
def test_writer_accepts_only_formal_artifacts(kind: str) -> None:
    assert mailbox_writer.new_write_envelope_problem(kind, "codex", "claude")


def test_agy_cannot_publish_a_self_review() -> None:
    problem = mailbox_writer.new_write_envelope_problem(
        "verification-report", "agy", "agy"
    )
    assert "self-addressed" in problem


def test_envelope_validation_binds_filename_sender(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    path, text = event(
        "2026-09-02T10-00-00Z", "codex", "claude", "verify-request", "body"
    )
    with pytest.raises(mailbox_writer.MailboxWriterError, match="envelope"):
        mailbox_writer.validate_event_envelope_bytes(
            root, text.replace("From:** codex", "From:** agy").encode(), path
        )


def test_envelope_validation_reads_the_kind_registry_unless_given(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    path, text = event(
        "2026-09-02T10-00-00Z", "codex", "claude", "verify-request", "body"
    )
    match = mailbox_writer.validate_event_envelope_bytes(root, text.encode(), path)
    assert match.group("kind") == "verify-request"
    with pytest.raises(mailbox_writer.MailboxWriterError, match="not registered"):
        mailbox_writer.validate_event_envelope_bytes(
            root, text.encode(), path, kinds=frozenset({"verification-report"})
        )
    (root / "coordination/mailbox/kinds.txt").write_bytes(b"verification-report\n")
    with pytest.raises(mailbox_writer.MailboxWriterError, match="not registered"):
        mailbox_writer.validate_event_envelope_bytes(root, text.encode(), path)


@pytest.mark.parametrize("author,author_model,reviewer,reviewer_model", (
    ("codex", "gpt-5.6-sol", "claude", CLAUDE_REVIEWER),
    ("claude", "claude-sonnet-5", "codex", CODEX_REVIEWER),
    ("codex", "gpt-5.6-sol", "agy", AGY_REVIEWER),
    ("claude", "claude-sonnet-5", "agy", AGY_REVIEWER),
))
def test_report_publication_reproduces_request_binding(
    tmp_path, monkeypatch, author, author_model, reviewer, reviewer_model,
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_text = event(
        "2026-09-02T09-59-00Z",
        author,
        reviewer,
        "verify-request",
        request_body(base, head, author_model=author_model),
    )
    request_commit = commit(root, {request_path: request_text}, "request")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    report_path = mailbox_writer.publish(
        root,
        sender=reviewer,
        recipient=author,
        kind="verification-report",
        subject="GO",
        body=report_body(
            request_path, request_commit, reviewer_model=reviewer_model,
            date=_FixedDateTime.day,
        ),
    )
    assert report_path.endswith(f"{reviewer}-to-{author}-verification-report.md")


def test_writer_refuses_a_request_that_cannot_follow_its_reviewed_head(
    tmp_path, monkeypatch
) -> None:
    """Every consumer requires the request commit's only parent to be Reviewed head."""

    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    commit(root, {"notes.txt": "later\n"}, "later work")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    with pytest.raises(mailbox_writer.MailboxWriterError, match="HEAD must be the Reviewed head"):
        mailbox_writer.publish(
            root,
            sender="codex",
            recipient="claude",
            kind="verify-request",
            subject="misplaced",
            body=request_body(base, head),
        )
    assert _sent(root) == []
    assert git(root, "status", "--porcelain") == ""


def test_writer_refuses_a_report_that_cannot_follow_its_request(tmp_path, monkeypatch) -> None:
    """Every consumer requires the report commit's only parent to be the request commit."""

    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_text = event(
        "2026-09-02T09-59-00Z", "codex", "claude", "verify-request", request_body(base, head)
    )
    request_commit = commit(root, {request_path: request_text}, "request")
    commit(root, {"notes.txt": "later\n"}, "later work")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    with pytest.raises(mailbox_writer.MailboxWriterError, match="HEAD must be the request commit"):
        mailbox_writer.publish(
            root,
            sender="claude",
            recipient="codex",
            kind="verification-report",
            subject="GO",
            body=report_body(request_path, request_commit),
        )
    assert _sent(root) == [Path(request_path).name]


def _finding_ref_cases(root: Path, full: str) -> dict[str, str]:
    tree = git(root, "rev-parse", f"{full}^{{tree}}")
    return {
        "HEAD": "HEAD",
        "HEAD~0": "HEAD~0",
        "short": full[:12],
        "upper": full.upper(),
        "branch": git(root, "branch", "--show-current"),
        "tree": tree,
        "fabricated": "0" * 40,
    }


@pytest.mark.parametrize(
    "case", ("HEAD", "HEAD~0", "short", "upper", "branch", "tree", "fabricated", "empty", "nopath")
)
def test_writer_requires_finding_refs_to_name_existing_full_commits(
    tmp_path, monkeypatch, case: str
) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    revisions = _finding_ref_cases(root, head)
    reference = {
        "empty": "pipeline/control.py@",
        "nopath": f"@{head}",
    }.get(case) or f"pipeline/control.py@{revisions[case]}"
    body = request_body(base, head) + f"\n\n## Finding Refs\n\n- {reference}"
    with pytest.raises(mailbox_writer.MailboxWriterError, match="finding ref"):
        mailbox_writer.publish(
            root, sender="codex", recipient="claude", kind="verify-request",
            subject="refs", body=body,
        )
    assert _sent(root) == []
    accepted = request_body(base, head) + (
        f"\n\n## Finding Refs\n\n- pipeline/control.py@{head}\n- sha256:{'b' * 64}"
    )
    mailbox_writer.publish(
        root, sender="codex", recipient="claude", kind="verify-request",
        subject="refs", body=accepted,
    )


def test_writer_checks_finding_refs_in_reports_too(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    request_path, request_text = event(
        "2026-09-02T09-59-00Z", "codex", "claude", "verify-request", request_body(base, head)
    )
    request_commit = commit(root, {request_path: request_text}, "request")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    body = report_body(request_path, request_commit) + "\n\n## Finding Refs\n\n- pipeline/control.py@HEAD"
    with pytest.raises(mailbox_writer.MailboxWriterError, match="finding ref"):
        mailbox_writer.publish(
            root, sender="claude", recipient="codex", kind="verification-report",
            subject="GO", body=body,
        )
    assert _sent(root) == [Path(request_path).name]


def test_invalid_report_leaves_no_artifact(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    with pytest.raises(mailbox_writer.MailboxWriterError):
        mailbox_writer.publish(
            root,
            sender="claude",
            recipient="codex",
            kind="verification-report",
            subject="invalid",
            body="Event type: verification-report",
        )
    assert list((root / "coordination/mailbox/sent").glob("*verification-report.md")) == []


def test_git_stage_failure_removes_the_created_artifact(tmp_path, monkeypatch) -> None:
    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    original_git = mailbox_writer._git

    def fail_stage(repo, *arguments, **kwargs):
        if arguments and arguments[0] == "update-index":
            raise mailbox_writer.MailboxWriterError("injected stage failure")
        return original_git(repo, *arguments, **kwargs)

    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    monkeypatch.setattr(mailbox_writer, "_git", fail_stage)
    with pytest.raises(mailbox_writer.MailboxWriterError, match="injected"):
        mailbox_writer.publish(
            root,
            sender="codex",
            recipient="claude",
            kind="verify-request",
            subject="review control",
            body=request_body(base, head),
        )
    assert list((root / "coordination/mailbox/sent").glob("*verify-request.md")) == []


def _link_directory(link: Path, target: Path) -> None:
    """Make ``link`` a directory link to ``target``: a junction on Windows, a symlink elsewhere."""
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True
        )
        return
    link.symlink_to(target, target_is_directory=True)


def test_writer_refuses_a_linked_parent_and_leaves_file_and_index_unchanged(
    tmp_path, monkeypatch
) -> None:
    """The reader refuses a linked parent; the writer must refuse the same path first.

    Before the guard, ``publish`` created the artifact through the link and
    staged it; the reader then refused the path the writer had just made.
    """

    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    outside = tmp_path / "outside"
    outside.mkdir()
    sent = root / "coordination/mailbox/sent"
    shutil.rmtree(sent)
    _link_directory(sent, outside)
    index_before = git(root, "ls-files", "--stage")
    monkeypatch.setattr(mailbox_writer, "datetime", _FixedDateTime)
    with pytest.raises(mailbox_writer.MailboxWriterError, match="traverses"):
        mailbox_writer.publish(
            root,
            sender="codex",
            recipient="claude",
            kind="verify-request",
            subject="review control",
            body=request_body(base, head),
        )
    assert list(outside.iterdir()) == []  # nothing was written through the link
    assert git(root, "ls-files", "--stage") == index_before  # nothing was staged


def test_envelope_validation_accepts_plain_and_online(tmp_path) -> None:
    root = tmp_path / "repo"
    init_repo(root)
    path, text = event(
        "2026-09-02T10-00-00Z", "codex", "claude", "verify-request", "body"
    )
    # Baseline with (online) and Cursor at send: cursorless
    mailbox_writer.validate_event_envelope_bytes(root, text.encode(), path)

    # Without (online)
    text_no_online = text.replace(" (online)", "")
    mailbox_writer.validate_event_envelope_bytes(root, text_no_online.encode(), path)

    # Without Cursor at send: cursorless
    text_no_cursor = text_no_online.replace("\n\nCursor at send: cursorless\n", "\n")
    mailbox_writer.validate_event_envelope_bytes(root, text_no_cursor.encode(), path)

    # With duplicate cursor lines fails
    text_dup_cursor = text + "Cursor at send: cursorless\n"
    with pytest.raises(mailbox_writer.MailboxWriterError, match="duplicate cursor declaration"):
        mailbox_writer.validate_event_envelope_bytes(root, text_dup_cursor.encode(), path)

    # With non-cursorless cursor line fails
    text_bad_cursor = text_no_cursor + "\nCursor at send: invalid-cursor\n"
    with pytest.raises(mailbox_writer.MailboxWriterError, match="cursor must be cursorless"):
        mailbox_writer.validate_event_envelope_bytes(root, text_bad_cursor.encode(), path)
