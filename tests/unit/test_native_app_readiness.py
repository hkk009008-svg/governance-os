from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import native_app_readiness as native


def _outputs() -> dict[str, str]:
    return {
        "codex": json.dumps({
            "name": "pipeline-team",
            "enabled": True,
            "transport": {
                "type": "stdio",
                "command": "git",
                "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "codex"],
                "cwd": None,
            },
        }),
        "claude": (
            "pipeline-team:\n"
            "  Scope: Project config (shared via .mcp.json)\n"
            "  Status: ✔ Connected\n"
            "  Type: stdio\n"
            "  Command: git\n"
            "  Args: --exec-path=./pipeline pipeline-team --member claude\n"
        ),
    }


def _install_fakes(monkeypatch, outputs: dict[str, str]) -> None:
    monkeypatch.setattr(native, "find_cli", lambda member: f"/bin/{member}")
    monkeypatch.setattr(
        native.subprocess,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv, 0, outputs[Path(argv[0]).name], ""
        ),
    )


def _agy_plugin(root: Path) -> None:
    manifest = root / native.AGY_PLUGIN_MANIFEST
    config = root / native.AGY_PLUGIN_CONFIG
    config.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps({"name": native.SERVER}) + "\n", encoding="utf-8"
    )
    config.write_text(
        json.dumps({"mcpServers": {native.SERVER: {
            "command": "git",
            "args": native.portable_team_args("agy"),
            "cwd": native.AGY_PLUGIN_CWD,
        }}}) + "\n",
        encoding="utf-8",
    )


def _native_tools(root: Path, tools_root: Path) -> None:
    _agy_plugin(root)
    directory = tools_root / native.AGY_TOOL_CACHE
    directory.mkdir(parents=True)
    if os.name == "nt":
        # Owner-only, like a cache no other principal may rewrite; icacls works on
        # every supported Python, unlike secure_directory (3.13+).
        import team_windows

        icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        user = team_windows._current_user()[0]
        subprocess.run(
            [icacls, directory, "/inheritance:r", "/grant:r", f"*{user}:(OI)(CI)F"],
            check=True, capture_output=True,
        )
    for tool, payload in native._tool_payloads().items():
        (directory / f"{tool}.json").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )


def test_native_products_discover_expected_project_server(
    tmp_path: Path, monkeypatch,
) -> None:
    tools = tmp_path / "tools"
    _native_tools(tmp_path, tools)  # before the fakes replace subprocess.run
    _install_fakes(monkeypatch, _outputs())
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "pipeline.json").write_text(
        json.dumps({"projectResources": {"resources": [
            {"gitFolder": {"folderUri": tmp_path.resolve().as_uri()}}
        ]}}),
        encoding="utf-8",
    )

    results = native.check_native_discovery(
        tmp_path, tmp_path / "storage", projects, tools
    )

    assert all(result.ok for result in results), results
    assert {result.harness for result in results} == {
        "codex", "claude", "agy-registration", "agy-native-mcp"
    }


def test_registration_does_not_substitute_for_native_tool_discovery(
    tmp_path: Path, monkeypatch,
) -> None:
    _install_fakes(monkeypatch, _outputs())
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "pipeline.json").write_text(
        json.dumps({"projectResources": {"resources": [
            {"gitFolder": {"folderUri": tmp_path.resolve().as_uri()}}
        ]}}),
        encoding="utf-8",
    )
    _agy_plugin(tmp_path)

    results = {row.harness: row for row in native.check_native_discovery(
        tmp_path, tmp_path / "storage", projects, tmp_path / "empty-tools"
    )}

    assert results["agy-registration"].ok
    assert not results["agy-native-mcp"].ok
    assert "no fresh native tool inventory" in results["agy-native-mcp"].detail


def test_both_antigravity_workspace_storage_roots_are_supported(
    tmp_path: Path,
) -> None:
    ide_storage = tmp_path / "Antigravity IDE/User/workspaceStorage"
    workspace = ide_storage / "hash"
    workspace.mkdir(parents=True)
    (workspace / "workspace.json").write_text(
        json.dumps({"folder": tmp_path.resolve().as_uri()}), encoding="utf-8"
    )

    ok, detail = native._agy_workspace(
        tmp_path,
        (tmp_path / "Antigravity/User/workspaceStorage", ide_storage),
        tmp_path / "projects",
    )

    assert ok and "workspace" in detail


