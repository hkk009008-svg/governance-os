"""safe_io: byte-exact, link-refusing file I/O and one exclusive lock."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

import safe_io


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")


def test_read_returns_exact_bytes_including_crlf_and_ctrl_z(tmp_path: Path) -> None:
    # A text-mode descriptor on Windows would turn CRLF into LF and stop at
    # 0x1A; formal artifacts are compared byte for byte with Git blobs.
    raw = b"line\r\nnext\n\x1atail\n"
    (tmp_path / "a.md").write_bytes(raw)
    assert safe_io.read_regular_bytes(tmp_path, "a.md", max_bytes=1024) == raw


def test_read_refuses_oversized_and_non_regular_files(tmp_path: Path) -> None:
    (tmp_path / "big.md").write_bytes(b"x" * 11)
    (tmp_path / "dir").mkdir()
    with pytest.raises(safe_io.SafeIOError, match="bounded regular file"):
        safe_io.read_regular_bytes(tmp_path, "big.md", max_bytes=10)
    with pytest.raises((safe_io.SafeIOError, OSError)):
        safe_io.read_regular_bytes(tmp_path, "dir", max_bytes=10)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX")
def test_read_refuses_a_fifo_instead_of_waiting_for_a_writer(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe.md")
    outcome: list[BaseException] = []

    def read() -> None:
        try:
            safe_io.read_regular_bytes(tmp_path, "pipe.md", max_bytes=10)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout=10)
    if reader.is_alive():
        # Release the blocked open so the daemon thread can finish.
        os.close(os.open(tmp_path / "pipe.md", os.O_WRONLY | os.O_NONBLOCK))
        pytest.fail("opening a FIFO waited for a writer")
    assert len(outcome) == 1 and isinstance(outcome[0], safe_io.SafeIOError)


def test_read_refuses_a_final_symlink(tmp_path: Path) -> None:
    (tmp_path / "real.md").write_bytes(b"real\n")
    _symlink_or_skip(tmp_path / "link.md", tmp_path / "real.md")
    with pytest.raises((safe_io.SafeIOError, OSError)):
        safe_io.read_regular_bytes(tmp_path, "link.md", max_bytes=1024)


def test_read_refuses_a_symlinked_parent(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.md").write_bytes(b"a\n")
    _symlink_or_skip(tmp_path / "linked", real)
    with pytest.raises(safe_io.SafeIOError, match="traverses a symlink"):
        safe_io.read_regular_bytes(tmp_path, "linked/a.md", max_bytes=1024)


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows reparse point")
def test_read_refuses_a_junction_parent_on_windows(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.md").write_bytes(b"a\n")
    junction = tmp_path / "junction"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
        check=True, capture_output=True,
    )
    assert junction.exists() and not junction.is_symlink()  # pathlib misses it
    with pytest.raises(safe_io.SafeIOError, match="traverses a symlink"):
        safe_io.read_regular_bytes(tmp_path, "junction/a.md", max_bytes=1024)


def test_create_exclusive_writes_exact_bytes_once(tmp_path: Path) -> None:
    target = tmp_path / "new.md"
    safe_io.create_exclusive(target, b"a\nb\r\n")
    assert target.read_bytes() == b"a\nb\r\n"
    with pytest.raises(FileExistsError):
        safe_io.create_exclusive(target, b"other")
    assert target.read_bytes() == b"a\nb\r\n"


def test_create_exclusive_never_writes_through_a_symlink(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep\n")
    _symlink_or_skip(tmp_path / "trap.md", victim)
    # POSIX refuses inside os.open (O_EXCL meets the link); Windows has no
    # O_NOFOLLOW, so the link is refused before opening, with SafeIOError.
    with pytest.raises((safe_io.SafeIOError, OSError)):
        safe_io.create_exclusive(tmp_path / "trap.md", b"overwrite")
    assert victim.read_bytes() == b"keep\n"


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows reparse point")
def test_create_exclusive_refuses_a_junction_before_opening_on_windows(tmp_path: Path) -> None:
    # Creating a junction needs no privilege, so this runs where symlinks skip.
    real = tmp_path / "real"
    real.mkdir()
    junction = tmp_path / "trap.md"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(real)],
        check=True, capture_output=True,
    )
    with pytest.raises(safe_io.SafeIOError, match="is a link"):
        safe_io.create_exclusive(junction, b"overwrite")
    assert list(real.iterdir()) == []


def test_exclusive_lock_serializes_holders(tmp_path: Path) -> None:
    lock = tmp_path / "writer.lock"
    holding = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()

    def first() -> None:
        with safe_io.exclusive_lock(lock):
            holding.set()
            release.wait(10)

    def second() -> None:
        with safe_io.exclusive_lock(lock):
            second_entered.set()

    one = threading.Thread(target=first)
    one.start()
    assert holding.wait(10)
    two = threading.Thread(target=second)
    two.start()
    # Known positive for the instrument: the waiter does get in once released.
    assert not second_entered.wait(0.5), "second holder entered a held lock"
    release.set()
    one.join(10)
    assert second_entered.wait(10)
    two.join(10)


def test_exclusive_lock_refuses_a_symlinked_lock(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep\n")
    _symlink_or_skip(tmp_path / "writer.lock", victim)
    with pytest.raises((safe_io.SafeIOError, OSError)):
        with safe_io.exclusive_lock(tmp_path / "writer.lock"):
            pass
    assert victim.read_bytes() == b"keep\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_lock_file_is_owner_only_on_posix(tmp_path: Path) -> None:
    lock = tmp_path / "writer.lock"
    with safe_io.exclusive_lock(lock):
        pass
    assert lock.stat().st_mode & 0o777 == 0o600
