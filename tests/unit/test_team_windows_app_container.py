"""Windows app-container access entries on the user's own data folders.

A desktop app that sandboxes its tools (the Claude desktop app is one) grants its own
package or capability SID access to the user's ``AppData`` folder. Such an entry names no
Windows user: it is evaluated only for a lowbox token, whose access is the intersection of
what its own user is granted and what these entries grant. So it cannot let another user
replace the path to the mailbox. The mailbox itself stays strict.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import team_windows


pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or sys.version_info < (3, 13),
    reason="requires the native Windows private-directory implementation",
)

CAPABILITY = "S-1-15-3-1"  # a capability SID (internetClient)
PACKAGE = "S-1-15-2-1"  # a package SID (ALL APPLICATION PACKAGES)
EVERYONE = "S-1-1-0"


def _grant(path: Path, sid: str, rights: str) -> None:
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, path, "/grant", f"*{sid}:{rights}"], check=True, capture_output=True)


def _trusted() -> set[str]:
    user, _ = team_windows._current_user()
    return {team_windows._SYSTEM, team_windows._ADMINS, team_windows._INSTALLER, user}


@pytest.mark.parametrize(
    ("sid", "expected"),
    [
        ("S-1-15-2-1", True),
        ("S-1-15-2-3557520199-3666692283-3112367039-3524159787-2791857073-3163583606-3692855932", True),
        ("S-1-15-3-1", True),
        ("S-1-15-3-1024-1065365936-1281604716-3511738428-1654721687-432734479-3232135806-4053264122-3456934681", True),
        ("S-1-15-2", False),  # the bare authority names no container
        ("S-1-15-3", False),
        ("S-1-15-20-1", False),  # the text only begins like a package SID
        ("S-1-15-30-1", False),
        ("S-1-15-1-1", False),
        ("S-1-1-0", False),  # Everyone
        ("S-1-5-11", False),  # Authenticated Users
        ("S-1-5-32-545", False),  # Users
        ("S-1-5-21-1-2-3-1001", False),  # a local user
        ("", False),
    ],
)
def test_only_package_and_capability_sids_are_app_container_sids(sid, expected):
    assert team_windows._app_container(sid) is expected


@pytest.mark.parametrize("sid", [CAPABILITY, PACKAGE])
def test_app_container_write_grant_on_a_user_data_parent_is_not_another_principal(tmp_path, sid):
    parent = tmp_path / "parent"
    team_windows.secure_directory(parent)
    _grant(parent, sid, "(F)")
    # Strict callers (the Git executable chain) still refuse it.
    with pytest.raises(ValueError, match="writable by another principal"):
        team_windows._assert_system_path(parent, _trusted(), team_windows._WRITE_RIGHTS)
    team_windows._assert_system_path(parent, _trusted(), team_windows._WRITE_RIGHTS, app_containers=True)


def test_another_users_write_grant_on_a_user_data_parent_is_still_refused(tmp_path):
    parent = tmp_path / "parent"
    team_windows.secure_directory(parent)
    _grant(parent, CAPABILITY, "(F)")
    _grant(parent, EVERYONE, "(W)")
    with pytest.raises(ValueError, match="writable by another principal"):
        team_windows._assert_system_path(parent, _trusted(), team_windows._WRITE_RIGHTS, app_containers=True)


@pytest.mark.parametrize("sid", [CAPABILITY, PACKAGE])
def test_known_folder_may_carry_an_app_container_grant_and_the_mailbox_may_not(tmp_path, sid):
    folder = tmp_path / "Local"
    team_windows.secure_directory(folder)
    _grant(folder, sid, "(OI)(CI)(F)")
    with pytest.raises(ValueError, match="another Windows principal"):
        team_windows.validate_private(folder)
    team_windows.validate_private(folder, known_folder=True)


def test_known_folder_with_another_users_read_grant_is_still_refused(tmp_path):
    folder = tmp_path / "Local"
    team_windows.secure_directory(folder)
    _grant(folder, CAPABILITY, "(OI)(CI)(F)")
    _grant(folder, EVERYONE, "(R)")
    with pytest.raises(ValueError, match="another Windows principal"):
        team_windows.validate_private(folder, known_folder=True)


def test_store_root_under_such_a_known_folder_is_created_private(tmp_path, monkeypatch):
    local = tmp_path / "Local"
    team_windows.secure_directory(local)
    _grant(local, CAPABILITY, "(OI)(CI)(F)")
    monkeypatch.setattr(team_windows, "_known_folder", lambda _: local)
    root = team_windows.user_store_root()
    assert root.parent == local and root.is_dir()
    team_windows.validate_private(root)  # strict: the mailbox inherits no app-container grant
    _, grants = team_windows._security(root)
    assert not any(team_windows._app_container(sid) for _, _, sid in grants)
    assert team_windows.user_store_root(create=False) == root


def test_only_the_user_data_chain_is_checked_with_the_app_container_rule(monkeypatch):
    """A writable Program Files chain would let sandboxed code replace the Git the transport runs."""
    seen = []
    monkeypatch.setattr(
        team_windows, "_assert_system_path",
        lambda path, trusted, forbidden, *, app_containers=False: seen.append(app_containers),
    )
    team_windows._known_folder(team_windows._PROGRAM_FILES)
    assert seen and not any(seen)
    seen.clear()
    team_windows._known_folder(team_windows._LOCAL_APP_DATA)
    assert seen and all(seen)


def test_store_root_resolves_in_the_real_profile():
    """The real entry: this user's own LocalAppData, with whatever its apps granted on it."""
    root = team_windows.user_store_root(create=False)
    assert root.name == "PipelineDesktopTeam" and root.is_absolute()
