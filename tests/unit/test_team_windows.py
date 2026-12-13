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


@pytest.mark.parametrize(
    "grants",
    [
        # SYSTEM has (OI)(CI) full control, while the owner only has non-inheritable access.
        lambda user: [(0, 0x001F01FF, user), (0x03, 0x001F01FF, team_windows._SYSTEM)],
        # Administrators has (OI)(CI) full control, while the owner is a normal non-elevated user.
        lambda user: [(0, 0x001F01FF, user), (0x03, 0x001F01FF, team_windows._ADMINS)],
        # Owner has (OI)(CI) read-only access, so child SQLite WAL/SHM files would not be writable.
        lambda user: [(0, 0x001F01FF, user), (0x03, 0x001200A9, user)],
        lambda user: [(0, 0x001F01FF, user), (0x03, 0x001200A9, team_windows._OWNER_RIGHTS)],
    ],
)
def test_existing_directory_requires_inheritable_owner_read_and_write_acl(
    tmp_path, monkeypatch, grants,
):
    user, _ = team_windows._current_user()
    monkeypatch.setattr(team_windows, "_current_user", lambda: (user, False))
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 3)
    monkeypatch.setattr(team_windows, "_security", lambda *_: (user, grants(user)))
    with pytest.raises(ValueError, match="pass its Windows ACL"):
        team_windows.validate_private(tmp_path)
    # Positive control: inheritable owner modify rights satisfy child SQLite/WAL creation.
    monkeypatch.setattr(
        team_windows, "_security",
        lambda *_: (user, [(0x03, 0x001301BF, user)]),
    )
    team_windows.validate_private(tmp_path)


def test_non_split_elevated_admin_accepts_inheritable_administrators_acl(tmp_path, monkeypatch):
    user, _ = team_windows._current_user()
    monkeypatch.setattr(team_windows, "_current_user", lambda: (user, True))
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 1)
    monkeypatch.setattr(
        team_windows, "_security",
        lambda *_: (user, [(0, 0x001F01FF, user), (0x03, 0x001F01FF, team_windows._ADMINS)]),
    )
    team_windows.validate_private(tmp_path)


def test_restricted_token_evaluates_restricting_sids_independently(tmp_path, monkeypatch):
    user, _ = team_windows._current_user()
    denies, _ = team_windows._token_security()
    monkeypatch.setattr(team_windows, "_current_user", lambda: (user, True))
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 1)
    monkeypatch.setattr(team_windows, "_token_security", lambda: (denies, frozenset({user})))

    # Administrators-only grant passes the primary non-split check, but fails the restricting-SIDs pass.
    monkeypatch.setattr(
        team_windows, "_security",
        lambda *_: (user, [(0x03, 0x001F01FF, team_windows._ADMINS)]),
    )
    with pytest.raises(ValueError, match="owner read/write access"):
        team_windows.validate_private(tmp_path)

    # OWNER RIGHTS on an Administrators-owned directory does not match a token restricted solely to user.
    monkeypatch.setattr(
        team_windows, "_security",
        lambda *_: (team_windows._ADMINS, [(0x03, 0x001F01FF, team_windows._OWNER_RIGHTS)]),
    )
    with pytest.raises(ValueError, match="owner read/write access"):
        team_windows.validate_private(tmp_path)

    # User-owned directory with OWNER RIGHTS or explicit user Modify passes both checks.
    for sid in (team_windows._OWNER_RIGHTS, user):
        monkeypatch.setattr(
            team_windows, "_security",
            lambda *_, granted=sid: (user, [(0x03, 0x001301BF, granted)]),
        )
        team_windows.validate_private(tmp_path)


def _icacls(path: Path, *args: str) -> None:
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, path, *args], check=True, capture_output=True)


def test_real_win32_dacl_with_only_system_inheritable_access_is_refused(tmp_path):
    user, _ = team_windows._current_user()
    broken = tmp_path / "broken_inherit"
    broken.mkdir()
    _icacls(broken, "/inheritance:r")
    _icacls(broken, "/remove", f"*{team_windows._OWNER_RIGHTS}", f"*{team_windows._ADMINS}")
    _icacls(broken, "/grant:r", f"*{user}:(F)", f"*{team_windows._SYSTEM}:(OI)(CI)(F)")
    _, aces = team_windows._dacl(broken)
    assert [(k, f & 0x0F, s) for k, f, _, s in aces if f & 0x03] == [
        (0, 0x03, team_windows._SYSTEM)
    ]
    with pytest.raises(ValueError, match="pass its Windows ACL"):
        team_windows.validate_private(broken)


