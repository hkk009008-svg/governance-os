#!/usr/bin/env python3
"""Read-only readiness check for the three desktop-app integrations.

Measures app bundles, project MCP bindings, adapter handshakes, native config
views, and the AGY permission without launching a model or sending a message.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager
from pathlib import Path

import team
import team_store
from native_app_readiness import (
    AGY_PLUGIN_CONFIG,
    AGY_PLUGIN_MANIFEST as _AGY_PLUGIN_MANIFEST,
    DEFAULT_AGY_CONFIG,
    DEFAULT_AGY_SETTINGS,
    TEAM_TOOLS,
    NativeResult as Result,
    check_agy_app_permission,
    check_agy_permission,
    check_native_discovery,
    load_agy_plugin_config,
    read_structured,
    team_binding,
)


APP_BUNDLES = {
    "codex": (
        ("ChatGPT.app", "com.openai.codex", "ChatGPT"),
        ("Codex.app", "com.openai.codex", "Codex"),
    ),
    "claude": (("Claude.app", "com.anthropic.claudefordesktop", "Claude"),),
    "agy": (
        ("Antigravity.app", "com.google.antigravity", "Antigravity"),
        ("Antigravity IDE.app", "com.google.antigravity-ide", "Electron"),
    ),
}
CONFIG_PATHS = {
    "codex": ".codex/config.toml",
    "claude": ".mcp.json",
    "agy": AGY_PLUGIN_CONFIG.as_posix(),
}
AGY_PLUGIN_MANIFEST = _AGY_PLUGIN_MANIFEST.as_posix()


def desktop_checks_default() -> bool:
    """App bundles and native app caches exist only on macOS hosts."""
    return sys.platform == "darwin"


def check_apps(applications: Path | None = None) -> list[Result]:
    """Verify each app's bundle identity, under /Applications unless told otherwise.

    Bundle identity exists only on macOS. Elsewhere, unless a folder is named,
    each row says the identity went unchecked rather than that the app is
    missing; it stays a FAIL because nothing was verified.
    """
    if applications is None:
        if not desktop_checks_default():
            return [
                Result(
                    member, False,
                    f"app bundle identity is checkable only on macOS; not checked on {sys.platform}",
                    "confirm the desktop app yourself, or run --desktop on macOS",
                )
                for member in APP_BUNDLES
            ]
        applications = Path("/Applications")
    results = []
    for member, identities in APP_BUNDLES.items():
        present = [item for item in identities if (applications / item[0]).is_dir()]
        if not present:
            labels = " / ".join(item[0].removesuffix(".app") for item in identities)
            results.append(Result(member, False, f"desktop app not found under {applications}", f"install {labels}"))
            continue
        failures = []
        for name, expected_id, expected_executable in present:
            bundle = applications / name
            try:
                with (bundle / "Contents/Info.plist").open("rb") as handle:
                    payload = plistlib.load(handle)
                executable = payload.get("CFBundleExecutable")
                binary = bundle / "Contents/MacOS" / str(executable)
                if (
                    payload.get("CFBundleIdentifier") != expected_id
                    or executable != expected_executable
                    or not binary.is_file()
                    or not os.access(binary, os.X_OK)
                ):
                    raise ValueError("bundle identifier or executable does not match")
                version = payload.get("CFBundleShortVersionString") or payload.get("CFBundleVersion") or "version unreported"
            except (OSError, ValueError, plistlib.InvalidFileException) as exc:
                failures.append(f"{name}: {exc}")
                continue
            results.append(Result(member, True, f"{name} {version}"))
            break
        else:
            results.append(Result(member, False, "desktop app identity invalid: " + "; ".join(failures), "reinstall the expected desktop app"))
    return results


def _load_member_config(root: Path, member: str) -> dict:
    if member == "agy":
        return load_agy_plugin_config(root)
    path = root / CONFIG_PATHS[member]
    payload = read_structured(path, toml=member == "codex")
    table = "mcp_servers" if member == "codex" else "mcpServers"
    if not isinstance(payload, dict) or set(payload) != {table}:
        raise ValueError(f"project config must contain only the {table} table")
    servers = payload.get(table)
    if not isinstance(servers, dict):
        raise ValueError("MCP server table is missing")
    if set(servers) != {"pipeline-team"}:
        raise ValueError(
            "project MCP server inventory must contain exactly pipeline-team"
        )
    config = servers["pipeline-team"]
    if not isinstance(config, dict):
        raise ValueError("pipeline-team server config must be an object")
    return config


def _validate_member_config(root: Path, member: str, config: dict) -> None:
    """Check one loaded entry; AGY's arrives already pinned by load_agy_plugin_config."""
    expected = team_binding(member)
    launcher = root / "pipeline/git-pipeline-team"
    if launcher.is_symlink() or not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise ValueError("repository team launcher is missing or not executable")
    if config.get("args") != expected["args"]:
        raise ValueError(f"{member} label must be configured by args {expected['args']!r}, got {config.get('args')!r}")
    if config.get("command") != expected["command"] or not (root / "bin/pipeline").is_file():
        raise ValueError("command must use the repository team launcher")
    if extras := set(config) - {"command", "args", "type", "cwd", "env"}:
        raise ValueError(f"unsupported config keys: {sorted(extras)}")
    if config.get("type", "stdio") != "stdio":
        raise ValueError("pipeline-team must use stdio transport")
    if config.get("cwd", ".") != expected.get("cwd", "."):
        raise ValueError(f"workspace cwd, when present, must be {expected.get('cwd', '.')!r}")
    if config.get("env") not in ({}, None):
        raise ValueError("team label and repository may not come from environment overrides")
    if member == "claude":
        settings = read_structured(root / ".claude/settings.json")
        if not isinstance(settings, dict):
            raise ValueError("Claude project settings must be an object")
        allowed_settings = {
            "$comment", "enabledMcpjsonServers", "enableAllProjectMcpServers",
        }
        if extras := set(settings) - allowed_settings:
            raise ValueError(
                f"Claude project settings contain unsupported keys: {sorted(extras)}"
            )
        if settings.get("enabledMcpjsonServers") != ["pipeline-team"]:
            raise ValueError(
                "Claude must approve exactly the pipeline-team project server"
            )
        broad_approval = settings.get("enableAllProjectMcpServers")
        if broad_approval is not None and broad_approval is not False:
            raise ValueError("Claude may not broadly approve all project MCP servers")


