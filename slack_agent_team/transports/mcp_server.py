"""JSON-RPC 2.0 MCP protocol adapter over HTTP (/mcp) and newline-delimited streams.

Exposes ``SlackAIAgentTeam`` specialists as standard MCP tools:
- ``list_team_agents``: inspect callable specialists, runtimes & ``required_inputs``
- ``delegate_task``: delegate a task to a target specialist and receive its
  structured ``HANDOFF_RESULT`` receipt and full reply
- ``get_task_result``: inspect or await an async task by ``task_id``
- ``cancel_task``: cancel an in-flight task
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, TextIO

from aiohttp import web as aio_web

from slack_agent_team.gateway.auth import CallerPrincipal, GatewayAuthenticator
from slack_agent_team.gateway.envelope import (
    InputContractViolation,
    TaskAuthorizationError,
    TaskEnvelope,
    TaskNotFoundError,
)
from slack_agent_team.gateway.router import (
    TaskGateway,
    build_agent_skill_descriptor,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_MCP_VERSIONS = frozenset({"2024-11-05", "2025-03-26"})

MCP_TOOLS_SCHEMA: tuple[dict[str, Any], ...] = (
    {
        "name": "list_team_agents",
        "description": (
            "List available specialist agents in SlackAIAgentTeam along with "
            "their role cards, runtimes, tool capabilities, and required_inputs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "delegate_task",
        "description": (
            "Delegate an engineering, review, QA, or planning task to a "
            "specific SlackAIAgentTeam specialist and receive its structured "
            "HANDOFF_RESULT receipt and full reply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_agent": {
                    "type": "string",
                    "description": "Name of the specialist agent (e.g. 'dev', 'reviewer', 'qa', 'pm').",
                },
                "goal": {
                    "type": "string",
                    "description": "Clear task objective and context.",
                },
                "inputs": {
                    "type": "object",
                    "description": "Structured contract parameters (e.g. {'pr_url': '...', 'head_sha': '...'}).",
                },
                "done_criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of acceptance checks.",
                },
                "context_urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional PR/issue/doc links.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional conversation ID to resume warm prompt cache across follow-up calls.",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "Optional deduplication key for safe retries.",
                },
                "difficulty_hint": {
                    "type": "string",
                    "enum": ["easy", "medium", "hard", "extreme"],
                    "description": "Optional task complexity hint when auto_routing is enabled.",
                },
                "wait": {
                    "type": "boolean",
                    "description": "Wait for completion (default true); set false to return task_id immediately.",
                },
            },
            "required": ["target_agent", "goal"],
        },
    },
    {
        "name": "get_task_result",
        "description": "Inspect the status, output, and artifacts of a previously submitted task_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task identifier returned by delegate_task.",
                },
                "wait": {
                    "type": "boolean",
                    "description": "If true, wait for an in-progress task to finish before returning.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Maximum seconds to wait when wait=true (default 120).",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cancel_task",
        "description": "Cancel an in-flight delegated task by task_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task identifier to cancel.",
                },
            },
            "required": ["task_id"],
        },
    },
)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, *, data: Any = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _mcp_tool_content(
    payload: dict[str, Any], *, is_error: bool = False
) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ],
        "structuredContent": payload,
        "isError": is_error,
    }


class McpServerDispatcher:
    """Stateless JSON-RPC 2.0 MCP handler backed by ``TaskGateway``."""

    def __init__(
        self,
        gateway: TaskGateway,
        *,
        server_name: str = "slack-ai-agent-team",
        server_version: str = "2.0.0",
    ) -> None:
        self.gateway = gateway
        self.server_name = server_name
        self.server_version = server_version

    async def handle_message(
        self,
        msg: dict[str, Any],
        principal: CallerPrincipal,
    ) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification; returns None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 request")

        method = str(msg.get("method") or "")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "params must be an object")

        if not has_id or method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
            negotiated = (
                client_ver
                if client_ver in SUPPORTED_MCP_VERSIONS
                else MCP_PROTOCOL_VERSION
            )
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": self.server_name,
                        "version": self.server_version,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(
                req_id, {"tools": list(MCP_TOOLS_SCHEMA)}
            )

        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _jsonrpc_error(
                    req_id, -32602, "tool arguments must be an object"
                )
            tool_res = await self._call_tool(tool_name, args, principal)
            if tool_res is None:
                return _jsonrpc_error(
                    req_id, -32602, f"Unknown MCP tool: {tool_name!r}"
                )
            return _jsonrpc_result(req_id, tool_res)

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    async def _call_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        principal: CallerPrincipal,
    ) -> dict[str, Any] | None:
        if tool_name == "list_team_agents":
            visible = self.gateway.list_visible_agents(principal)
            return _mcp_tool_content(
                {
                    "ok": True,
                    "agents": [
                        build_agent_skill_descriptor(a) for a in visible
                    ],
                }
            )

        if tool_name == "delegate_task":
            wait_flag = bool(args.get("wait", True))
            timeout_sec = float(args.get("timeout", 300.0) or 300.0)
            try:
                envelope = TaskEnvelope.from_dict(
                    args, default_transport="mcp"
                )
                record = await self.gateway.submit_task(
                    envelope,
                    principal,
                    wait=wait_flag,
                    timeout=max(1.0, min(900.0, timeout_sec)),
                )
            except InputContractViolation as exc:
                return _mcp_tool_content(
                    {
                        "ok": False,
                        "error": str(exc),
                        "error_code": "missing_required_inputs",
                        "target_agent": exc.agent_name,
                        "missing_fields": list(exc.missing_fields),
                    },
                    is_error=True,
                )
            except (
                ValueError,
                KeyError,
                TaskAuthorizationError,
            ) as exc:
                return _mcp_tool_content(
                    {"ok": False, "error": str(exc)},
                    is_error=True,
                )
            except asyncio.TimeoutError:
                return _mcp_tool_content(
                    {
                        "ok": False,
                        "error": "wait timeout exceeded; call get_task_result to poll",
                        "error_code": "wait_timeout",
                    },
                    is_error=True,
                )
            is_err = record.state == "failed"
            return _mcp_tool_content(
                {"ok": not is_err, "task": record.to_dict(include_artifacts=True)},
                is_error=is_err,
            )

        if tool_name == "get_task_result":
            task_id = str(args.get("task_id") or "").strip()
            if not task_id:
                return _mcp_tool_content(
                    {"ok": False, "error": "task_id is required"},
                    is_error=True,
                )
            try:
                record = self.gateway.get_task(task_id, principal)
                if args.get("wait") and not record.is_terminal:
                    timeout_sec = float(args.get("timeout", 120.0) or 120.0)
                    await asyncio.wait_for(
                        record.done_event.wait(),
                        timeout=max(1.0, min(900.0, timeout_sec)),
                    )
            except (TaskNotFoundError, TaskAuthorizationError, asyncio.TimeoutError) as exc:
                return _mcp_tool_content(
                    {"ok": False, "error": str(exc)},
                    is_error=True,
                )
            return _mcp_tool_content(
                {"ok": True, "task": record.to_dict(include_artifacts=True)}
            )

        if tool_name == "cancel_task":
            task_id = str(args.get("task_id") or "").strip()
            if not task_id:
                return _mcp_tool_content(
                    {"ok": False, "error": "task_id is required"},
                    is_error=True,
                )
            try:
                record = await self.gateway.cancel_task(task_id, principal)
            except (TaskNotFoundError, TaskAuthorizationError) as exc:
                return _mcp_tool_content(
                    {"ok": False, "error": str(exc)},
                    is_error=True,
                )
            return _mcp_tool_content(
                {"ok": True, "task": record.to_dict(include_artifacts=False)}
            )

        return None


def register_mcp_http_routes(
    app: aio_web.Application,
    dispatcher: McpServerDispatcher,
    gateway_auth: GatewayAuthenticator,
    *,
    caller_principal_key: aio_web.RequestKey[CallerPrincipal],
) -> None:
    """Mount Streamable HTTP JSON-RPC MCP endpoint at ``POST /mcp``."""

    async def h_mcp_post(request: aio_web.Request) -> aio_web.Response:
        principal = request.get(caller_principal_key)
        if principal is None:
            principal = gateway_auth.authenticate(
                request.headers.get("Authorization")
            )
        if principal is None:
            return aio_web.json_response(
                _jsonrpc_error(None, -32001, "Authentication required"),
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            body = await request.json()
        except Exception:
            return aio_web.json_response(
                _jsonrpc_error(None, -32700, "Parse error"), status=400
            )
        if isinstance(body, list):
            responses = []
            for item in body:
                out = await dispatcher.handle_message(item, principal)
                if out is not None:
                    responses.append(out)
            if not responses:
                return aio_web.Response(status=202)
            return aio_web.json_response(responses)

        response = await dispatcher.handle_message(body, principal)
        if response is None:
            return aio_web.Response(status=202)
        return aio_web.json_response(response)

    app.router.add_post("/mcp", h_mcp_post)


async def run_stdio_mcp_bridge(
    dispatcher: McpServerDispatcher,
    *,
    reader_stream: TextIO,
    writer_stream: TextIO,
    principal: CallerPrincipal | None = None,
) -> None:
    """Process newline-delimited JSON-RPC 2.0 MCP messages over text streams."""
    actor = principal or CallerPrincipal(
        caller_id="stdio-mcp-client",
        kind="mcp_local",
        external_untrusted=True,
    )
    for raw_line in reader_stream:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            out = _jsonrpc_error(None, -32700, "Parse error")
        else:
            out = await dispatcher.handle_message(parsed, actor)
        if out is not None:
            writer_stream.write(json.dumps(out, ensure_ascii=False) + "\n")
            writer_stream.flush()
