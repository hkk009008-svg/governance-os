"""Native Windows filesystem checks for the private desktop-team mailbox."""
from __future__ import annotations

import ctypes
import stat
import sys
from ctypes import wintypes
from functools import cache
from pathlib import Path
from uuid import UUID


_SYSTEM = "S-1-5-18"
_ADMINS = "S-1-5-32-544"
_CREATOR_OWNER = "S-1-3-0"
_CREATOR_GROUP = "S-1-3-1"
_OWNER_RIGHTS = "S-1-3-4"
_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
_LOCAL_APP_DATA = "F1B32785-6FBA-4FCF-9D55-7B8E7F157091"
_PROGRAM_FILES = "905E63B6-C1BF-494E-B29C-65B732D3D21A"
_P = ctypes.c_void_p
_PP = ctypes.POINTER(_P)
_DWORD = wintypes.DWORD
# Generic write/all, ownership/ACL/deletion and file/directory modification rights.
_WRITE_RIGHTS = 0x50000000 | 0x000D0000 | 0x00000156
# Win32 FILE_GENERIC_READ, FILE_GENERIC_WRITE, FILE_GENERIC_EXECUTE, and FILE_ALL_ACCESS.
_FILE_READ = 0x00120089
_FILE_WRITE = 0x00120116
_FILE_EXECUTE = 0x001200A0
_FILE_ALL = 0x001F01FF
_FILE_READ_WRITE = _FILE_READ | _FILE_WRITE


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", _P), ("attributes", _DWORD)]


class _TokenGroupsHeader(ctypes.Structure):
    _fields_ = [("count", _DWORD), ("first", _SidAndAttributes)]


@cache
def _api(library, name, result, *arguments):
    function = getattr(ctypes.WinDLL(library, use_last_error=True), name)
    function.argtypes = arguments
    function.restype = result
    return function


def _require(success):
    if not success:
        raise ctypes.WinError(ctypes.get_last_error())


def _free_local(pointer):
    _api("kernel32", "LocalFree", _P, _P)(pointer)


def _sid_string(sid) -> str:
    text = _P()
    _require(_api("advapi32", "ConvertSidToStringSidW", wintypes.BOOL, _P, _PP)(
        sid, ctypes.byref(text)
    ))
    try:
        return ctypes.wstring_at(text)
    finally:
        _free_local(text)


@cache
def _current_user() -> tuple[str, bool]:
    token = _P()
    process = _api("kernel32", "GetCurrentProcess", _P)()
    _require(_api("advapi32", "OpenProcessToken", wintypes.BOOL, _P, _DWORD, _PP)(
        process, 0x0008, ctypes.byref(token)  # TOKEN_QUERY
    ))
    get_info = _api("advapi32", "GetTokenInformation", wintypes.BOOL,
                    _P, ctypes.c_int, _P, _DWORD, ctypes.POINTER(_DWORD))
    try:
        size = _DWORD()
        get_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise ctypes.WinError(ctypes.get_last_error())
        user = ctypes.create_string_buffer(size.value)
        _require(get_info(token, 1, user, size, ctypes.byref(size)))
        sid = _sid_string(_P.from_buffer(user))
        elevated = _DWORD()
        _require(get_info(token, 20, ctypes.byref(elevated), ctypes.sizeof(elevated),
                          ctypes.byref(size)))  # TokenElevation
        return sid, bool(elevated.value)
    finally:
        _api("kernel32", "CloseHandle", wintypes.BOOL, _P)(token)


@cache
def _elevation_type() -> int:
    """TokenElevationType: 1 no split token, 2 UAC-elevated full token, 3 limited token."""
    token = _P()
    process = _api("kernel32", "GetCurrentProcess", _P)()
    _require(_api("advapi32", "OpenProcessToken", wintypes.BOOL, _P, _DWORD, _PP)(
        process, 0x0008, ctypes.byref(token)  # TOKEN_QUERY
    ))
    get_info = _api("advapi32", "GetTokenInformation", wintypes.BOOL,
                    _P, ctypes.c_int, _P, _DWORD, ctypes.POINTER(_DWORD))
    try:
        value, size = _DWORD(), _DWORD()
        _require(get_info(token, 18, ctypes.byref(value), ctypes.sizeof(value),
                          ctypes.byref(size)))  # TokenElevationType
        return value.value
    finally:
        _api("kernel32", "CloseHandle", wintypes.BOOL, _P)(token)


