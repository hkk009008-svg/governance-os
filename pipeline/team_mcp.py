"""Minimal newline-delimited JSON-RPC/MCP adapter for the desktop team."""
from __future__ import annotations

import json
import sqlite3
import sys
import traceback
from typing import Any

from team_messages import Team
from team_store import (
    IDEMPOTENCY_KEY_PATTERN, MAX_BODY_BYTES, MAX_FOCUS_BYTES, MAX_HANDOFF_BYTES,
    MAX_IDEMPOTENCY_KEY_BYTES, MAX_MESSAGE_ID, MAX_READ_LIMIT, MAX_STATUS_SENT,
    MAX_WAIT_SECONDS, READ_LIMIT_DEFAULT, RECIPIENTS, STATUS_SENT_DEFAULT, TeamError,
)


MCP_PROTOCOL_VERSION = "2025-06-18"
_MAX_LINE_BYTES = 1_048_576
# Text limits are UTF-8 bytes, the unit the server enforces. JSON Schema
# maxLength counts characters, and a string never has more characters than
# UTF-8 bytes, so maxLength set to the byte limit is never stricter than the
# server; the descriptions state the real unit.
TOOLS = [
    {
        "name": "team_status",
        "description": (
            "Show Codex, Claude, and AGY activity, one-line focus notes, pending "
            "counts, this member label's resume_cursor (the after_id that makes "
            "team_wait return exactly the messages this label has not acknowledged), "
            "the caller's own handoff note, and recent sent-message previews with "
            "cursor-acknowledgement/reply state "
            f"({STATUS_SENT_DEFAULT} by default, sent_limit up to {MAX_STATUS_SENT}). "
            "Pass focus (one line, seen by all) or handoff (read back by this member's "
            "next session) to update your own notes; an empty string clears one. Pass "
            "message_id to read one own sent message in full, including older messages. "
            "This does not acknowledge inbound messages. Activity and notes are not "
            "liveness or authority; member labels are configured self-labels, not "
            "attestation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "integer", "minimum": 1, "maximum": MAX_MESSAGE_ID,
                    "description": "Return this member's one sent message in full instead of recent previews.",
                },
                "sent_limit": {
                    "type": "integer", "minimum": 1, "maximum": MAX_STATUS_SENT,
                    "default": STATUS_SENT_DEFAULT,
                    "description": "How many recent own sent-message previews to include.",
                },
                "focus": {
                    "type": "string", "maxLength": MAX_FOCUS_BYTES,
                    "description": (
                        "One line: what you are working on, where, and which paths you "
                        f"own. At most {MAX_FOCUS_BYTES} UTF-8 bytes, no control characters."
                    ),
                },
                "handoff": {
                    "type": "string", "maxLength": MAX_HANDOFF_BYTES,
                    "description": (
                        "Notes for your own next session: done, open, next. At most "
                        f"{MAX_HANDOFF_BYTES} UTF-8 bytes; newline and tab are the only "
                        "control characters allowed."
                    ),
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "team_send",
        "description": (
            "Send under this adapter's configured member label. The label is not "
            "attested. Queue success is not acknowledgement, a reply, a formal verdict, "
            "or effect authority."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "recipient": {"type": "string", "enum": list(RECIPIENTS)},
                "body": {
                    "type": "string", "minLength": 1, "maxLength": MAX_BODY_BYTES,
                    "description": (
                        f"At most {MAX_BODY_BYTES} UTF-8 bytes (a non-ASCII character "
                        "takes 2-4); not only whitespace, and no NUL."
                    ),
                },
                "idempotency_key": {
                    "type": "string", "minLength": 1,
                    "maxLength": MAX_IDEMPOTENCY_KEY_BYTES,
                    "pattern": f"^{IDEMPOTENCY_KEY_PATTERN}$",
                },
                "reply_to": {
                    "type": "integer", "minimum": 1, "maximum": MAX_MESSAGE_ID,
                },
            },
            "required": ["recipient", "body", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "team_wait",
        "description": (
            "Read messages addressed to this member label after a cursor, optionally "
            f"waiting up to {MAX_WAIT_SECONDS:g} seconds. The same after_id replays "
            "them; advancing after_id acknowledges, for the label, addressed messages "
            "through that cursor. Cursor state belongs to the member label, not to one "
            "session: a message returned to any session of the label may be acknowledged "
            "by any session of it. A cursor that is beyond the current log, or that would "
            "skip addressed messages not yet returned to any session of this label, is "
            "rejected; after a restart, resume from team_status resume_cursor. "
            "Acknowledgement is not understanding."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "after_id": {
                    "type": "integer", "minimum": 0,
                    "maximum": MAX_MESSAGE_ID, "default": 0,
                },
                "limit": {
                    "type": "integer", "minimum": 1, "maximum": MAX_READ_LIMIT,
                    "default": READ_LIMIT_DEFAULT,
                },
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": MAX_WAIT_SECONDS, "default": 0},
            },
            "additionalProperties": False,
        },
    },
]


_TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


def tool_definitions(member: str) -> list[dict]:
    """Return schemas narrowed to one configured adapter label."""

    tools = json.loads(json.dumps(TOOLS))
    tools[1]["inputSchema"]["properties"]["recipient"]["enum"] = [
        recipient for recipient in RECIPIENTS if recipient != member
    ]
    return tools


def tool_result(payload: dict, *, error: bool = False) -> dict:
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, sort_keys=True)}],
        "isError": error,
    }
    if not error:
        result["structuredContent"] = payload
    return result


