from __future__ import annotations

import ast
import sys
from itertools import permutations
from pathlib import Path

import pytest

import protocol_mailbox


def test_current_roster_kinds_and_routes_are_exact() -> None:
    assert protocol_mailbox.APP_MEMBERS == ("codex", "claude", "agy")
    assert protocol_mailbox.FORMAL_REVIEWERS == {"codex", "claude", "agy"}
    assert protocol_mailbox.FORMAL_REVIEW_KINDS == {"verify-request", "verification-report"}
    assert protocol_mailbox.load_known_kinds() == {"verify-request", "verification-report"}
    for author, reviewer in permutations(protocol_mailbox.APP_MEMBERS, 2):
        assert protocol_mailbox.formal_review_route_problem(
            "verify-request", author, reviewer
        ) is None
        assert protocol_mailbox.formal_review_route_problem(
            "verification-report", reviewer, author
        ) is None


def test_invalid_formal_routes_fail_closed() -> None:
    for member in protocol_mailbox.APP_MEMBERS:
        for kind in protocol_mailbox.FORMAL_REVIEW_KINDS:
            assert "self-addressed" in protocol_mailbox.formal_review_route_problem(
                kind, member, member
            )
    assert "reviewer" in protocol_mailbox.formal_review_route_problem(
        "verify-request", "agy", "all"
    )
    assert "publisher" in protocol_mailbox.formal_review_route_problem(
        "verification-report", "all", "codex"
    )
    assert "not a formal-review kind" in protocol_mailbox.formal_review_route_problem(
        "status", "codex", "claude"
    )
    assert protocol_mailbox.new_write_envelope_problem("status", "codex", "claude") == (
        "Git mailbox accepts only verify-request and verification-report"
    )


def test_the_grammar_module_is_a_stdlib_only_leaf() -> None:
    """The parser, the writer and the gate share this grammar; it imports none of them."""

    source = Path(protocol_mailbox.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    assert imported, "the scan must see the module's imports"
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


@pytest.mark.parametrize(
    "stamp",
    [
        "٢٠٢٦-09-02T10-00-00Z",  # Arabic-Indic digits
        "２０２６-09-02T10-00-00Z",  # fullwidth digits
    ],
)
def test_event_names_accept_only_ascii_digit_stamps(stamp: str) -> None:
    canonical = "2026-09-02T10-00-00Z-codex-to-claude-verify-request.md"
    assert protocol_mailbox.EVENT_NAME_RE.fullmatch(canonical) is not None
    assert protocol_mailbox.EVENT_NAME_RE.fullmatch(
        f"{stamp}-codex-to-claude-verify-request.md"
    ) is None


def _artifact(body: str = "Event type: verify-request") -> tuple[str, bytes]:
    stamp = "2026-09-02T10-00-00Z"
    path = f"coordination/mailbox/sent/{stamp}-codex-to-claude-verify-request.md"
    return path, protocol_mailbox.event_bytes(stamp, "codex", "claude", "subject", body)


def test_event_bytes_build_the_envelope_the_validator_accepts() -> None:
    path, raw = _artifact()
    assert raw == (
        "# Codex → Claude: subject\n\n"
        "**When:** 2026-09-02T10:00:00Z · **From:** codex (online)\n\n"
        "Event type: verify-request\n\nCursor at send: cursorless\n"
    ).encode("utf-8")
    assert protocol_mailbox.event_when("2026-09-02T10-00-00Z") == "2026-09-02T10:00:00Z"
    match = protocol_mailbox.validate_event_envelope_bytes(
        raw, path, kinds=protocol_mailbox.FORMAL_REVIEW_KINDS
    )
    assert (match.group("sender"), match.group("recipient"), match.group("kind")) == (
        "codex", "claude", "verify-request"
    )


def test_envelope_errors_are_value_errors_with_the_writer_messages() -> None:
    path, raw = _artifact()
    kinds = protocol_mailbox.FORMAL_REVIEW_KINDS
    cases = {
        "artifact path is not canonical": (raw, path.replace("/", "\\")),
        "artifact kind is not registered": (raw, path),
        "artifact envelope does not match filename": (
            raw.replace(b"From:** codex", b"From:** agy"), path
        ),
        "artifact is not one bounded text event": (raw + b"\x00", path),
    }
    for message, (candidate, relative) in cases.items():
        allowed = frozenset() if "registered" in message else kinds
        with pytest.raises(protocol_mailbox.EnvelopeError, match=message):
            protocol_mailbox.validate_event_envelope_bytes(candidate, relative, kinds=allowed)
    assert issubclass(protocol_mailbox.EnvelopeError, ValueError)


@pytest.mark.parametrize(
    "separator", [" ", " ", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\r"]
)
def test_lines_break_on_lf_only_and_refuse_other_breaks(separator: str) -> None:
    """str.splitlines breaks on these; Git, grep and a reviewer's pager do not."""

    with pytest.raises(protocol_mailbox.EnvelopeError, match=f"U\\+{ord(separator):04X}"):
        protocol_mailbox.event_lines(f"Findings text.{separator}Reviewer model: x\n")
    path, raw = _artifact(f"Event type: verify-request\nnote{separator}Risk class: x")
    with pytest.raises(protocol_mailbox.EnvelopeError, match="line 6"):
        protocol_mailbox.validate_event_envelope_bytes(
            raw, path, kinds=protocol_mailbox.FORMAL_REVIEW_KINDS
        )


def test_lines_keep_tabs_and_crlf_like_their_lf_original() -> None:
    assert protocol_mailbox.event_lines("a\tb\nc\n") == ["a\tb", "c"]
    assert protocol_mailbox.event_lines("a\r\nb\r\n") == ["a", "b"]
    assert protocol_mailbox.event_lines("a\n\n") == ["a", ""]
    assert protocol_mailbox.event_lines("") == []
    for text in ("a\tb\nc\n", "a\n\nb", "a\n\n", "x"):
        assert protocol_mailbox.event_lines(text) == text.splitlines()
