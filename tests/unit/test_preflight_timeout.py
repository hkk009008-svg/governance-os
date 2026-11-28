"""A slow helper or verbose adapter must not stall a desktop preflight."""

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

import harness_preflight as preflight


def test_timeout_cleans_up_a_helper_that_inherited_the_protocol_pipe(tmp_path: Path) -> None:
    helper = tmp_path / "helper.py"
    helper.write_text(
        "from pathlib import Path\nimport sqlite3, time\n"
        "db = sqlite3.connect('helper.sqlite3')\n"
        "db.execute('BEGIN EXCLUSIVE')\n"
        "Path('started').touch()\n"
        "time.sleep(4)\n",
        encoding="utf-8",
    )
    adapter = tmp_path / "adapter.py"
    adapter.write_text(
        "import subprocess, sys\n"
        "sys.stdin.readline()\n"
        "subprocess.Popen([sys.executable, 'helper.py'], stdout=sys.stdout, stderr=sys.stderr)\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        preflight._run_handshake(
            [sys.executable, str(adapter)], cwd=tmp_path, env=dict(os.environ), timeout=1,
        )
    assert (tmp_path / "started").exists()
    assert time.monotonic() - started < 2.5
    # The adapter exited first. Its helper must also have released its lock.
    with closing(sqlite3.connect(tmp_path / "helper.sqlite3", timeout=0.5)) as observer:
        observer.execute("BEGIN EXCLUSIVE")


def test_stderr_larger_than_a_pipe_does_not_block_the_handshake(tmp_path: Path) -> None:
    adapter = tmp_path / "verbose.py"
    adapter.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    if request.get('id') == 1:\n"
        "        sys.stderr.write('v' * 262144 + 'done')\n"
        "        sys.stderr.flush()\n"
        "    if 'id' in request:\n"
        "        print(json.dumps({'id': request['id'], 'result': {}}), flush=True)\n",
        encoding="utf-8",
    )
    completed = preflight._run_handshake(
        [sys.executable, str(adapter)], cwd=tmp_path, env=dict(os.environ), timeout=2,
    )
    assert completed.returncode == 0
    assert completed.stderr == "v" * 262144 + "done"
    assert len(completed.stdout.splitlines()) == 3
