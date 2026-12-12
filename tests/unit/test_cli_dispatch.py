from __future__ import annotations

import functools
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import cli


ROOT = Path(__file__).resolve().parents[2]


def _windows_shell() -> str | None:
    """Git for Windows' sh, whose MINGW uname selects bin/pipeline's Windows branch."""
    try:
        from team_windows import repository_git

        shell = Path(repository_git()).parents[1] / "bin/sh.exe"
    except (OSError, ValueError):
        return None
    return str(shell) if shell.is_file() else None


def launcher(tool_root: Path = ROOT) -> list[str] | None:
    """The command that runs ``tool_root``'s bin/pipeline on this host, or None.

    POSIX executes the script itself. Windows CreateProcess ignores shebangs,
    so the script goes through Git's sh; the path is passed with forward
    slashes because the script's ``dirname "$0"`` splits on ``/`` only.
    """
    if os.name != "nt":
        return [str(tool_root / "bin/pipeline")]
    shell = _windows_shell()
    return None if shell is None else [shell, (tool_root / "bin/pipeline").as_posix()]


def pipeline_command(tool_root: Path = ROOT) -> list[str]:
    """bin/pipeline where it can run, else the dispatcher it executes."""
    return launcher(tool_root) or [sys.executable, str(tool_root / "pipeline/cli.py")]


def run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*pipeline_command(), *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@functools.lru_cache(maxsize=None)
def _help(words: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return run(*words, "--help")


_COMMANDS = sorted(cli.COMMANDS)


def test_help_lists_only_live_commands() -> None:
    result = run("--help")
    assert result.returncode == 0
    assert "team" in result.stdout and "mail send" in result.stdout
    for retired in ("doctor", "checkpoint", "learn", "claim", "ceremony"):
        assert retired not in result.stdout


def test_longest_prefix_dispatch_keeps_team_subcommands() -> None:
    resolved = cli._resolve(["team", "serve", "--member", "codex"])
    assert resolved is not None
    key, target, rest = resolved
    assert key == ("team",)
    assert target[:2] == ("team", "main")
    assert rest == ["serve", "--member", "codex"]


def test_unknown_command_is_a_usage_error() -> None:
    result = run("retired")
    assert result.returncode == 2
    assert "unknown command" in result.stderr


@pytest.mark.parametrize("words", _COMMANDS, ids=" ".join)
def test_live_subcommands_answer_help_without_running(words: tuple[str, ...]) -> None:
    result = _help(words)
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout.lower()


@pytest.mark.parametrize("words", _COMMANDS, ids=" ".join)
def test_help_names_the_command_the_user_typed(words: tuple[str, ...]) -> None:
    """argparse would shorten the dispatcher's argv[0] to 'pipeline <words>'."""
    result = _help(words)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"usage: bin/pipeline {' '.join(words)}"), result.stdout


def test_review_request_help_names_required_stdin_outcome() -> None:
    result = run("review", "request", "--help")
    assert result.returncode == 0
    assert "required Outcome text is read from stdin" in result.stdout


def _legacy_encoding_env() -> dict[str, str]:
    """The stdio a piped Windows run gets outside UTF-8 mode, on any host."""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.update({"PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"})
    return env


def test_piped_output_is_utf8_whatever_the_locale_encoding() -> None:
    """Fixed text holds U+2014; a direct, piped run must not raise on it."""
    command = [sys.executable, str(ROOT / "pipeline/cli.py")]
    shown = subprocess.run(
        [*command, "--help"], cwd=ROOT, capture_output=True, env=_legacy_encoding_env(),
        check=False,
    )
    assert shown.returncode == 0, shown.stderr.decode("utf-8", "replace")
    assert "bin/pipeline — local harness".encode("utf-8") in shown.stdout
    refused = subprocess.run(
        [*command, "retired"], cwd=ROOT, capture_output=True, env=_legacy_encoding_env(),
        check=False,
    )
    assert refused.returncode == 2
    assert "bin/pipeline — local harness".encode("utf-8") in refused.stderr


