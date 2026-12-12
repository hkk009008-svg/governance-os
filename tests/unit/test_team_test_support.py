"""The stdio test client fails fast and never leaves its adapter running."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from team_test_support import McpProcess, repo_factory as repo_factory, team_repo as team_repo


def _busy_wait_request(request_id: int) -> dict:
    # A long poll keeps the adapter busy without any fault of its own.
    return {
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": "team_wait", "arguments": {"wait_seconds": 30}},
    }


def test_a_missing_response_times_out_and_kills_the_server(team_repo: Path) -> None:
    app = McpProcess(team_repo, "claude")
    started = time.monotonic()
    with pytest.raises(AssertionError, match="no frame within"):
        app.exchange(_busy_wait_request(99), timeout=0.5)
    assert time.monotonic() - started < 10
    assert app.process.poll() is not None


def test_closing_a_server_that_does_not_exit_kills_it(team_repo: Path) -> None:
    app = McpProcess(team_repo, "claude")
    app._write(_busy_wait_request(99))
    with pytest.raises(AssertionError, match="did not exit"):
        app.close(timeout=0.5)
    assert app.process.poll() is not None
