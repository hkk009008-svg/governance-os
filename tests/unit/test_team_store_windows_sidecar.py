"""SQLite sidecars of the Windows mailbox while another connection removes them.

SQLite can remove a WAL, SHM or journal as the mailbox checks it. On Windows, a
zero link count can also mean that lstat could not read file-handle information.
"""
from __future__ import annotations

import ctypes
import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace

import pytest

import team
import team_store
import team_windows
from team_test_support import repo_factory as repo_factory, team_repo as team_repo


pytestmark = pytest.mark.skipif(os.name != "nt", reason="the Windows store check")

SIDECARS = ("-wal", "-shm", "-journal")


def _report_links(monkeypatch: pytest.MonkeyPatch, sidecar: Path, counts: Iterable[int]) -> None:
    real_lstat = Path.lstat
    links = iter(counts)

    def lstat(path: Path):
        observed = real_lstat(path)
        if path == sidecar:
            return SimpleNamespace(
                st_mode=observed.st_mode, st_nlink=next(links, observed.st_nlink),
                st_file_attributes=observed.st_file_attributes,
            )
        return observed

    monkeypatch.setattr(Path, "lstat", lstat)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_unlinked_sidecar_snapshot_is_a_safe_close_race(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    def closing():
        sidecar.unlink()
        yield 0

    _report_links(monkeypatch, sidecar, closing())

    assert team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_existing_sidecar_with_persistently_unknown_link_count_is_refused(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    _report_links(monkeypatch, sidecar, repeat(0))

    with pytest.raises(team.TeamError, match="link count"):
        team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_transient_zero_requires_normal_acl_check_of_remaining_sidecar(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    _report_links(monkeypatch, sidecar, (0,))
    _fail_access_check(monkeypatch, sidecar, ValueError("private ACL refused"), remove=False)

    with pytest.raises(ValueError, match="private ACL refused"):
        team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_sidecar_with_one_name_is_still_checked(team_repo: Path, suffix: str) -> None:
    member = team.Team(team_repo, "codex")
    Path(f"{member.store_path}{suffix}").write_bytes(b"")

    assert team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_sidecar_with_a_second_name_is_refused(team_repo: Path, tmp_path: Path, suffix: str) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    os.link(sidecar, tmp_path / "second-name")

    with pytest.raises(team.TeamError, match="one filesystem name"):
        team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_sidecar_reported_with_two_links_is_refused(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    _report_links(monkeypatch, sidecar, (2,))

    with pytest.raises(team.TeamError, match="one filesystem name"):
        team_store._validate_store_path(member.common_dir, member.store_path)


def _fail_access_check(
    monkeypatch: pytest.MonkeyPatch, sidecar: Path, error: Exception, *, remove: bool
) -> None:
    real = team_windows.validate_private

    def validate(path, **options):
        if Path(path) == sidecar:
            if remove:
                sidecar.unlink()
            raise error
        return real(path, **options)

    monkeypatch.setattr(team_windows, "validate_private", validate)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_sidecar_removed_while_its_access_list_is_read_is_a_safe_close_race(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """Observed under parallel writers: reading the access list of a sidecar that has just
    been removed fails with "element not found" (1168), which is not FileNotFoundError."""
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    _fail_access_check(monkeypatch, sidecar, ctypes.WinError(1168), remove=True)

    assert team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_os_error_on_a_sidecar_that_is_still_there_is_not_excused(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    _fail_access_check(monkeypatch, sidecar, ctypes.WinError(1168), remove=False)

    with pytest.raises(OSError) as caught:
        team_store._validate_store_path(member.common_dir, member.store_path)
    assert caught.value.winerror == 1168


@pytest.mark.parametrize("suffix", SIDECARS)
def test_access_error_followed_by_persistent_zero_is_refused(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    _report_links(monkeypatch, sidecar, chain((1,), repeat(0)))
    _fail_access_check(monkeypatch, sidecar, ctypes.WinError(1168), remove=False)

    with pytest.raises((team.TeamError, OSError)):
        team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("suffix", SIDECARS)
def test_refused_sidecar_is_not_excused_by_its_removal(
    team_repo: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    member = team.Team(team_repo, "codex")
    sidecar = Path(f"{member.store_path}{suffix}")
    sidecar.write_bytes(b"")
    refusal = ValueError("private team storage grants access to another Windows principal")
    _fail_access_check(monkeypatch, sidecar, refusal, remove=True)

    with pytest.raises(ValueError, match="another Windows principal"):
        team_store._validate_store_path(member.common_dir, member.store_path)


@pytest.mark.parametrize("attempt", range(6))
def test_writers_in_parallel_never_meet_a_false_sidecar_refusal(team_repo: Path, attempt: int) -> None:
    """The real entry: two apps that send at the same time. Repeated, because it is a race."""

    def send(index: int) -> int:
        member = "codex" if index % 2 else "agy"
        return team.Team(team_repo, member).send(
            "claude", f"parallel-{attempt}-{index}", idempotency_key=f"p-{attempt}-{index}"
        )["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(send, range(80)))

    assert len(set(ids)) == 80
