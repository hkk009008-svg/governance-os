"""Windows access checks against disposable filesystem objects."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import team_windows


pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or sys.version_info < (3, 13),
    reason="requires the native Windows private-directory implementation",
)


def test_sqlite_database_and_live_sidecars_inherit_private_acl(tmp_path):
    directory = tmp_path / "private"
    team_windows.secure_directory(directory)
    team_windows.secure_directory(directory)
    db = directory / "messages.sqlite3"
    connection = sqlite3.connect(db)
    try:
        assert connection.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        connection.execute("create table test (x)")
        for path in (db, Path(f"{db}-wal"), Path(f"{db}-shm")):
            team_windows.validate_private(path)
    finally:
        connection.close()


def test_another_principals_read_grant_is_refused(tmp_path):
    directory = tmp_path / "private"
    team_windows.secure_directory(directory)
    file = directory / "example"
    file.touch()
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, file, "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True)
    with pytest.raises(ValueError, match="another Windows principal"):
        team_windows.validate_private(file)


def test_repository_ownership_separate_from_mailbox_permissions(tmp_path):
    common = tmp_path / "common"
    team_windows.secure_directory(common)
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, common, "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True)
    team_windows.validate_repository_owner(common)
    with pytest.raises(ValueError, match="another Windows principal"):
        team_windows.secure_directory(common)


def test_owner_rights_is_trusted_only_after_owner_matches(tmp_path, monkeypatch):
    target = tmp_path / "file"
    target.touch()
    grants = [(0, 0x001F01FF, "S-1-3-4")]
    monkeypatch.setattr(team_windows, "_security", lambda *_: ("S-1-1-0", grants))
    with pytest.raises(ValueError, match="owned by the current Windows user"):
        team_windows.validate_private(target)


def test_existing_directory_requires_inheritable_acl(tmp_path, monkeypatch):
    user, _ = team_windows._current_user()
    monkeypatch.setattr(team_windows, "_security", lambda *_: (user, [(0, 0x001F01FF, user)]))
    with pytest.raises(ValueError, match="pass its Windows ACL"):
        team_windows.validate_private(tmp_path)


def test_directory_junction_is_refused(tmp_path):
    import _winapi

    target = tmp_path / "target"
    team_windows.secure_directory(target)
    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(target), str(junction))
    with pytest.raises(ValueError, match="reparse point"):
        team_windows.secure_directory(junction)


def test_inspection_does_not_create_missing_store(tmp_path, monkeypatch):
    local = tmp_path / "Local"
    team_windows.secure_directory(local)
    monkeypatch.setattr(team_windows, "_known_folder", lambda _: local)
    root = team_windows.user_store_root(create=False)
    assert root.parent == local and not root.exists()
    assert team_windows.user_store_root() == root
    assert team_windows.user_store_root(create=False) == root


def test_known_folder_ignores_environment_and_git_ignores_path(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    actual = team_windows._known_folder(team_windows._LOCAL_APP_DATA)
    assert actual != tmp_path and actual.is_absolute()
    fixed_git = Path(team_windows.repository_git())
    assert fixed_git.parent.parent.name == "Git" and fixed_git.is_file()


def test_validate_owned_checks_kind_reparse_owner_and_private(tmp_path, monkeypatch):
    import stat

    directory = tmp_path / "owned"
    team_windows.secure_directory(directory)
    file = directory / "config.json"
    file.write_text("{}", encoding="utf-8")

    team_windows.validate_owned(file, stat.S_ISREG)
    team_windows.validate_owned(directory, stat.S_ISDIR, private=True)

    with pytest.raises(ValueError, match="not an owned trusted path"):
        team_windows.validate_owned(directory, stat.S_ISREG)

    import _winapi

    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(directory), str(junction))
    with pytest.raises(ValueError, match="not an owned trusted path"):
        team_windows.validate_owned(junction, stat.S_ISDIR)

    with monkeypatch.context() as patch:
        patch.setattr(team_windows, "_security", lambda *_a, **_k: ("S-1-1-0", []))
        with pytest.raises(ValueError, match="owned by the current Windows user"):
            team_windows.validate_owned(file, stat.S_ISREG)

    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, file, "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True)
    with pytest.raises(ValueError, match="another Windows principal"):
        team_windows.validate_owned(file, stat.S_ISREG, private=True)