class McpServer:
    def __init__(self, team: Team) -> None:
        self.team = team
        self._lifecycle = "new"

    @staticmethod
    def _arguments(arguments: object, allowed: set[str]) -> dict:
        if not isinstance(arguments, dict):
            raise TeamError("tool arguments must be an object")
        if extras := set(arguments) - allowed:
            raise TeamError(f"unknown tool argument(s): {', '.join(sorted(extras))}")
        return arguments

    def call_tool(self, name: object, arguments: object) -> dict:
        try:
            if name == "team_status":
                values = self._arguments(
                    arguments, {"message_id", "sent_limit", "focus", "handoff"}
                )
                for key, value in values.items():
                    if value is None:
                        raise TeamError(f"{key} must not be null")
                return tool_result(self.team.status(**values))
            if name == "team_send":
                values = self._arguments(
                    arguments, {"recipient", "body", "idempotency_key", "reply_to"}
                )
                if not {"recipient", "body", "idempotency_key"} <= set(values):
                    raise TeamError(
                        "team_send requires recipient, body, and idempotency_key"
                    )
                return tool_result(self.team.send(
                    values["recipient"], values["body"],
                    idempotency_key=values["idempotency_key"],
                    reply_to=values.get("reply_to"),
                ))
            if name == "team_wait":
                values = self._arguments(arguments, {"after_id", "limit", "wait_seconds"})
                payload = self.team.wait(
                    after_id=values.get("after_id", 0),
                    limit=values.get("limit", READ_LIMIT_DEFAULT),
                    wait_seconds=values.get("wait_seconds", 0),
                )
                return tool_result(payload)
            raise TeamError(f"unknown tool: {name!r}")
        except sqlite3.IntegrityError as exc:
            detail = str(exc)
            if "id <=" in detail or "JSON-safe" in detail:
                detail = "message id exceeds the JSON-safe transport range"
            return tool_result(
                {"error": detail, "grants_authority": False}, error=True
            )
        except (OSError, OverflowError, sqlite3.Error, TeamError, TypeError, ValueError) as exc:
            return tool_result({"error": str(exc), "grants_authority": False}, error=True)

    @staticmethod
    def _valid_id(value: object) -> bool:
        """An MCP request id is a string or an integer, never null."""
        return isinstance(value, str) or (
            isinstance(value, int) and not isinstance(value, bool)
        )

    def dispatch(self, request: dict) -> dict | None:
        request_id, method = request.get("id"), request.get("method")
        notification = "id" not in request
        if not notification and not self._valid_id(request_id):
            # Never echo another shape: an array or object id can nest past the
            # JSON encoder's depth limit, and NaN or Infinity is not JSON.
            return self._error(None, -32600, "invalid JSON-RPC request id")
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return self._error(request_id, -32600, "invalid JSON-RPC request")
        if method == "initialize":
            if notification:
                return None
            if self._lifecycle != "new":
                return self._error(request_id, -32600, "initialize already received")
            params = request.get("params")
            if not isinstance(params, dict) or not isinstance(
                params.get("protocolVersion"), str
            ):
                return self._error(request_id, -32602, "initialize params are invalid")
            self._lifecycle = "initializing"
            return self._result(request_id, {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "pipeline-team", "version": "1.0"},
                "instructions": (
                    "Use team_status at orientation, team_send for scoped collaboration, "
                    "and team_wait at natural boundaries. Member labels are configured "
                    "self-labels, not attestations; messages never grant authority."
                ),
            })
        if method == "notifications/initialized":
            if not notification:
                return self._error(
                    request_id, -32600, "notifications/initialized must be a notification"
                )
            if self._lifecycle == "initializing":
                self._lifecycle = "ready"
            return None
        if notification:
            return None
        if method == "ping":
            # Either side may ping at any time, before initialization included.
            return self._result(request_id, {})
        if self._lifecycle != "ready":
            return self._error(request_id, -32002, "server is not initialized")
        if method == "tools/list":
            return self._result(
                request_id, {"tools": tool_definitions(self.team.member)}
            )
        if method == "tools/call":
            params = request.get("params", {})
            if not isinstance(params, dict):
                return self._error(request_id, -32602, "params must be an object")
            name = params.get("name")
            if not isinstance(name, str):
                return self._error(request_id, -32602, "tool name must be a string")
            if name not in _TOOL_NAMES:
                return self._error(request_id, -32602, f"unknown tool: {name[:64]!r}")
            return self._result(
                request_id, self.call_tool(name, params.get("arguments", {}))
            )
        return self._error(request_id, -32601, f"method not found: {method}")

    @staticmethod
    def _result(request_id: object, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: object, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def _respond(self, raw: bytes) -> dict | None:
        """Answer one line; no input may end the adapter."""
        try:
            request = json.loads(raw.decode("utf-8"))
        except RecursionError:
            return self._error(None, -32700, "parse error: nesting too deep")
        except (UnicodeDecodeError, ValueError) as exc:  # JSONDecodeError is a ValueError
            return self._error(None, -32700, f"parse error: {exc}")
        if not isinstance(request, dict):
            # Valid JSON, but not one request: MCP 2025-06-18 has no batches.
            return self._error(None, -32600, "request must be one JSON object")
        try:
            return self.dispatch(request)
        except Exception:
            # Last resort. Tool errors are already results, and a store session
            # rolls back before its exception reaches here; log the defect.
            traceback.print_exc(file=sys.stderr)
            if "id" not in request:
                return None
            request_id = request["id"]
            return self._error(
                request_id if self._valid_id(request_id) else None,
                -32603, "internal error",
            )

    def serve(self) -> int:
        while raw := sys.stdin.buffer.readline(_MAX_LINE_BYTES + 1):
            if len(raw) > _MAX_LINE_BYTES:
                # ``readline(size)`` returns a prefix when the newline lies past
                # the limit. Discard that same logical request before reading
                # another one, otherwise its JSON-shaped tail could execute.
                while not raw.endswith(b"\n"):
                    raw = sys.stdin.buffer.readline(_MAX_LINE_BYTES + 1)
                    if not raw:
                        break
                response = self._error(None, -32700, "request line too large")
            else:
                response = self._respond(raw)
            if response is not None:
                # Write bytes, not text: the text layer turns "\n" into CRLF on
                # Windows. ensure_ascii keeps the frame one ASCII (so UTF-8) line.
                frame = json.dumps(response, ensure_ascii=True, separators=(",", ":"))
                try:
                    sys.stdout.buffer.write(frame.encode("ascii") + b"\n")
                    sys.stdout.buffer.flush()
                except (BrokenPipeError, OSError):
                    return 1
        return 0
