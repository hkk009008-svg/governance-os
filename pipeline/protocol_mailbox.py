#!/usr/bin/env python3
"""Shared filename, route, line and envelope grammar for formal-review artifacts.

This module is a stdlib-only leaf. The parser (``compact_pair_loop``), the
fixed writer (``mailbox_writer``) and the admission gate all apply the same
grammar from here, so none of them has to import another to agree with it.
Problems raise :class:`EnvelopeError`; callers translate it into their own
error type.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
APP_MEMBERS = ("codex", "claude", "agy")
FORMAL_REVIEWERS = frozenset(APP_MEMBERS)
RECIPIENTS = (*APP_MEMBERS, "all")
FORMAL_REVIEW_KINDS = frozenset({"verify-request", "verification-report"})
SENT_DIRECTORY = "coordination/mailbox/sent"
MAX_EVENT_BYTES = 262_144
EVENT_STAMP_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z"
EVENT_NAME_PATTERN = (
    rf"(?P<stamp>{EVENT_STAMP_PATTERN})-"
    rf"(?P<sender>{'|'.join(APP_MEMBERS)})-to-"
    rf"(?P<recipient>{'|'.join(RECIPIENTS)})-"
    r"(?P<kind>[a-z0-9-]+)\.md"
)
EVENT_NAME_RE = re.compile(rf"^{EVENT_NAME_PATTERN}$")
# Every C0 control but tab, DEL, every C1 control (U+0085 NEL included), and
# the Unicode line and paragraph separators. ``str.splitlines`` breaks lines
# on several of these and Git does not, so they would let a parser and a
# reader of the same bytes see different lines.
_FORBIDDEN_CHARACTER = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f  ]")


class EnvelopeError(ValueError):
    """Artifact bytes or path do not follow the formal-review grammar."""


def load_known_kinds(root: Path | None = None) -> frozenset[str]:
    path = (root or ROOT) / "coordination/mailbox/kinds.txt"
    return frozenset(
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def formal_review_route_problem(kind: str, sender: str, recipient: str) -> str | None:
    if kind == "verify-request":
        if sender not in APP_MEMBERS:
            return "verify-request author must be codex, claude, or agy"
        if recipient not in FORMAL_REVIEWERS:
            return "verify-request reviewer must be codex, claude, or agy"
    elif kind == "verification-report":
        if sender not in FORMAL_REVIEWERS:
            return "verification-report publisher must be codex, claude, or agy"
        if recipient not in {*APP_MEMBERS, "all"}:
            return "verification-report recipient must be codex, claude, agy, or all"
    else:
        return f"{kind} is not a formal-review kind"
    return f"{kind} cannot be self-addressed" if sender == recipient else None


def new_write_envelope_problem(kind: str, sender: str, recipient: str) -> str | None:
    if kind not in FORMAL_REVIEW_KINDS:
        return "Git mailbox accepts only verify-request and verification-report"
    return formal_review_route_problem(kind, sender, recipient)


def event_when(stamp: str) -> str:
    """The envelope's ``**When:**`` value for a filename stamp."""

    return stamp[:11] + stamp[11:19].replace("-", ":") + "Z"


def event_bytes(stamp: str, sender: str, recipient: str, subject: str, body: str) -> bytes:
    """The exact bytes the fixed writer publishes for one event."""

    content = (
        f"# {sender.capitalize()} → {recipient.capitalize()}: {subject}\n\n"
        f"**When:** {event_when(stamp)} · **From:** {sender} (online)\n\n"
        f"{body.rstrip()}\n\nCursor at send: cursorless\n"
    )
    return content.encode("utf-8")


def event_lines(text: str) -> list[str]:
    """Split artifact text into lines at LF only, the way Git and grep do.

    One trailing CR per line is dropped, so a CRLF copy reads like its LF
    original. Any other control character, C1 control or Unicode line break
    raises :class:`EnvelopeError` naming the line and code point. For text
    without those characters the result equals ``text.splitlines()``.
    """

    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    result: list[str] = []
    for number, line in enumerate(lines, 1):
        if line.endswith("\r"):
            line = line[:-1]
        forbidden = _FORBIDDEN_CHARACTER.search(line)
        if forbidden is not None:
            raise EnvelopeError(
                f"artifact line {number} contains forbidden character "
                f"U+{ord(forbidden.group()):04X}"
            )
        result.append(line)
    return result


def validate_event_envelope_bytes(
    raw: bytes, relative: str, *, kinds: Collection[str]
) -> re.Match[str]:
    """Check one artifact's path, size, encoding, lines and envelope.

    ``relative`` must be the exact canonical repository path; no separator
    or other normalisation is applied. ``kinds`` is the kind registry the
    caller trusts.
    """

    directory, _, name = relative.rpartition("/")
    match = EVENT_NAME_RE.fullmatch(name)
    if match is None or directory != SENT_DIRECTORY:
        raise EnvelopeError("artifact path is not canonical")
    if len(raw) > MAX_EVENT_BYTES or b"\x00" in raw:
        raise EnvelopeError("artifact is not one bounded text event")
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise EnvelopeError("artifact is not UTF-8") from exc
    lines = event_lines(text)
    if match.group("kind") not in frozenset(kinds):
        raise EnvelopeError("artifact kind is not registered")
    when = event_when(match.group("stamp"))
    sender = match.group("sender")
    recipient = match.group("recipient")
    expected_header = f"# {sender.capitalize()} → {recipient.capitalize()}: "
    expected_envelope_online = f"**When:** {when} · **From:** {sender} (online)"
    expected_envelope_plain = f"**When:** {when} · **From:** {sender}"
    if (
        len(lines) < 5
        or not lines[0].startswith(expected_header)
        or lines[1] != ""
        or (lines[2] != expected_envelope_online and lines[2] != expected_envelope_plain)
        or lines[3] != ""
        or sum(line.startswith("# ") for line in lines) != 1
        or sum(line.startswith("**When:** ") for line in lines) != 1
    ):
        raise EnvelopeError("artifact envelope does not match filename")
    cursor_lines = sum(line.startswith("Cursor at send: ") for line in lines)
    if cursor_lines > 1:
        raise EnvelopeError("artifact envelope has duplicate cursor declaration")
    if cursor_lines == 1 and lines[-1] != "Cursor at send: cursorless":
        raise EnvelopeError("artifact envelope cursor must be cursorless at end")
    return match
