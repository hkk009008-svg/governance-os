"""Read-only status coverage for the desktop-team transport."""

import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import status
import status_team_store
import team
import team_store
from team_test_support import (
    make_symlink, posix_permissions, private_store_directory,
    repo_factory as repo_factory, team_repo as repo,
)


def _store(repo: Path) -> Path:
    return team_store.mailbox_path((repo / ".git").resolve())


def test_status_does_not_create_an_absent_store(repo: Path) -> None:
    store = _store(repo)
    assert not store.parent.exists()

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "absent"
    assert "did not create" in observed["detail"]
    assert not store.parent.exists()


@posix_permissions
def test_status_refuses_group_or_world_writable_git_common_directory(
    repo: Path,
) -> None:
    common = repo / ".git"
    common.chmod(common.stat().st_mode | 0o020)

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert "Git common directory is group/world writable" in observed["detail"]


def test_observation_does_not_touch_members_or_database(repo: Path) -> None:
    codex = team.Team(repo, "codex")
    claude = team.Team(repo, "claude")
    queued = codex.send(
        "claude", "Please inspect this range.", idempotency_key="status-review"
    )
    store = _store(repo)
    connection = sqlite3.connect(store)
    try:
        members_before = connection.execute(
            "SELECT name,instance_id,last_seen FROM members ORDER BY name"
        ).fetchall()
    finally:
        connection.close()
    files_before = {path.name: path.read_bytes() for path in store.parent.iterdir()}

    before_acknowledgement = status.collect_team_transport(repo)

    connection = sqlite3.connect(store)
    try:
        members_after = connection.execute(
            "SELECT name,instance_id,last_seen FROM members ORDER BY name"
        ).fetchall()
    finally:
        connection.close()
    assert {path.name: path.read_bytes() for path in store.parent.iterdir()} == files_before
    assert members_after == members_before
    assert before_acknowledgement["queued_messages"] == 1
    assert before_acknowledgement["acknowledgement_receipts"] == 0
    assert before_acknowledgement["reply_messages"] == 0
    assert before_acknowledgement["pending"]["claude"] == 1
    assert before_acknowledgement["resume"]["claude"] == {
        "next_unread_id": queued["id"], "resume_cursor": queued["id"] - 1,
    }
    assert before_acknowledgement["members"]["codex"]["focus"] == ""

    claude.wait(after_id=0)
    claude.wait(after_id=queued["id"])
    claude.send(
        "codex",
        "I read it.",
        reply_to=queued["id"],
        idempotency_key="status-review-reply",
    )
    after_reply = status.collect_team_transport(repo)
    assert after_reply["queued_messages"] == 2
    assert after_reply["acknowledgement_receipts"] == 1
    assert after_reply["reply_messages"] == 1
    assert after_reply["pending"]["codex"] == 1
    assert after_reply["resume"]["claude"] == {"next_unread_id": None, "resume_cursor": 2}
    assert after_reply["resume"]["codex"] == {"next_unread_id": 2, "resume_cursor": 1}


def test_observation_reports_notes_and_tolerates_stores_without_them(repo: Path) -> None:
    claude = team.Team(repo, "claude")
    claude.status(focus="mapping the gate", handoff="NEXT: probe")

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "ready"
    assert observed["members"]["claude"]["focus"] == "mapping the gate"
    assert observed["members"]["claude"]["handoff"] == "NEXT: probe"

    connection = sqlite3.connect(_store(repo))
    try:
        connection.executescript(
            "CREATE TABLE members_old ("
            "name TEXT PRIMARY KEY CHECK (name IN ('codex','claude','agy')),"
            " instance_id TEXT NOT NULL, capabilities TEXT NOT NULL,"
            " last_seen TEXT NOT NULL) WITHOUT ROWID;"
            " INSERT INTO members_old SELECT name,instance_id,capabilities,last_seen FROM members;"
            " DROP TABLE members; ALTER TABLE members_old RENAME TO members;"
        )
        connection.commit()
    finally:
        connection.close()

    downgraded = status.collect_team_transport(repo)

    assert downgraded["state"] == "ready"
    assert downgraded["members"]["claude"]["focus"] == ""
    assert downgraded["members"]["claude"]["handoff"] == ""


def test_live_wal_is_read_without_touching_shared_files(repo: Path) -> None:
    team.Team(repo, "codex")
    store = _store(repo)
    writer = sqlite3.connect(store)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute(
            "INSERT INTO messages("
            "idempotency_key,sender,recipient,body,created_at"
            ") VALUES(?,?,?,?,?)",
            ("live-wal", "codex", "claude", "live", "fixture"),
        )
        writer.commit()
        files_before = {path.name: path.read_bytes() for path in store.parent.iterdir()}

        observed = status.collect_team_transport(repo)

        assert observed["state"] == "ready"
        assert observed["queued_messages"] == 1
        assert observed["pending"]["claude"] == 1
        assert {path.name: path.read_bytes() for path in store.parent.iterdir()} == files_before
    finally:
        writer.close()