def _known_folder(folder_id: str) -> Path:
    guid = ctypes.create_string_buffer(UUID(folder_id).bytes_le, 16)
    text = _P()
    result = _api("shell32", "SHGetKnownFolderPath", wintypes.LONG,
                  _P, _DWORD, _P, _PP)(guid, 0, None, ctypes.byref(text))
    try:
        if result:
            raise OSError(f"Windows known folder unavailable (HRESULT {result:#x})")
        folder = Path(ctypes.wstring_at(text))
        if not folder.is_absolute() or folder.drive.startswith("\\\\"):
            raise ValueError("team transport requires a local Windows known folder")
        if _api("kernel32", "GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)(folder.anchor) != 3:
            raise ValueError("team transport known folder must be on a local fixed drive")
        for part in (*reversed(folder.parents), folder):
            if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("team transport known folder contains a reparse point")
        # Verify the existing parent chain cannot be replaced by another user.
        # Normal drive roots let users create sibling directories (FILE_ADD_SUBDIRECTORY).
        # User data folders can also have package or capability grants. Windows
        # checks the user's rights as well as the AppContainer's rights.
        trusted = {_SYSTEM, _ADMINS, _INSTALLER, _current_user()[0]}
        for part in folder.parents:
            _assert_system_path(part, trusted, _WRITE_RIGHTS & ~0x0004,
                                app_containers=folder_id == _LOCAL_APP_DATA)
        return folder
    finally:
        _api("ole32", "CoTaskMemFree", None, _P)(text)


def _read_token_groups(token, info_class: int, *, attr_mask: int | None) -> set[str]:
    get_info = _api("advapi32", "GetTokenInformation", wintypes.BOOL,
                    _P, ctypes.c_int, _P, _DWORD, ctypes.POINTER(_DWORD))
    size = _DWORD()
    get_info(token, info_class, None, 0, ctypes.byref(size))
    if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(size.value)
    _require(get_info(token, info_class, buf, size, ctypes.byref(size)))
    count = _DWORD.from_buffer(buf).value
    if not count:
        return set()
    entries = (_SidAndAttributes * count).from_address(
        ctypes.addressof(buf) + _TokenGroupsHeader.first.offset
    )
    return {
        _sid_string(entry.sid)
        for entry in entries
        if attr_mask is None or (entry.attributes & attr_mask)
    }


@cache
def _token_security() -> tuple[frozenset[str], frozenset[str] | None]:
    """Return (deny_sids, restricted_sids_or_None) for the current process token."""
    token = _P()
    process = _api("kernel32", "GetCurrentProcess", _P)()
    _require(_api("advapi32", "OpenProcessToken", wintypes.BOOL, _P, _DWORD, _PP)(
        process, 0x0008, ctypes.byref(token)  # TOKEN_QUERY
    ))
    try:
        # SE_GROUP_ENABLED (0x04) | SE_GROUP_USE_FOR_DENY_ONLY (0x10).
        sids = _read_token_groups(token, 2, attr_mask=0x00000014)
        restricted = None
        if _api("advapi32", "IsTokenRestricted", wintypes.BOOL, _P)(token):
            restricted_set = _read_token_groups(token, 11, attr_mask=None)  # TokenRestrictedSids
            sids |= restricted_set
            restricted = frozenset(restricted_set)
        return frozenset(sids), restricted
    finally:
        _api("kernel32", "CloseHandle", wintypes.BOOL, _P)(token)


def _dacl(path: Path, *, owner_only: bool = False) -> tuple[str, list[tuple[int, int, int, str]]]:
    """Read the owner and ordered (kind, flags, mask, sid) ACEs. Fail closed on unknown ACE forms."""
    owner, dacl, descriptor = _P(), _P(), _P()
    status = _api("advapi32", "GetNamedSecurityInfoW", _DWORD, wintypes.LPCWSTR,
                  ctypes.c_int, _DWORD, _PP, _PP, _PP, _PP, _PP)(
        str(path), 1, 0x1 if owner_only else 0x5, ctypes.byref(owner), None,
        None if owner_only else ctypes.byref(dacl), None, ctypes.byref(descriptor),
    )  # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    if status:
        raise ctypes.WinError(status)
    try:
        if not owner:
            raise ValueError("team transport requires a Windows owner")
        if owner_only:
            return _sid_string(owner), []
        if not dacl:
            raise ValueError("team transport requires an owner and a non-null DACL")
        count = ctypes.c_ushort.from_address(dacl.value + 4).value  # ACL.AceCount
        get_ace = _api("advapi32", "GetAce", wintypes.BOOL, _P, _DWORD, _PP)
        aces = []
        for index in range(count):
            address = _P()
            _require(get_ace(dacl, index, ctypes.byref(address)))
            kind, flags = ctypes.string_at(address, 2)  # ACE_HEADER
            if kind not in (0, 1):  # ACCESS_ALLOWED_ACE (0) and ACCESS_DENIED_ACE (1).
                raise ValueError("team transport cannot validate this Windows ACL entry")
            mask = _DWORD.from_address(address.value + 4).value
            aces.append((kind, flags, mask, _sid_string(address.value + 8)))
        return _sid_string(owner), aces
    finally:
        _free_local(descriptor)


def _security(path: Path, *, owner_only: bool = False) -> tuple[str, list[tuple[int, int, str]]]:
    """Read the owner and all allow grants. Fail closed on unknown ACE forms."""
    owner, aces = _dacl(path, owner_only=owner_only)
    return owner, [(flags, mask, sid) for kind, flags, mask, sid in aces if kind == 0]


_DEFAULT_SECURITY = _security


def _assert_user_owner(owner: str) -> str:
    user, elevated = _current_user()
    if owner != user and not (owner == _ADMINS and elevated and _elevation_type() != 2):
        raise ValueError("team transport path must be owned by the current Windows user")
    return user


def _app_container(sid: str) -> bool:
    """A package (S-1-15-2) or capability (S-1-15-3) SID. It names no Windows user.

    Windows evaluates such an entry only for a lowbox token, and gives that token no more
    than its own user is granted. So the entry cannot give another user access.
    """
    return sid.startswith(("S-1-15-2-", "S-1-15-3-"))


def _assert_system_path(
    path: Path, trusted: set[str], forbidden: int, *, app_containers: bool = False
) -> None:
    owner, grants = _security(path)
    if owner not in trusted or any(
        not (flags & 0x08) and mask & forbidden and sid not in (trusted | {_OWNER_RIGHTS})
        and not (app_containers and _app_container(sid))
        for flags, mask, sid in grants
    ):
        raise ValueError("Windows system path is writable by another principal")


def _map_file_mask(mask: int) -> int:
    if mask & 0x10000000:
        mask |= _FILE_ALL
    if mask & 0x80000000:
        mask |= _FILE_READ
    if mask & 0x40000000:
        mask |= _FILE_WRITE
    if mask & 0x20000000:
        mask |= _FILE_EXECUTE
    return mask


def _has_direct_access(
    aces: list[tuple[int, int, int, str]],
    allow_sids: set[str],
    deny_sids: set[str],
) -> bool:
    """Evaluate effective FILE_GENERIC_READ | FILE_GENERIC_WRITE on this object in ACE order."""
    remaining = _FILE_READ_WRITE
    for kind, flags, mask, sid in aces:
        if flags & 0x08:  # INHERIT_ONLY_ACE does not apply to this object itself.
            continue
        mapped = _map_file_mask(mask)
        if kind == 1:
            if (sid in deny_sids or _app_container(sid)) and (mapped & remaining):
                return False
        elif kind == 0 and sid in allow_sids:
            remaining &= ~mapped
            if not remaining:
                return True
    return not remaining


def _has_inherited_child_access(
    aces: list[tuple[int, int, int, str]],
    allow_sids: set[str],
    deny_sids: set[str],
) -> bool:
    """Require propagatable owner read/write for child files and directories without denies."""
    child_denies = deny_sids | {_CREATOR_OWNER, _CREATOR_GROUP}
    file_allowed = 0
    dir_allowed = 0
    for kind, flags, mask, sid in aces:
        if not (flags & 0x03):
            continue
        mapped = _map_file_mask(mask)
        if kind == 1:
            if (sid in child_denies or _app_container(sid)) and (mapped & _FILE_READ_WRITE):
                return False
        elif kind == 0 and not (flags & 0x04) and sid in allow_sids:
            if flags & 0x01:
                file_allowed |= mapped
            if flags & 0x02:
                dir_allowed |= mapped
    return (
        (file_allowed & _FILE_READ_WRITE) == _FILE_READ_WRITE
        and (dir_allowed & _FILE_READ_WRITE) == _FILE_READ_WRITE
    )


def validate_private(path: Path, *, known_folder: bool = False) -> None:
    """Require a regular, non-reparse object private to this user and OS administrators.

    ``known_folder`` is for the user's own LocalAppData only: an app-container entry there
    is not another principal. The mailbox under it gets its own DACL and stays strict.
    """
    path = Path(path)
    info = path.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("private team storage must not be a reparse point")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError("private team storage requires a regular file or directory")
    if _security is _DEFAULT_SECURITY:
        owner, aces = _dacl(path)
        grants = [(flags, mask, sid) for kind, flags, mask, sid in aces if kind == 0]
    else:
        owner, grants = _security(path)
        aces = [(0, flags, mask, sid) for flags, mask, sid in grants]
    user = _assert_user_owner(owner)
    _, elevated = _current_user()
    # Python's 0o700 DACL uses OWNER RIGHTS, which denotes the owner verified here.
    owner_allow_sids = {user, owner, _OWNER_RIGHTS}
    if elevated and _elevation_type() != 2:
        owner_allow_sids.add(_ADMINS)
    trusted = {user, owner, _ADMINS, _SYSTEM, _OWNER_RIGHTS}
    # Include inherit-only grants: SQLite's new WAL/SHM files inherit these.
    if any(
        mask and sid not in trusted and not (known_folder and _app_container(sid))
        for _, mask, sid in grants
    ):
        raise ValueError("private team storage grants access to another Windows principal")
    token_denies, restricted = _token_security()
    deny_sids = set(token_denies) | {user, owner, _OWNER_RIGHTS}
    allow_sets = [owner_allow_sids]
    if restricted is not None:
        # Windows runs a second independent access check against restricting SIDs alone.
        restricted_allow = set(restricted) & owner_allow_sids
        if owner in restricted:
            restricted_allow.add(_OWNER_RIGHTS)
        allow_sets.append(restricted_allow)
    for allow_sids in allow_sets:
        if not _has_direct_access(aces, allow_sids, deny_sids):
            raise ValueError("private team storage requires owner read/write access")
        if stat.S_ISDIR(info.st_mode) and not _has_inherited_child_access(
            aces, allow_sids, deny_sids
        ):
            raise ValueError("private team directory must pass its Windows ACL to child files and directories")


def validate_repository_owner(common_dir: Path) -> None:
    """Require this user's Git directory. Its contents are separate from the mailbox."""
    path = Path(common_dir)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("team repository common directory must be a real directory")
    owner, _ = _security(path, owner_only=True)
    _assert_user_owner(owner)


def validate_owned(path: Path, kind, *, private: bool = False):
    """Require a non-reparse path of ``kind`` owned by the current Windows user.

    ``private`` is the integrity rule of the POSIX ``mode & 0o022`` check: no other
    principal may modify, delete, or re-permission the path, while reading stays
    allowed. Inherit-only grants count, because new children receive them.
    """
    path = Path(path)
    info = path.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not kind(info.st_mode):
        raise ValueError(f"{path} is not an owned trusted path")
    owner, grants = _security(path, owner_only=not private)
    trusted = {_assert_user_owner(owner), _ADMINS, _SYSTEM, _OWNER_RIGHTS}
    if any(mask & _WRITE_RIGHTS and sid not in trusted for _, mask, sid in grants):
        raise ValueError(f"{path} grants write access to another Windows principal")
    return info


def _refuse_split_elevation() -> None:
    if _elevation_type() == 2:
        raise ValueError(
            "the desktop team mailbox cannot be opened from an elevated (Run as "
            "administrator) Windows process: files it creates would belong to "
            "Administrators and lock out this user's normal sessions; run it without "
            "elevation"
        )


def secure_directory(path: Path) -> None:
    """Create with a private inheritable DACL, or validate an existing directory."""
    path = Path(path)
    if sys.version_info < (3, 13):
        raise ValueError("private Windows team storage requires Python 3.13 or newer")
    _refuse_split_elevation()
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    validate_private(path)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("private team storage path must be a directory")


def user_store_root(*, create: bool = True) -> Path:
    """Return the current user's private transport root; optionally create it.

    A UAC-elevated process may not create or write the store: what it creates is
    owned by Administrators, which this user's normal sessions then refuse.
    """
    if create:
        _refuse_split_elevation()
    local = _known_folder(_LOCAL_APP_DATA)
    validate_private(local, known_folder=True)
    root = local / "PipelineDesktopTeam"
    if create:
        secure_directory(root)
    else:
        try:
            root.lstat()
        except FileNotFoundError:
            return root
        validate_private(root)
        if not root.is_dir():
            raise ValueError("private team storage path must be a directory")
    return root


def repository_git() -> str:
    """The system Git for Windows installation, independent of PATH and the checkout.

    ``Git/cmd/git.exe`` is a launcher that runs the architecture's ``bin/git.exe``,
    so both executables and their directories must be unwritable by other users.
    """
    base = _known_folder(_PROGRAM_FILES)
    git = base / "Git"
    executable = git / "cmd" / "git.exe"
    privileged = {_ADMINS, _SYSTEM, _INSTALLER}
    invalid = f"Pipeline requires a real system Git for Windows installation under {git}"
    # The launcher's MSYS2 environment: ucrt64 from Git for Windows 2.56, mingw64
    # before it, clangarm64 on ARM64, mingw32 for 32-bit builds. Every one present
    # is checked, so a directory an upgrade left behind cannot be the one the
    # launcher runs; Git's checked directory admits no other.
    machines = [
        git / name for name in ("ucrt64", "mingw64", "clangarm64", "mingw32")
        if (git / name / "bin" / "git.exe").exists()
    ]
    if not machines:
        raise ValueError(
            f"{invalid}: none of its ucrt64, mingw64, clangarm64, or mingw32 "
            "directories has bin\\git.exe"
        )
    executables = {executable, *(machine / "bin" / "git.exe" for machine in machines)}
    parts = [base, git, executable.parent, executable]
    for machine in machines:
        parts += [machine, machine / "bin", machine / "bin" / "git.exe"]
    for part in parts:
        info = part.lstat()
        expect_kind = stat.S_ISREG if part in executables else stat.S_ISDIR
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not expect_kind(info.st_mode):
            raise ValueError(f"{invalid}: {part} is a link or of the wrong kind")
        try:
            _assert_system_path(part, privileged, _WRITE_RIGHTS)
        except ValueError as exc:
            raise ValueError(f"{invalid}: {part}: {exc}") from exc
    return str(executable)
