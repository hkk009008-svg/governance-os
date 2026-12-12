"""An adapter that fails must leave its own explanation in the preflight row."""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import harness_preflight as preflight


ANSWER_INITIALIZE = (
    "import json, sys\n"
    "request = json.loads(sys.stdin.readline())\n"
    "print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': {}}), flush=True)\n"
)


def _adapter(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "adapter.py"
    script.write_text(body, encoding="utf-8")
    return [sys.executable, str(script)]


def _rows_for(monkeypatch, repo_root: Path, argv: list[str], timeout: float = 10) -> str:
    """Run the real check_team_handshakes row logic against ``argv`` for codex."""
    real = preflight._run_handshake
    monkeypatch.setattr(preflight, "_load_member_config", lambda *_a: {
        "command": argv[0], "args": argv[1:],
    })
    monkeypatch.setattr(preflight, "_validate_member_config", lambda *_a: None)
    monkeypatch.setattr(
        preflight, "_run_handshake",
        lambda command, **kwargs: real(command, **kwargs, timeout=timeout),
    )
    [row] = preflight.check_team_handshakes(repo_root, ("codex",))
    assert not row.ok
    return row.detail


def test_adapter_exiting_before_initialize_reports_its_stderr(tmp_path: Path) -> None:
    argv = _adapter(
        tmp_path, "import sys\nsys.stderr.write('ROOT CAUSE: marker-A\\n')\nsys.exit(3)\n"
    )

    completed = preflight._run_handshake(argv, cwd=tmp_path, env=dict(os.environ))

    assert completed.returncode == 3
    assert "ROOT CAUSE: marker-A" in completed.stderr


def test_adapter_exiting_after_initialize_reports_its_stderr(tmp_path: Path) -> None:
    argv = _adapter(
        tmp_path,
        ANSWER_INITIALIZE + "sys.stdin.close()\nsys.stderr.write('ROOT CAUSE: marker-B\\n')\nsys.exit(5)\n",
    )

    completed = preflight._run_handshake(argv, cwd=tmp_path, env=dict(os.environ))

    assert completed.returncode == 5
    assert len(completed.stdout.splitlines()) == 1
    assert "ROOT CAUSE: marker-B" in completed.stderr


def test_early_exit_row_carries_a_bounded_stderr_tail(
    tmp_path: Path, repo_root: Path, monkeypatch,
) -> None:
    argv = _adapter(
        tmp_path,
        "import sys\n"
        "sys.stderr.write('noise line\\n' * 20000)\n"
        "sys.stderr.write('pipeline: no Python interpreter available\\n')\n"
        "sys.exit(4)\n",
    )

    detail = _rows_for(monkeypatch, repo_root, argv)

    assert detail.startswith("adapter exited 4: ")
    assert detail.endswith("pipeline: no Python interpreter available")
    assert len(detail) < 1000


def test_silent_success_without_answers_is_still_a_failure(
    tmp_path: Path, repo_root: Path, monkeypatch,
) -> None:
    argv = _adapter(tmp_path, "import sys\nsys.stderr.write('ROOT CAUSE: marker-F\\n')\n")

    detail = _rows_for(monkeypatch, repo_root, argv)

    assert "empty response" in detail
    assert "ROOT CAUSE: marker-F" in detail


def test_timed_out_adapter_row_carries_its_stderr(
    tmp_path: Path, repo_root: Path, monkeypatch,
) -> None:
    # Closes stdout but keeps running: the deadline, not EOF, ends the probe.
    argv = _adapter(
        tmp_path,
        "import os, sys, time\n"
        "sys.stderr.write('ROOT CAUSE: marker-T\\n'); sys.stderr.flush()\n"
        "os.close(1)\n"
        "time.sleep(30)\n",
    )

    started = time.monotonic()
    detail = _rows_for(monkeypatch, repo_root, argv, timeout=1)

    assert time.monotonic() - started < 8
    assert "timed out" in detail and "ROOT CAUSE: marker-T" in detail


def test_reader_never_blocks_and_drains_what_an_exited_writer_left() -> None:
    silent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, bufsize=0,
    )
    try:
        assert preflight._nonblocking_reader(silent.stdout)() is None
    finally:
        silent.kill()
        silent.wait(timeout=5)
        silent.stdout.close()

    exited = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdout.write('ready' * 100)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, bufsize=0,
    )
    try:
        exited.wait(timeout=10)
        read = preflight._nonblocking_reader(exited.stdout)
        data, deadline = b"", time.monotonic() + 5
        while (chunk := read()) != b"":
            assert time.monotonic() < deadline
            data += chunk or b""
        assert data == b"ready" * 100
    finally:
        exited.stdout.close()


@pytest.mark.skipif(os.name != "nt", reason="POSIX always has os.set_blocking")
def test_windows_handshake_reader_does_not_need_os_set_blocking(
    tmp_path: Path, monkeypatch,
) -> None:
    # Windows CPython 3.11 has no os.set_blocking; pyproject allows 3.11.
    monkeypatch.delattr(os, "set_blocking")
    argv = _adapter(
        tmp_path,
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    if 'id' in request:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': {}}), flush=True)\n",
    )

    completed = preflight._run_handshake(argv, cwd=tmp_path, env=dict(os.environ))

    assert completed.returncode == 0, completed.stderr
    assert len(completed.stdout.splitlines()) == 3


@pytest.mark.skipif(os.name != "nt", reason="POSIX always has os.set_blocking")
def test_windows_reader_still_honors_the_deadline_without_set_blocking(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.delattr(os, "set_blocking")
    argv = _adapter(tmp_path, "import time\ntime.sleep(30)\n")

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        preflight._run_handshake(argv, cwd=tmp_path, env=dict(os.environ), timeout=1)
    assert time.monotonic() - started < 4


_DRIVER = """
import os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import harness_preflight
child = sys.argv[2]
with harness_preflight._disposable_adapter(
    [sys.executable, child], cwd=os.getcwd(), env=dict(os.environ), stderr=subprocess.DEVNULL,
):
    time.sleep(60)
"""

_WEDGED = """
import os, time
from pathlib import Path
Path('wedged.pid').write_text(str(os.getpid()))
time.sleep(60)
"""


def _process_exits(pid: int, seconds: float) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel.OpenProcess(0x00100000 | 0x0001, False, pid)  # SYNCHRONIZE | TERMINATE
    if not handle:
        return True  # already gone
    try:
        if kernel.WaitForSingleObject(handle, int(seconds * 1000)) == 0:
            return True
        kernel.TerminateProcess(handle, 1)  # do not leave the probe behind
        return False
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object semantics")
def test_hard_killed_preflight_takes_its_adapter_with_it(tmp_path: Path) -> None:
    # TerminateProcess runs no finally block; only the job's kill-on-close limit
    # can stop an adapter that never reads stdin.
    (tmp_path / "driver.py").write_text(_DRIVER, encoding="utf-8")
    (tmp_path / "wedged.py").write_text(_WEDGED, encoding="utf-8")
    pipeline = Path(preflight.__file__).resolve().parent
    driver = subprocess.Popen(
        [sys.executable, "driver.py", str(pipeline), "wedged.py"], cwd=tmp_path,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        marker = tmp_path / "wedged.pid"
        while not marker.exists() or not marker.read_text():
            assert driver.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        pid = int(marker.read_text())
        driver.kill()
        driver.wait(timeout=5)

        assert _process_exits(pid, seconds=5)
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.wait(timeout=5)
