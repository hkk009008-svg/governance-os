"""Validated message operations over the repository-scoped team store."""
from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
import uuid
from pathlib import Path

from team_store import (
    CAPABILITIES, IDEMPOTENCY_KEY_PATTERN, MAX_BODY_BYTES, MAX_FOCUS_BYTES,
    MAX_HANDOFF_BYTES, MAX_READ_LIMIT, MAX_MESSAGE_ID, MAX_STATUS_SENT,
    MAX_WAIT_SECONDS, MEMBERS, POLL_INTERVAL_SECONDS, READ_LIMIT_DEFAULT,
    RECIPIENTS, STATUS_SENT_DEFAULT, UNREAD_SQL, Store, TeamError, bounded_int,
    now, unread_state,
)


_KEY_RE = re.compile(IDEMPOTENCY_KEY_PATTERN)
_STATUS_PREVIEW_BYTES = 256
_INBOUND_SQL = (
    "SELECT id FROM messages WHERE id>? AND sender!=? "
    "AND (recipient=? OR recipient='all') ORDER BY id LIMIT ?"
)
# Every C0/C1 control (tab and DEL included) and the Unicode line and paragraph
# separators. str.splitlines() breaks only on characters of these categories,
# and terminal escape sequences start with one.
_CONTROL_CATEGORIES = frozenset(("Cc", "Zl", "Zp"))


