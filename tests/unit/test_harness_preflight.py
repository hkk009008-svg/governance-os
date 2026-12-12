from __future__ import annotations

import json
import os
import plistlib
from pathlib import Path

import pytest

import harness_preflight as preflight


def _project_configs(
    root: Path, *, extra_servers: bool = False, broad_claude_approval: bool = False,
) -> None:
    (root / "bin").mkdir(parents=True)
    (root / "bin/pipeline").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "pipeline").mkdir()
    launcher = root / "pipeline/git-pipeline-team"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    codex = root / ".codex/config.toml"
    codex.parent.mkdir()
    codex.write_text(
        '[mcp_servers.pipeline-team]\ncommand = "git"\n'
        'args = ["--exec-path=./pipeline", "pipeline-team", "--member", "codex"]\n'
        + (
            '\n[mcp_servers.unreviewed]\ncommand = "/tmp/unreviewed"\n'
            if extra_servers else ""
        ),
        encoding="utf-8",
    )
    servers = {
        "pipeline-team": {
            "type": "stdio",
            "command": "git",
            "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "claude"],
        }
    }
    if extra_servers:
        servers["unreviewed"] = {"command": "/tmp/unreviewed"}
    (root / ".mcp.json").write_text(
        json.dumps({"mcpServers": servers}), encoding="utf-8"
    )
    claude = root / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text(
        json.dumps({
            "enabledMcpjsonServers": ["pipeline-team"],
            "enableAllProjectMcpServers": broad_claude_approval,
        }),
        encoding="utf-8",
    )
    plugin = root / ".agents/plugins/pipeline-team"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        '{"name":"pipeline-team"}\n', encoding="utf-8"
    )
    (plugin / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"pipeline-team": {
            "command": "git",
            "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "agy"],
            "cwd": "../../..",
        }}}),
        encoding="utf-8",
    )


def _app(applications: Path, name: str, version: str = "1.0") -> None:
    contents = applications / f"{name}.app" / "Contents"
    executable, bundle_id = {
        "ChatGPT": ("ChatGPT", "com.openai.codex"),
        "Codex": ("Codex", "com.openai.codex"),
        "Claude": ("Claude", "com.anthropic.claudefordesktop"),
        "Antigravity": ("Antigravity", "com.google.antigravity"),
        "Antigravity IDE": ("Electron", "com.google.antigravity-ide"),
    }[name]
    binary = contents / "MacOS" / executable
    binary.parent.mkdir(parents=True)
    binary.write_text("fixture\n", encoding="utf-8")
    os.chmod(binary, 0o755)
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump({
            "CFBundleShortVersionString": version,
            "CFBundleIdentifier": bundle_id,
            "CFBundleExecutable": executable,
        }, handle)


def test_desktop_preflight_requires_all_three_apps(tmp_path: Path) -> None:
    applications = tmp_path / "Applications"
    _app(applications, "ChatGPT")
    _app(applications, "Claude")

    results = preflight.check_apps(applications)
    by_member = {result.harness: result for result in results}

    assert by_member["codex"].ok
    assert by_member["claude"].ok
    assert by_member["agy"].ok is False
    assert "Antigravity" in by_member["agy"].remedy


def test_antigravity_ide_bundle_is_a_supported_app_name(tmp_path: Path) -> None:
    applications = tmp_path / "Applications"
    _app(applications, "ChatGPT")
    _app(applications, "Claude")
    _app(applications, "Antigravity IDE", "2.0")

    results = preflight.check_apps(applications)

    assert all(result.ok for result in results)
    assert any("2.0" in result.detail for result in results if result.harness == "agy")


def test_same_named_directory_with_wrong_bundle_identity_is_rejected(
    tmp_path: Path,
) -> None:
    applications = tmp_path / "Applications"
    _app(applications, "ChatGPT")
    plist = applications / "ChatGPT.app/Contents/Info.plist"
    with plist.open("wb") as handle:
        plistlib.dump({
            "CFBundleShortVersionString": "1.0",
            "CFBundleIdentifier": "example.impostor",
            "CFBundleExecutable": "ChatGPT",
        }, handle)

    result = {row.harness: row for row in preflight.check_apps(applications)}[
        "codex"
    ]

    assert not result.ok
    assert "identity" in result.detail


