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