def _utf8_size(value: str, label: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise TeamError(f"{label} must be valid UTF-8 text") from exc


class Team:
    """One configured member label's view of the shared conversation."""

    def __init__(self, repo_root: Path | str, member: str) -> None:
        if member not in MEMBERS:
            raise TeamError(f"member must be one of {', '.join(MEMBERS)}")
        self.member = member
        self.store = Store(repo_root)
        self.repo_root, self.common_dir = self.store.repo_root, self.store.common_dir
        self.store_path = self.store.path
        self.instance_id = uuid.uuid4().hex

    def _touch(self) -> None:
        self.store.touch(self.member, self.instance_id)

    @staticmethod
    def _validate_key(key: str) -> str:
        # The pattern is ASCII-only, so its length bound is the byte bound.
        if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
            raise TeamError(
                "idempotency_key must be 1-128 ASCII letters, digits, '.', '_', ':', or '-'"
            )
        return key

    @staticmethod
    def _validate_body(body: str) -> str:
        if not isinstance(body, str) or not body.strip() or "\x00" in body:
            raise TeamError("body must be nonempty UTF-8 text without NUL bytes")
        if _utf8_size(body, "body") > MAX_BODY_BYTES:
            raise TeamError(f"body exceeds {MAX_BODY_BYTES} UTF-8 bytes")
        return body

    def send(
        self, recipient: str, body: str, *, idempotency_key: str,
        reply_to: int | None = None,
    ) -> dict:
        """Queue one message; queue success is not acknowledgement or a reply."""
        if recipient not in RECIPIENTS:
            raise TeamError(f"recipient must be one of {', '.join(RECIPIENTS)}")
        if recipient == self.member:
            raise TeamError("recipient must be another member or all")
        body, key = self._validate_body(body), self._validate_key(idempotency_key)
        if reply_to is not None:
            bounded_int(reply_to, "reply_to", 1, MAX_MESSAGE_ID)
        with self.store.session() as connection:
            if reply_to is not None:
                original = connection.execute(
                    "SELECT sender,recipient FROM messages WHERE id=?", (reply_to,)
                ).fetchone()
                if original is None:
                    raise TeamError("reply target does not exist")
                if original["sender"] == self.member or original["recipient"] not in {
                    self.member, "all",
                }:
                    raise TeamError("reply target was not addressed to this member")
                if recipient != original["sender"]:
                    raise TeamError("reply recipient must be the original sender")
            cursor = connection.execute(
                "INSERT INTO messages(idempotency_key,sender,recipient,body,reply_to,created_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(sender,idempotency_key) DO NOTHING",
                (key, self.member, recipient, body, reply_to, now()),
            )
            existing = connection.execute(
                "SELECT id,recipient,body,reply_to FROM messages "
                "WHERE sender=? AND idempotency_key=?", (self.member, key),
            ).fetchone()
            assert existing is not None
            if (existing["recipient"], existing["body"], existing["reply_to"]) != (
                recipient, body, reply_to,
            ):
                raise TeamError("idempotency key already names a different message")
            result = self.store.message_view(connection, existing["id"])
            result["state"] = "queued" if cursor.rowcount == 1 else "already-queued"
        self._touch()
        return result

    @staticmethod
    def _validate_read(after_id: int, limit: int, wait_seconds: float) -> None:
        bounded_int(after_id, "after_id", 0, MAX_MESSAGE_ID)
        bounded_int(limit, "limit", 1, MAX_READ_LIMIT)
        if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)):
            raise TeamError("wait_seconds must be a finite number")
        if not 0 <= float(wait_seconds) <= MAX_WAIT_SECONDS:
            raise TeamError(f"wait_seconds must be between 0 and {MAX_WAIT_SECONDS:g}")

    def _advance_frontier(self, connection: sqlite3.Connection, message_id: int) -> None:
        connection.execute(
            "INSERT INTO cursor_frontiers(member,message_id) VALUES(?,?) "
            "ON CONFLICT(member) DO UPDATE SET message_id="
            "MAX(cursor_frontiers.message_id,excluded.message_id)",
            (self.member, message_id),
        )

    def _acknowledge(self, connection: sqlite3.Connection, after_id: int) -> None:
        """Check ``after_id`` against the log, then record acknowledgement through it.

        Cursor state belongs to the member label, not to one session: the
        frontier is the highest id ever returned to any session of the label.
        A cursor may not pass an addressed, unacknowledged message above that
        frontier, which no session of the label has been returned yet. Messages
        at or below it may be acknowledged by any session of the label.
        """
        high_water = connection.execute(
            "SELECT COALESCE(MAX(id),0) FROM messages"
        ).fetchone()[0]
        if after_id > high_water:
            raise TeamError("after_id is beyond the current message log")
        frontier_row = connection.execute(
            "SELECT message_id FROM cursor_frontiers WHERE member=?",
            (self.member,),
        ).fetchone()
        frontier = frontier_row["message_id"] if frontier_row else 0
        if after_id > frontier:
            skipped = connection.execute(
                f"SELECT m.id {UNREAD_SQL} AND m.id>? AND m.id<=? ORDER BY m.id LIMIT 1",
                (self.member, self.member, self.member, frontier, after_id),
            ).fetchone()
            if skipped is not None:
                raise TeamError(
                    "after_id would skip unread addressed messages; "
                    "use next_cursor returned by team_wait"
                )
            self._advance_frontier(connection, after_id)
        if after_id:
            connection.execute(
                "INSERT OR IGNORE INTO deliveries(message_id,member,delivered_at) "
                "SELECT id,?,? FROM messages WHERE id<=? AND sender!=? "
                "AND (recipient=? OR recipient='all')",
                (self.member, now(), after_id, self.member, self.member),
            )

    def _deliverable(
        self, connection: sqlite3.Connection, after_id: int, limit: int
    ) -> list[dict]:
        """Return the next inbound slice and record it as returned, not acknowledged."""
        rows = list(connection.execute(
            _INBOUND_SQL, (after_id, self.member, self.member, limit)
        ))
        if not rows:
            return []
        self._advance_frontier(connection, rows[-1]["id"])
        return [self.store.message_view(connection, row["id"]) for row in rows]

    def _poll(self, after_id: int, limit: int, deadline: float) -> list[dict]:
        """Hold one read connection and wake only when another connection commits.

        ``PRAGMA data_version`` changes exactly when a different connection
        commits, so the store is reopened once on arrival instead of on every
        tick. The baseline version is read before the first check, so a commit
        that lands between the two is seen by the check or by the next tick.
        """
        reader = self.store.connect()
        try:
            version = reader.execute("PRAGMA data_version").fetchone()[0]
            while (
                reader.execute(
                    _INBOUND_SQL, (after_id, self.member, self.member, 1)
                ).fetchone() is None
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                time.sleep(min(POLL_INTERVAL_SECONDS, remaining))
                observed = reader.execute("PRAGMA data_version").fetchone()[0]
                while observed == version:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return []
                    time.sleep(min(POLL_INTERVAL_SECONDS, remaining))
                    observed = reader.execute("PRAGMA data_version").fetchone()[0]
                version = observed
        finally:
            reader.close()
        with self.store.session() as connection:
            return self._deliverable(connection, after_id, limit)

    def wait(
        self, *, after_id: int = 0, limit: int = READ_LIMIT_DEFAULT,
        wait_seconds: float = 0,
    ) -> dict:
        """Acknowledge through ``after_id`` and return the later log slice.

        Returned messages remain replayable until a later call advances the
        cursor. This makes client progress, rather than a server-side flush,
        the only acknowledgement signal.
        """

        self._validate_read(after_id, limit, wait_seconds)
        deadline = time.monotonic() + float(wait_seconds)
        with self.store.session() as connection:
            self._acknowledge(connection, after_id)
            messages = self._deliverable(connection, after_id, limit)
        if not messages and float(wait_seconds) > 0:
            messages = self._poll(after_id, limit, deadline)
        self._touch()
        return {
            "member": self.member,
            "messages": messages,
            "acknowledged_through": after_id,
            "next_cursor": messages[-1]["id"] if messages else after_id,
            "grants_authority": False,
        }

    @staticmethod
    def _validate_note(value: object, label: str, limit: int, *, one_line: bool) -> str | None:
        """Accept text without control characters; a multi-line note keeps \\n and \\t."""
        if value is None:
            return None
        if not isinstance(value, str) or "\x00" in value:
            raise TeamError(f"{label} must be UTF-8 text without NUL bytes")
        if not one_line:
            # A Windows line break is a line break; a lone CR stays refused.
            value = value.replace("\r\n", "\n")
        if _utf8_size(value, label) > limit:
            raise TeamError(f"{label} exceeds {limit} UTF-8 bytes")
        allowed = "" if one_line else "\n\t"
        if any(
            char not in allowed and unicodedata.category(char) in _CONTROL_CATEGORIES
            for char in value
        ):
            raise TeamError(
                f"{label} must be one line of text without control characters"
                if one_line else
                f"{label} must be text without control characters other than newline and tab"
            )
        return value.strip()

    def status(
        self, *, message_id: int | None = None, sent_limit: int | None = None,
        focus: str | None = None, handoff: str | None = None,
    ) -> dict:
        """Return recent sent previews, or one own sent message in full.

        Read-back does not advance an inbound cursor or acknowledge messages.
        Activity and pending counts are never a liveness or authority claim.
        ``resume_cursor`` is the ``after_id`` that makes ``wait`` return exactly
        the caller's unacknowledged messages, or wait for new ones when there
        are none. ``focus`` (one line, visible to every member) and ``handoff``
        (read back by this member's next session) are self-declared notes; an
        empty string clears one and None leaves it unchanged.
        """
        if message_id is not None:
            bounded_int(message_id, "message_id", 1, MAX_MESSAGE_ID)
        if sent_limit is None:
            sent_limit = STATUS_SENT_DEFAULT
        else:
            bounded_int(sent_limit, "sent_limit", 1, MAX_STATUS_SENT)
        focus = self._validate_note(focus, "focus", MAX_FOCUS_BYTES, one_line=True)
        handoff = self._validate_note(handoff, "handoff", MAX_HANDOFF_BYTES, one_line=False)
        with self.store.session() as connection:
            # One write transaction from the first statement: the activity
            # record, the ownership check, and every read share one snapshot,
            # and a refused call rolls the notes back with everything else.
            connection.execute("BEGIN IMMEDIATE")
            self.store.record_activity(
                connection, self.member, self.instance_id, focus=focus, handoff=handoff
            )
            if message_id is not None and connection.execute(
                "SELECT id FROM messages WHERE id=? AND sender=?",
                (message_id, self.member),
            ).fetchone() is None:
                raise TeamError("message_id is not a message sent by this member")
            observed = {row["name"]: row for row in connection.execute(
                "SELECT name,capabilities,last_seen,focus,handoff FROM members"
            )}
            unread = unread_state(connection)
            members = []
            for name in MEMBERS:
                row = observed.get(name)
                members.append({
                    "name": name, "last_seen": row["last_seen"] if row else None,
                    "capabilities": json.loads(row["capabilities"]) if row else list(CAPABILITIES[name]),
                    "pending": unread[name]["pending"],
                    "focus": row["focus"] if row else "",
                })
            if message_id is not None:
                ids = [message_id]
            else:
                ids = [row["id"] for row in connection.execute(
                    "SELECT id FROM messages WHERE sender=? ORDER BY id DESC LIMIT ?",
                    (self.member, sent_limit),
                )][::-1]
            sent = [self.store.message_view(connection, item_id) for item_id in ids]
            if message_id is None:
                for item in sent:
                    body = item.pop("body").encode("utf-8")
                    item.update(
                        body_preview=body[:_STATUS_PREVIEW_BYTES].decode(
                            "utf-8", errors="ignore"
                        ),
                        body_bytes=len(body),
                        body_truncated=len(body) > _STATUS_PREVIEW_BYTES,
                    )
        own = observed.get(self.member)
        return {
            "member": self.member, "members": members,
            "next_unread_id": unread[self.member]["next_unread_id"],
            "resume_cursor": unread[self.member]["resume_cursor"],
            "handoff": own["handoff"] if own else "",
            "sent": sent,
            "store": str(self.store_path),
            "grants_authority": False,
        }

    def close(self) -> None:
        """No persistent connection is held; provided for scoped callers."""