def test_checkpoint_between_main_and_wal_copy_retries_consistently(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    team.Team(repo, "codex")
    store = _store(repo)
    writer = sqlite3.connect(store)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute(
            "INSERT INTO messages("
            "idempotency_key,sender,recipient,body,created_at"
            ") VALUES(?,?,?,?,?)",
            ("raced-wal", "codex", "claude", "committed", "fixture"),
        )
        writer.commit()
        assert Path(f"{store}-wal").exists()

        real_copyfile = shutil.copyfile
        main_copies = 0

        def copy_with_checkpoint(source, destination, *args, **kwargs):
            nonlocal main_copies
            result = real_copyfile(source, destination, *args, **kwargs)
            if Path(source) == store:
                main_copies += 1
                if main_copies == 1:
                    checkpoint = sqlite3.connect(store)
                    try:
                        checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    finally:
                        checkpoint.close()
                    writer.execute(
                        "INSERT INTO messages("
                        "idempotency_key,sender,recipient,body,created_at"
                        ") VALUES(?,?,?,?,?)",
                        ("new-wal", "agy", "claude", "new generation", "fixture"),
                    )
                    writer.commit()
            return result

        monkeypatch.setattr(status_team_store.shutil, "copyfile", copy_with_checkpoint)

        observed = status.collect_team_transport(repo)

        assert main_copies >= 2
        assert observed["state"] == "ready"
        assert observed["queued_messages"] == 2
        assert observed["pending"]["claude"] == 2
    finally:
        writer.close()


def test_malformed_store_is_unavailable_not_absent(repo: Path) -> None:
    store = _store(repo)
    private_store_directory(store.parent)
    store.write_text("not sqlite", encoding="utf-8")
    store.chmod(0o600)

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert "unreadable" in observed["detail"]


def test_status_refuses_a_hard_linked_database(repo: Path, tmp_path: Path) -> None:
    team.Team(repo, "codex")
    store = _store(repo)
    os.link(store, tmp_path / "second-name.sqlite3")

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert "one filesystem name" in observed["detail"]


@posix_permissions
def test_status_refuses_git_common_directory_owned_by_another_user(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    team.Team(repo, "codex")
    different_uid = os.geteuid() + 1
    monkeypatch.setattr(
        status_team_store.os, "geteuid", lambda: different_uid
    )

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert (
        observed["detail"]
        == "Git common directory is not owned by the current user"
    )


@pytest.mark.parametrize("suffix", ("-wal", "-shm"))
@pytest.mark.parametrize(
    "violation", (pytest.param("group-readable", marks=posix_permissions), "hard-linked")
)
def test_status_refuses_unsafe_sqlite_sidecars(
    repo: Path, tmp_path: Path, suffix: str, violation: str
) -> None:
    team.Team(repo, "codex")
    sidecar = Path(f"{_store(repo)}{suffix}")
    sidecar.write_bytes(b"")
    sidecar.chmod(0o600)
    if violation == "group-readable":
        sidecar.chmod(0o640)
    else:
        os.link(sidecar, tmp_path / f"second-name{suffix}")

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    expected = (
        "group/world accessible"
        if violation == "group-readable"
        else "one filesystem name"
    )
    assert expected in observed["detail"]


@pytest.mark.parametrize("suffix", ("-wal", "-shm"))
def test_status_refuses_symlinked_sqlite_sidecars(
    repo: Path, tmp_path: Path, suffix: str,
) -> None:
    team.Team(repo, "codex")
    sidecar = Path(f"{_store(repo)}{suffix}")
    target = tmp_path / f"target{suffix}"
    target.write_bytes(b"")
    make_symlink(sidecar, target)

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert "one regular file" in observed["detail"] or "reparse" in observed["detail"]


@posix_permissions
@pytest.mark.parametrize("suffix", ("-wal", "-shm"))
def test_status_refuses_sqlite_sidecars_owned_by_another_user(
    repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str,
) -> None:
    team.Team(repo, "codex")
    store = _store(repo)
    sidecar = Path(f"{store}{suffix}")
    sidecar.write_bytes(b"")
    sidecar.chmod(0o600)
    real_lstat = Path.lstat

    def lstat_with_foreign_sidecar(path: Path):
        observed = real_lstat(path)
        if path == sidecar:
            return SimpleNamespace(
                st_mode=observed.st_mode,
                st_uid=os.geteuid() + 1,
                st_nlink=observed.st_nlink,
            )
        return observed

    monkeypatch.setattr(Path, "lstat", lstat_with_foreign_sidecar)

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert observed["detail"] == (
        f"team store {suffix[1:]} sidecar is not owned by the current user"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX lstat can see an unlinked sidecar")
@pytest.mark.parametrize("suffix", ("-wal", "-shm"))
def test_status_and_transport_agree_an_unlinked_sidecar_is_a_safe_close_race(
    repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str,
) -> None:
    member = team.Team(repo, "codex")
    member.send("claude", "still readable", idempotency_key="close-race")
    sidecar = Path(f"{_store(repo)}{suffix}")
    sidecar.write_bytes(b"")
    sidecar.chmod(0o600)
    real_lstat = Path.lstat

    def lstat_during_unlink(path: Path):
        observed = real_lstat(path)
        if path == sidecar:
            return SimpleNamespace(
                st_mode=observed.st_mode, st_uid=observed.st_uid, st_nlink=0,
            )
        return observed

    monkeypatch.setattr(Path, "lstat", lstat_during_unlink)

    assert team_store._validate_store_path(member.common_dir, member.store_path)
    observed = status.collect_team_transport(repo)
    assert observed["state"] == "ready", observed
    assert observed["pending"]["claude"] == 1


def test_status_refuses_a_store_bound_to_another_repository(repo_factory) -> None:
    repo, other = repo_factory(), repo_factory("other")
    team.Team(repo, "codex")
    store = _store(repo)
    connection = sqlite3.connect(store)
    try:
        connection.execute(
            "UPDATE metadata SET value=? WHERE key='git_common_dir'",
            (os.path.normcase(str((other / ".git").resolve())),),
        )
        connection.commit()
    finally:
        connection.close()

    observed = status.collect_team_transport(repo)

    assert observed["state"] == "unavailable"
    assert "repository identity is missing or mismatched" in observed["detail"]
    assert str(store) in observed["detail"]
    with pytest.raises(team.TeamError) as refused:
        team.Team(repo, "codex")
    assert str(refused.value) == observed["detail"]


def test_status_snapshot_retries_transient_permission_error_and_preserves_persistent_one(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = team.Team(repo, "codex")
    member.send("claude", "transient lock check", idempotency_key="win-perm-retry")
    real_copyfile = shutil.copyfile
    calls = 0

    def flaky_copyfile(src, dst, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError(13, "transient Windows sharing violation", str(src))
        return real_copyfile(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", flaky_copyfile)
    observed = status.collect_team_transport(repo)
    assert observed["state"] == "ready", observed
    assert observed["pending"]["claude"] == 1
    assert calls >= 3

    real_fingerprint = status_team_store._fingerprint
    fp_calls = 0

    def flaky_fingerprint(path: Path):
        nonlocal fp_calls
        fp_calls += 1
        if fp_calls == 1:
            raise PermissionError(13, "transient WAL pending-delete lock", str(path))
        return real_fingerprint(path)

    monkeypatch.setattr(shutil, "copyfile", real_copyfile)
    monkeypatch.setattr(status_team_store, "_fingerprint", flaky_fingerprint)
    observed_fp = status.collect_team_transport(repo)
    assert observed_fp["state"] == "ready", observed_fp
    assert fp_calls >= 2
    monkeypatch.setattr(status_team_store, "_fingerprint", real_fingerprint)

    def denied_copyfile(src, dst, *args, **kwargs):
        raise PermissionError(13, "persistent ACL denial", str(src))

    monkeypatch.setattr(shutil, "copyfile", denied_copyfile)
    denied = status.collect_team_transport(repo)
    assert denied["state"] == "unavailable"
    assert "persistent ACL denial" in denied["detail"]
    assert "stayed busy" not in denied["detail"]

    # Mixed exhaustion: 7 permission denials followed by a concurrent main/WAL change on attempt 8
    # must preserve the permission-denial context rather than reporting only a busy store.
    mixed_calls = 0

    def mixed_copyfile(src, dst, *args, **kwargs):
        nonlocal mixed_calls
        mixed_calls += 1
        if mixed_calls <= 7:
            raise PermissionError(13, "denied WAL copy before churn", str(src))
        raise RuntimeError("team store changed while being fingerprinted")

    monkeypatch.setattr(shutil, "copyfile", mixed_copyfile)
    mixed = status.collect_team_transport(repo)
    assert mixed["state"] == "unavailable"
    assert "stayed busy after permission errors" in mixed["detail"]
    assert "denied WAL copy before churn" in mixed["detail"]
