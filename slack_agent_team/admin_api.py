"""Local HTTP control-plane & external agent gateway API.

Exposes:
- Control-plane endpoints (``/healthz``, ``/state``, ``/reload``, worktrees,
  and per-agent runtime/model/effort/auto-routing/stop/resume) under
  ``ControlAuthenticator``.
- Google A2A HTTP endpoints (``/.well-known/agent.json``, ``/v1/agents``,
  ``/v1/tasks``, ``/v1/tasks/{task_id}/events``) and Streamable HTTP MCP
  (``POST /mcp``) under scoped ``GatewayAuthenticator`` so external caller
  tokens can delegate tasks without gaining operator/reload privileges.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from typing import Any

import yaml

from control_auth import ControlAuthenticator, ControlPrincipal
from slack_agent_team.gateway.auth import (
    CallerPrincipal,
    GatewayAuthenticator,
    resolve_caller_env_path,
)
from slack_agent_team.gateway.router import TaskGateway
from slack_agent_team.oar.orientation import probe_all_runtimes_orientation
from slack_agent_team.transports.a2a_http import register_a2a_routes
from slack_agent_team.transports.mcp_server import (
    McpServerDispatcher,
    register_mcp_http_routes,
)
from worktree_manager import WorktreeError, WorktreeManager

logger = logging.getLogger("multi_app")


def _agent_owner(agent: Any) -> str:
    return agent.cfg.owner or agent.roster.owner_of(agent.name)


def build_control_authenticator(
    agents: list[Any],
    gcfg: Any,
    *,
    environ: Any | None = None,
) -> ControlAuthenticator:
    source = os.environ if environ is None else environ
    return ControlAuthenticator.from_environment(
        owner_user_ids={
            agent.cfg.owner for agent in agents if agent.cfg.owner
        },
        admin_user_ids=gcfg.admin_user_ids,
        required=bool(gcfg.control_auth_required),
        environ=source,
    )


def build_admin_app(
    agents: list[Any],
    gcfg: Any,
    config_path: str = "agents.yaml",
    *,
    env_path: str | None = None,
    authenticator: ControlAuthenticator | None = None,
    gateway_authenticator: GatewayAuthenticator | None = None,
    gateway: TaskGateway | None = None,
    reload_fn: Callable[[str, list[Any], Any], dict[str, Any]] | None = None,
    merge_pending_fn: Callable[[dict[str, Any], dict[str, Any] | None], None]
    | None = None,
) -> Any:
    from aiohttp import web as aio_web

    by_name = {a.name: a for a in agents}
    control_auth = authenticator or build_control_authenticator(agents, gcfg)
    initial_env_path = resolve_caller_env_path(config_path, env_path)
    gw_auth = gateway_authenticator or GatewayAuthenticator.from_environment(
        control_auth,
        caller_policies=getattr(gcfg, "external_callers", None) or {},
        env_path=initial_env_path,
    )
    task_gateway = gateway or TaskGateway(agents)
    mcp_dispatcher = McpServerDispatcher(task_gateway)
    principal_key = aio_web.RequestKey(
        "control_principal", ControlPrincipal
    )
    caller_principal_key = aio_web.RequestKey(
        "caller_principal", CallerPrincipal
    )
    transcript_store = agents[0].transcript_store if agents else None
    worktree_managers: list[WorktreeManager] = []
    seen_worktree_managers: set[int] = set()
    for agent in agents:
        manager = agent.worktree_manager
        if manager is None or id(manager) in seen_worktree_managers:
            continue
        seen_worktree_managers.add(id(manager))
        worktree_managers.append(manager)

    @aio_web.middleware
    async def security_headers(
        request: aio_web.Request, handler: Any
    ) -> aio_web.StreamResponse:
        def harden(
            response: aio_web.StreamResponse,
        ) -> aio_web.StreamResponse:
            if response.prepared:
                return response
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            return response

        try:
            response = await handler(request)
        except aio_web.HTTPException as exc:
            harden(exc)
            raise
        except Exception:
            logger.exception(
                "admin API unhandled error path=%s", request.path
            )
            response = aio_web.Response(
                status=500,
                text=(
                    "500 Internal Server Error\n\n"
                    "Server got itself in trouble"
                ),
            )
        return harden(response)

    @aio_web.middleware
    async def authenticate_control_request(
        request: aio_web.Request, handler: Any
    ) -> aio_web.StreamResponse:
        if request.path in {"/healthz", "/.well-known/agent.json"}:
            return await handler(request)
        if (
            request.path in {"/v1/agents", "/v1/tasks", "/mcp"}
            or request.path.startswith("/v1/tasks/")
        ):
            caller_actor = gw_auth.authenticate(
                request.headers.get("Authorization")
            )
            if caller_actor is None:
                if request.path == "/mcp":
                    return aio_web.json_response(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32001,
                                "message": "Authentication required",
                            },
                        },
                        status=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                return aio_web.json_response(
                    {"ok": False, "error": "authentication required"},
                    status=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            request[caller_principal_key] = caller_actor
            return await handler(request)
        actor = control_auth.authenticate(
            request.headers.get("Authorization")
        )
        if actor is None:
            return aio_web.json_response(
                {"ok": False, "error": "authentication required"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        request[principal_key] = actor
        return await handler(request)

    def principal(request: aio_web.Request) -> ControlPrincipal:
        return request[principal_key]

    def request_agent(request: aio_web.Request) -> Any:
        agent = by_name.get(request.match_info["name"])
        if agent is None:
            raise aio_web.HTTPNotFound(text="unknown agent")
        if not principal(request).can_manage(_agent_owner(agent)):
            raise aio_web.HTTPForbidden(text="forbidden")
        return agent

    async def h_health(_request: aio_web.Request) -> aio_web.Response:
        return aio_web.json_response({"ok": True})

    async def h_runtimes(_request: aio_web.Request) -> aio_web.Response:
        return aio_web.json_response(
            {
                "ok": True,
                "runtimes": probe_all_runtimes_orientation(),
            }
        )

    async def h_state(request: aio_web.Request) -> aio_web.Response:
        actor = principal(request)
        visible_agents = [
            agent
            for agent in agents
            if actor.can_manage(_agent_owner(agent))
        ]
        owner_usage: dict[str, dict[str, Any]] = {}
        for owner in sorted(
            {_agent_owner(agent) for agent in visible_agents}
        ):
            if not owner:
                continue
            owner_agents = [
                agent
                for agent in visible_agents
                if _agent_owner(agent) == owner
            ]
            snapshot = owner_agents[0].quota_tracker.snapshot(owner)
            snapshot["agent_names"] = sorted(
                agent.name for agent in owner_agents
            )
            owner_usage[owner] = snapshot
        worktrees: list[dict[str, Any]] = []
        seen_worktrees: set[str] = set()
        worktree_owner = (
            None if actor.is_admin or actor.legacy else actor.user_id
        )
        for manager in worktree_managers:
            for item in manager.status_snapshot(owner=worktree_owner):
                digest = str(item.get("identity_digest") or "")
                if digest in seen_worktrees:
                    continue
                seen_worktrees.add(digest)
                worktrees.append(item)
        worktrees.sort(
            key=lambda item: (
                -float(item.get("last_used_at") or 0),
                str(item.get("identity_digest") or ""),
            )
        )
        return aio_web.json_response(
            {
                "online": True,
                "max_agent_rounds": gcfg.max_agent_rounds,
                "github_repo": gcfg.github_repo,
                "transcript": (
                    transcript_store.status_snapshot()
                    if transcript_store is not None
                    else {
                        "threads": 0,
                        "messages": 0,
                        "warm_threads": 0,
                        "partial_threads": 0,
                    }
                ),
                "owner_usage": owner_usage,
                "worktrees": worktrees,
                "gateway": task_gateway.status_snapshot(
                    visible_agent_names={a.name for a in visible_agents},
                    gcfg=gcfg,
                ),
                "agents": [a.status_snapshot() for a in visible_agents],
            }
        )

    async def h_remove_worktree(
        request: aio_web.Request,
    ) -> aio_web.Response:
        identity_digest = request.match_info["identity_digest"]
        if not re.fullmatch(r"[0-9a-f]{64}", identity_digest):
            raise aio_web.HTTPBadRequest(text="invalid worktree identity")
        candidates: list[tuple[WorktreeManager, dict[str, Any]]] = []
        for manager in worktree_managers:
            for item in manager.status_snapshot():
                if item.get("identity_digest") == identity_digest:
                    candidates.append((manager, item))
        if not candidates:
            raise aio_web.HTTPNotFound(text="unknown worktree")
        owners = {str(item.get("owner") or "") for _, item in candidates}
        if len(owners) != 1:
            return aio_web.json_response(
                {"ok": False, "error": "worktree registry collision"},
                status=409,
            )
        owner = next(iter(owners))
        if not principal(request).can_manage(owner):
            raise aio_web.HTTPForbidden(text="forbidden")
        manager = candidates[0][0]
        mapping = candidates[0][1]
        repo_digest = str(mapping.get("repo_digest") or "")
        repo_spec = next(
            (
                agent._repo_spec
                for agent in agents
                if agent.worktree_manager is manager
                and agent._repo_spec is not None
                and agent._repo_spec.repo_digest == repo_digest
            ),
            None,
        )
        if repo_spec is None:
            return aio_web.json_response(
                {
                    "ok": False,
                    "error": (
                        "worktree repository is not configured on this node"
                    ),
                },
                status=409,
            )
        plan = manager.plan(
            repo_spec,
            team_id=str(mapping.get("team_id") or ""),
            channel_id=str(mapping.get("channel_id") or ""),
            root_thread_ts=str(mapping.get("root_thread_ts") or ""),
        )
        if plan.identity_digest != identity_digest:
            return aio_web.json_response(
                {"ok": False, "error": "worktree identity validation failed"},
                status=409,
            )
        try:
            record = await manager.remove(plan, owner=owner)
        except WorktreeError as exc:
            return aio_web.json_response(
                {"ok": False, "error": str(exc)}, status=409
            )
        return aio_web.json_response(
            {
                "ok": True,
                "identity_digest": record.identity_digest,
                "status": record.status,
                "branch": record.branch,
            }
        )

    async def h_set_model(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        body = await request.json()
        async with agent._pending_config_lock:
            agent.set_model(str(body.get("model") or ""))
        return aio_web.json_response(
            {
                "ok": True,
                "model": agent.effective_model(),
                "runtime": agent.cfg.runtime,
            }
        )

    async def h_set_runtime(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        body = await request.json()
        try:
            async with agent._pending_config_lock:
                agent.set_runtime(str(body.get("runtime") or ""))
        except (ValueError, RuntimeError) as exc:
            return aio_web.json_response({"ok": False, "error": str(exc)})
        return aio_web.json_response(
            {"ok": True, "runtime": agent.cfg.runtime}
        )

    async def h_restart(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        cleared = agent.restart_sessions()
        return aio_web.json_response(
            {"ok": True, "cleared_sessions": cleared}
        )

    async def h_stop(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        result = await agent.stop()
        return aio_web.json_response({"ok": True, "stopped": True, **result})

    async def h_slack_identity(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        try:
            identity = await agent.refresh_slack_identity()
        except Exception as exc:
            return aio_web.json_response(
                {"ok": False, "error": str(exc)[:200]}
            )
        return aio_web.json_response({"ok": True, "slack": identity})

    async def h_resume(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        persisted = agent.resume()
        return aio_web.json_response(
            {"ok": True, "stopped": False, "persisted": persisted}
        )

    async def h_set_reply_language(
        request: aio_web.Request,
    ) -> aio_web.Response:
        agent = request_agent(request)
        body = await request.json()
        async with agent._pending_config_lock:
            agent.set_reply_language(str(body.get("reply_language") or ""))
        return aio_web.json_response(
            {"ok": True, "reply_language": agent.cfg.reply_language}
        )

    async def h_set_effort(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        body = await request.json()
        try:
            async with agent._pending_config_lock:
                agent.set_effort(str(body.get("effort") or ""))
        except ValueError as exc:
            return aio_web.json_response({"ok": False, "error": str(exc)})
        return aio_web.json_response({"ok": True, "effort": agent.cfg.effort})

    def _coerce_bool_payload(body: dict[str, Any], *, current: bool) -> bool:
        if body.get("toggle") is True:
            return not current
        if "enabled" in body:
            raw_val = body.get("enabled")
        elif "auto_routing" in body:
            raw_val = body.get("auto_routing")
        else:
            raise ValueError("auto_routing requires enabled/auto_routing boolean")
        if isinstance(raw_val, bool):
            return raw_val
        if isinstance(raw_val, int) and raw_val in (0, 1):
            return bool(raw_val)
        if isinstance(raw_val, str):
            lowered = raw_val.strip().lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
        raise ValueError(f"invalid boolean value: {raw_val!r}")

    async def h_set_auto_routing(request: aio_web.Request) -> aio_web.Response:
        agent = request_agent(request)
        body = await request.json()
        if not isinstance(body, dict):
            return aio_web.json_response(
                {"ok": False, "error": "JSON object body required"}
            )
        tiers_present = "auto_routing_tiers" in body or "tiers" in body
        tiers_raw = (
            body.get("auto_routing_tiers")
            if "auto_routing_tiers" in body
            else body.get("tiers")
        )
        policy_present = (
            "auto_routing_cache_policy" in body or "cache_policy" in body
        )
        policy_raw = (
            body.get("auto_routing_cache_policy")
            if "auto_routing_cache_policy" in body
            else body.get("cache_policy")
        )
        has_bool_field = any(
            k in body for k in ("toggle", "enabled", "auto_routing")
        )
        try:
            async with agent._pending_config_lock:
                enabled = (
                    _coerce_bool_payload(
                        body, current=bool(agent.cfg.auto_routing)
                    )
                    if has_bool_field or not (tiers_present or policy_present)
                    else bool(agent.cfg.auto_routing)
                )
                agent.set_auto_routing(
                    enabled,
                    tiers=tiers_raw if tiers_present else None,
                    cache_policy=(
                        str(policy_raw) if policy_present else None
                    ),
                )
        except (ValueError, RuntimeError) as exc:
            return aio_web.json_response({"ok": False, "error": str(exc)})
        return aio_web.json_response(
            {
                "ok": True,
                "auto_routing": agent.cfg.auto_routing,
                "auto_routing_cache_policy": (
                    agent.cfg.auto_routing_cache_policy
                ),
                "auto_routing_tiers": agent.cfg.auto_routing_tiers,
            }
        )

    async def h_set_global_auto_routing(
        request: aio_web.Request,
    ) -> aio_web.Response:
        actor = principal(request)
        visible_agents = [
            agent
            for agent in agents
            if actor.can_manage(_agent_owner(agent))
        ]
        if not visible_agents and agents:
            raise aio_web.HTTPForbidden(text="forbidden")
        body = await request.json()
        if not isinstance(body, dict):
            return aio_web.json_response(
                {"ok": False, "error": "JSON object body required"}
            )
        policy_present = (
            "auto_routing_cache_policy" in body or "cache_policy" in body
        )
        policy_raw = (
            body.get("auto_routing_cache_policy")
            if "auto_routing_cache_policy" in body
            else body.get("cache_policy")
        )
        has_bool_field = any(
            k in body for k in ("toggle", "enabled", "auto_routing")
        )
        all_enabled = bool(visible_agents) and all(
            bool(a.cfg.auto_routing) for a in visible_agents
        )
        try:
            enabled = (
                _coerce_bool_payload(body, current=all_enabled)
                if has_bool_field or not policy_present
                else all_enabled
            )
            for agent in visible_agents:
                async with agent._pending_config_lock:
                    agent.set_auto_routing(
                        enabled
                        if has_bool_field or not policy_present
                        else bool(agent.cfg.auto_routing),
                        cache_policy=(
                            str(policy_raw) if policy_present else None
                        ),
                    )
        except (ValueError, RuntimeError) as exc:
            return aio_web.json_response({"ok": False, "error": str(exc)})
        return aio_web.json_response(
            {
                "ok": True,
                "auto_routing": enabled,
                "auto_routing_cache_policy": (
                    visible_agents[0].cfg.auto_routing_cache_policy
                    if visible_agents and policy_present
                    else None
                ),
                "updated_agents": [a.name for a in visible_agents],
            }
        )

    async def h_reload(request: aio_web.Request) -> aio_web.Response:
        if not principal(request).is_admin:
            raise aio_web.HTTPForbidden(text="forbidden")
        if reload_fn is None:
            raise aio_web.HTTPInternalServerError(
                text="reload handler is not configured"
            )
        resolved_env_path = resolve_caller_env_path(config_path, env_path)
        try:
            gw_auth.preflight_env_reload(resolved_env_path)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("caller token reload rejected: %s", exc)
            return aio_web.json_response(
                {"ok": False, "error": f"invalid .env caller token: {exc}"}
            )
        try:
            report = reload_fn(config_path, agents, gcfg)
        except (
            OSError,
            RuntimeError,
            yaml.YAMLError,
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:
            logger.warning("config reload rejected: %s", exc)
            return aio_web.json_response(
                {"ok": False, "error": f"invalid agents.yaml: {exc}"}
            )
        caller_tok_report = gw_auth.reload_from_env_file(
            resolved_env_path,
            caller_policies=getattr(gcfg, "external_callers", None),
        )
        report["caller_tokens"] = caller_tok_report
        if (
            caller_tok_report.get("added")
            or caller_tok_report.get("updated")
            or caller_tok_report.get("removed")
        ):
            g_changed = report.setdefault("global_changed", [])
            if isinstance(g_changed, list) and "caller_tokens" not in g_changed:
                g_changed.append("caller_tokens")
        for agent in agents:
            result = await agent.consume_pending_config()
            if merge_pending_fn is not None:
                merge_pending_fn(report, result)
        logger.info("config reloaded: %s", report)
        return aio_web.json_response({"ok": True, **report})

    app = aio_web.Application(
        middlewares=[security_headers, authenticate_control_request]
    )
    app.router.add_get("/healthz", h_health)
    app.router.add_get("/runtimes", h_runtimes)
    app.router.add_get("/state", h_state)
    app.router.add_post(
        "/worktrees/{identity_digest}/remove", h_remove_worktree
    )
    app.router.add_post("/reload", h_reload)
    app.router.add_post("/auto_routing", h_set_global_auto_routing)
    app.router.add_post("/agents/{name}/model", h_set_model)
    app.router.add_post("/agents/{name}/runtime", h_set_runtime)
    app.router.add_post("/agents/{name}/restart", h_restart)
    app.router.add_post("/agents/{name}/stop", h_stop)
    app.router.add_post("/agents/{name}/resume", h_resume)
    app.router.add_post("/agents/{name}/slack-identity", h_slack_identity)
    app.router.add_post(
        "/agents/{name}/reply_language", h_set_reply_language
    )
    app.router.add_post("/agents/{name}/effort", h_set_effort)
    app.router.add_post(
        "/agents/{name}/auto_routing", h_set_auto_routing
    )
    register_a2a_routes(
        app,
        task_gateway,
        gw_auth,
        caller_principal_key=caller_principal_key,
    )
    register_mcp_http_routes(
        app,
        mcp_dispatcher,
        gw_auth,
        caller_principal_key=caller_principal_key,
    )
    return app
