"""Native MCP discovery proxies and the explicit AGY team permission."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Mapping, NamedTuple
from urllib.parse import unquote, urlsplit

import git_runner
from team_mcp import tool_definitions


SERVER = "pipeline-team"
AGY_TOOL_PERMISSION = f"mcp({SERVER}/*)"
DEFAULT_AGY_SETTINGS = Path.home() / ".gemini/antigravity-cli/settings.json"
# The Antigravity app's grants; the AGY CLI merges them under its own settings.
DEFAULT_AGY_CONFIG = Path.home() / ".gemini/config/config.json"
DEFAULT_AGY_PROJECTS = Path.home() / ".gemini/config/projects"
DEFAULT_AGY_TOOL_ROOTS = tuple(
    Path.home() / f".gemini/{name}/mcp"
    for name in ("antigravity", "antigravity-ide", "antigravity-cli")
)
AGY_PLUGIN_CONFIG = Path(".agents/plugins/pipeline-team/mcp_config.json")
AGY_PLUGIN_MANIFEST = Path(".agents/plugins/pipeline-team/plugin.json")
AGY_PLUGIN_CWD = "../../.."
# Antigravity caches a plugin's server as <plugin>_<server>; load_agy_plugin_config
# pins both the manifest name and the only server key to SERVER. A user-global
# server of the same name is cached under the bare name and is not this binding.
AGY_TOOL_CACHE = f"{SERVER}_{SERVER}"


def agy_workspace_storage(
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    home: Path | None = None,
) -> tuple[Path, ...]:
    """Antigravity's VS Code workspace storage under the Electron app-data folder."""
    home = Path.home() if home is None else home
    if platform == "darwin":
        base = home / "Library/Application Support"
    elif platform == "win32":
        base = Path(environ.get("APPDATA") or home / "AppData/Roaming")
    else:
        base = Path(environ.get("XDG_CONFIG_HOME") or home / ".config")
    return tuple(
        base / name / "User/workspaceStorage" for name in ("Antigravity", "Antigravity IDE")
    )


DEFAULT_AGY_WORKSPACES = agy_workspace_storage()


class NativeResult(NamedTuple):
    harness: str
    ok: bool
    detail: str
    remedy: str = ""


def _tool_payloads() -> dict[str, dict]:
    return {
        item["name"]: {
            "name": item["name"],
            "description": item["description"],
            "parameters": item["inputSchema"],
        }
        for item in tool_definitions("agy")
    }


TEAM_TOOLS = frozenset(_tool_payloads())


def read_structured(path: Path, *, toml: bool = False) -> object:
    """Parse one UTF-8 JSON (or TOML) file; any content defect raises ValueError.

    Apps and hand edits can leave truncated, non-UTF-8 (PowerShell 5.1
    redirection writes UTF-16) or absurdly nested files. Callers turn OSError
    and ValueError into FAIL rows, so such a file fails closed instead of
    crashing preflight or being decoded by guesswork.
    """
    text = path.read_text(encoding="utf-8")
    try:
        return tomllib.loads(text) if toml else json.loads(text)
    except RecursionError as exc:
        raise ValueError(f"{path.name} is nested too deeply to parse") from exc


def _member(payload: object, *keys: str) -> object:
    """``payload[key][key]...`` while every level is an object, else None."""
    for key in keys:
        if not isinstance(payload, dict):
            return None
        payload = payload.get(key)
    return payload


def _many(value: Path | tuple[Path, ...]) -> tuple[Path, ...]:
    return (value,) if isinstance(value, Path) else value