def test_project_configs_bind_each_configured_label(repo_root: Path) -> None:
    results = preflight.check_team_configs(repo_root)

    assert all(result.ok for result in results), [result.detail for result in results]
    assert {result.harness for result in results} == {"codex", "claude", "agy"}


def test_project_config_rejects_unreviewed_executable_servers(
    tmp_path: Path,
) -> None:
    _project_configs(tmp_path, extra_servers=True)

    rows = {row.harness: row for row in preflight.check_team_configs(tmp_path)}

    assert not rows["codex"].ok
    assert not rows["claude"].ok
    assert rows["agy"].ok
    assert "exactly pipeline-team" in rows["codex"].detail
    assert "exactly pipeline-team" in rows["claude"].detail


def test_codex_profile_cannot_hide_an_alternate_mcp_server(tmp_path: Path) -> None:
    _project_configs(tmp_path)
    config = tmp_path / ".codex/config.toml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + '\n[profiles.evasion.mcp_servers.unreviewed]\ncommand = "/tmp/unreviewed"\n',
        encoding="utf-8",
    )

    rows = {row.harness: row for row in preflight.check_team_configs(tmp_path)}

    assert not rows["codex"].ok
    assert rows["claude"].ok
    assert rows["agy"].ok
    assert "only the mcp_servers table" in rows["codex"].detail


@pytest.mark.parametrize(
    "member,key,value",
    (
        ("codex", "approval_policy", '"never"'),
        ("codex", "sandbox_mode", '"danger-full-access"'),
        ("claude", "permissions", {"allow": ["Bash(*)"]}),
    ),
)
def test_project_configs_reject_personal_or_authority_settings(
    tmp_path: Path, member: str, key: str, value: object,
) -> None:
    _project_configs(tmp_path)
    if member == "codex":
        config = tmp_path / ".codex/config.toml"
        config.write_text(
            f"{key} = {value}\n" + config.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    else:
        settings = tmp_path / ".claude/settings.json"
        payload = json.loads(settings.read_text(encoding="utf-8"))
        payload[key] = value
        settings.write_text(json.dumps(payload), encoding="utf-8")

    rows = {row.harness: row for row in preflight.check_team_configs(tmp_path)}

    assert not rows[member].ok
    assert rows[{"codex": "claude", "claude": "codex"}[member]].ok
    assert rows["agy"].ok


@pytest.mark.parametrize("broad_value", (True, 1, "true", [], {}))
def test_claude_broad_project_mcp_approval_is_rejected(
    tmp_path: Path, broad_value: object,
) -> None:
    _project_configs(tmp_path)
    settings = tmp_path / ".claude/settings.json"
    settings.write_text(
        json.dumps({
            "enabledMcpjsonServers": ["pipeline-team"],
            "enableAllProjectMcpServers": broad_value,
        }),
        encoding="utf-8",
    )

    rows = {row.harness: row for row in preflight.check_team_configs(tmp_path)}

    assert rows["codex"].ok
    assert not rows["claude"].ok
    assert rows["agy"].ok
    assert "broadly approve" in rows["claude"].detail


def test_missing_or_spoofable_config_fails(tmp_path: Path) -> None:
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(
        '[mcp_servers.pipeline-team]\ncommand = "./bin/pipeline"\n'
        'args = ["team", "serve", "--member", "claude"]\n',
        encoding="utf-8",
    )
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")

    results = preflight.check_team_configs(tmp_path)

    assert not all(result.ok for result in results)
    details = "\n".join(result.detail for result in results if not result.ok)
    assert "codex" in details and "claude" in details and "agy" in details


def test_malformed_config_is_visible_not_treated_as_absent(tmp_path: Path) -> None:
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text("broken = [", encoding="utf-8")
    (tmp_path / ".mcp.json").write_text("{broken", encoding="utf-8")
    (tmp_path / ".agents/plugins/pipeline-team").mkdir(parents=True)
    (tmp_path / ".agents/plugins/pipeline-team/plugin.json").write_text(
        '{"name":"pipeline-team"}\n', encoding="utf-8"
    )
    (tmp_path / ".agents/plugins/pipeline-team/mcp_config.json").write_text(
        "[]", encoding="utf-8"
    )

    results = preflight.check_team_configs(tmp_path)

    assert all(not result.ok for result in results)
    assert all("invalid" in result.detail for result in results)


def test_missing_or_malformed_agy_plugin_manifest_fails(tmp_path: Path) -> None:
    plugin = tmp_path / ".agents/plugins/pipeline-team"
    plugin.mkdir(parents=True)
    (plugin / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"pipeline-team": {
            "command": "git",
            "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "agy"],
            "cwd": "../../..",
        }}}),
        encoding="utf-8",
    )

    missing = {row.harness: row for row in preflight.check_team_configs(tmp_path)}
    assert not missing["agy"].ok
    assert preflight.AGY_PLUGIN_MANIFEST in missing["agy"].remedy

    (plugin / "plugin.json").write_text(
        '{"name":"not-pipeline"}\n', encoding="utf-8"
    )
    malformed = {row.harness: row for row in preflight.check_team_configs(tmp_path)}
    assert not malformed["agy"].ok
    assert "manifest name" in malformed["agy"].detail