@pytest.mark.parametrize(
    ("name", "child_grant", "deny_kind"),
    [
        ("raw_data_bits_only", "(RD,WD,AD)", None),
        ("group_deny_write", "(M)", "token_group"),
        ("creator_owner_deny_write", "(M)", "creator_owner"),
    ],
)
def test_real_win32_child_sidecar_lockout_masks_and_denies_are_refused(
    tmp_path, name, child_grant, deny_kind,
):
    import team_store

    user, _ = team_windows._current_user()
    token_denies, _ = team_windows._token_security()
    group_sid = "S-1-5-32-545" if "S-1-5-32-545" in token_denies else "S-1-5-11"
    assert group_sid in token_denies

    directory = tmp_path / name
    directory.mkdir()
    _icacls(directory, "/inheritance:r", "/grant:r", f"*{user}:(F)")
    _icacls(directory, "/remove", f"*{team_windows._OWNER_RIGHTS}", f"*{team_windows._ADMINS}")
    _icacls(directory, "/grant", f"*{user}:(OI)(CI)(IO){child_grant}")
    if deny_kind == "token_group":
        _icacls(directory, "/deny", f"*{group_sid}:(OI)(CI)(IO)(WD)")
    elif deny_kind == "creator_owner":
        _icacls(directory, "/deny", f"*{team_windows._CREATOR_OWNER}:(OI)(CI)(IO)(WD)")

    _, dir_aces = team_windows._dacl(directory)
    assert [s for k, f, _, s in dir_aces if k == 0 and (f & 0x03) and s != team_windows._SYSTEM] == [user]
    if deny_kind is not None:
        assert any(k == 1 and (f & 0x03) for k, f, _, _ in dir_aces)

    with pytest.raises(ValueError, match="pass its Windows ACL"):
        team_windows.secure_directory(directory)

    # Also verify a regular sidecar/file carrying that insufficient mask or deny is refused directly.
    good_dir = tmp_path / f"{name}_file_check"
    team_windows.secure_directory(good_dir)
    db = good_dir / "messages.sqlite3"
    db.write_bytes(b"")
    wal = Path(f"{db}-wal")
    wal.write_bytes(b"")
    _icacls(wal, "/inheritance:r", "/grant:r", f"*{user}:{child_grant}")
    _icacls(wal, "/remove", f"*{team_windows._OWNER_RIGHTS}", f"*{team_windows._ADMINS}")
    if deny_kind is not None:
        _icacls(wal, "/deny", f"*{group_sid}:(WD)")
    _, wal_aces = team_windows._dacl(wal)
    assert [s for k, _, _, s in wal_aces if k == 0 and s != team_windows._SYSTEM] == [user]
    if deny_kind is not None:
        assert any(k == 1 and s == group_sid for k, _, _, s in wal_aces)
    try:
        with pytest.raises(ValueError, match="owner read/write access"):
            team_store._validate_windows_store(db)
    finally:
        _icacls(wal, "/reset")