def _owned(path: Path, kind, *, private: bool = False):
    if os.name == "nt":
        import team_windows

        return team_windows.validate_owned(path, kind, private=private)
    info = path.lstat()
    if (
        not kind(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.geteuid()
        or (private and stat.S_IMODE(info.st_mode) & 0o022)
    ):
        raise ValueError(f"{path} is not an owned trusted path")
    return info


def portable_team_args(member: str) -> list[str]:
    return ["--exec-path=./pipeline", "pipeline-team", "--member", member]


def team_binding(member: str) -> dict:
    """The pipeline-team server entry each app's project config must hold.

    AGY's plugin entry must equal it exactly. Codex and Claude may also spell
    the defaults out (type stdio, cwd ".", empty env).
    """
    binding = {"command": "git", "args": portable_team_args(member)}
    if member == "agy":
        binding["cwd"] = AGY_PLUGIN_CWD  # from the plugin folder back to the root
    return binding


def _codex(root: Path, text: str) -> tuple[bool, str]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = {}
    transport = payload.get("transport") if isinstance(payload, dict) else None
    ok = (
        isinstance(transport, dict)
        and payload.get("name") == SERVER
        and payload.get("enabled") is True
        and transport.get("type") == "stdio"
        and transport.get("command") == "git"
        and transport.get("args") == portable_team_args("codex")
        and transport.get("cwd") in (None, ".", str(root))
    )
    detail = "Codex natively discovers enabled pipeline-team as member=codex"
    return ok, detail if ok else "Codex does not discover the expected enabled pipeline-team"


def _claude(root: Path, text: str) -> tuple[bool, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    fields = dict(line.split(":", 1) for line in lines[1:] if ":" in line)
    fields = {key: value.strip() for key, value in fields.items()}
    ok = (
        bool(lines)
        and lines[0] == f"{SERVER}:"
        and fields.get("Scope") == "Project config (shared via .mcp.json)"
        and fields.get("Status") == "✔ Connected"
        and fields.get("Type") == "stdio"
        and fields.get("Command") == "git"
        and fields.get("Args") == " ".join(portable_team_args("claude"))
    )
    detail = "Claude natively discovers connected pipeline-team as member=claude"
    return ok, detail if ok else "Claude has not approved and connected the expected pipeline-team"


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _folder_key(uri: object) -> str | None:
    """The local folder a ``file:`` URI names, in the form ``_path_key`` gives.

    Antigravity (a VS Code fork) writes ``file:///c%3A/repo`` where pathlib
    writes ``file:///C:/repo``. Decode exactly once, keep a Windows UNC host,
    and refuse other schemes, other hosts, queries and fragments.
    """
    if not isinstance(uri, str):
        return None
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme.lower() != "file" or parts.query or parts.fragment:
        return None
    path = unquote(parts.path)
    host = "" if parts.netloc.lower() in ("", "localhost") else parts.netloc
    if os.name == "nt":
        if host:
            path = f"//{host}{path}"
        elif path[:1] == "/" and path[2:3] == ":":
            path = path[1:]
    elif host:
        return None
    return _path_key(Path(path))


def _agy_workspace(
    root: Path, storage: Path | tuple[Path, ...], projects: Path,
) -> tuple[bool, str]:
    expected = {_path_key(path) for path in _registration_roots(root)}
    for storage_root in _many(storage):
        for path in storage_root.glob("*/workspace.json"):
            try:
                payload = read_structured(path)
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict) and _folder_key(
                payload.get("folder", payload.get("workspace"))
            ) in expected:
                return True, "Antigravity has registered this repository workspace"
    for path in projects.glob("*.json"):
        try:
            resources = _member(read_structured(path), "projectResources", "resources")
        except (OSError, ValueError):
            continue
        if isinstance(resources, list) and any(
            _folder_key(_member(item, "gitFolder", "folderUri")) in expected
            for item in resources
        ):
            return True, "Antigravity has registered this repository project"
    return False, "Antigravity has not registered this repository project or workspace"


def _registration_roots(root: Path) -> tuple[Path, ...]:
    """Return this checkout and its canonical primary worktree when linked."""
    resolved = root.resolve()
    roots = [resolved]
    if not (resolved / ".git").exists():
        return tuple(roots)
    try:
        result = git_runner.run_git(
            resolved,
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            mode="dashboard",
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return tuple(roots)  # Without Git, only this checkout's own registration counts.
    if result.returncode == 0:
        common = Path(result.stdout.strip()).resolve()
        primary = common.parent
        if primary not in roots:
            roots.append(primary)
    return tuple(roots)


def load_agy_plugin_config(root: Path) -> dict:
    """Load the exact workspace-plugin binding."""
    paths = (root / AGY_PLUGIN_MANIFEST, root / AGY_PLUGIN_CONFIG)
    for path in paths:
        try:
            _owned(path, stat.S_ISREG)
        except ValueError as exc:
            raise ValueError(f"{path.relative_to(root)} must be an owned regular file: {exc}") from exc
    manifest = read_structured(paths[0])
    if not isinstance(manifest, dict) or manifest.get("name") != SERVER:
        raise ValueError("Antigravity plugin manifest name must be pipeline-team")
    if extras := set(manifest) - {"$schema", "name", "description"}:
        raise ValueError(f"Antigravity plugin manifest has unsupported keys: {sorted(extras)}")
    payload = read_structured(paths[1])
    if not isinstance(payload, dict) or set(payload) != {"mcpServers"}:
        raise ValueError("Antigravity plugin MCP config must contain only mcpServers")
    servers = payload["mcpServers"]
    if not isinstance(servers, dict) or set(servers) != {SERVER}:
        raise ValueError("Antigravity plugin must configure exactly pipeline-team")
    config = servers[SERVER]
    if config != team_binding("agy") or (root / AGY_PLUGIN_CONFIG.parent / AGY_PLUGIN_CWD).resolve() != root.resolve():
        raise ValueError("Antigravity pipeline-team binding is not the exact member=agy adapter")
    return config


def _agy_tools(root: Path, tool_roots: Path | tuple[Path, ...]) -> tuple[bool, str]:
    """Require Antigravity's cache of this workspace plugin's tools to match exactly."""
    try:
        load_agy_plugin_config(root)
    except (OSError, ValueError) as exc:
        return False, f"Antigravity workspace plugin binding is invalid: {exc}"
    expected = _tool_payloads()
    for product_root in _many(tool_roots):
        directory = product_root / AGY_TOOL_CACHE
        try:
            _owned(directory, stat.S_ISDIR, private=True)
            json_names = {
                path.name for path in directory.iterdir() if path.suffix == ".json"
            }
            if json_names != {f"{tool}.json" for tool in TEAM_TOOLS}:
                raise ValueError("unexpected tool inventory")
            for tool in TEAM_TOOLS:
                path = directory / f"{tool}.json"
                _owned(path, stat.S_ISREG)
                if read_structured(path) != expected[tool]:
                    raise ValueError("stale or mismatched tool")
        except (OSError, ValueError):
            continue
        return True, f"Antigravity native cache matches the exact {SERVER} workspace-plugin tools"
    return False, "Antigravity has no fresh native tool inventory for the pipeline-team plugin"


def find_cli(member: str) -> str | None:
    """A member CLI from an absolute ``PATH`` entry, never the current directory.

    ``shutil.which`` on Windows searches the current directory before ``PATH``,
    and discovery runs from the checkout, so a ``codex.exe`` committed at its
    root would answer. Relative ``PATH`` entries are skipped for the same reason.
    """
    suffixes = [""]
    if os.name == "nt":
        pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        suffixes = [suffix for suffix in pathext.split(os.pathsep) if suffix]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip('"') if os.name == "nt" else entry
        if not entry or not os.path.isabs(entry):
            continue
        for suffix in suffixes:
            candidate = os.path.join(entry, member + suffix)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def check_native_discovery(
    root: Path, agy_workspaces: Path | tuple[Path, ...] = DEFAULT_AGY_WORKSPACES,
    agy_projects: Path = DEFAULT_AGY_PROJECTS,
    agy_tool_roots: Path | tuple[Path, ...] = DEFAULT_AGY_TOOL_ROOTS,
) -> list[NativeResult]:
    """Inspect native config views without launching a model."""
    checks = {
        "codex": (["mcp", "get", SERVER, "--json"], _codex),
        "claude": (["mcp", "get", SERVER], _claude),
    }
    environment = {key: value for key, value in os.environ.items() if key != "GIT_INDEX_FILE"}
    environment["CLAUDE_PROJECT_DIR"] = str(root.resolve())
    environment["PIPELINE_TEAM_DISCOVERY_ONLY"] = "1"
    if os.name == "nt":
        # The CLIs run from the checkout, and an npm shim starts `node` by bare
        # name: keep cmd.exe and CreateProcess out of the current directory for
        # every PATHEXT type, so no file committed at the root can answer.
        environment["NoDefaultCurrentDirectoryInExePath"] = "1"
    results = []
    for member, (arguments, validate) in checks.items():
        executable = find_cli(member)
        if executable is None:
            results.append(NativeResult(member, False, f"{member} CLI is unavailable for native discovery", f"install or expose the {member} app CLI on PATH"))
            continue
        try:
            completed = subprocess.run(
                [executable, *arguments], cwd=root.resolve(), env=environment,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            results.append(NativeResult(member, False, f"native discovery failed: {exc}"))
            continue
        if completed.returncode:
            detail = completed.stderr.strip() or completed.stdout.strip() or "no output"
            results.append(NativeResult(member, False, f"native discovery exited {completed.returncode}: {detail}", f"open this repository in {member} and inspect its MCP settings"))
            continue
        ok, detail = validate(root.resolve(), completed.stdout)
        results.append(NativeResult(member, ok, detail, "open this repository and approve or reload pipeline-team" if not ok else ""))
    for harness, check, remedy in (
        ("agy-registration", _agy_workspace(root, agy_workspaces, agy_projects), "open this exact folder in Antigravity, then refresh Installed MCP Servers"),
        ("agy-native-mcp", _agy_tools(root.resolve(), agy_tool_roots), "open this project and refresh its pipeline-team plugin; AGY CLI /mcp can refresh without a model"),
    ):
        ok, detail = check
        results.append(NativeResult(harness, ok, detail, remedy if not ok else ""))
    return results


_SHARED_GRANTS = "Antigravity shared config"
_SHARED_KEYS = ("userSettings", "globalPermissionGrants")
_CLI_GRANTS = "AGY CLI settings"


def _grant_scope(path: Path, keys: tuple[str, ...]) -> dict[str, list[str]] | None:
    """One scope's deny/ask/allow rules: None if its file is absent, ValueError if invalid.

    An omitted key at any depth means the scope sets no rules. A key that is
    present must hold an object at every depth, the last one included, so an
    explicit null or a list fails closed instead of reading as "no rules".
    """
    try:
        payload = read_structured(path)
    except FileNotFoundError:
        return None
    for depth, key in enumerate(keys):
        if not isinstance(payload, dict):
            raise ValueError(f"{'.'.join(keys[:depth]) or path.name} must be an object")
        if key not in payload:
            return {}
        payload = payload[key]
    if not isinstance(payload, dict):
        raise ValueError(f"{'.'.join(keys)} must be an object")
    rules = {priority: payload.get(priority, []) for priority in ("deny", "ask", "allow")}
    for priority, values in rules.items():
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ValueError(f"{priority} rules must be strings")
    return rules


def _permission_row(
    harness: str, product: str, scopes: list[tuple[str, dict]], remedy: str,
) -> NativeResult:
    """Fail on any broad, deny or ask rule in any scope; else pass on an exact allow."""
    failed = lambda detail, fix=remedy: NativeResult(harness, False, detail, fix)
    for label, rules in scopes:
        if any("mcp(*)" in values for values in rules.values()):
            return failed(f"{label} has an unsafe or overriding broad mcp(*) rule", f"remove mcp(*) and allow only {AGY_TOOL_PERMISSION}")
    matching = {AGY_TOOL_PERMISSION, *(f"mcp({SERVER}/{tool})" for tool in TEAM_TOOLS)}
    for priority in ("deny", "ask"):
        for label, rules in scopes:
            if matching.intersection(rules.get(priority, [])):
                return failed(f"{label} {priority} rules override the pipeline-team allow")
    if any(AGY_TOOL_PERMISSION in rules.get("allow", []) for _, rules in scopes):
        return NativeResult(harness, True, f"{product} allows global name scope {AGY_TOOL_PERMISSION}; avoid same-named untrusted servers")
    return failed(f"{product} will ask before pipeline-team tool calls")


def check_agy_app_permission(config: Path = DEFAULT_AGY_CONFIG) -> NativeResult:
    """Read the Antigravity app's own grant for interruption-free AGY tool calls."""
    harness, remedy = "agy-app-permission", f"approve {AGY_TOOL_PERMISSION} in the Antigravity app"
    try:
        shared = _grant_scope(config, _SHARED_KEYS)
    except (OSError, ValueError) as exc:
        return NativeResult(harness, False, f"{_SHARED_GRANTS} is invalid: {exc}", remedy)
    if shared is None:
        return NativeResult(harness, False, f"{_SHARED_GRANTS} is missing", remedy)
    return _permission_row(harness, "Antigravity app", [(_SHARED_GRANTS, shared)], remedy)


def check_agy_permission(
    settings: Path = DEFAULT_AGY_SETTINGS, config: Path = DEFAULT_AGY_CONFIG,
) -> NativeResult:
    """Read the AGY CLI's merged grants: its own settings plus the shared app config."""
    harness, remedy = "agy-cli-permission", f"approve {AGY_TOOL_PERMISSION} in Antigravity"
    scopes = []
    for path, keys, label in (
        (config, _SHARED_KEYS, _SHARED_GRANTS), (settings, ("permissions",), _CLI_GRANTS),
    ):
        try:
            rules = _grant_scope(path, keys)
        except (OSError, ValueError) as exc:
            return NativeResult(harness, False, f"{label} is invalid: {exc}", remedy)
        if rules is not None:
            scopes.append((label, rules))
    return _permission_row(harness, "AGY CLI", scopes, remedy)
