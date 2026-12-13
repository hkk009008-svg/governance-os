from __future__ import annotations

from itertools import permutations

import protocol_mailbox


def test_current_roster_kinds_and_routes_are_exact() -> None:
    assert protocol_mailbox.APP_MEMBERS == ("codex", "claude", "agy")
    assert protocol_mailbox.FORMAL_REVIEWERS == {"codex", "claude", "agy"}
    assert protocol_mailbox.KNOWN_KINDS == {"verify-request", "verification-report"}
    for author, reviewer in permutations(protocol_mailbox.APP_MEMBERS, 2):
        assert protocol_mailbox.formal_review_route_problem(
            "verify-request", author, reviewer
        ) is None
        assert protocol_mailbox.formal_review_route_problem(
            "verification-report", reviewer, author
        ) is None


def test_invalid_formal_routes_fail_closed() -> None:
    for member in protocol_mailbox.APP_MEMBERS:
        for kind in protocol_mailbox.KNOWN_KINDS:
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