@pytest.mark.parametrize("utf8_mode", [False, True], ids=["legacy-locale", "utf8-mode"])
@pytest.mark.parametrize(
    "preamble", [b"", b"\xef\xbb\xbf", b"\xef\xbb\xbf" * 2],
    ids=["plain", "byte-order-mark", "two-byte-order-marks"],
)
def test_piped_artifact_body_is_read_as_utf8_whatever_the_locale_encoding(
    tmp_path: Path, utf8_mode: bool, preamble: bytes,
) -> None:
    """A piped body is UTF-8, never the ANSI code page, and a PowerShell BOM is not text."""
    from formal_review_support import commit, init_repo

    root = tmp_path / "repo"
    base = init_repo(root)
    head = commit(root, {"pipeline/control.py": "enabled = True\n"}, "candidate")
    outcome = "Range — ok 가"
    environment = _legacy_encoding_env()
    if utf8_mode:  # as bin/pipeline runs it
        environment.pop("PYTHONIOENCODING")
        environment["PYTHONUTF8"] = "1"
    composed = subprocess.run(
        [
            sys.executable, str(ROOT / "pipeline/cli.py"), "review", "request",
            "--repo-root", str(root), "--author", "codex", "--author-model", "gpt-5.6-sol",
            "--reviewer", "claude", "--risk-class", "high-risk-control",
            "--base", base, "--head", head, "--abuse-class", "Identity laundering",
        ],
        cwd=ROOT, input=preamble + outcome.encode("utf-8"), capture_output=True,
        env=environment, check=False,
    )
    assert composed.returncode == 0, composed.stderr.decode("utf-8", "replace")
    assert outcome.encode("utf-8") in composed.stdout
    assert b"\xef\xbb\xbf" not in composed.stdout


class _Stream(io.TextIOWrapper):
    def __init__(self, encoding: str, *, tty: bool, errors: str = "strict") -> None:
        super().__init__(io.BytesIO(), encoding=encoding, errors=errors)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def test_utf8_stdio_rewrites_only_redirected_legacy_streams() -> None:
    piped = _Stream("cp949", tty=False, errors="backslashreplace")
    cli._prefer_utf8(piped)
    assert (piped.encoding, piped.errors) == ("utf-8", "backslashreplace")
    # A terminal's encoding is the user's; a Windows console is UTF-8 already.
    console = _Stream("cp949", tty=True)
    cli._prefer_utf8(console)
    assert console.encoding == "cp949"
    already = _Stream("UTF-8", tty=False, errors="surrogateescape")
    cli._prefer_utf8(already)
    assert (already.encoding, already.errors) == ("UTF-8", "surrogateescape")
    # Captured or absent streams (pytest, pythonw) are left as they are.
    cli._prefer_utf8(io.StringIO())
    cli._prefer_utf8(None)


def _tool_copy(tmp_path: Path) -> Path:
    """A standalone checkout of the launcher and dispatcher, with no .venv."""
    tool = tmp_path / "tool"
    shutil.copytree(
        ROOT / "pipeline", tool / "pipeline", ignore=shutil.ignore_patterns("__pycache__")
    )
    (tool / "bin").mkdir()
    shutil.copy2(ROOT / "bin/pipeline", tool / "bin/pipeline")
    # Its own repository, so the launcher resolves this copy as the primary
    # checkout instead of whatever repository encloses the temporary directory.
    subprocess.run(["git", "init", "-q", str(tool)], check=True, capture_output=True)
    return tool


def _fallback_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    return env


def test_launcher_without_a_venv_announces_its_fallback_and_platform_remedy(
    tmp_path: Path,
) -> None:
    tool = _tool_copy(tmp_path)
    command = launcher(tool)
    if command is None:
        pytest.skip("bin/pipeline needs Git for Windows' sh on this host")
    result = subprocess.run(
        [*command, "--help"], cwd=tool, capture_output=True, text=True, encoding="utf-8",
        env=_fallback_env(), check=False,
    )
    assert ".venv is absent; falling back to " in result.stderr
    if os.name == "nt":
        assert (
            r"py -3.13 -m venv .venv; .venv\Scripts\python.exe -m pip install "
            "--require-hashes -r requirements-dev.txt"
        ) in result.stderr
        assert "python3 -m venv" not in result.stderr
    else:
        assert (
            "python3 -m venv .venv && .venv/bin/pip install --require-hashes "
            "-r requirements-dev.txt"
        ) in result.stderr
    assert result.returncode == 0, result.stderr
    assert "bin/pipeline — local harness" in result.stdout


@pytest.mark.parametrize("through", ["bin/pipeline", "pipeline/cli.py"])
def test_root_level_modules_cannot_shadow_pipeline_or_stdlib_modules(
    tmp_path: Path, through: str
) -> None:
    """Only pipeline/ is importable: a root-level <name>.py replaces nothing."""
    tool = _tool_copy(tmp_path)
    for name in ("status", "status_desktop", "git_runner", "argparse", "json"):
        (tool / f"{name}.py").write_text(
            f"raise SystemExit('HIJACKED by root-level {name}.py')\n", encoding="utf-8"
        )
    if through == "bin/pipeline":
        command = launcher(tool)
        if command is None:
            pytest.skip("bin/pipeline needs Git for Windows' sh on this host")
    else:
        command = [sys.executable, str(tool / "pipeline/cli.py")]
    result = subprocess.run(
        [*command, "status", "--help"], cwd=tool, capture_output=True, text=True,
        encoding="utf-8", env=_fallback_env(), check=False,
    )
    assert "HIJACKED" not in result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
