#!/usr/bin/env python3
"""Byte-exact, link-refusing file I/O and one exclusive lock, on POSIX and Windows.

Formal artifacts are compared byte for byte with Git blobs, so every read and
write here is binary: ``os.O_BINARY`` stops the Windows C runtime from turning
CRLF into LF (and stopping at 0x1A) behind the caller's back. Links are
refused rather than followed. POSIX gets that from ``O_NOFOLLOW``; Windows has
no such flag, so a path is ``lstat``-ed first, symlinks and other reparse
points (junctions included) are refused, and the opened handle must still be
the same file afterwards.

The lock is ``flock(LOCK_EX)`` on POSIX and a blocking ``LockFileEx``
exclusive lock on Windows: both wait for the holder and both are released when
the descriptor closes, so the fixed writer has one serialization point on
every platform. There is no no-op fallback.

Violations raise :class:`SafeIOError` (a ``ValueError``); callers translate it
into their own error type.
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path, PurePosixPath
from typing import Iterator

O_BINARY = getattr(os, "O_BINARY", 0)
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

# O_NONBLOCK: opening a FIFO for reading would otherwise wait for a writer
# before the regular-file check could refuse it. Regular files ignore it.
READ_FLAGS = os.O_RDONLY | O_BINARY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK
CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY | O_CLOEXEC | O_NOFOLLOW
LOCK_FLAGS = os.O_RDWR | os.O_CREAT | O_BINARY | O_CLOEXEC | O_NOFOLLOW


class SafeIOError(ValueError):
    """A path or file failed a link, type, size, or stability check."""


def is_link(info: os.stat_result) -> bool:
    """True for a symlink, or for any Windows reparse point such as a junction."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _same_file(first: os.stat_result, second: os.stat_result) -> bool:
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def open_nofollow(path: Path | str, flags: int = READ_FLAGS, mode: int = 0o600) -> int:
    """Open ``path`` without following a final-component link.

    On Windows an existing path is ``lstat``-ed first and the opened handle
    must be that same file; a path created by this call (``O_EXCL``) has no
    earlier identity and is checked after opening only.
    """
    path = os.fspath(path)
    before = None
    if os.name == "nt":
        try:
            before = os.lstat(path)
        except FileNotFoundError:
            if not flags & os.O_CREAT:
                raise
        else:
            if is_link(before):
                raise SafeIOError(f"{path} is a link")
    descriptor = os.open(path, flags, mode)
    try:
        if os.name == "nt":
            after = os.lstat(path)
            if is_link(after) or not _same_file(after, os.fstat(descriptor)):
                raise SafeIOError(f"{path} changed while opening")
            if before is not None and not _same_file(before, after):
                raise SafeIOError(f"{path} changed while opening")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def reject_linked_parents(root: Path, relative: str) -> None:
    """Refuse a repository-relative path whose directories traverse a link."""
    current = Path(root).resolve()
    for component in PurePosixPath(relative).parts[:-1]:
        current /= component
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return
        if is_link(info):
            raise SafeIOError("artifact path traverses a symlink")


def read_regular_bytes(root: Path, relative: str, *, max_bytes: int) -> bytes:
    """Return the exact bytes of one bounded regular file under ``root``.

    Raises :class:`SafeIOError` for a linked path, a non-regular or oversized
    file, or a file that changed size or identity while it was read.
    """
    reject_linked_parents(root, relative)
    descriptor = open_nofollow(Path(root) / relative)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > max_bytes:
            raise SafeIOError("artifact is not one bounded regular file")
        chunks = []
        remaining = before.st_size + 1
        while remaining > 0:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(descriptor)
        if len(raw) != before.st_size or not _same_file(before, after) or (
            before.st_size != after.st_size
        ):
            raise SafeIOError("artifact changed while reading")
        return raw
    finally:
        os.close(descriptor)


def write_all(descriptor: int, data: bytes) -> None:
    """Write every byte or raise; a zero-length write is an error, not a loop."""
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("write made no progress")
        view = view[written:]


def create_exclusive(path: Path | str, data: bytes, mode: int = 0o600) -> None:
    """Create a new file holding exactly ``data`` and flush it to disk.

    Raises ``FileExistsError`` if anything already exists at ``path``. On
    Windows an existing link or junction there is refused before opening,
    with ``SafeIOError``.
    """
    descriptor = open_nofollow(path, CREATE_FLAGS, mode)
    try:
        write_all(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def restrict_to_owner(descriptor: int) -> None:
    """Set mode 0600 on POSIX; Windows access is governed by inherited ACLs."""
    if os.name != "nt":
        os.fchmod(descriptor, 0o600)


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_EXCLUSIVE_LOCK = 0x2

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _LockFileEx = _kernel32.LockFileEx
    _LockFileEx.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
    )
    _LockFileEx.restype = wintypes.BOOL
    _UnlockFileEx = _kernel32.UnlockFileEx
    _UnlockFileEx.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_Overlapped),
    )
    _UnlockFileEx.restype = wintypes.BOOL

    def _lock(descriptor: int) -> None:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(descriptor))
        overlapped = _Overlapped()
        if not _LockFileEx(
            handle, _LOCKFILE_EXCLUSIVE_LOCK, 0, 0xFFFFFFFF, 0xFFFFFFFF,
            ctypes.byref(overlapped),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def _unlock(descriptor: int) -> None:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(descriptor))
        overlapped = _Overlapped()
        if not _UnlockFileEx(handle, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(overlapped)):
            raise ctypes.WinError(ctypes.get_last_error())

else:
    import fcntl

    def _lock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_EX)

    def _unlock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextlib.contextmanager
def exclusive_lock(path: Path | str) -> Iterator[None]:
    """Hold an exclusive, blocking lock on the regular file at ``path``.

    The file is created owner-only if absent and is never followed through a
    link. The lock is released before the descriptor closes.
    """
    descriptor = open_nofollow(path, LOCK_FLAGS, 0o600)
    try:
        restrict_to_owner(descriptor)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise SafeIOError("lock is not a regular file")
        _lock(descriptor)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)
