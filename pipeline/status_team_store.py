"""Read-only observation of the desktop-team SQLite transport."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from pathlib import Path

import team_store


TEAM_MEMBERS = team_store.MEMBERS


def _query(store: Path, *, immutable: bool) -> dict:
    suffix = "mode=ro&immutable=1" if immutable else "mode=ro"
    uri = f"{store.as_uri()}?{suffix}"
    connection = sqlite3.connect(uri, uri=True, timeout=1)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 1000")
        identity = connection.execute(
            "SELECT value FROM metadata WHERE key='git_common_dir'"
        ).fetchone()
        # Stores created before the notes columns existed are still readable.
        notes = {"focus", "handoff"} <= {
            row["name"] for row in connection.execute("PRAGMA table_info(members)")
        }
        members = {
            row["name"]: {
                "instance_id": row["instance_id"],
                "last_seen": row["last_seen"],
                "focus": row["focus"] if notes else "",
                "handoff": row["handoff"] if notes else "",
            }
            for row in connection.execute(
                "SELECT name,instance_id,last_seen"
                + (",focus,handoff" if notes else "")
                + " FROM members ORDER BY name"
            )
        }
        unread = team_store.unread_state(connection, TEAM_MEMBERS)
        pending = {member: unread[member]["pending"] for member in TEAM_MEMBERS}
        resume = {
            member: {
                "next_unread_id": unread[member]["next_unread_id"],
                "resume_cursor": unread[member]["resume_cursor"],
            }
            for member in TEAM_MEMBERS
        }
        queued = connection.execute("SELECT count(*) AS n FROM messages").fetchone()["n"]
        acknowledgements = connection.execute(
            "SELECT count(*) AS n FROM deliveries"
        ).fetchone()["n"]
        replies = connection.execute(
            "SELECT count(*) AS n FROM messages WHERE reply_to IS NOT NULL"
        ).fetchone()["n"]
    finally:
        connection.close()
    return {
        "identity": identity["value"] if identity is not None else None,
        "members": members,
        "pending": pending,
        "resume": resume,
        "queued_messages": queued,
        "acknowledgement_receipts": acknowledgements,
        "reply_messages": replies,
    }


def _fingerprint(path: Path):
    """Return stable file identity plus content digest, or ``None`` if absent."""

    try:
        with path.open("rb", buffering=0) as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"snapshot source is not a regular file: {path}")
            digest = hashlib.file_digest(handle, "sha256").digest()
            after = os.fstat(handle.fileno())
    except FileNotFoundError:
        return None
    stable = lambda item: (
        item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns
    )
    if stable(before) != stable(after):
        raise RuntimeError("team store changed while being fingerprinted")
    return (*stable(after), digest)


def _content(fingerprint):
    return None if fingerprint is None else (fingerprint[2], fingerprint[4])


def _copy_consistent_store(store: Path, snapshot: Path) -> bool:
    """Copy one stable main/WAL pair without touching the shared database."""

    wal, snapshot_wal = Path(f"{store}-wal"), Path(f"{snapshot}-wal")
    last_permission_error: PermissionError | None = None
    for attempt in range(8):
        try:
            before = (_fingerprint(store), _fingerprint(wal))
            if before[0] is None:
                raise ValueError("team store disappeared during snapshot")
            shutil.copyfile(store, snapshot)
            if before[1] is None:
                snapshot_wal.unlink(missing_ok=True)
            else:
                shutil.copyfile(wal, snapshot_wal)
            copied = (_fingerprint(snapshot), _fingerprint(snapshot_wal))
            after = (_fingerprint(store), _fingerprint(wal))
        except (FileNotFoundError, RuntimeError):
            continue
        except PermissionError as exc:
            if attempt == 7:
                raise
            last_permission_error = exc
            time.sleep(0.005 * (attempt + 1))
            continue
        if before == after and tuple(map(_content, before)) == tuple(
            map(_content, copied)
        ):
            return before[1] is not None
    if last_permission_error is not None:
        raise sqlite3.OperationalError(
            "team store stayed busy after permission errors during a consistent "
            f"read-only snapshot: {last_permission_error}"
        ) from last_permission_error
    raise sqlite3.OperationalError(
        "team store stayed busy during a consistent read-only snapshot"
    )


def _query_live_snapshot(store: Path) -> dict:
    # A read-only SQLite connection can still create or change WAL sidecars.
    # Stabilize and copy the main/WAL byte pair, then query only that disposable
    # snapshot. A checkpoint or writer between copies forces a bounded retry.
    with tempfile.TemporaryDirectory(prefix="pipeline-status-") as scratch:
        snapshot = Path(scratch) / store.name
        has_wal = _copy_consistent_store(store, snapshot)
        return _query(snapshot, immutable=not has_wal)


def collect_team_transport(repo_root: Path) -> dict:
    """Inspect existing transport state without creating or touching it."""

    # The same identity and store checks the transport applies before it opens
    # the store, without creating anything.
    try:
        common = team_store.repository_common_dir(repo_root)
        store, problem = team_store.inspect_store(common)
    except Exception as exc:
        return {"state": "unavailable", "detail": str(exc)}
    if problem == "absent":
        return {
            "state": "absent",
            "store": str(store),
            "detail": "not initialized; status did not create it",
            "members": {},
            "pending": {member: 0 for member in TEAM_MEMBERS},
            "resume": {
                member: {"next_unread_id": None, "resume_cursor": 0}
                for member in TEAM_MEMBERS
            },
            "queued_messages": 0,
            "acknowledgement_receipts": 0,
            "reply_messages": 0,
        }
    if problem is not None:
        return {"state": "unavailable", "store": str(store), "detail": problem}
    try:
        result = _query_live_snapshot(store)
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        return {
            "state": "unavailable",
            "store": str(store),
            "detail": f"existing team store is unreadable: {exc}",
        }
    try:
        # A moved POSIX repository reads as ready: the transport rebinds it on
        # its next open, and this read-only observer never writes.
        team_store.repository_binding(result.pop("identity"), common, store)
    except ValueError as exc:
        return {"state": "unavailable", "store": str(store), "detail": str(exc)}
    return {
        "state": "ready",
        "store": str(store),
        "detail": "activity is observational, not liveness or authority",
        **result,
    }
