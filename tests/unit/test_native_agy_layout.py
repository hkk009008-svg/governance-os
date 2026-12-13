"""Antigravity's on-disk layout as measured on a real host, not as the code assumed it.

Measured read-only on a Windows host running Antigravity (December 2026):
- Tool caches live in ~/.gemini/antigravity/mcp/. A user-global server from
  ~/.gemini/config/mcp_config.json is cached under its bare name; a plugin's
  server under <plugin>_<server> (gemini-api_gemini-api-docs,
  pipeline-team_pipeline-team).
- Workspace and project registrations hold VS Code style file URIs:
  ``file:///c%3A/governance-os`` (lower-case drive, percent-encoded colon).
- Workspace storage is %APPDATA%\\Antigravity IDE\\User\\workspaceStorage.
- The desktop app keeps its grants in ~/.gemini/config/config.json under
  userSettings.globalPermissionGrants {allow, deny, ask}; the AGY CLI merges
  its own ~/.gemini/antigravity-cli/settings.json with that shared file.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

import native_app_readiness as native


PLUGIN_CACHE = "pipeline-team_pipeline-team"  # measured: <plugin>_<server>


def _plugin(root: Path) -> None:
    config = root / native.AGY_PLUGIN_CONFIG
    config.parent.mkdir(parents=True, exist_ok=True)
    (root / native.AGY_PLUGIN_MANIFEST).write_text(
        json.dumps({"name": native.SERVER}) + "\n", encoding="utf-8"
    )
    config.write_text(
        json.dumps({"mcpServers": {native.SERVER: {
            "command": "git",
            "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "agy"],
            "cwd": "../../..",
        }}}) + "\n",
        encoding="utf-8",
    )


def _icacls(*arguments: object) -> None:
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run([icacls, *map(str, arguments)], check=True, capture_output=True)


def _owner_only_directory(directory: Path) -> None:
    """A cache folder no other principal may change, on every platform and Python."""
    directory.mkdir(parents=True)
    if os.name == "nt":
        import team_windows

        user = team_windows._current_user()[0]
        _icacls(directory, "/inheritance:r", "/grant:r", f"*{user}:(OI)(CI)F")
    else:
        directory.chmod(0o755)


def _cache(tools_root: Path, folder: str) -> Path:
    directory = tools_root / folder
    _owner_only_directory(directory)
    for tool, payload in native._tool_payloads().items():
        (directory / f"{tool}.json").write_text(json.dumps(payload), encoding="utf-8")
    return directory


def _vscode_uri(path: Path) -> str:
    """The folder URI form Antigravity (a VS Code fork) writes for ``path``."""
    text = path.resolve().as_posix()
    if os.name == "nt" and text[1:2] == ":":
        return "file:///" + text[0].lower() + "%3A" + quote(text[2:])
    return "file://" + quote(text)


# agy-native-mcp: which cache folder is evidence of the workspace plugin


def test_plugin_server_cache_folder_is_native_evidence(tmp_path: Path) -> None:
    _plugin(tmp_path)
    _cache(tmp_path / "mcp", PLUGIN_CACHE)

    ok, detail = native._agy_tools(tmp_path, tmp_path / "mcp")

    assert ok, detail
    assert "exact" in detail


def test_bare_global_server_cache_folder_is_not_plugin_evidence(tmp_path: Path) -> None:
    # A user-global server named pipeline-team is cached under the bare name and
    # may point at another checkout; it must not satisfy the plugin check.
    _plugin(tmp_path)
    _cache(tmp_path / "mcp", "pipeline-team")

    ok, detail = native._agy_tools(tmp_path, tmp_path / "mcp")

    assert not ok
    assert "no fresh native tool inventory" in detail


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL inheritance")
def test_cache_writable_by_another_windows_principal_is_rejected(tmp_path: Path) -> None:
    _plugin(tmp_path)
    directory = _cache(tmp_path / "mcp", PLUGIN_CACHE)
    _icacls(directory, "/grant", "*S-1-1-0:(OI)(CI)(M)")

    assert not native._agy_tools(tmp_path, tmp_path / "mcp")[0]


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL inheritance")
def test_cache_readable_by_another_windows_principal_is_accepted(tmp_path: Path) -> None:
    # POSIX "private" forbids only group/world write; read access cannot forge tools.
    _plugin(tmp_path)
    directory = _cache(tmp_path / "mcp", PLUGIN_CACHE)
    _icacls(directory, "/grant", "*S-1-1-0:(OI)(CI)(RX)")

    assert native._agy_tools(tmp_path, tmp_path / "mcp")[0]


# agy-registration: URI forms and storage locations


def test_registration_accepts_antigravity_uri_form(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "p.json").write_text(json.dumps({"projectResources": {"resources": [
        {"gitFolder": {"folderUri": _vscode_uri(tmp_path)}}
    ]}}), encoding="utf-8")
    storage = tmp_path / "storage" / "hash"
    storage.mkdir(parents=True)

    assert native._agy_workspace(tmp_path, tmp_path / "storage", projects)[0]

    (storage / "workspace.json").write_text(
        json.dumps({"folder": _vscode_uri(tmp_path)}), encoding="utf-8"
    )
    ok, detail = native._agy_workspace(tmp_path, tmp_path / "storage", tmp_path / "none")
    assert ok and "workspace" in detail


@pytest.mark.parametrize("suffix", ("/", "%2F"))
def test_registration_ignores_an_equivalent_trailing_separator(
    tmp_path: Path, suffix: str,
) -> None:
    storage = tmp_path / "storage" / "hash"
    storage.mkdir(parents=True)
    (storage / "workspace.json").write_text(
        json.dumps({"folder": tmp_path.resolve().as_uri() + suffix}), encoding="utf-8"
    )

    assert native._agy_workspace(tmp_path, tmp_path / "storage", tmp_path / "none")[0]


@pytest.mark.parametrize(
    "uri",
    (
        lambda root: root.resolve().as_uri() + "-other",
        lambda root: root.resolve().parent.as_uri(),
        lambda root: (root.resolve() / "child").as_uri(),
        lambda root: "vscode-remote://ssh-remote+host" + root.resolve().as_uri()[7:],
        lambda root: "file://elsewhere" + root.resolve().as_uri()[7:],
        lambda root: "file://[bad" + root.resolve().as_uri()[7:],
    ),
)
def test_registration_rejects_other_folders_and_hosts(tmp_path: Path, uri) -> None:
    storage = tmp_path / "storage" / "hash"
    storage.mkdir(parents=True)
    (storage / "workspace.json").write_text(
        json.dumps({"folder": uri(tmp_path)}), encoding="utf-8"
    )

    assert not native._agy_workspace(tmp_path, tmp_path / "storage", tmp_path / "none")[0]


def test_workspace_storage_follows_each_platforms_app_data(tmp_path: Path) -> None:
    home = tmp_path / "home"
    names = ("Antigravity", "Antigravity IDE")

    def expected(base: Path) -> tuple[Path, ...]:
        return tuple(base / name / "User" / "workspaceStorage" for name in names)

    assert native.agy_workspace_storage("darwin", {}, home) == expected(
        home / "Library" / "Application Support"
    )
    assert native.agy_workspace_storage("win32", {"APPDATA": str(tmp_path / "roam")}, home) == (
        expected(tmp_path / "roam")
    )
    assert native.agy_workspace_storage("win32", {}, home) == expected(
        home / "AppData" / "Roaming"
    )
    assert native.agy_workspace_storage("linux", {}, home) == expected(home / ".config")
    assert native.agy_workspace_storage(
        "linux", {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}, home
    ) == expected(tmp_path / "xdg")
    assert native.DEFAULT_AGY_WORKSPACES == native.agy_workspace_storage()


# Third-party files: any defect is a FAIL row, never a traceback


_MALFORMED_PROJECTS = (
    {"projectResources": {"resources": [{"gitFolder": None}]}},
    {"projectResources": {"resources": [{"gitFolder": "x"}]}},
    {"projectResources": {"resources": [{"gitFolder": {"folderUri": ["x"]}}]}},
    {"projectResources": {"resources": [{"gitFolder": {"folderUri": {"x": 1}}}]}},
    {"projectResources": {"resources": {"x": 1}}},
    {"projectResources": None},
    [],
    None,
)


@pytest.mark.parametrize("payload", _MALFORMED_PROJECTS)
def test_malformed_project_shapes_fail_closed(tmp_path: Path, payload: object) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "a.json").write_text(json.dumps(payload), encoding="utf-8")

    assert native._agy_workspace(tmp_path, tmp_path / "storage", projects) == (
        False, "Antigravity has not registered this repository project or workspace",
    )


@pytest.mark.parametrize(
    "payload", ({"folder": ["x"]}, {"folder": {"x": 1}}, {"workspace": [1]}, [], "x")
)
def test_malformed_workspace_shapes_fail_closed(tmp_path: Path, payload: object) -> None:
    storage = tmp_path / "storage" / "hash"
    storage.mkdir(parents=True)
    (storage / "workspace.json").write_text(json.dumps(payload), encoding="utf-8")

    assert not native._agy_workspace(tmp_path, tmp_path / "storage", tmp_path / "none")[0]


_UNREADABLE = (
    b"\xff\xfe{\x00}\x00",  # UTF-16 with BOM, as PowerShell 5.1 redirection writes
    b'{"folder": "\xe2\x82',  # truncated multibyte write
    b"[" * 100_000,  # nesting deep enough to exhaust the parser's recursion
)
_UNREADABLE_IDS = ("utf16-bom", "truncated-utf8", "deep-nesting")


@pytest.mark.parametrize("raw", _UNREADABLE, ids=_UNREADABLE_IDS)
def test_unreadable_registration_files_do_not_hide_a_valid_one(
    tmp_path: Path, raw: bytes,
) -> None:
    storage = tmp_path / "storage"
    projects = tmp_path / "projects"
    (storage / "a").mkdir(parents=True)
    (storage / "a" / "workspace.json").write_bytes(raw)
    projects.mkdir()
    (projects / "a.json").write_bytes(raw)

    assert not native._agy_workspace(tmp_path, storage, projects)[0]

    (projects / "b.json").write_text(json.dumps({"projectResources": {"resources": [
        {"gitFolder": {"folderUri": tmp_path.resolve().as_uri()}}
    ]}}), encoding="utf-8")
    assert native._agy_workspace(tmp_path, storage, projects)[0]


@pytest.mark.parametrize("raw", _UNREADABLE, ids=_UNREADABLE_IDS)
def test_unreadable_tool_cache_file_fails_closed(tmp_path: Path, raw: bytes) -> None:
    _plugin(tmp_path)
    directory = _cache(tmp_path / "mcp", PLUGIN_CACHE)
    (directory / "team_status.json").write_bytes(raw)

    assert not native._agy_tools(tmp_path, tmp_path / "mcp")[0]


@pytest.mark.parametrize("raw", _UNREADABLE, ids=_UNREADABLE_IDS)
def test_unreadable_permission_files_fail_closed(tmp_path: Path, raw: bytes) -> None:
    settings, config = tmp_path / "settings.json", tmp_path / "config.json"
    settings.write_bytes(raw)
    config.write_bytes(raw)

    app = native.check_agy_app_permission(config)
    cli = native.check_agy_permission(settings, config)

    assert (app.harness, app.ok) == ("agy-app-permission", False)
    assert (cli.harness, cli.ok) == ("agy-cli-permission", False)
    assert "invalid" in app.detail and "invalid" in cli.detail


# agy permissions: the desktop app's shared grants, and the CLI's merged view


def _grants(path: Path, **rules: list) -> Path:
    path.write_text(
        json.dumps({"userSettings": {"globalPermissionGrants": rules}}), encoding="utf-8"
    )
    return path


def _cli(path: Path, **rules: list) -> Path:
    path.write_text(json.dumps({"permissions": rules}), encoding="utf-8")
    return path


def test_desktop_app_grant_in_shared_config_satisfies_app_and_cli(tmp_path: Path) -> None:
    config = _grants(tmp_path / "config.json", allow=["execute_url(localhost)", native.AGY_TOOL_PERMISSION])
    absent = tmp_path / "no-cli-settings.json"

    app = native.check_agy_app_permission(config)
    cli = native.check_agy_permission(absent, config)

    assert app.ok and app.harness == "agy-app-permission", app
    assert cli.ok and cli.harness == "agy-cli-permission", cli
    assert "execute_url" not in app.detail + cli.detail


def test_cli_only_grant_does_not_reach_the_desktop_app(tmp_path: Path) -> None:
    config = _grants(tmp_path / "config.json", allow=["execute_url(localhost)"])
    settings = _cli(tmp_path / "settings.json", allow=[native.AGY_TOOL_PERMISSION])

    assert native.check_agy_permission(settings, config).ok
    app = native.check_agy_app_permission(config)
    assert not app.ok and "ask" in app.detail


@pytest.mark.parametrize("priority", ("deny", "ask"))
@pytest.mark.parametrize(
    "rule", (native.AGY_TOOL_PERMISSION, "mcp(pipeline-team/team_send)")
)
def test_shared_deny_or_ask_overrides_every_allow(
    tmp_path: Path, priority: str, rule: str,
) -> None:
    config = _grants(
        tmp_path / "config.json", allow=[native.AGY_TOOL_PERMISSION], **{priority: [rule]}
    )
    settings = _cli(tmp_path / "settings.json", allow=[native.AGY_TOOL_PERMISSION])

    app = native.check_agy_app_permission(config)
    cli = native.check_agy_permission(settings, config)

    assert not app.ok and priority in app.detail
    assert not cli.ok and priority in cli.detail


@pytest.mark.parametrize("scope", ("shared", "cli"))
def test_broad_mcp_rule_in_any_merged_scope_fails(tmp_path: Path, scope: str) -> None:
    config = _grants(
        tmp_path / "config.json",
        allow=[native.AGY_TOOL_PERMISSION] + (["mcp(*)"] if scope == "shared" else []),
    )
    settings = _cli(
        tmp_path / "settings.json",
        ask=["mcp(*)"] if scope == "cli" else [],
    )

    cli = native.check_agy_permission(settings, config)
    assert not cli.ok and "mcp(*)" in cli.detail
    assert native.check_agy_app_permission(config).ok is (scope == "cli")


def test_missing_shared_config_fails_the_app_row(tmp_path: Path) -> None:
    app = native.check_agy_app_permission(tmp_path / "absent.json")

    assert not app.ok and "missing" in app.detail
    assert native.AGY_TOOL_PERMISSION in app.remedy


@pytest.mark.parametrize(
    "payload",
    (
        [],
        {"userSettings": []},
        {"userSettings": {"globalPermissionGrants": []}},
        {"userSettings": {"globalPermissionGrants": {"allow": "mcp(pipeline-team/*)"}}},
        {"userSettings": {"globalPermissionGrants": {"allow": [None]}}},
    ),
)
def test_malformed_shared_grants_fail_closed(tmp_path: Path, payload: object) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps(payload), encoding="utf-8")
    settings = _cli(tmp_path / "settings.json", allow=[native.AGY_TOOL_PERMISSION])

    assert not native.check_agy_app_permission(config).ok
    assert not native.check_agy_permission(settings, config).ok


def test_shared_config_without_grants_means_the_app_will_ask(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"userSettings": {"enableTerminalSandbox": True}}), encoding="utf-8")

    app = native.check_agy_app_permission(config)

    assert not app.ok and "ask" in app.detail
