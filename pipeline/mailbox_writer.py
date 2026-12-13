#!/usr/bin/env python3
"""Atomic writer for the two durable formal-review artifact kinds."""

from __future__ import annotations

import argparse
import contextlib
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Iterator

import compact_pair_loop
import git_runner
import protocol_mailbox
import safe_io


ROOT = Path(__file__).resolve().parent.parent
# Compatibility name: the envelope grammar lives in protocol_mailbox.
FORMAL_REVIEW_KINDS = protocol_mailbox.FORMAL_REVIEW_KINDS
_LOCK_NAME = "pipeline-mailbox-writer.lock"


class MailboxWriterError(RuntimeError):
    pass


def _git(root: Path, *arguments: str, input_bytes: bytes | None = None) -> bytes:
    """Run one hermetic Git command with literal pathspecs; failures raise."""

    try:
        result = git_runner.run_git(
            root,
            ("--literal-pathspecs", *arguments),
            mode="authority",
            input_data=input_bytes,
        )
    except subprocess.TimeoutExpired as exc:
        raise MailboxWriterError(f"git {arguments[0]} timed out") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise MailboxWriterError(detail or f"git {arguments[0]} failed")
    return result.stdout


@contextlib.contextmanager
def writer_fence(repo_root: Path | str) -> Iterator[None]:
    """Serialize writers on one lock file in the Git common directory.

    Linked worktrees share the common directory, so they share the lock.
    The lock is safe_io's, so this module needs no POSIX-only import and
    read-only admission can import it on Windows too.
    """

    root = Path(repo_root).resolve(strict=True)
    common = Path(
        _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        .decode("utf-8", "strict")
        .strip()
    ).resolve(strict=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(safe_io.exclusive_lock(common / _LOCK_NAME))
        except safe_io.SafeIOError as exc:
            raise MailboxWriterError(f"writer lock refused: {exc}") from exc
        yield


def new_write_envelope_problem(kind: str, sender: str, recipient: str) -> str | None:
    """Compatibility name for protocol_mailbox.new_write_envelope_problem."""

    return protocol_mailbox.new_write_envelope_problem(kind, sender, recipient)


def validate_event_envelope_bytes(
    root: Path,
    raw: bytes,
    relative: str,
    *,
    kinds: Collection[str] | None = None,
) -> re.Match[str]:
    """Compatibility wrapper: the grammar is protocol_mailbox's.

    Without ``kinds`` the registry is read from ``root``'s checkout.
    """

    allowed = kinds if kinds is not None else protocol_mailbox.load_known_kinds(root)
    try:
        return protocol_mailbox.validate_event_envelope_bytes(raw, relative, kinds=allowed)
    except protocol_mailbox.EnvelopeError as exc:
        raise MailboxWriterError(str(exc)) from exc


def validate_event_candidate_bytes(root: Path, raw: bytes, relative: str) -> None:
    """Refuse an artifact that a new write may not publish.

    The rules are ``compact_pair_loop.new_artifact_violations``, the same
    judgement ``bin/pipeline review validate`` gives, so the two cannot
    disagree about a candidate.
    """

    try:
        violations = compact_pair_loop.new_artifact_violations(root, relative, raw)
    except (compact_pair_loop.CompactPairError, subprocess.TimeoutExpired) as exc:
        raise MailboxWriterError(str(exc)) from exc
    if violations:
        raise MailboxWriterError("; ".join(violations))


def _event_bytes(
    stamp: str, sender: str, recipient: str, subject: str, body: str
) -> bytes:
    return protocol_mailbox.event_bytes(stamp, sender, recipient, subject, body)


def publish(
    root: Path,
    *,
    sender: str,
    recipient: str,
    kind: str,
    subject: str,
    body: str,
) -> str:
    root = root.resolve(strict=True)
    if not subject.strip() or subject != subject.strip() or any(ord(char) < 0x20 for char in subject):
        raise MailboxWriterError("subject must be one nonempty line")
    problem = new_write_envelope_problem(kind, sender, recipient)
    if problem:
        raise MailboxWriterError(problem)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    relative = f"coordination/mailbox/sent/{stamp}-{sender}-to-{recipient}-{kind}.md"
    raw = _event_bytes(stamp, sender, recipient, subject, body)
    validate_event_candidate_bytes(root, raw, relative)
    destination = root / relative
    with writer_fence(root):
        if _git(root, "ls-files", "--stage", "--", relative):
            raise MailboxWriterError("artifact path already exists in the index")
        # Binary and exclusive: the file on disk is exactly the blob staged
        # below, on Windows as well, and an existing path is never replaced.
        try:
            # The reader refuses a path whose directories traverse a link; the
            # writer must refuse the same path before it creates anything there.
            safe_io.reject_linked_parents(root, relative)
            safe_io.create_exclusive(destination, raw)
        except FileExistsError as exc:
            raise MailboxWriterError("timestamp collision; retry in one second") from exc
        except safe_io.SafeIOError as exc:
            raise MailboxWriterError(str(exc)) from exc
        try:
            blob = _git(root, "hash-object", "-w", "--stdin", input_bytes=raw).decode().strip()
            if re.fullmatch(r"[0-9a-f]{40,64}", blob) is None:
                raise MailboxWriterError("Git returned an invalid blob ID")
            _git(root, "update-index", "--add", "--cacheinfo", "100644", blob, relative)
        except MailboxWriterError:
            with contextlib.suppress(FileNotFoundError):
                destination.unlink()
            raise
    return relative


def send_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bin/pipeline mail send",
        description="Publish one exact-range review request or report; body on stdin.",
    )
    parser.add_argument("sender")
    parser.add_argument("recipient")
    parser.add_argument("kind", choices=sorted(FORMAL_REVIEW_KINDS))
    parser.add_argument("subject", nargs="+")
    arguments = parser.parse_args(argv)
    try:
        relative = publish(
            ROOT,
            sender=arguments.sender,
            recipient=arguments.recipient,
            kind=arguments.kind,
            subject=" ".join(arguments.subject),
            body=sys.stdin.read().lstrip("\ufeff"),  # byte order marks: see cli._prefer_utf8
        )
    except (MailboxWriterError, OSError, UnicodeError) as exc:
        print(f"mail send failed: {exc}", file=sys.stderr)
        return 4
    # A plain `git commit` re-reads the worktree through clean filters; the
    # review commands commit and then verify the committed blob instead.
    print(
        f"created {relative} (staged; for formal review prefer bin/pipeline "
        "review publish or review accept, which verify the committed bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(send_main())