def test_linked_worktree_accepts_primary_workspace_registration(
    tmp_path: Path,
) -> None:
    primary = tmp_path / "primary"
    linked = tmp_path / "linked"
    primary.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=primary, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=primary,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=primary, check=True
    )
    (primary / "tracked.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=primary, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=primary, check=True)
    subprocess.run(
        ["git", "worktree", "add", "-q", "--detach", str(linked)],
        cwd=primary,
        check=True,
    )
    storage = tmp_path / "storage" / "hash"
    storage.mkdir(parents=True)
    (storage / "workspace.json").write_text(
        json.dumps({"folder": primary.resolve().as_uri()}), encoding="utf-8"
    )

    ok, detail = native._agy_workspace(
        linked, tmp_path / "storage", tmp_path / "projects"
    )

    assert ok and "workspace" in detail


def test_native_cli_checks_reject_wrong_command_and_scope(
    tmp_path: Path, monkeypatch,
) -> None:
    outputs = _outputs()
    codex = json.loads(outputs["codex"])
    codex["transport"]["command"] = "/tmp/not-pipeline"
    outputs["codex"] = json.dumps(codex)
    outputs["claude"] = outputs["claude"].replace(
        "Scope: Project config (shared via .mcp.json)", "Scope: User config"
    )
    _install_fakes(monkeypatch, outputs)
    plugin = tmp_path / native.AGY_PLUGIN_CONFIG
    plugin.parent.mkdir(parents=True)
    plugin.write_text('{}\n', encoding="utf-8")

    rows = {row.harness: row for row in native.check_native_discovery(
        tmp_path, tmp_path / "storage", tmp_path / "projects", tmp_path / "tools"
    )}

    assert not rows["codex"].ok
    assert not rows["claude"].ok


def test_identical_native_tools_survive_newer_checkout_mtime(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    _native_tools(tmp_path, tools)
    config = tmp_path / native.AGY_PLUGIN_CONFIG
    future = config.stat().st_mtime_ns + 2_000_000_000
    os.utime(config, ns=(future, future))

    ok, detail = native._agy_tools(tmp_path, tools)

    assert ok and "exact" in detail


def test_tampered_native_tool_schema_is_rejected(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    _native_tools(tmp_path, tools)
    tampered = tools / native.AGY_TOOL_CACHE / "team_send.json"
    payload = json.loads(tampered.read_text(encoding="utf-8"))
    payload["parameters"] = {"type": "object"}
    tampered.write_text(json.dumps(payload), encoding="utf-8")

    ok, detail = native._agy_tools(tmp_path, tools)

    assert not ok and "no fresh" in detail


def test_extra_native_tool_is_rejected_from_exact_inventory(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    _native_tools(tmp_path, tools)
    (tools / native.AGY_TOOL_CACHE / "dangerous_extra.json").write_text(
        '{"name":"dangerous_extra"}\n', encoding="utf-8"
    )

    ok, detail = native._agy_tools(tmp_path, tools)

    assert not ok and "no fresh" in detail


def test_non_tool_plugin_instructions_do_not_expand_tool_inventory(
    tmp_path: Path,
) -> None:
    tools = tmp_path / "tools"
    _native_tools(tmp_path, tools)
    (tools / native.AGY_TOOL_CACHE / "instructions.md").write_text(
        "Use the three declared team tools.\n", encoding="utf-8"
    )

    ok, detail = native._agy_tools(tmp_path, tools)

    assert ok and "exact" in detail


def test_native_discovery_pins_repository_and_disables_team_operations(
    tmp_path: Path, monkeypatch,
) -> None:
    outputs = _outputs()
    observed: list[tuple[Path, dict[str, str]]] = []

    def run(argv, **kwargs):
        observed.append((Path(kwargs["cwd"]), kwargs["env"]))
        return subprocess.CompletedProcess(
            argv, 0, outputs[Path(argv[0]).name], ""
        )

    monkeypatch.setattr(native, "find_cli", lambda member: f"/bin/{member}")
    monkeypatch.setattr(native.subprocess, "run", run)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp/untrusted-project")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/untrusted-index")

    rows = native.check_native_discovery(
        tmp_path, tmp_path / "storage", tmp_path / "projects", tmp_path / "tools"
    )

    assert all(row.ok for row in rows if row.harness in {"codex", "claude"})
    assert len(observed) == 2
    for cwd, environment in observed:
        assert cwd == tmp_path.resolve()
        assert environment["CLAUDE_PROJECT_DIR"] == str(tmp_path.resolve())
        assert environment["PIPELINE_TEAM_DISCOVERY_ONLY"] == "1"
        assert "GIT_INDEX_FILE" not in environment
        if os.name == "nt":
            assert environment["NoDefaultCurrentDirectoryInExePath"] == "1"


def _plant_cli(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("codex.cmd" if os.name == "nt" else "codex")
    path.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_find_cli_skips_the_current_directory_and_relative_path_entries(
    tmp_path: Path, monkeypatch,
) -> None:
    checkout = tmp_path / "checkout"
    planted = _plant_cli(checkout)
    _plant_cli(checkout / "relative")
    real = _plant_cli(tmp_path / "bin")
    monkeypatch.chdir(checkout)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    if os.name == "nt":
        # Known positive: the lookup this replaced answers from the checkout.
        monkeypatch.setenv("PATH", str(real.parent))
        assert Path(shutil.which("codex")).resolve() == planted.resolve()

    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative"]))
    assert native.find_cli("codex") is None
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative", f'"{real.parent}"' if os.name == "nt" else str(real.parent)]))
    assert Path(native.find_cli("codex")).resolve() == real.resolve()


def test_malformed_json_shapes_fail_closed_without_crashing(tmp_path: Path) -> None:
    assert native._codex(tmp_path, '{"transport": []}')[0] is False

    tools = tmp_path / "tools"
    _native_tools(tmp_path, tools)
    (tools / native.AGY_TOOL_CACHE / "team_status.json").write_text(
        "[]", encoding="utf-8"
    )
    assert native._agy_tools(tmp_path, tools)[0] is False

    settings = tmp_path / "settings.json"
    settings.write_text('{"permissions": []}', encoding="utf-8")
    assert native.check_agy_permission(settings, tmp_path / "no-config.json").ok is False


_PERMIT = {"allow": [native.AGY_TOOL_PERMISSION]}
_SHARED_PERMIT = {"userSettings": {"globalPermissionGrants": _PERMIT}}


@pytest.mark.parametrize(
    ("shared", "cli", "reason"),
    [
        # An omitted key at any depth is an empty scope; the other scope's
        # exact allow then decides.
        (_SHARED_PERMIT, {}, None),
        ({}, {"permissions": _PERMIT}, None),
        ({"userSettings": {}}, {"permissions": _PERMIT}, None),
        # A present key with a null or a list fails closed at every depth,
        # even when the other scope grants exactly, and names that depth.
        (_SHARED_PERMIT, {"permissions": None}, "AGY CLI settings is invalid: permissions must be"),
        (_SHARED_PERMIT, {"permissions": []}, "AGY CLI settings is invalid: permissions must be"),
        (_SHARED_PERMIT, None, "invalid: settings.json must be"),
        ({"userSettings": None}, {"permissions": _PERMIT}, "invalid: userSettings must be"),
        ({"userSettings": []}, {"permissions": _PERMIT}, "invalid: userSettings must be"),
        ({"userSettings": {"globalPermissionGrants": None}}, {"permissions": _PERMIT},
         "invalid: userSettings.globalPermissionGrants must be"),
        ({"userSettings": {"globalPermissionGrants": []}}, {"permissions": _PERMIT},
         "invalid: userSettings.globalPermissionGrants must be"),
        ([], {"permissions": _PERMIT}, "invalid: config.json must be"),
        # Deny and ask in either scope still override an allow in the other.
        (_SHARED_PERMIT, {"permissions": {"deny": [native.AGY_TOOL_PERMISSION]}},
         "AGY CLI settings deny rules override"),
        ({"userSettings": {"globalPermissionGrants": {"ask": [native.AGY_TOOL_PERMISSION]}}},
         {"permissions": _PERMIT}, "Antigravity shared config ask rules override"),
    ],
)
def test_agy_permission_scopes_separate_omitted_keys_from_invalid_values(
    tmp_path: Path, shared: object, cli: object, reason: str | None,
) -> None:
    config, settings = tmp_path / "config.json", tmp_path / "settings.json"
    config.write_text(json.dumps(shared), encoding="utf-8")
    settings.write_text(json.dumps(cli), encoding="utf-8")
    result = native.check_agy_permission(settings, config)
    assert result.ok is (reason is None), result.detail
    if reason is not None:
        assert reason in result.detail


def test_agy_app_permission_reads_an_omitted_grant_as_asking(tmp_path: Path) -> None:
    """The app row shares the scope reader: omitted asks, a null fails closed."""
    config = tmp_path / "config.json"
    observed = {}
    for label, payload in (
        ("omitted", {}), ("null", {"userSettings": {"globalPermissionGrants": None}}),
        ("granted", _SHARED_PERMIT),
    ):
        config.write_text(json.dumps(payload), encoding="utf-8")
        observed[label] = native.check_agy_app_permission(config)
    assert not observed["omitted"].ok and "will ask" in observed["omitted"].detail
    assert not observed["null"].ok
    assert "userSettings.globalPermissionGrants must be" in observed["null"].detail
    assert observed["granted"].ok


def test_agy_permission_honors_deny_ask_allow_precedence(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"

    def observed(permissions: dict) -> native.NativeResult:
        settings.write_text(json.dumps({"permissions": permissions}), encoding="utf-8")
        return native.check_agy_permission(settings, tmp_path / "no-shared-config.json")

    assert not observed({"allow": ["command(git status)"]}).ok
    assert not observed({
        "allow": [native.AGY_TOOL_PERMISSION], "ask": [native.AGY_TOOL_PERMISSION]
    }).ok
    assert not observed({
        "allow": [native.AGY_TOOL_PERMISSION], "deny": [native.AGY_TOOL_PERMISSION]
    }).ok
    assert not observed({
        "allow": [native.AGY_TOOL_PERMISSION, "mcp(*)"]
    }).ok
    assert not observed({
        "allow": [native.AGY_TOOL_PERMISSION], "ask": ["mcp(*)"]
    }).ok
    assert observed({"allow": [native.AGY_TOOL_PERMISSION]}).ok
