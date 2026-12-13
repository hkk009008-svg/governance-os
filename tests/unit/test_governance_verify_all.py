"""Exercise local full-check exit status with real, isolated pytest runs."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import governance_verify_all as verifier


_SKIPPED = "import pytest\n@pytest.mark.skip(reason='control')\ndef test_skip(): pass\n"


@pytest.fixture
def isolated_suite(tmp_path: Path, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    shutil.copyfile(repo_root / "tests/conftest.py", suite / "conftest.py")
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for key in ("PIPELINE_REQUIRE_EXECUTED_TEST", "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setattr(verifier, "ROOT", suite)
    # These controls isolate the real full-check pytest invocation, not native
    # app configuration or unrelated repository mailbox contents.
    monkeypatch.setattr(verifier, "_project_smoke", lambda: 0)
    monkeypatch.setattr(verifier, "_coordination_check", lambda verbose=False: 0)
    return suite


def test_script_never_imports_a_root_level_module_in_place_of_pipeline(
    tmp_path: Path, repo_root: Path,
) -> None:
    checkout = tmp_path / "checkout"
    shutil.copytree(
        repo_root / "pipeline", checkout / "pipeline",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for name in ("team", "harness_preflight", "codex_protocol_model", "check_coordination"):
        (checkout / f"{name}.py").write_text(
            f"raise SystemExit('HIJACKED by root {name}.py')\n", encoding="utf-8"
        )
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", str(checkout / "pipeline/governance_verify_all.py"), "--fast"],
        cwd=tmp_path, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120, check=False,
    )
    assert "HIJACKED" not in result.stdout + result.stderr
    # The copied checkout lacks app bindings, so the smoke itself may fail;
    # it must fail as the real modules, not as root-level stand-ins.
    assert "PROJECT SMOKE" in result.stdout, result.stderr


def test_fast_check_accepts_verbose_and_rejects_unknown_options(isolated_suite: Path, capfd) -> None:
    assert verifier.main(["--fast", "--verbose"]) == 0
    assert "FAST CHECK — PASS" in capfd.readouterr().out
    assert verifier.main(["--bogus"]) == 2


def test_coordination_advisories_are_summarized_unless_verbose(monkeypatch, capsys) -> None:
    import check_coordination

    advisory = [check_coordination.CoordIssue(
        "mailbox/sent/old.md", "historical_fail", "ADVISORY", "unsuperseded historical FAIL",
    )]
    monkeypatch.setattr(check_coordination, "run", lambda *_a, **_k: advisory)
    assert verifier._coordination_check() == 0
    compact = capsys.readouterr().out
    assert "COORDINATION — OK (1 advisory; details: check --verbose)" in compact
    assert "historical_fail" not in compact
    assert verifier._coordination_check(verbose=True) == 0
    assert "COORDINATION ADVISORY [historical_fail]" in capsys.readouterr().out

    fatal = [check_coordination.CoordIssue(
        "mailbox/sent", "invalid_formal_artifact", "FATAL", "broken",
    )]
    monkeypatch.setattr(check_coordination, "run", lambda *_a, **_k: fatal)
    assert verifier._coordination_check() == 1
    assert "COORDINATION FATAL [invalid_formal_artifact]" in capsys.readouterr().out


@pytest.mark.parametrize("inherited_guard", (None, "0", "1"))
def test_full_check_rejects_all_skipped_even_without_inherited_guard(
    isolated_suite: Path, monkeypatch: pytest.MonkeyPatch, capfd, inherited_guard: str | None,
) -> None:
    if inherited_guard is not None:
        monkeypatch.setenv("PIPELINE_REQUIRE_EXECUTED_TEST", inherited_guard)
    (isolated_suite / "test_control.py").write_text(_SKIPPED, encoding="utf-8")

    assert verifier.main([]) == pytest.ExitCode.TESTS_FAILED
    output = capfd.readouterr().out
    assert "1 skipped" in output
    assert "FULL CHECK — PASS" not in output


@pytest.mark.parametrize("source,expected_exit,summary", (
    ("def test_pass(): assert True\n", pytest.ExitCode.OK, "1 passed"),
    ("", pytest.ExitCode.NO_TESTS_COLLECTED, "no tests ran"),
    (
        "import pytest\n@pytest.fixture(autouse=True)\ndef bad_setup(): raise RuntimeError('setup control')\n"
        "def test_unreached(): pass\n",
        pytest.ExitCode.TESTS_FAILED, "1 error",
    ),
))
def test_full_check_preserves_real_pass_empty_and_setup_failure(
    isolated_suite: Path, capfd, source: str, expected_exit: pytest.ExitCode, summary: str,
) -> None:
    (isolated_suite / "test_control.py").write_text(source, encoding="utf-8")
    assert verifier.main([]) == expected_exit
    output = capfd.readouterr().out
    assert summary in output
    assert ("FULL CHECK — PASS" in output) is (expected_exit == pytest.ExitCode.OK)


def test_full_check_cannot_disable_execution_guard_with_pytest_addopts(
    isolated_suite: Path, monkeypatch: pytest.MonkeyPatch, capfd,
) -> None:
    (isolated_suite / "test_control.py").write_text(_SKIPPED, encoding="utf-8")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--noconftest")
    assert verifier.main([]) == pytest.ExitCode.TESTS_FAILED
    output = capfd.readouterr().out
    assert "1 skipped" in output
    assert "FULL CHECK — PASS" not in output


def test_full_check_cannot_override_result_with_injected_pytest_plugin(
    isolated_suite: Path, monkeypatch: pytest.MonkeyPatch, capfd,
) -> None:
    (isolated_suite / "test_control.py").write_text(_SKIPPED, encoding="utf-8")
    (isolated_suite / "force_success.py").write_text(
        "import pytest\n@pytest.hookimpl(trylast=True)\n"
        "def pytest_sessionfinish(session, exitstatus): session.exitstatus = pytest.ExitCode.OK\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(isolated_suite))
    monkeypatch.setenv("PYTEST_PLUGINS", "force_success")
    assert verifier.main([]) == pytest.ExitCode.TESTS_FAILED
    output = capfd.readouterr().out
    assert "1 skipped" in output
    assert "FULL CHECK — PASS" not in output


_FAKE_PYTEST = "print('1 passed (stand-in pytest)')\nraise SystemExit(0)\n"


@pytest.mark.parametrize("vector", ("sitecustomize", "pytest-package", "root-pytest-module"))
def test_full_check_ignores_inherited_paths_that_replace_pytest_or_its_options(
    isolated_suite: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd, vector: str,
) -> None:
    (isolated_suite / "test_control.py").write_text(_SKIPPED, encoding="utf-8")
    injected = tmp_path / "injected"
    injected.mkdir()
    if vector == "sitecustomize":
        # Runs at child startup, after the parent stripped PYTEST_ADDOPTS.
        (injected / "sitecustomize.py").write_text(
            "import os\nos.environ['PYTEST_ADDOPTS'] = '--noconftest'\n", encoding="utf-8"
        )
    elif vector == "pytest-package":
        (injected / "pytest").mkdir()
        (injected / "pytest/__init__.py").write_text("", encoding="utf-8")
        (injected / "pytest/__main__.py").write_text(_FAKE_PYTEST, encoding="utf-8")
    else:
        # `python -m` would put the working directory (the checkout) first.
        (isolated_suite / "pytest.py").write_text(_FAKE_PYTEST, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(injected))
    monkeypatch.setenv("PYTHONSTARTUP", str(injected / "sitecustomize.py"))

    assert verifier.main([]) == pytest.ExitCode.TESTS_FAILED
    output = capfd.readouterr().out
    assert "1 skipped" in output
    assert "stand-in" not in output
    assert "FULL CHECK — PASS" not in output


def test_conftest_git_ceiling_survives_an_inherited_ceiling(tmp_path: Path, repo_root: Path) -> None:
    # The scratch base lives inside a repository, and the caller already set a
    # ceiling. Joining the two with ":" makes Git for Windows (separator ";")
    # discard both, so git in a scratch directory finds the enclosing checkout.
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=outer, check=True, capture_output=True)
    suite = outer / "suite"
    suite.mkdir()
    shutil.copyfile(repo_root / "tests/conftest.py", suite / "conftest.py")
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (suite / "test_ceiling.py").write_text(
        "import subprocess\n"
        "def test_scratch_directory_is_not_a_repository(tmp_path):\n"
        "    found = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=tmp_path,\n"
        "                           capture_output=True, text=True)\n"
        "    assert found.returncode != 0, 'escaped to ' + found.stdout\n",
        encoding="utf-8",
    )
    inherited = tmp_path / "inherited-ceiling"
    inherited.mkdir()
    environment = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PIPELINE_REQUIRE_EXECUTED_TEST"}
    }
    environment["GIT_CEILING_DIRECTORIES"] = str(inherited)
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"--basetemp={outer / 'basetemp'}"],
        cwd=suite, env=environment, capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert "1 passed" in result.stdout


@pytest.mark.parametrize("guard_enabled", (False, True))
def test_execution_guard_is_nonvacuous_on_real_skipped_suite(
    isolated_suite: Path, guard_enabled: bool,
) -> None:
    (isolated_suite / "test_control.py").write_text(_SKIPPED, encoding="utf-8")
    environment = os.environ.copy()
    if guard_enabled:
        environment["PIPELINE_REQUIRE_EXECUTED_TEST"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=isolated_suite,
        env=environment, capture_output=True, text=True, check=False, timeout=20,
    )
    assert result.returncode == (pytest.ExitCode.TESTS_FAILED if guard_enabled else pytest.ExitCode.OK)
    assert "1 skipped" in result.stdout
    assert "ERROR" not in result.stdout + result.stderr
