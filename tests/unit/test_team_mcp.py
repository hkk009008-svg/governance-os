"""End-to-end stdio MCP behavior for Codex, Claude, and AGY."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import team
import team_mcp
import team_store
from team_test_support import McpProcess, git, repo_factory as repo_factory, team_repo as team_repo


def test_linked_worktrees_share_one_store(team_repo: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    git(team_repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    try:
        sender = team.Team(team_repo, "codex")
        receiver = team.Team(linked, "claude")
        assert sender.store_path == receiver.store_path
        queued = sender.send("claude", "shared", idempotency_key="worktree")
        assert receiver.wait()["messages"][0]["id"] == queued["id"]
    finally:
        git(team_repo, "worktree", "remove", "--force", str(linked))


def test_three_stdio_mcp_apps_complete_round_trip(team_repo: Path) -> None:
    apps = [McpProcess(team_repo, member) for member in team.MEMBERS]
    codex, claude, agy = apps
    try:
        assert [tool["name"] for tool in codex.request("tools/list")["tools"]] == [
            "team_status", "team_send", "team_wait"
        ]
        first = codex.tool(
            "team_send",
            {"recipient": "claude", "body": "review", "idempotency_key": "chain-1"},
        )
        claude.tool("team_wait")
        reply = claude.tool(
            "team_send",
            {
                "recipient": "codex",
                "body": "reviewed",
                "reply_to": first["id"],
                "idempotency_key": "chain-2",
            },
        )
        codex.tool("team_wait", {"after_id": first["id"]})
        broadcast = codex.tool(
            "team_send",
            {
                "recipient": "all",
                "body": "accepted context",
                "idempotency_key": "chain-3",
            },
        )
        assert broadcast["id"] > reply["id"]
        assert agy.tool("team_wait")["messages"][-1]["body"] == "accepted context"
        agy_reply = agy.tool(
            "team_send",
            {
                "recipient": "codex",
                "body": "challenge complete",
                "reply_to": broadcast["id"],
                "idempotency_key": "chain-4",
            },
        )
        assert codex.tool("team_wait", {"after_id": broadcast["id"]})["messages"][0][
            "id"
        ] == agy_reply["id"]
    finally:
        for app in apps:
            app.close()


def test_stdio_status_compaction_and_own_message_readback(team_repo: Path) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        schema = codex.request("tools/list")["tools"][0]["inputSchema"]
        assert set(schema["properties"]) == {"message_id", "sent_limit", "focus", "handoff"}
        assert schema["properties"]["sent_limit"]["default"] == team.STATUS_SENT_DEFAULT
        assert {key: schema["properties"]["message_id"][key] for key in (
            "type", "minimum", "maximum"
        )} == {
            "type": "integer", "minimum": 1, "maximum": team.MAX_MESSAGE_ID,
        }
        body = "🙂large message " * 800
        queued = codex.tool("team_send", {
            "recipient": "claude", "body": body, "idempotency_key": "status-full",
        })
        wire = codex.request("tools/call", {"name": "team_status", "arguments": {}})
        assert body not in json.dumps(wire, ensure_ascii=False)
        assert len(json.dumps(wire, ensure_ascii=False).encode()) < 6000
        summary = wire["structuredContent"]["sent"][0]
        assert "body" not in summary
        assert summary["body_bytes"] == len(body.encode())
        full = codex.tool("team_status", {"message_id": queued["id"]})
        assert full["sent"][0]["body"] == body
        assert full["sent"][0]["grants_authority"] is False
        assert "identity_assurance" not in full
        assert len(codex.tool("team_status", {"sent_limit": 1})["sent"]) == 1
        inbound = team.Team(team_repo, "claude").send("codex", "unread", idempotency_key="inbound")
        assert codex.tool("team_status")["next_unread_id"] == inbound["id"]
        noted = codex.tool(
            "team_status", {"focus": "reviewing chain-1", "handoff": "NEXT: reply"}
        )
        assert next(m for m in noted["members"] if m["name"] == "codex")["focus"] == "reviewing chain-1"
        assert noted["handoff"] == "NEXT: reply"
        for arguments in (
            {"message_id": inbound["id"]}, {"message_id": True},
            {"message_id": None}, {"sent_limit": None}, {"sent_limit": 0},
            {"focus": None}, {"focus": 5}, {"handoff": ["x"]},
            {"message_id": queued["id"], "member": "claude"},
        ):
            rejected = codex.request("tools/call", {"name": "team_status", "arguments": arguments})
            assert rejected["isError"] is True
            assert "unread" not in rejected["content"][0]["text"]
        assert codex.tool("team_wait")["messages"][0]["id"] == inbound["id"]
    finally:
        codex.close()


def test_mcp_identity_is_not_a_tool_argument(team_repo: Path) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        called = codex.request(
            "tools/call",
            {
                "name": "team_send",
                "arguments": {
                    "sender": "claude",
                    "recipient": "agy",
                    "body": "spoof",
                    "idempotency_key": "spoof",
                },
            },
        )
        assert called["isError"] is True
        assert "sender" in called["content"][0]["text"]
        assert team.Team(team_repo, "agy").wait()["messages"] == []
    finally:
        codex.close()


def test_flushed_wait_replays_after_client_session_ends_before_cursor_advance(
    team_repo: Path,
) -> None:
    sent = team.Team(team_repo, "codex").send(
        "claude", "replay after flush", idempotency_key="after-flush"
    )
    first = McpProcess(team_repo, "claude")
    try:
        flushed = first.tool("team_wait", {"after_id": 0})
        assert flushed["messages"][0]["id"] == sent["id"]
    finally:
        first.close()

    restarted = McpProcess(team_repo, "claude")
    try:
        replayed = restarted.tool("team_wait", {"after_id": 0})
        assert replayed["messages"][0]["id"] == sent["id"]
        assert restarted.tool("team_wait", {"after_id": sent["id"]})[
            "messages"
        ] == []
    finally:
        restarted.close()


def test_wait_rejects_cursor_beyond_log_without_skipping_future_message(
    team_repo: Path,
) -> None:
    claude = McpProcess(team_repo, "claude")
    try:
        rejected = claude.request(
            "tools/call",
            {"name": "team_wait", "arguments": {"after_id": 1}},
        )
        assert rejected["isError"] is True
        assert "beyond the current message log" in rejected["content"][0]["text"]
        sent = team.Team(team_repo, "codex").send(
            "claude", "still visible", idempotency_key="after-bad-cursor"
        )
        assert claude.tool("team_wait", {"after_id": 0})["messages"][0]["id"] == sent["id"]
    finally:
        claude.close()


def test_wait_rejects_sent_id_that_would_skip_unread_inbound_message(
    team_repo: Path,
) -> None:
    inbound = team.Team(team_repo, "agy").send(
        "codex", "must remain visible", idempotency_key="mcp-unread"
    )
    codex = McpProcess(team_repo, "codex")
    try:
        outbound = codex.tool(
            "team_send",
            {
                "recipient": "claude",
                "body": "later outbound",
                "idempotency_key": "mcp-outbound",
            },
        )
        rejected = codex.request(
            "tools/call",
            {"name": "team_wait", "arguments": {"after_id": outbound["id"]}},
        )
        assert rejected["isError"] is True
        assert "skip unread addressed messages" in rejected["content"][0]["text"]
        assert codex.tool("team_wait", {"after_id": 0})["messages"][0]["id"] == inbound[
            "id"
        ]
    finally:
        codex.close()


def test_mcp_requires_initialize_then_initialized_notification(team_repo: Path) -> None:
    server = team.McpServer(team.Team(team_repo, "codex"))
    early = server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert early is not None and "error" in early

    initialized = server.dispatch(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {
                "protocolVersion": team.MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        }
    )
    assert initialized is not None and "result" in initialized
    not_ready = server.dispatch(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
    )
    assert not_ready is not None and "error" in not_ready

    assert server.dispatch(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
    ) is None
    listed = server.dispatch({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    assert listed is not None and "result" in listed


def test_tool_schema_matches_configured_adapter_constraints(team_repo: Path) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        tools = {item["name"]: item for item in codex.request("tools/list")["tools"]}
        send = tools["team_send"]["inputSchema"]
        assert send["properties"]["recipient"]["enum"] == ["claude", "agy", "all"]
        assert "idempotency_key" in send["required"]
        assert send["properties"]["idempotency_key"]["pattern"]
        assert send["properties"]["reply_to"]["maximum"] == team.MAX_MESSAGE_ID
        assert team.MAX_MESSAGE_ID == (1 << 53) - 1
        wait = tools["team_wait"]["inputSchema"]
        assert wait["properties"]["after_id"]["maximum"] == team.MAX_MESSAGE_ID

        missing_key = codex.request(
            "tools/call",
            {
                "name": "team_send",
                "arguments": {"recipient": "claude", "body": "unsafe retry"},
            },
        )
        assert missing_key["isError"] is True

        null_key = codex.request(
            "tools/call",
            {
                "name": "team_send",
                "arguments": {
                    "recipient": "claude",
                    "body": "unsafe retry",
                    "idempotency_key": None,
                },
            },
        )
        assert null_key["isError"] is True
        assert team.Team(team_repo, "claude").wait()["messages"] == []
    finally:
        codex.close()


def test_oversized_message_ids_are_tool_errors_and_server_survives(
    team_repo: Path,
) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        oversized_reply = codex.request(
            "tools/call",
            {
                "name": "team_send",
                "arguments": {
                    "recipient": "claude",
                    "body": "must not crash",
                    "idempotency_key": "oversized-reply",
                    "reply_to": team.MAX_MESSAGE_ID + 1,
                },
            },
        )
        assert oversized_reply["isError"] is True
        assert "reply_to" in oversized_reply["content"][0]["text"]
        assert codex.request("ping") == {}

        oversized_cursor = codex.request(
            "tools/call",
            {
                "name": "team_wait",
                "arguments": {"after_id": team.MAX_MESSAGE_ID + 1},
            },
        )
        assert oversized_cursor["isError"] is True
        assert "after_id" in oversized_cursor["content"][0]["text"]
        assert codex.request("ping") == {}
    finally:
        codex.close()


def test_exhausted_database_id_space_is_a_tool_error_not_process_exit(
    team_repo: Path,
) -> None:
    first = team.Team(team_repo, "agy").send(
        "claude", "seed sequence", idempotency_key="seed-sequence"
    )
    connection = sqlite3.connect(team.Team(team_repo, "agy").store_path)
    try:
        connection.execute(
            "UPDATE sqlite_sequence SET seq=? WHERE name='messages'",
            (team.MAX_MESSAGE_ID,),
        )
        connection.commit()
    finally:
        connection.close()

    agy = McpProcess(team_repo, "agy")
    try:
        rejected = agy.request(
            "tools/call",
            {
                "name": "team_send",
                "arguments": {
                    "recipient": "claude",
                    "body": "must remain portable",
                    "idempotency_key": "past-json-limit",
                },
            },
        )
        assert rejected["isError"] is True
        assert "JSON-safe" in rejected["content"][0]["text"]
        assert agy.request("ping") == {}
        assert team.Team(team_repo, "claude").wait()["messages"][0]["id"] == first["id"]
    finally:
        agy.close()


def test_discovery_only_handshake_does_not_create_or_touch_team_state(
    team_repo: Path,
) -> None:
    environment = {
        key: value for key, value in os.environ.items() if key != "GIT_INDEX_FILE"
    }
    environment["PIPELINE_TEAM_DISCOVERY_ONLY"] = "1"
    requests = (
        {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": team.MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "team_status", "arguments": {}},
        },
    )
    completed = subprocess.run(
        [
            sys.executable, str(Path(team.__file__).resolve()), "serve",
            "--repo-root", str(team_repo), "--member", "claude",
        ],
        input="".join(json.dumps(item) + "\n" for item in requests),
        capture_output=True, text=True, env=environment, timeout=10, check=False,
    )

    assert completed.returncode == 0, completed.stderr
    responses = [json.loads(line) for line in completed.stdout.splitlines()]
    assert [item["id"] for item in responses] == [1, 2, 3]
    assert [tool["name"] for tool in responses[1]["result"]["tools"]] == [
        "team_status", "team_send", "team_wait"
    ]
    assert responses[2]["result"]["isError"] is True
    common = Path(git(team_repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    assert not team_store.mailbox_path(common).parent.exists()


def test_oversized_request_tail_cannot_execute_as_a_second_request(
    team_repo: Path,
) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        malicious = {
            "jsonrpc": "2.0",
            "id": 999,
            "method": "tools/call",
            "params": {
                "name": "team_send",
                "arguments": {
                    "recipient": "claude",
                    "body": "must not execute",
                    "idempotency_key": "oversized-tail",
                },
            },
        }
        codex.write_raw(
            b"x" * (team_mcp._MAX_LINE_BYTES + 1)
            + json.dumps(malicious, separators=(",", ":")).encode("utf-8")
            + b"\n"
        )
        rejected = codex.read_message()
        assert rejected["error"]["message"] == "request line too large"

        # The server remains usable, but the JSON tail above was discarded.
        assert codex.request("ping") == {}
        assert team.Team(team_repo, "claude").wait()["messages"] == []
    finally:
        codex.close()


def _assert_alive(app: McpProcess) -> None:
    assert app.request("ping") == {}


def test_deeply_nested_input_is_a_json_rpc_error_and_server_survives(
    team_repo: Path,
) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        # Past every interpreter's decoder depth: a parse error, never a crash.
        codex.write_raw(b"[" * 200_000 + b"\n")
        rejected = codex.read_message()
        assert rejected["id"] is None and rejected["error"]["code"] == -32700
        _assert_alive(codex)
        # An id that parses but nests deeper than the encoder allows must not
        # be echoed back: JSON-RPC/MCP ids are strings or integers.
        depth = 16_000
        codex.write_raw(
            b'{"jsonrpc":"2.0","method":"ping","id":'
            + b"[" * depth + b"]" * depth + b"}\n"
        )
        rejected = codex.read_message()
        assert rejected["id"] is None
        assert rejected["error"]["code"] in (-32700, -32600)
        _assert_alive(codex)
    finally:
        codex.close()


@pytest.mark.parametrize(
    "request_id", (None, True, 1.5, [1], {"id": 1}, float("inf")),
    ids=("null", "bool", "fraction", "array", "object", "infinity"),
)
def test_request_ids_must_be_strings_or_integers(team_repo: Path, request_id) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        rejected = codex.exchange({"jsonrpc": "2.0", "id": request_id, "method": "ping"})
        assert rejected == {
            "jsonrpc": "2.0", "id": None,
            "error": {"code": -32600, "message": "invalid JSON-RPC request id"},
        }
        assert codex.exchange({"jsonrpc": "2.0", "id": "text-id", "method": "ping"}) == {
            "jsonrpc": "2.0", "id": "text-id", "result": {},
        }
    finally:
        codex.close()


@pytest.mark.parametrize(
    "line", (b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]', b"[]", b"1", b'"ping"', b"null"),
    ids=("batch", "empty-batch", "number", "string", "null"),
)
def test_valid_json_that_is_not_one_request_object_is_an_invalid_request(
    team_repo: Path, line: bytes,
) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        codex.write_raw(line + b"\n")
        rejected = codex.read_message()
        assert rejected["id"] is None and rejected["error"]["code"] == -32600
        _assert_alive(codex)
    finally:
        codex.close()


def test_ping_is_answered_in_every_lifecycle_state(team_repo: Path) -> None:
    app = McpProcess(team_repo, "codex", initialize=False)
    try:
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert app.exchange(ping)["result"] == {}
        assert app.exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[
            "error"
        ]["code"] == -32002
        initialized = app.exchange({
            "jsonrpc": "2.0", "id": 3, "method": "initialize",
            "params": {
                "protocolVersion": team.MCP_PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1"},
            },
        })
        assert initialized["result"]["protocolVersion"] == team.MCP_PROTOCOL_VERSION
        assert app.exchange({**ping, "id": 4})["result"] == {}
        app.notify("notifications/initialized", {})
        assert app.exchange({**ping, "id": 5})["result"] == {}
        # A notification never gets a response, ping included.
        app.notify("ping")
        assert app.exchange({**ping, "id": 6})["id"] == 6
    finally:
        app.close()


@pytest.mark.parametrize(
    "params",
    (
        {"name": "nope", "arguments": {}},
        {"name": ["team_status"], "arguments": {}},
        {"name": {"team_status": 1}, "arguments": {}},
        {"arguments": {}},
        [],
    ),
    ids=("unknown", "array-name", "object-name", "missing-name", "array-params"),
)
def test_unknown_tool_or_malformed_call_params_are_invalid_params(
    team_repo: Path, params,
) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        rejected = codex.exchange(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
        )
        assert rejected["id"] == 7 and rejected["error"]["code"] == -32602
        _assert_alive(codex)
    finally:
        codex.close()


def test_frames_are_ascii_json_lines_ending_in_one_line_feed(team_repo: Path) -> None:
    codex = McpProcess(team_repo, "codex")
    try:
        codex._write({
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "team_send", "arguments": {
                "recipient": "claude", "body": "수신 확인 \u2028 🙂",
                "idempotency_key": "frame-bytes",
            }},
        })
        frame = codex.read_frame()
        assert frame.endswith(b"}\n") and frame.count(b"\n") == 1 and b"\r" not in frame
        assert frame.decode("ascii")
        assert json.loads(frame)["result"]["structuredContent"]["body"] == "수신 확인 \u2028 🙂"
    finally:
        codex.close()


def test_tool_schemas_state_the_limits_the_server_enforces(team_repo: Path) -> None:
    tools = {tool["name"]: tool for tool in team_mcp.tool_definitions("codex")}
    status, send, wait = (tools[name] for name in ("team_status", "team_send", "team_wait"))
    for schema, limit in (
        (status["inputSchema"]["properties"]["focus"], team.MAX_FOCUS_BYTES),
        (status["inputSchema"]["properties"]["handoff"], team.MAX_HANDOFF_BYTES),
        (send["inputSchema"]["properties"]["body"], team.MAX_BODY_BYTES),
    ):
        # Characters never outnumber UTF-8 bytes, so this bound is never stricter
        # than the server; the description must name the unit the server counts.
        assert schema["maxLength"] == limit
        assert f"{limit} UTF-8 bytes" in schema["description"]
    assert f"sent_limit up to {team.MAX_STATUS_SENT}" in status["description"]
    assert f"{team.STATUS_SENT_DEFAULT} by default" in status["description"]
    assert f"up to {team.MAX_WAIT_SECONDS:g} seconds" in wait["description"]
    assert wait["inputSchema"]["properties"]["limit"]["default"] == team_store.READ_LIMIT_DEFAULT
    # Cursor state is per member label, and the description says so.
    assert "any session of the label" in wait["description"]

    key = send["inputSchema"]["properties"]["idempotency_key"]
    assert key["maxLength"] == team.MAX_IDEMPOTENCY_KEY_BYTES
    codex = team.Team(team_repo, "codex")
    for candidate in ("a" * team.MAX_IDEMPOTENCY_KEY_BYTES, "a" * (team.MAX_IDEMPOTENCY_KEY_BYTES + 1),
                      "-leading", "ok.key:1_2-3", "space key", "trailing\n"):
        schema_accepts = (
            re.fullmatch(key["pattern"], candidate) is not None
            and len(candidate) <= key["maxLength"]
        )
        try:
            codex.send("claude", "body", idempotency_key=candidate)
            server_accepts = True
        except team.TeamError:
            server_accepts = False
        assert schema_accepts == server_accepts, candidate

    oversized = "가" * (team.MAX_FOCUS_BYTES // 3 + 1)
    assert len(oversized) <= status["inputSchema"]["properties"]["focus"]["maxLength"]
    with pytest.raises(team.TeamError, match=f"{team.MAX_FOCUS_BYTES} UTF-8 bytes"):
        codex.status(focus=oversized)
