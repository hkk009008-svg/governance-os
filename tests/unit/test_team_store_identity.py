"""Repository identity of the team store: Git's reasons, moves, and indexes."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

import status
import team
import team_store
from team_test_support import git, make_symlink, repo_factory as repo_factory, team_repo as team_repo


def _recorded(store: Path) -> str:
    connection = sqlite3.connect(store)
    try:
        return connection.execute(
            "SELECT value FROM metadata WHERE key='git_common_dir'"
        ).fetchone()[0]
    finally:
        connection.close()


def _record(store: Path, value: str) -> None:
    connection = sqlite3.connect(store)
    try:
        connection.execute("UPDATE metadata SET value=? WHERE key='git_common_dir'", (value,))
        connection.commit()
    finally:
        connection.close()


def test_repository_refusal_keeps_gits_reason(tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
    with pytest.raises(team.TeamError) as refused:
        team.Team(bare, "codex")
    message = str(refused.value)
    assert message.startswith("repo-root must identify one Git worktree: ")
    assert "fatal:" in message and "\n" not in message


def test_store_bound_to_an_existing_other_repository_is_refused_with_a_remedy(
    repo_factory,
) -> None:
    repo, other = repo_factory(), repo_factory("other")
    store = team.Team(repo, "codex").store_path
    foreign = os.path.normcase(str((other / ".git").resolve()))
    _record(store, foreign)

    with pytest.raises(team.TeamError) as refused:
        team.Team(repo, "codex")
    message = str(refused.value)
    assert "repository identity is missing or mismatched" in message
    assert str(store) in message and foreign in message
    assert "move this repository back" in message and "aside" in message
    assert _recorded(store) == foreign


@pytest.mark.skipif(os.name != "nt", reason="the Windows store key includes the path")
def test_windows_store_recording_a_missing_repository_is_still_refused(
    team_repo: Path, tmp_path: Path,
) -> None:
    store = team.Team(team_repo, "codex").store_path
    missing = os.path.normcase(str(tmp_path / "gone" / ".git"))
    _record(store, missing)
    with pytest.raises(team.TeamError, match="identity is missing or mismatched"):
        team.Team(team_repo, "codex")
    assert status.collect_team_transport(team_repo)["state"] == "unavailable"


@pytest.mark.skipif(os.name == "nt", reason="a POSIX store moves with its Git directory")
def test_moved_posix_repository_keeps_its_mailbox(tmp_path: Path) -> None:
    from team_test_support import make_repo

    original = make_repo(tmp_path / "original")
    sent = team.Team(original, "codex").send("claude", "carried along", idempotency_key="moved")
    moved = tmp_path / "moved"
    shutil.move(str(original), str(moved))

    observed = status.collect_team_transport(moved)
    assert observed["state"] == "ready", observed
    assert observed["pending"]["claude"] == 1
    receiver = team.Team(moved, "claude")
    assert [m["id"] for m in receiver.wait()["messages"]] == [sent["id"]]
    assert _recorded(receiver.store_path) == str((moved / ".git").resolve())


@pytest.mark.skipif(os.name == "nt", reason="a POSIX store moves with its Git directory")
def test_posix_repository_reached_through_its_old_path_alias_keeps_its_mailbox(
    tmp_path: Path,
) -> None:
    from team_test_support import make_repo

    original = make_repo(tmp_path / "original")
    team.Team(original, "codex").send("claude", "aliased", idempotency_key="alias")
    moved = tmp_path / "moved"
    shutil.move(str(original), str(moved))
    make_symlink(original, moved, directory=True)

    assert status.collect_team_transport(moved)["state"] == "ready"
    assert len(team.Team(moved, "claude").wait()["messages"]) == 1


def test_reply_lookups_use_an_index_and_old_stores_gain_it(team_repo: Path) -> None:
    member = team.Team(team_repo, "codex")
    connection = sqlite3.connect(member.store_path)
    try:
        plan = " ".join(
            row[-1] for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM messages WHERE reply_to=? ORDER BY id", (1,)
            )
        )
        assert "messages_reply_to" in plan and "SCAN" not in plan, plan
        connection.execute("DROP INDEX messages_reply_to")
        connection.commit()
    finally:
        connection.close()

    reopened = team.Team(team_repo, "codex")
    connection = sqlite3.connect(reopened.store_path)
    try:
        assert connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='index' AND name='messages_reply_to'"
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_repository_path_that_is_not_utf8_is_refused(tmp_path: Path, monkeypatch) -> None:
    def git_printing_raw_bytes(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=b"/r\xff\n/r\xff/.git\n", stderr=b"")

    monkeypatch.setattr(team_store.subprocess, "run", git_printing_raw_bytes)
    with pytest.raises(team.TeamError, match="not UTF-8"):
        team_store._repository_identity(tmp_path)


@pytest.fixture
def fresh_git_lookup():
    """Forget the Git a test resolved, before and after it."""
    team_store._posix_git.cache_clear()
    yield
    team_store._posix_git.cache_clear()


@pytest.mark.skipif(os.name == "nt", reason="Windows runs the system Git for Windows")
def test_git_outside_usr_bin_answers_and_is_resolved_once(
    team_repo: Path, tmp_path: Path, monkeypatch, fresh_git_lookup,
) -> None:
    elsewhere = tmp_path / "local-bin"
    elsewhere.mkdir()
    make_symlink(elsewhere / "git", Path(shutil.which("git")))
    monkeypatch.setattr(
        team_store, "POSIX_GIT_SEARCH_PATH", (str(tmp_path / "no-git-here"), str(elsewhere)),
    )
    ran = []
    real_run = subprocess.run

    def recording_run(command, **kwargs):
        ran.append(command[0])
        return real_run(command, **kwargs)

    monkeypatch.setattr(team_store.subprocess, "run", recording_run)
    assert team_store._repository_identity(team_repo)[0] == team_repo.resolve()
    # Resolved once: a later call runs the same absolute path without looking again.
    monkeypatch.setattr(team_store, "POSIX_GIT_SEARCH_PATH", (str(tmp_path / "no-git-here"),))
    assert team_store._repository_identity(team_repo)[0] == team_repo.resolve()
    assert ran == [str(elsewhere / "git")] * 2


@pytest.mark.skipif(os.name == "nt", reason="Windows runs the system Git for Windows")
def test_missing_git_is_refused_naming_where_it_was_looked_for(
    team_repo: Path, tmp_path: Path, monkeypatch, fresh_git_lookup, capsys,
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(team_store, "POSIX_GIT_SEARCH_PATH", (str(empty),))
    with pytest.raises(team.TeamError, match="no Git executable") as refused:
        team_store._repository_identity(team_repo)
    assert str(empty) in str(refused.value) and "PATH" in str(refused.value)

    assert team.main(["call", "team_status", "--member", "codex", "--repo-root", str(team_repo)]) == 2
    assert "no Git executable" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="Windows runs the system Git for Windows")
def test_a_git_first_on_path_does_not_answer_for_the_repository(
    team_repo: Path, tmp_path: Path, monkeypatch, fresh_git_lookup,
) -> None:
    # Under `git --exec-path=./pipeline pipeline-team`, Git puts the checkout's
    # own pipeline/ directory first on PATH.
    planted = tmp_path / "planted"
    planted.mkdir()
    marker = tmp_path / "planted-git-ran"
    (planted / "git").write_text(f"#!/bin/sh\n: > '{marker}'\nexit 1\n", encoding="utf-8")
    (planted / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{planted}{os.pathsep}{os.environ.get('PATH', '')}")
    assert team_store._repository_identity(team_repo)[0] == team_repo.resolve()
    assert not marker.exists()