def check_team_configs(root: Path, members=team.MEMBERS) -> list[Result]:
    root = root.resolve()
    results = []
    for member in members:
        try:
            _validate_member_config(root, member, _load_member_config(root, member))
        except (OSError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
            repair = CONFIG_PATHS[member]
            if member == "agy":
                repair = f"{AGY_PLUGIN_MANIFEST} and {repair}"
            results.append(Result(member, False, f"{member} project MCP config invalid: {exc}", f"repair {repair}"))
        else:
            results.append(Result(member, True, f"{CONFIG_PATHS[member]} configures member={member}"))
    return results


def _handshake_requests() -> tuple[dict, ...]:
    return (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": team.MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "pipeline-preflight", "version": "1"},
        }},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "team_status", "arguments": {}},
        },
    )


def _send_protocol_line(process: subprocess.Popen, payload: dict) -> None:
    if process.stdin is None:
        raise OSError("adapter stdin is unavailable")
    process.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode())
    process.stdin.flush()


def _kill_job_on_close(kernel, job) -> None:
    """Make Windows end every job process when the last job handle closes.

    A hard-killed preflight (TerminateProcess) runs no finally block; this limit
    still takes a wedged adapter and its descendants down with it.
    """
    import ctypes

    class BasicLimits(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class ExtendedLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),  # IO_COUNTERS
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # 9 is JobObjectExtendedLimitInformation; the basic class cannot carry this flag.
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _disposable_adapter(argv, *, cwd, env, stderr):
    """Confine timeout cleanup to the process group or job owned by this probe."""
    job = None
    command = argv
    with ExitStack() as resources:
        if os.name == "nt":
            import ctypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = ctypes.c_void_p
            job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
            if not job.value:
                raise ctypes.WinError(ctypes.get_last_error())
            resources.callback(kernel.CloseHandle, job)
            _kill_job_on_close(kernel, job)
            # The base interpreter (not the venv redirector) waits for membership
            # in our private job before it starts the adapter or any descendants.
            bootstrap = (
                "import os, subprocess, sys\n"
                "if os.read(0, 1) == b'1': sys.exit(subprocess.call(sys.argv[1:]))"
            )
            command = [sys._base_executable, "-I", "-S", "-c", bootstrap, *argv]
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=stderr, bufsize=0, start_new_session=os.name != "nt",
        )
        resources.callback(process.stdout.close)
        resources.callback(process.stdin.close)
        try:
            if job:
                if not kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(process._handle))):
                    raise ctypes.WinError(ctypes.get_last_error())
                process.stdin.write(b"1")
            yield process
        finally:
            if job:
                # Also reaches children whose immediate parent already exited.
                if not kernel.TerminateJobObject(job, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
                if process.returncode is None:
                    process.kill()  # Also covers a failure to assign the waiting launcher.
            elif process.returncode is None:
                # The group leader's PID has not been reaped or recycled.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=2)


def _nonblocking_reader(pipe):
    """Return a read() that never blocks: bytes, None while empty, b"" at EOF.

    POSIX sets O_NONBLOCK. Windows CPython 3.11 cannot do that for pipes (no
    os.set_blocking), so on Windows PeekNamedPipe reports how many bytes are
    waiting and only those are read.
    """
    if os.name != "nt":
        os.set_blocking(pipe.fileno(), False)
        return lambda: pipe.read(64 * 1024)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = (
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD,
    )
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(pipe.fileno())

    def read():
        waiting = wintypes.DWORD()
        if not peek(handle, None, 0, None, ctypes.byref(waiting), None):
            error = ctypes.get_last_error()
            if error == 109:  # ERROR_BROKEN_PIPE: drained, and every writer closed
                return b""
            raise ctypes.WinError(error)
        return pipe.read(min(waiting.value, 64 * 1024)) if waiting.value else None

    return read


def _captured(errors) -> str:
    errors.seek(0)
    return errors.read(os.fstat(errors.fileno()).st_size).decode("utf-8", "replace")


def _stderr_tail(stderr: str, *, lines: int = 5, chars: int = 800) -> str:
    """The last few stderr lines on one line, bounded for a preflight row."""
    kept = [line.strip() for line in stderr.splitlines() if line.strip()][-lines:]
    text = " | ".join(kept)
    return text if len(text) <= chars else "..." + text[-chars:]


def _run_handshake(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float = 10,
) -> subprocess.CompletedProcess:
    """Exchange MCP frames in lifecycle order with a disposable adapter.

    An adapter that exits or stops reading early still yields its exit status
    and stderr; a timeout carries the stderr captured so far.
    """

    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        return seconds

    def read_lines(pipe):
        # A wrapper may exit while a descendant still has this pipe open. A
        # nonblocking read lets us close our end without waiting for EOF.
        read = _nonblocking_reader(pipe)
        pending = bytearray()
        while True:
            seconds = remaining()
            chunk = read()
            if chunk is None:
                time.sleep(min(0.01, seconds))
                continue
            if not chunk:
                if pending:
                    yield pending.decode()
                return
            parts = chunk.split(b"\n")
            for part in parts[:-1]:
                pending.extend(part)
                yield pending.decode() + "\n"
                pending.clear()
            pending.extend(parts[-1])

    with tempfile.TemporaryFile() as errors:
        try:
            with _disposable_adapter(argv, cwd=cwd, env=env, stderr=errors) as process:
                lines = read_lines(process.stdout)
                stdout = []

                def exchange(*frames) -> bool:
                    """Send frames, then read one reply; False once the adapter is gone."""
                    try:
                        for frame in frames:
                            _send_protocol_line(process, frame)
                    except OSError:  # EPIPE on POSIX, EINVAL on Windows: reader exited
                        return False
                    line = next(lines, None)
                    if line is None:
                        return False
                    stdout.append(line)
                    return True

                initialize, initialized, listed, status = _handshake_requests()
                if exchange(initialize):
                    try:
                        first = json.loads(stdout[0])
                    except json.JSONDecodeError:
                        first = None
                    if (
                        isinstance(first, dict)
                        and first.get("id") == 1
                        and isinstance(first.get("result"), dict)
                    ):
                        if exchange(initialized, listed):
                            exchange(status)
                # Fewer than three replies fail _handshake_valid; the exit status
                # and stderr below say why.
                process.stdin.close()
                stdout.extend(lines)
                returncode = process.wait(timeout=remaining())
                return subprocess.CompletedProcess(argv, returncode, "".join(stdout), _captured(errors))
        except subprocess.TimeoutExpired as expired:
            expired.stderr = _captured(errors)
            raise


def _handshake_valid(stdout: str, member: str) -> tuple[bool, str]:
    if not stdout.strip():
        return False, "process exited successfully with an empty response"
    try:
        responses = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        return False, f"response is not JSON: {exc}"
    initialized = responses[0]
    if not isinstance(initialized, dict):
        return False, "response is not a JSON-RPC object"
    if initialized.get("jsonrpc") != "2.0":
        return False, "response is not JSON-RPC 2.0"
    try:
        result = initialized["result"]
        name = result["serverInfo"]["name"]
        version = result["protocolVersion"]
        tools = result["capabilities"]["tools"]
    except (KeyError, TypeError):
        return False, "response lacks result.serverInfo, protocolVersion, or tool capabilities"
    if initialized.get("id") != 1 or name != "pipeline-team":
        return False, "response identity does not match pipeline-team request id 1"
    if version != team.MCP_PROTOCOL_VERSION or not isinstance(tools, dict):
        return False, "response protocol or tool capability is incompatible"
    if len(responses) != 3:
        return False, f"expected three protocol responses, got {len(responses)} lines"
    listed = responses[1]
    if not isinstance(listed, dict):
        return False, "tools/list response is not a JSON-RPC object"
    if listed.get("jsonrpc") != "2.0" or listed.get("id") != 2:
        return False, "tools/list response is not JSON-RPC 2.0 request id 2"
    try:
        definitions = listed["result"]["tools"]
    except (KeyError, TypeError):
        return False, "tools/list response lacks tool definitions"
    if not isinstance(definitions, list) or not all(
        isinstance(item, dict) and isinstance(item.get("name"), str)
        and isinstance(item.get("inputSchema"), dict) for item in definitions
    ):
        return False, "tools/list returned invalid tool definitions or input schemas"
    names = {item["name"] for item in definitions}
    if names != TEAM_TOOLS:
        return False, f"tools/list returned unexpected tools: {sorted(names)}"
    called = responses[2]
    if not isinstance(called, dict) or called.get("jsonrpc") != "2.0" or called.get("id") != 3:
        return False, "team_status response is not JSON-RPC 2.0 request id 3"
    try:
        tool_result = called["result"]
        status = tool_result["structuredContent"]
    except (KeyError, TypeError):
        return False, "team_status response lacks structured content"
    if (
        tool_result.get("isError") is not False
        or not isinstance(status, dict)
        or status.get("member") != member
        or status.get("grants_authority") is not False
    ):
        return False, "team_status did not execute under the configured member label"
    return True, (
        f"stdio initialize {version} listed all three tools and executed "
        f"team_status as member={member}"
    )


def _clean_windows_preflight_store(path: Path) -> None:
    import team_windows

    if path.parent.exists():
        team_windows.validate_private(path.parent)
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
        path.parent.rmdir()


def check_team_handshakes(root: Path, members=team.MEMBERS) -> list[Result]:
    root = root.resolve()
    results = []
    environment = {
        key: value for key, value in os.environ.items()
        if key not in {"GIT_INDEX_FILE", "PIPELINE_TEAM_DISCOVERY_ONLY"}
    }
    with tempfile.TemporaryDirectory(prefix="pipeline-team-preflight-") as scratch, ExitStack() as cleanup:
        test_repo = Path(scratch) / "repo"
        test_repo.mkdir()
        try:
            git = "/usr/bin/git"
            if os.name == "nt":
                import team_windows
                git = team_windows.repository_git()
            subprocess.run(
                [git, "init", "-q", "-b", "main"], cwd=test_repo,
                env={key: value for key, value in environment.items() if not key.startswith("GIT_")},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                timeout=10, check=True,
            )
            if os.name == "nt":
                store = team_store.mailbox_path((test_repo / ".git").resolve())
                if os.path.lexists(store.parent):
                    raise ValueError("temporary repository mailbox already exists")
                cleanup.callback(_clean_windows_preflight_store, store)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return [Result(member, False, f"temporary Git preflight unavailable: {exc}") for member in members]
        for member in members:
            try:
                config = _load_member_config(root, member)
                _validate_member_config(root, member, config)
                run_cwd = (
                    (root / AGY_PLUGIN_CONFIG.parent / config["cwd"]).resolve()
                    if member == "agy"
                    else root
                )
                completed = _run_handshake(
                    [config["command"], *config["args"], "--repo-root", str(test_repo)],
                    cwd=run_cwd, env=environment,
                )
            except (OSError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError, subprocess.SubprocessError) as exc:
                detail = f"handshake failed: {exc}"
                stderr = getattr(exc, "stderr", None)
                if isinstance(stderr, str) and (tail := _stderr_tail(stderr)):
                    detail += f"; stderr: {tail}"
                results.append(Result(member, False, detail))
                continue
            if completed.returncode:
                detail = _stderr_tail(completed.stderr) or "no stderr"
                results.append(Result(member, False, f"adapter exited {completed.returncode}: {detail}"))
                continue
            ok, detail = _handshake_valid(completed.stdout, member)
            if not ok and (tail := _stderr_tail(completed.stderr)):
                detail += f"; stderr: {tail}"
            results.append(Result(member, ok, detail, "inspect the app's MCP log" if not ok else ""))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bin/pipeline preflight")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--member", choices=team.MEMBERS, action="append",
                        help="check the project binding and transport for this member (repeatable)")
    parser.add_argument("--applications", type=Path, default=None,
                        help="check app bundles in this folder (default: /Applications, macOS only)")
    parser.add_argument("--agy-settings", type=Path, default=DEFAULT_AGY_SETTINGS)
    parser.add_argument("--agy-config", type=Path, default=DEFAULT_AGY_CONFIG)
    parser.add_argument(
        "--desktop", action=argparse.BooleanOptionalAction, default=None,
        help="also check app bundles, native discovery, and the AGY permission "
             "(default: only on macOS)",
    )
    args = parser.parse_args(argv)
    desktop = desktop_checks_default() if args.desktop is None else args.desktop
    root = args.repo_root.resolve()
    selected = {} if args.member is None else {"members": tuple(dict.fromkeys(args.member))}
    results = check_team_configs(root, **selected) + check_team_handshakes(root, **selected)
    if desktop:
        results = (
            check_apps(args.applications) + results + check_native_discovery(root)
            + [
                check_agy_app_permission(args.agy_config),
                check_agy_permission(args.agy_settings, args.agy_config),
            ]
        )
    for result in results:
        print(f"{'PASS' if result.ok else 'FAIL'} {result.harness}: {result.detail}")
        if result.remedy:
            print(f"  remedy: {result.remedy}")
    if not desktop:
        print(
            "SKIP desktop: app bundle, native discovery, and AGY permission checks "
            "run on macOS by default or with --desktop"
        )
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
