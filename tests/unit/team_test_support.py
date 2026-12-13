"""Small process helpers shared by desktop-team tests."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import team
import team_store


posix_permissions = pytest.mark.skipif(os.name == "nt", reason="POSIX uid and mode bits")


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    )
    return completed.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Team Test")
    git(path, "config", "user.email", "team@example.invalid")
    (path / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-q", "-m", "test: base")
    return path


@pytest.fixture
def repo_factory(tmp_path: Path, request: pytest.FixtureRequest):
    """Give each disposable Windows repo its own disposable mailbox."""
    def create(name: str = "repo") -> Path:
        repo = make_repo(tmp_path / name)
        if os.name == "nt":
            directory = team_store.mailbox_path((repo / ".git").resolve()).parent
            # Only clean up the directory belonging to this newly created test repo.
            assert not directory.exists() and not directory.is_symlink()

            def cleanup() -> None:
                if directory.is_symlink():
                    directory.unlink()
                elif directory.exists():
                    for suffix in ("", "-wal", "-shm", "-journal"):
                        (directory / ("messages.sqlite3" + suffix)).unlink(missing_ok=True)
                    directory.rmdir()

            request.addfinalizer(cleanup)
        return repo

    return create


@pytest.fixture
def team_repo(repo_factory) -> Path:
    return repo_factory()


def private_store_directory(path: Path) -> None:
    if os.name == "nt":
        import team_windows

        team_windows.user_store_root(create=True)
        team_windows.secure_directory(path)
    else:
        path.mkdir(mode=0o700)


def make_symlink(path: Path, target: Path, *, directory: bool = False) -> None:
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("creating a Windows symbolic link requires permission")
        raise


class McpProcess:
    """One stdio adapter under test, read as raw newline-delimited frames.

    Every read has a deadline, and a failed start, read, or close kills the
    server, so a hung adapter fails its test instead of hanging the suite or
    outliving it.
    """

    TIMEOUT = 30.0

    def __init__(self, repo: Path, member: str, *, initialize: bool = True) -> None:
        environment = {
            key: value for key, value in os.environ.items() if key != "GIT_INDEX_FILE"
        }
        self.process = subprocess.Popen(
            [
                sys.executable,
                str(Path(team.__file__).resolve()),
                "serve",
                "--repo-root",
                str(repo),
                "--member",
                member,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        self._frames: queue.Queue[bytes | None] = queue.Queue()
        self._stderr: list[bytes] = []
        self._readers = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for reader in self._readers:
            reader.start()
        self._next_id = 1
        if not initialize:
            return
        try:
            initialized = self.request(
                "initialize",
                {
                    "protocolVersion": team.MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1"},
                },
            )
            assert initialized["protocolVersion"] == team.MCP_PROTOCOL_VERSION
            self.notify("notifications/initialized", {})
        except BaseException:
            self.kill()
            raise

    def __enter__(self) -> "McpProcess":
        return self

    def __exit__(self, *_exc_info) -> None:
        self.close()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for frame in iter(self.process.stdout.readline, b""):
            self._frames.put(frame)
        self._frames.put(None)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in iter(self.process.stderr.readline, b""):
            self._stderr.append(line)

    def stderr_text(self) -> str:
        return b"".join(self._stderr).decode("utf-8", errors="replace")

    def kill(self) -> None:
        """Stop the server now and release its pipes; safe to call twice."""
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=self.TIMEOUT)
        finally:
            self._release()

    def _release(self) -> None:
        # The readers stop at EOF once the server has exited; join them before
        # closing the pipes they read.
        for reader in self._readers:
            reader.join(timeout=self.TIMEOUT)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    def write_raw(self, data: bytes) -> None:
        assert self.process.stdin is not None
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except BaseException:
            self.kill()
            raise

    def _write(self, payload: dict) -> None:
        self.write_raw(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")

    def read_frame(self, timeout: float | None = None) -> bytes:
        """Return one raw frame; it must end in LF, never CRLF."""
        limit = self.TIMEOUT if timeout is None else timeout
        try:
            frame = self._frames.get(timeout=limit)
        except queue.Empty:
            self.kill()
            raise AssertionError(
                f"MCP server sent no frame within {limit:g}s; stderr: {self.stderr_text()}"
            ) from None
        if frame is None:
            self.kill()
            raise AssertionError(f"MCP server closed stdout; stderr: {self.stderr_text()}")
        if not frame.endswith(b"\n") or frame.endswith(b"\r\n"):
            self.kill()
            raise AssertionError(f"MCP frame must end in LF only: {frame[-32:]!r}")
        return frame

    def read_message(self, timeout: float | None = None) -> dict:
        return json.loads(self.read_frame(timeout).decode("utf-8"))

    def exchange(self, payload: dict, timeout: float | None = None) -> dict:
        """Send one request and return the whole response, error or result."""
        self._write(payload)
        return self.read_message(timeout)

    def request(
        self, method: str, params: dict | None = None, *, timeout: float | None = None
    ) -> dict:
        request_id = self._next_id
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        response = self.exchange(payload, timeout)
        assert response["id"] == request_id
        assert "error" not in response, response
        return response["result"]

    def notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._write(payload)

    def tool(self, name: str, arguments: dict | None = None) -> dict:
        result = self.request(
            "tools/call", {"name": name, "arguments": arguments or {}}
        )
        assert result["isError"] is False, result
        return result["structuredContent"]

    def close(self, timeout: float = 5.0) -> None:
        """End input, require a clean exit, and kill a server that does not exit."""
        try:
            if self.process.stdin is not None and not self.process.stdin.closed:
                try:
                    self.process.stdin.close()
                except OSError:
                    pass
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.kill()
                raise AssertionError(
                    f"MCP server did not exit within {timeout:g}s after stdin closed"
                ) from None
        finally:
            self._release()
        assert self.process.returncode == 0, self.stderr_text()