@pytest.mark.parametrize(
    ("name", "child_grant"),
    [
        ("modify", "(M)"),
        ("mapped_read_write", "(RD,WD,AD,REA,WEA,RA,WA,RC,S)"),
    ],
)
def test_real_win32_two_connection_sqlite_wal_control_succeeds(tmp_path, name, child_grant):
    from contextlib import ExitStack, closing
    import team_store

    user, _ = team_windows._current_user()
    directory = tmp_path / name
    directory.mkdir()
    _icacls(directory, "/inheritance:r", "/grant:r", f"*{user}:(F)")
    _icacls(directory, "/remove", f"*{team_windows._OWNER_RIGHTS}")
    _icacls(
        directory, "/grant",
        f"*{team_windows._SYSTEM}:(OI)(CI)(F)",
        f"*{team_windows._ADMINS}:(OI)(CI)(F)",
        f"*{user}:(OI)(CI)(IO){child_grant}",
    )

    team_windows.secure_directory(directory)
    db = directory / "messages.sqlite3"
    with ExitStack() as stack:
        first = stack.enter_context(closing(sqlite3.connect(db, timeout=1.0)))
        assert first.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        first.execute("create table items (val text)")
        first.commit()

        team_store._validate_windows_store(db)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db}{suffix}")
            assert sidecar.exists()
            with sidecar.open("r+b"):
                pass

        second = stack.enter_context(closing(sqlite3.connect(db, timeout=1.0)))
        second.execute("insert into items values ('write passed')")
        second.commit()
        assert first.execute("select val from items").fetchall() == [("write passed",)]


def test_split_token_elevation_refuses_administrators_owner_and_direct_directory_creation(
    tmp_path, monkeypatch,
):
    user, _ = team_windows._current_user()
    target = tmp_path / "admin_owned"
    target.mkdir()
    monkeypatch.setattr(team_windows, "_current_user", lambda: (user, True))
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 2)
    monkeypatch.setattr(
        team_windows, "_security",
        lambda *_a, **_k: (team_windows._ADMINS, [(0x03, 0x001F01FF, team_windows._ADMINS)]),
    )
    with pytest.raises(ValueError, match="owned by the current Windows user"):
        team_windows.validate_private(target)
    with pytest.raises(ValueError, match="owned by the current Windows user"):
        team_windows.validate_repository_owner(target)

    uncreated = tmp_path / "elevated_direct"
    with pytest.raises(ValueError, match="elevated .*Run as administrator"):
        team_windows.secure_directory(uncreated)
    assert not uncreated.exists()

    # Non-split elevated tokens (Type 1: UAC disabled / built-in Administrator) remain supported.
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 1)
    team_windows.validate_private(target)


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