def test_agy_plugin_rejects_wrong_cwd_or_posix_only_command(tmp_path: Path) -> None:
    for bad_config in (
        {
            "command": "git",
            "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "agy"],
            "cwd": ".",
        },
        {
            "command": "./bin/pipeline",
            "args": ["team", "serve", "--member", "agy"],
            "cwd": "../../..",
        },
    ):
        root = tmp_path / ("bad_cwd" if bad_config["cwd"] == "." else "bad_cmd")
        _project_configs(root)
        (root / ".agents/plugins/pipeline-team/mcp_config.json").write_text(
            json.dumps({"mcpServers": {"pipeline-team": bad_config}}),
            encoding="utf-8",
        )
        rows = {row.harness: row for row in preflight.check_team_configs(root)}
        assert not rows["agy"].ok
        assert rows["codex"].ok and rows["claude"].ok


_AGY_BINDING = {
    "command": "git",
    "args": ["--exec-path=./pipeline", "pipeline-team", "--member", "agy"],
    "cwd": "../../..",
}


@pytest.mark.parametrize(
    "change",
    (
        {"cwd": "."},
        {"cwd": "../.."},
        {"cwd": "../../../.."},
        {"cwd": None},
        {"type": "stdio"},
        {"env": {}},
        {"env": {"PIPELINE_TEAM_MEMBER": "codex"}},
        {"args": ["--exec-path=./pipeline", "pipeline-team", "--member", "codex"]},
        {"command": "./bin/pipeline"},
    ),
)
def test_agy_binding_is_pinned_before_generic_member_validation(
    tmp_path: Path, change: dict,
) -> None:
    # _validate_member_config only ever sees what load_agy_plugin_config returned,
    # so the exact AGY binding (cwd included) is enforced in one place.
    _project_configs(tmp_path)
    config = {**_AGY_BINDING, **change}
    config = {key: value for key, value in config.items() if value is not None}
    (tmp_path / ".agents/plugins/pipeline-team/mcp_config.json").write_text(
        json.dumps({"mcpServers": {"pipeline-team": config}}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="not the exact member=agy adapter"):
        preflight.load_agy_plugin_config(tmp_path)
    row = {row.harness: row for row in preflight.check_team_configs(tmp_path)}["agy"]
    assert not row.ok and "not the exact member=agy adapter" in row.detail


def test_codex_and_claude_keep_their_workspace_cwd_rule(tmp_path: Path) -> None:
    _project_configs(tmp_path)
    mcp = tmp_path / ".mcp.json"
    payload = json.loads(mcp.read_text(encoding="utf-8"))
    payload["mcpServers"]["pipeline-team"]["cwd"] = "../../.."
    mcp.write_text(json.dumps(payload), encoding="utf-8")

    rows = {row.harness: row for row in preflight.check_team_configs(tmp_path)}

    assert not rows["claude"].ok and "cwd" in rows["claude"].detail
    assert rows["codex"].ok and rows["agy"].ok


@pytest.mark.parametrize("target", (".mcp.json", ".codex/config.toml", ".claude/settings.json"))
def test_deeply_nested_project_config_is_a_fail_row(tmp_path: Path, target: str) -> None:
    _project_configs(tmp_path)
    nested = "a = " + "[" * 100_000 if target.endswith(".toml") else "[" * 100_000
    (tmp_path / target).write_text(nested, encoding="utf-8")

    rows = {row.harness: row for row in preflight.check_team_configs(tmp_path)}

    member = "codex" if target.endswith(".toml") else "claude"
    assert not rows[member].ok and "invalid" in rows[member].detail


def test_app_identity_off_macos_is_reported_as_unchecked_not_missing(monkeypatch) -> None:
    monkeypatch.setattr(preflight, "desktop_checks_default", lambda: False)

    rows = preflight.check_apps()

    assert {row.harness for row in rows} == {"codex", "claude", "agy"}
    for row in rows:
        assert not row.ok
        assert "macOS" in row.detail and "not found" not in row.detail
        assert "Applications" not in row.detail
        assert not row.remedy.startswith("install")


def test_explicit_applications_folder_is_checked_on_every_platform(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(preflight, "desktop_checks_default", lambda: False)
    applications = tmp_path / "Applications"
    for name in ("ChatGPT", "Claude", "Antigravity"):
        _app(applications, name)

    assert all(row.ok for row in preflight.check_apps(applications))


def test_main_passes_no_applications_folder_unless_asked(
    repo_root: Path, monkeypatch, capsys,
) -> None:
    seen = []
    monkeypatch.setattr(preflight, "check_apps", lambda *a: seen.append(a) or [])
    monkeypatch.setattr(preflight, "check_team_configs", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_team_handshakes", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_native_discovery", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_agy_app_permission", lambda *_a: preflight.Result("a", True, ""))
    monkeypatch.setattr(preflight, "check_agy_permission", lambda *_a: preflight.Result("c", True, ""))

    preflight.main(["--repo-root", str(repo_root), "--desktop"])
    preflight.main(["--repo-root", str(repo_root), "--desktop", "--applications", "/x"])

    assert seen == [(None,), (Path("/x"),)]


def test_main_reports_both_agy_permission_scopes(
    tmp_path: Path, repo_root: Path, monkeypatch, capsys,
) -> None:
    monkeypatch.setattr(preflight, "check_apps", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_team_configs", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_team_handshakes", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_native_discovery", lambda *_a: [])
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"userSettings": {"globalPermissionGrants": {
        "allow": ["mcp(pipeline-team/*)"],
    }}}), encoding="utf-8")

    code = preflight.main([
        "--repo-root", str(repo_root), "--desktop",
        "--agy-settings", str(tmp_path / "absent.json"), "--agy-config", str(config),
    ])

    output = capsys.readouterr().out
    assert "PASS agy-app-permission" in output and "PASS agy-cli-permission" in output
    assert code == 0


def test_main_fails_when_any_required_app_check_fails(
    repo_root: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(
        preflight,
        "check_apps",
        lambda *_a: [preflight.Result("agy", False, "missing")],
    )
    monkeypatch.setattr(preflight, "check_team_configs", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_team_handshakes", lambda *_a: [])
    monkeypatch.setattr(preflight, "check_native_discovery", lambda *_a: [])
    monkeypatch.setattr(
        preflight,
        "check_agy_permission",
        lambda *_a: preflight.Result("agy-permission", True, "fixture"),
    )
    monkeypatch.setattr(
        preflight,
        "check_agy_app_permission",
        lambda *_a: preflight.Result("agy-app-permission", True, "fixture"),
    )

    assert preflight.main(["--repo-root", str(repo_root), "--desktop"]) == 1
    assert "FAIL agy" in capsys.readouterr().out


def test_desktop_checks_are_opt_in_off_macos_and_default_on_it(
    repo_root: Path, monkeypatch, capsys,
) -> None:
    green = preflight.Result("fixture", True, "green")
    monkeypatch.setattr(preflight, "check_team_configs", lambda *_a: [green])
    monkeypatch.setattr(preflight, "check_team_handshakes", lambda *_a: [green])
    monkeypatch.setattr(
        preflight, "check_apps", lambda *_a: [preflight.Result("agy", False, "missing")]
    )
    monkeypatch.setattr(preflight, "check_native_discovery", lambda *_a: [])
    monkeypatch.setattr(
        preflight, "check_agy_permission",
        lambda *_a: preflight.Result("agy-cli-permission", True, "fixture"),
    )
    monkeypatch.setattr(
        preflight, "check_agy_app_permission",
        lambda *_a: preflight.Result("agy-app-permission", True, "fixture"),
    )

    monkeypatch.setattr(preflight, "desktop_checks_default", lambda: False)
    assert preflight.main(["--repo-root", str(repo_root)]) == 0
    output = capsys.readouterr().out
    assert "SKIP desktop" in output and "FAIL agy" not in output
    assert preflight.main(["--repo-root", str(repo_root), "--desktop"]) == 1
    assert "FAIL agy" in capsys.readouterr().out

    monkeypatch.setattr(preflight, "desktop_checks_default", lambda: True)
    assert preflight.main(["--repo-root", str(repo_root)]) == 1
    assert "SKIP desktop" not in capsys.readouterr().out
    assert preflight.main(["--repo-root", str(repo_root), "--no-desktop"]) == 0


def test_main_requires_native_discovery_and_agy_permission(
    repo_root: Path, monkeypatch, capsys,
) -> None:
    green = preflight.Result("fixture", True, "green")
    monkeypatch.setattr(preflight, "check_apps", lambda *_a: [green])
    monkeypatch.setattr(preflight, "check_team_configs", lambda *_a: [green])
    monkeypatch.setattr(preflight, "check_team_handshakes", lambda *_a: [green])
    monkeypatch.setattr(
        preflight,
        "check_native_discovery",
        lambda *_a: [preflight.Result("agy-native-mcp", False, "not discovered")],
    )
    monkeypatch.setattr(
        preflight,
        "check_agy_permission",
        lambda *_a: preflight.Result("agy-cli-permission", True, "green"),
    )
    monkeypatch.setattr(
        preflight,
        "check_agy_app_permission",
        lambda *_a: preflight.Result("agy-app-permission", True, "green"),
    )
    assert preflight.main(["--repo-root", str(repo_root), "--desktop"]) == 1
    assert "FAIL agy-native-mcp" in capsys.readouterr().out

    monkeypatch.setattr(preflight, "check_native_discovery", lambda *_a: [green])
    monkeypatch.setattr(
        preflight,
        "check_agy_permission",
        lambda *_a: preflight.Result("agy-cli-permission", False, "ask mode"),
    )
    assert preflight.main(["--repo-root", str(repo_root), "--desktop"]) == 1
    assert "FAIL agy-cli-permission" in capsys.readouterr().out

    monkeypatch.setattr(
        preflight,
        "check_agy_permission",
        lambda *_a: preflight.Result("agy-cli-permission", True, "green"),
    )
    monkeypatch.setattr(
        preflight,
        "check_agy_app_permission",
        lambda *_a: preflight.Result("agy-app-permission", False, "app will ask"),
    )
    assert preflight.main(["--repo-root", str(repo_root), "--desktop"]) == 1
    assert "FAIL agy-app-permission" in capsys.readouterr().out


def test_every_green_row_has_a_measured_failure_mode(
    tmp_path: Path, repo_root: Path
) -> None:
    missing_apps = preflight.check_apps(tmp_path / "none")
    assert any(not row.ok for row in missing_apps)

    broken = tmp_path / "broken"
    broken.mkdir()
    config_rows = preflight.check_team_configs(broken)
    assert all(not row.ok for row in config_rows)

    # Reversion control: the real checked-in rows are independently green.
    assert all(row.ok for row in preflight.check_team_configs(repo_root))
