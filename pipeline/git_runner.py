#!/usr/bin/env python3
"""One Git subprocess environment policy, applied per call.

Before this seam existed, at least nine modules each built their own Git
environment: some stripped every ``GIT_*`` variable, some stripped only
``GIT_INDEX_FILE``, and several inherited the ambient environment unchanged,
so ``GIT_DIR`` or a leaked index could silently retarget a gate. None pinned
repository discovery, so a non-repository root (for example a scratch
directory inside a real checkout) walked up and confidently answered with the
*enclosing* repository's state.

Two explicit modes:

- :func:`authority_env` — hermetic. Fixed ``PATH`` and C locale, isolated
  HOME/XDG, no inherited ``GIT_*``, no user/system config, prompts disabled.
  For validators and gates whose answers grant or deny authority.
- :func:`dashboard_env` — best-effort. Inherits the caller's environment
  (credential helpers, ssh-agent, proxies keep working) minus the variables
  that can retarget which repository, index, or config answers. For
  read-only status and metrics surfaces.

Both modes pin repository discovery to the requested root via
``GIT_CEILING_DIRECTORIES``: a root that is not itself a repository (or a
linked worktree) answers "not a repository" instead of escaping upward.

The formal writer has additional index-safety checks of its own; this module
provides the shared subprocess environment for all repository Git calls.
"""

from __future__ import annotations

import functools
import os
import struct
import subprocess
from pathlib import Path

# Variables that change WHICH repository/index a git command answers for.
# These are stripped everywhere: no legitimate caller retargets a governance
# git call through the ambient environment.
REPO_RETARGETING_GIT_VARS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_DIR",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_WORK_TREE",
)

# Config-selection variables additionally change WHAT configuration answers
# (aliases, hooksPath). Both modes strip them.
CONFIG_GIT_VARS = (
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_SYSTEM",
)

RETARGETING_GIT_VARS = tuple(sorted(REPO_RETARGETING_GIT_VARS + CONFIG_GIT_VARS))

# HOME and XDG_CONFIG_HOME still select files Git reads after the global config
# is disabled (``$XDG_CONFIG_HOME/git/attributes`` and ``.../git/ignore``). On
# POSIX they point at a root-owned empty or absent absolute directory. On
# Windows "/nonexistent" would be drive-relative and creatable by any local
# user, so they point beneath the NUL device, where nothing can exist.
if os.name == "nt":
    _ISOLATED_HOME = os.devnull
else:
    _ISOLATED_HOME = "/var/empty" if os.path.isdir("/var/empty") else "/nonexistent"


def _ceiling(root: Path) -> str:
    # Discovery starting inside ``root`` may find ``root`` itself but must
    # not ascend past it. git excludes the listed directory and everything
    # above it, so the parent is the correct pin.
    return str(Path(root).resolve().parent)


def authority_env(root: Path) -> dict[str, str]:
    """Hermetic environment for authority-bearing git reads/writes."""

    return {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "LC_ALL": "C",
        "LANGUAGE": "C",
        "HOME": _ISOLATED_HOME,
        "XDG_CONFIG_HOME": _ISOLATED_HOME,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CEILING_DIRECTORIES": _ceiling(root),
    }


def dashboard_env(root: Path) -> dict[str, str]:
    """Best-effort environment for read-only dashboard/metrics git reads."""

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in RETARGETING_GIT_VARS
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env.update(
        {
            "LANG": "C",
            "LC_ALL": "C",
            "LANGUAGE": "C",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CEILING_DIRECTORIES": _ceiling(root),
        }
    )
    return env


@functools.cache
def _windows_git() -> str:
    import team_windows

    return team_windows.repository_git()


def git_program() -> str:
    """The Git executable every repository call runs.

    On Windows, a bare ``git`` lets CreateProcess search the Python
    executable's directory and the current directory before ``PATH``, and the
    ``PATH`` it searches is the caller's, not the one in ``env``. A ``git.exe``
    at the checkout root would then answer every gate. Windows therefore runs
    the system Git for Windows by absolute path, validated as unwritable by
    other users, as the team transport does. On POSIX, ``git`` is looked up in
    the call's own ``PATH``, which authority mode fixes to ``/usr/bin:/bin``.
    """

    if os.name != "nt":
        return "git"
    try:
        return _windows_git()
    except (OSError, ValueError) as exc:
        hint = ""
        if struct.calcsize("P") == 4 and os.environ.get("PROCESSOR_ARCHITEW6432"):
            hint = (
                "; this 32-bit Python sees Program Files as Program Files (x86), "
                "so use a 64-bit Python"
            )
        # Callers already treat a missing Git as an OSError.
        raise FileNotFoundError(f"{exc}{hint}") from exc


def run_git(
    root: Path,
    args: list[str] | tuple[str, ...],
    *,
    mode: str = "authority",
    check: bool = False,
    timeout: int = 120,
    text: bool = False,
    input_data: str | bytes | None = None,
    encoding: str | None = None,
) -> subprocess.CompletedProcess:
    """Run one git command rooted at ``root`` under the selected policy.

    Text output is decoded as UTF-8, the encoding Git uses for paths, log
    messages, and formal artifacts, never the process locale. Bytes that are
    not UTF-8 (a hook printing in the console code page) become U+FFFD: strict
    decoding fails inside subprocess's Windows reader thread, which then
    returns ``None`` for that stream instead of raising.
    """

    errors = None
    if text and encoding is None:
        encoding = "utf-8"
        errors = "replace"
        if isinstance(input_data, str):
            # "replace" would also turn unencodable input into "?": refuse it.
            input_data.encode(encoding)
    if mode == "authority":
        env = authority_env(root)
    elif mode == "dashboard":
        env = dashboard_env(root)
    else:
        raise ValueError(f"unknown git_runner mode {mode!r}")
    # Without core.longpaths, Git for Windows refuses a `<commit>:<path>`
    # argument once the checkout path and the name pass MAX_PATH together.
    longpaths = ("-c", "core.longpaths=true") if os.name == "nt" else ()
    return subprocess.run(
        [git_program(), *longpaths, "--no-replace-objects", "-C", str(root), *args],
        env=env,
        capture_output=True,
        check=check,
        timeout=timeout,
        text=text,
        input=input_data,
        encoding=encoding,
        errors=errors,
    )