def test_validate_owned_private_is_the_posix_integrity_rule(tmp_path):
    """Like POSIX ``mode & 0o022``: other principals may read, never modify."""
    import stat

    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    directory = tmp_path / "cache"
    team_windows.secure_directory(directory)
    file = directory / "tool.json"
    file.write_text("{}", encoding="utf-8")

    # The shape a real tool cache has: an inherited read grant to a sandbox group.
    subprocess.run([icacls, directory, "/grant", "*S-1-1-0:(OI)(CI)(RX)"],
                   check=True, capture_output=True)
    subprocess.run([icacls, file, "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True)
    team_windows.validate_owned(directory, stat.S_ISDIR, private=True)
    team_windows.validate_owned(file, stat.S_ISREG, private=True)

    subprocess.run([icacls, file, "/grant", "*S-1-1-0:(M)"], check=True, capture_output=True)
    with pytest.raises(ValueError, match="write access to another Windows principal"):
        team_windows.validate_owned(file, stat.S_ISREG, private=True)
    # Inherit-only grants reach every file created later, so they count too.
    subprocess.run([icacls, directory, "/grant", "*S-1-1-0:(OI)(CI)(IO)(M)"],
                   check=True, capture_output=True)
    with pytest.raises(ValueError, match="write access to another Windows principal"):
        team_windows.validate_owned(directory, stat.S_ISDIR, private=True)
    # The mailbox rule stays strict: no foreign grant of any kind.
    with pytest.raises(ValueError, match="another Windows principal"):
        team_windows.validate_private(directory)


@pytest.mark.parametrize("right", (0x00010000, 0x00040000, 0x00080000, 0x00000040, 0x40000000))
def test_validate_owned_private_refuses_each_foreign_modify_right(tmp_path, monkeypatch, right):
    import stat

    user, _ = team_windows._current_user()
    monkeypatch.setattr(team_windows, "_security", lambda *_a, **_k: (
        user, [(0, 0x001F01FF, user), (0, 0x00120089 | right, "S-1-5-32-545")],
    ))
    with pytest.raises(ValueError, match="write access"):
        team_windows.validate_owned(tmp_path, stat.S_ISDIR, private=True)


def test_elevated_process_creates_no_mailbox(tmp_path, monkeypatch):
    user, _ = team_windows._current_user()
    local = tmp_path / "Local"
    team_windows.secure_directory(local)
    real_dacl = team_windows._dacl

    def user_owned_local(path: Path, *, owner_only: bool = False):
        owner, aces = real_dacl(path, owner_only=owner_only)
        if Path(path) == local:
            return user, aces
        return owner, aces

    monkeypatch.setattr(team_windows, "_known_folder", lambda _: local)
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 2)
    with monkeypatch.context() as patch:
        patch.setattr(team_windows, "_dacl", user_owned_local)
        with pytest.raises(ValueError, match="elevated .*Run as administrator"):
            team_windows.user_store_root()
        assert list(local.iterdir()) == []
        # Read-only inspection on a user-owned profile directory creates nothing and stays available.
        assert team_windows.user_store_root(create=False) == local / "PipelineDesktopTeam"

    # An Administrators-owned profile directory is refused under split-token elevation (type 2).
    with monkeypatch.context() as patch:
        patch.setattr(
            team_windows, "_dacl",
            lambda path, *, owner_only=False: (
                team_windows._ADMINS,
                [] if owner_only else [(0, 0x03, 0x001F01FF, team_windows._ADMINS)],
            ),
        )
        patch.setattr(team_windows, "_current_user", lambda: (user, True))
        with pytest.raises(ValueError, match="owned by the current Windows user"):
            team_windows.user_store_root(create=False)

    # Type 1 is a token without a split (UAC off, or a standard user): allowed.
    monkeypatch.setattr(team_windows, "_elevation_type", lambda: 1)
    assert team_windows.user_store_root().is_dir()


def test_this_test_process_reports_a_token_elevation_type():
    assert team_windows._elevation_type() in (1, 2, 3)


def _fake_git_installation(root: Path, machine: str = "mingw64") -> Path:
    for relative in ("Git/cmd/git.exe", f"Git/{machine}/bin/git.exe"):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(b"MZ")
    return root


def _git_security(monkeypatch, weak_paths):
    def security(path, owner_only=False):
        grants = [(0, 0x001F01FF, team_windows._SYSTEM), (0, 0x001200A9, "S-1-5-32-545")]
        if Path(path) in weak_paths:
            grants.append((0, 0x001301BF, "S-1-5-32-545"))  # Users: modify
        return team_windows._ADMINS, grants

    monkeypatch.setattr(team_windows, "_security", security)


# ucrt64 replaced mingw64 in Git for Windows 2.56; clangarm64 is the ARM64 layout.
@pytest.mark.parametrize("machine", ["ucrt64", "mingw64", "clangarm64", "mingw32"])
def test_repository_git_checks_the_executable_the_launcher_runs(tmp_path, monkeypatch, machine):
    programs = _fake_git_installation(tmp_path / "Program Files", machine)
    monkeypatch.setattr(team_windows, "_known_folder", lambda _: programs)
    weak = {programs / "Git" / machine / "bin" / "git.exe"}
    _git_security(monkeypatch, weak)
    with pytest.raises(
        ValueError, match=rf"real system Git for Windows .*{machine}.*git\.exe: .*writable by another principal"
    ):
        team_windows.repository_git()
    weak.clear()
    assert team_windows.repository_git() == str(programs / "Git" / "cmd" / "git.exe")
    (programs / "Git" / machine / "bin" / "git.exe").unlink()
    with pytest.raises(ValueError, match="real system Git for Windows .*none of its ucrt64"):
        team_windows.repository_git()


def test_repository_git_checks_an_environment_an_upgrade_left_behind(tmp_path, monkeypatch):
    programs = _fake_git_installation(tmp_path / "Program Files", "ucrt64")
    _fake_git_installation(programs, "mingw64")
    monkeypatch.setattr(team_windows, "_known_folder", lambda _: programs)
    weak = {programs / "Git" / "mingw64" / "bin"}
    _git_security(monkeypatch, weak)
    with pytest.raises(ValueError, match=r"mingw64.bin: .*writable by another principal"):
        team_windows.repository_git()
    weak.clear()
    assert team_windows.repository_git() == str(programs / "Git" / "cmd" / "git.exe")
