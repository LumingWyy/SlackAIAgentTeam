"""Google A2A-compatible HTTP transport adapter (Agent Card, Tasks API & SSE).

Mounts standard external agent invocation routes onto an ``aiohttp`` app:
- ``GET /.well-known/agent.json``: public capability & input-schema discovery
- ``GET /v1/agents``: authenticated detailed skill descriptors
- ``POST /v1/tasks``: sync (``wait=true``) or async (``wait=false``, 202) task delegation
- ``GET /v1/tasks`` & ``GET /v1/tasks/{task_id}``: task status, artifacts & ``handoff_result``
- ``POST /v1/tasks/{task_id}/cancel``: graceful task cancellation
- ``GET /v1/tasks/{task_id}/events``: real-time SSE stream of OAR & task events
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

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


def register_a2a_routes(
    app: aio_web.Application,
    gateway: TaskGateway,
    gateway_auth: GatewayAuthenticator,
    *,
    caller_principal_key: aio_web.RequestKey[CallerPrincipal],
) -> None:
    """Attach A2A capability discovery, task lifecycle, and SSE routes to ``app``."""

    def _caller(request: aio_web.Request) -> CallerPrincipal:
        actor = request.get(caller_principal_key)
        if actor is not None:
            return actor
        resolved = gateway_auth.authenticate(
            request.headers.get("Authorization")
        )
        if resolved is None:
            raise aio_web.HTTPUnauthorized(
                text=json.dumps(
                    {"ok": False, "error": "authentication required"}
                ),
                content_type="application/json",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return resolved

    async def h_agent_card(request: aio_web.Request) -> aio_web.Response:
        scheme = request.scheme or "http"
        host = request.host or "127.0.0.1:8766"
        card = gateway.build_agent_card(base_url=f"{scheme}://{host}")
        return aio_web.json_response(card)

    async def h_list_agents(request: aio_web.Request) -> aio_web.Response:
        principal = _caller(request)
        visible = gateway.list_visible_agents(principal)
        return aio_web.json_response(
            {
                "ok": True,
                "caller_id": principal.caller_id,
                "caller_kind": principal.kind,
                "agents": [build_agent_skill_descriptor(a) for a in visible],
            }
        )

    async def h_submit_task(request: aio_web.Request) -> aio_web.Response:
        principal = _caller(request)
        try:
            body = await request.json()
        except Exception:
            return aio_web.json_response(
                {"ok": False, "error": "invalid JSON body"}, status=400
            )
        if not isinstance(body, dict):
            return aio_web.json_response(
                {"ok": False, "error": "JSON object body required"}, status=400
            )
        wait_flag = bool(body.get("wait", True))
        timeout_sec = float(body.get("timeout", 300.0) or 300.0)
        try:
            envelope = TaskEnvelope.from_dict(body, default_transport="a2a")
            record = await gateway.submit_task(
                envelope,
                principal,
                wait=wait_flag,
                timeout=max(1.0, min(900.0, timeout_sec)),
            )
        except InputContractViolation as exc:
            return aio_web.json_response(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_code": "missing_required_inputs",
                    "target_agent": exc.agent_name,
                    "missing_fields": list(exc.missing_fields),
                },
                status=400,
            )
        except ValueError as exc:
            return aio_web.json_response(
                {"ok": False, "error": str(exc), "error_code": "invalid_request"},
                status=400,
            )
        except KeyError as exc:
            return aio_web.json_response(
                {"ok": False, "error": str(exc), "error_code": "unknown_agent"},
                status=404,
            )
        except TaskAuthorizationError as exc:
            return aio_web.json_response(
                {"ok": False, "error": str(exc), "error_code": "forbidden"},
                status=403,
            )
        except asyncio.TimeoutError:
            return aio_web.json_response(
                {
                    "ok": False,
                    "error": "wait timeout exceeded; poll GET /v1/tasks/{task_id}",
                    "error_code": "wait_timeout",
                },
                status=202,
            )

        http_status = 200 if (wait_flag or record.is_terminal) else 202
        return aio_web.json_response(
            {"ok": True, "task": record.to_dict(include_artifacts=True)},
            status=http_status,
        )

    async def h_list_tasks(request: aio_web.Request) -> aio_web.Response:
        principal = _caller(request)
        limit_raw = request.query.get("limit", "50")
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = 50
        records = gateway.list_tasks(principal, limit=limit)
        return aio_web.json_response(
            {
                "ok": True,
                "tasks": [r.to_dict(include_artifacts=False) for r in records],
            }
        )

    async def h_get_task(request: aio_web.Request) -> aio_web.Response:
        principal = _caller(request)
        task_id = request.match_info["task_id"]
        try:
            record = gateway.get_task(task_id, principal)
        except TaskNotFoundError:
            return aio_web.json_response(
                {"ok": False, "error": "unknown task", "error_code": "not_found"},
                status=404,
            )
        except TaskAuthorizationError:
            return aio_web.json_response(
                {"ok": False, "error": "forbidden", "error_code": "forbidden"},
                status=403,
            )
        return aio_web.json_response(
            {"ok": True, "task": record.to_dict(include_artifacts=True)}
        )

    async def h_cancel_task(request: aio_web.Request) -> aio_web.Response:
        principal = _caller(request)
        task_id = request.match_info["task_id"]
        try:
            record = await gateway.cancel_task(task_id, principal)
        except TaskNotFoundError:
            return aio_web.json_response(
                {"ok": False, "error": "unknown task", "error_code": "not_found"},
                status=404,
            )
        except TaskAuthorizationError:
            return aio_web.json_response(
                {"ok": False, "error": "forbidden", "error_code": "forbidden"},
                status=403,
            )
        return aio_web.json_response(
            {"ok": True, "task": record.to_dict(include_artifacts=False)}
        )

    async def h_stream_task_events(
        request: aio_web.Request,
    ) -> aio_web.StreamResponse:
        principal = _caller(request)
        task_id = request.match_info["task_id"]
        try:
            gateway.get_task(task_id, principal)
        except TaskNotFoundError:
            return aio_web.json_response(
                {"ok": False, "error": "unknown task"}, status=404
            )
        except TaskAuthorizationError:
            return aio_web.json_response(
                {"ok": False, "error": "forbidden"}, status=403
            )

        resp = aio_web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            },
        )
        await resp.prepare(request)
        try:
            async for evt in gateway.subscribe_events(task_id, principal):
                frame = (
                    f"id: {evt.seq}\n"
                    f"event: {evt.kind}\n"
                    f"data: {json.dumps(evt.to_dict(), ensure_ascii=False)}\n\n"
                )
                await resp.write(frame.encode("utf-8"))
        except ConnectionResetError:
            pass
        return resp

    app.router.add_get("/.well-known/agent.json", h_agent_card)
    app.router.add_get("/v1/agents", h_list_agents)
    app.router.add_post("/v1/tasks", h_submit_task)
    app.router.add_get("/v1/tasks", h_list_tasks)
    app.router.add_get("/v1/tasks/{task_id}", h_get_task)
    app.router.add_post("/v1/tasks/{task_id}/cancel", h_cancel_task)
    app.router.add_get("/v1/tasks/{task_id}/events", h_stream_task_events)
