"""git_runner: one Git environment policy, containment by construction."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import git_runner


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)


def test_authority_env_is_hermetic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", "/tmp/evil-git-dir")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/evil-index")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    env = git_runner.authority_env(tmp_path)
    assert "GIT_DIR" not in env
    assert "GIT_INDEX_FILE" not in env
    assert "SSH_AUTH_SOCK" not in env
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CEILING_DIRECTORIES"] == str(tmp_path.resolve().parent)


def test_dashboard_env_keeps_credentials_and_strips_retargeting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", "/tmp/evil-git-dir")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/evil-tree")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'alias.status=!false'")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "alias.status")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "!false")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    env = git_runner.dashboard_env(tmp_path)
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_CONFIG_PARAMETERS" not in env
    assert "GIT_CONFIG_KEY_0" not in env
    assert "GIT_CONFIG_VALUE_0" not in env
    assert env["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
    assert env["GIT_CEILING_DIRECTORIES"] == str(tmp_path.resolve().parent)


@pytest.mark.parametrize("mode", ("authority", "dashboard"))
def test_run_git_answers_for_the_named_root_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # The guarantee belongs to the runner itself, so drop any ambient
    # ceiling the test session installed.
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    _init_repo(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    at_root = git_runner.run_git(
        tmp_path, ["rev-parse", "--is-inside-work-tree"], mode=mode, text=True
    )
    assert at_root.returncode == 0
    assert at_root.stdout.strip() == "true"

    # A root that is not itself a repository must answer "not a repository",
    # never the enclosing checkout's facts.
    inside = git_runner.run_git(
        scratch, ["rev-parse", "--is-inside-work-tree"], mode=mode, text=True
    )
    assert inside.returncode != 0


def test_run_git_rejects_unknown_mode(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown git_runner mode"):
        git_runner.run_git(tmp_path, ["status"], mode="casual")


def test_run_git_supports_bounded_batch_input(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    blob = git_runner.run_git(
        tmp_path,
        ["hash-object", "-w", "--stdin"],
        mode="authority",
        check=True,
        input_data=b"payload",
    ).stdout.strip()
    result = git_runner.run_git(
        tmp_path,
        ["cat-file", "--batch"],
        mode="authority",
        check=True,
        input_data=blob + b"\n",
    )
    assert result.stdout.endswith(b"payload\n")


def _plant_home(tmp_path: Path) -> Path:
    """A home whose global config and XDG attributes would be visible to git."""
    home = tmp_path / "planted-home"
    (home / "git").mkdir(parents=True)
    (home / ".gitconfig").write_bytes(b"[pipeline]\n\tplanted = home\n")
    (home / "git" / "config").write_bytes(b"[pipeline]\n\tplanted = xdg\n")
    (home / "git" / "attributes").write_bytes(b"f planted=yes\n")
    return home


def test_authority_env_disables_every_global_config_source(tmp_path: Path) -> None:
    env = git_runner.authority_env(tmp_path)
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    if os.name == "nt":
        # "/nonexistent" would be drive-relative on Windows and creatable by
        # any local user; nothing can exist beneath the NUL device.
        assert env["HOME"] == env["XDG_CONFIG_HOME"] == os.devnull
    else:
        assert env["HOME"] == env["XDG_CONFIG_HOME"]
        assert os.path.isabs(env["HOME"])


def test_authority_mode_ignores_planted_global_config_and_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "f").write_bytes(b"x\n")
    home = _plant_home(tmp_path)

    # Known positive: the instrument sees a planted home when git is pointed
    # at it, so an empty answer below means "ignored", not "blind".
    visible = subprocess.run(
        ["git", "-C", str(repo), "check-attr", "planted", "f"],
        env={**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home)},
        capture_output=True, text=True, check=True,
    )
    assert "planted: yes" in visible.stdout

    # The ambient home never reaches an authority call.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    attributes = git_runner.run_git(
        repo, ["check-attr", "planted", "f"], mode="authority", text=True, check=True
    )
    assert "planted: unspecified" in attributes.stdout

    # Even if the isolated home itself were attacker-writable (as the old
    # drive-relative "/nonexistent" was on Windows), no global config loads.
    monkeypatch.setattr(git_runner, "_ISOLATED_HOME", str(home))
    config = git_runner.run_git(
        repo, ["config", "--get", "pipeline.planted"], mode="authority", text=True
    )
    assert config.returncode == 1 and config.stdout == ""


def test_run_git_text_is_utf8_whatever_the_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    real_run = subprocess.run

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return real_run(*args, **kwargs)

    _init_repo(tmp_path)
    message = "governance \u2192 \ud55c\uad6d\uc5b4 \u2713"
    subprocess.run(
        ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "--allow-empty", "-F", "-"],
        input=message.encode("utf-8"), check=True,
    )
    monkeypatch.setattr(git_runner.subprocess, "run", spy)
    result = git_runner.run_git(
        tmp_path, ["log", "-1", "--format=%s"], mode="authority", text=True, check=True
    )
    assert result.stdout.strip() == message
    assert calls[-1]["encoding"] == "utf-8"


def test_run_git_text_survives_output_that_is_not_utf8(tmp_path: Path) -> None:
    """A hook printing in the console code page must not lose the stream.

    Strict decoding fails inside subprocess's Windows reader thread, which then
    returns None for the stream instead of raising.
    """
    _init_repo(tmp_path)
    blob = git_runner.run_git(
        tmp_path, ["hash-object", "-w", "--stdin"], input_data=b"caf\xe9 \xc7\xd1\n",
        check=True,
    ).stdout.decode("ascii").strip()
    result = git_runner.run_git(tmp_path, ["cat-file", "blob", blob], text=True)
    assert result.returncode == 0
    assert result.stdout == "caf\ufffd \ufffd\ufffd\n"
    assert result.stderr == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows searches the current directory first")
def test_run_git_ignores_a_git_exe_in_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git.exe at the checkout root must not answer a governance call."""
    _init_repo(tmp_path)
    planted = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"
    (tmp_path / "git.exe").write_bytes(planted.read_bytes())
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    result = git_runner.run_git(tmp_path, ["rev-parse", "--is-inside-work-tree"], text=True)
    assert (result.returncode, result.stdout) == (0, "true\n")


def test_run_git_refuses_text_input_it_cannot_encode(tmp_path: Path) -> None:
    """With errors="replace" the lone surrogate would reach Git as "?"."""
    _init_repo(tmp_path)
    with pytest.raises(UnicodeEncodeError):
        git_runner.run_git(tmp_path, ["hash-object", "--stdin"], text=True, input_data="\udcff")


@pytest.mark.skipif(os.name != "nt", reason="Windows looks Git up under Program Files")
def test_missing_git_under_wow64_names_the_32_bit_python(monkeypatch: pytest.MonkeyPatch) -> None:
    def unusable() -> str:
        raise ValueError("Pipeline requires a real system Git for Windows installation")

    monkeypatch.setattr(git_runner, "_windows_git", unusable)
    monkeypatch.setattr(git_runner.struct, "calcsize", lambda _format: 4)
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
    with pytest.raises(FileNotFoundError, match="real system Git.*use a 64-bit Python"):
        git_runner.git_program()
