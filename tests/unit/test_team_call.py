"""One-shot callers and persistent MCP clients use the same mailbox."""
import json
import subprocess
import sys
from pathlib import Path

import team
from team_mcp import McpServer
from team_test_support import McpProcess, repo_factory, team_repo  # noqa: F401


def test_unavailable_store_is_a_tool_error_and_server_survives(team_repo, monkeypatch):
    member = team.Team(team_repo, "codex")
    server = McpServer(member)

    def temporarily_unavailable(**_arguments):
        raise PermissionError("fixture mailbox unavailable")

    with monkeypatch.context() as changes:
        changes.setattr(member, "status", temporarily_unavailable)
        assert server.call_tool("team_status", {})["isError"] is True
    assert server.call_tool("team_status", {})["structuredContent"]["member"] == "codex"


def test_shell_call_and_mcp_share_one_message_and_reply(team_repo):
    script = str(Path(team.__file__).with_name("cli.py"))

    def call(tool, arguments=None):
        command = [sys.executable, script, "team", "call", "--member", "codex", tool]
        payload = None
        if arguments is not None:
            command.append("--stdin")
            payload = json.dumps(arguments, ensure_ascii=False).encode("utf-8")
        output = subprocess.run(command, cwd=team_repo, input=payload, capture_output=True, check=True)
        return json.loads(output.stdout)

    assert call("team_status")["resume_cursor"] == 0
    question = {"recipient": "claude", "idempotency_key": "fixture-input", "body": "接收確認 — 수신"}
    sent = call("team_send", question)
    assert call("team_send", question)["id"] == sent["id"]
    receiver = McpProcess(team_repo, "claude")
    try:
        received = receiver.tool("team_wait")
        assert received["messages"][0]["body"] == question["body"]
        reply = receiver.tool("team_send", {
            "recipient": "codex", "reply_to": sent["id"],
            "idempotency_key": "fixture-reply", "body": "fixture reply",
        })
    finally:
        receiver.close()
    inbox = call("team_wait", {"after_id": sent["id"]})
    assert [(m["id"], m["reply_to"]) for m in inbox["messages"]] == [(reply["id"], sent["id"])]


def test_three_way_communication_between_agy_claude_and_codex(team_repo):
    script = str(Path(team.__file__).with_name("cli.py"))

    def call(member, tool, arguments=None):
        command = [sys.executable, script, "team", "call", "--member", member, tool]
        payload = None
        if arguments is not None:
            command.append("--stdin")
            payload = json.dumps(arguments, ensure_ascii=False).encode("utf-8")
        output = subprocess.run(command, cwd=team_repo, input=payload, capture_output=True, check=True)
        return json.loads(output.stdout)

    agy_to_claude = call("agy", "team_send", {
        "recipient": "claude",
        "idempotency_key": "agy-hello-claude",
        "body": "AGY -> Claude check-in",
    })
    broadcast = call("agy", "team_send", {
        "recipient": "all",
        "idempotency_key": "agy-broadcast",
        "body": "AGY -> all status sync",
    })

    claude = McpProcess(team_repo, "claude")
    codex = McpProcess(team_repo, "codex")
    try:
        claude_inbox = claude.tool("team_wait")
        assert [(m["id"], m["sender"], m["recipient"]) for m in claude_inbox["messages"]] == [
            (agy_to_claude["id"], "agy", "claude"),
            (broadcast["id"], "agy", "all"),
        ]
        claude_reply = claude.tool("team_send", {
            "recipient": "agy",
            "reply_to": agy_to_claude["id"],
            "idempotency_key": "claude-reply-agy",
            "body": "Claude received AGY",
        })

        codex_inbox = codex.tool("team_wait")
        assert [(m["id"], m["sender"], m["recipient"]) for m in codex_inbox["messages"]] == [
            (broadcast["id"], "agy", "all"),
        ]
        codex_reply = codex.tool("team_send", {
            "recipient": "agy",
            "reply_to": broadcast["id"],
            "idempotency_key": "codex-reply-agy",
            "body": "Codex received AGY broadcast",
        })
    finally:
        claude.close()
        codex.close()

    agy_inbox = call("agy", "team_wait", {"after_id": 0})
    assert [(m["id"], m["sender"], m["reply_to"]) for m in agy_inbox["messages"]] == [
        (claude_reply["id"], "claude", agy_to_claude["id"]),
        (codex_reply["id"], "codex", broadcast["id"]),
    ]


def test_shell_call_refuses_pathological_arguments_with_a_clean_exit(team_repo):
    script = str(Path(team.__file__).with_name("cli.py"))
    completed = subprocess.run(
        [sys.executable, script, "team", "call", "--member", "codex", "team_status", "--stdin"],
        cwd=team_repo, input=b"[" * 200_000, capture_output=True, timeout=60, check=False,
    )
    assert completed.returncode == 2, completed.stderr
    assert completed.stderr.startswith(b"bin/pipeline team: ")
    assert b"Traceback" not in completed.stderr


def test_shell_call_arguments_may_follow_byte_order_marks(team_repo):
    """Windows PowerShell 5.1 can start a native pipe with two UTF-8 marks."""
    script = str(Path(team.__file__).with_name("cli.py"))
    completed = subprocess.run(
        [sys.executable, script, "team", "call", "--member", "codex", "team_status", "--stdin"],
        cwd=team_repo, input=b"\xef\xbb\xbf" * 2 + b"{}", capture_output=True, timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["member"] == "codex"
