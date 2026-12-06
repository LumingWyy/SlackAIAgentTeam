"""Protocol-agnostic TaskGateway: Agent Card discovery, preflight, SSE & Webhooks.

Unifies A2A HTTP, MCP, and programmatic task invocations onto ``AgentRunner``:
- Generates machine-readable Google A2A ``/.well-known/agent.json`` capability
  cards and JSON Schema input contracts directly from live agent configs.
- Enforces caller ACL, idempotency deduplication, and zero-token input contract
  preflight (``validate_agent_input_contract``) before waking any LLM.
- Tracks task lifecycle (``submitted`` -> ``working`` -> ``completed`` |
  ``failed`` | ``canceled``), fans out OAR frames to live SSE subscribers,
  optionally mirrors results + ``HANDOFF_RESULT`` to Slack, dispatches
  HMAC-SHA256 signed push webhooks, and produces live telemetry snapshots for
  the WebUI console.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import hashlib
import hmac
import json
import logging
import time
from typing import Any

from multi_core import (
    append_handoff_result,
    effective_card,
    validate_agent_input_contract,
)
from slack_agent_team.engine.runner import (
    AgentRunner,
    RunnerTurnOutcome,
    RunnerTurnRequest,
)
from slack_agent_team.engine.session_key import SessionKey
from slack_agent_team.gateway.auth import CallerPrincipal
from slack_agent_team.gateway.envelope import (
    InputContractViolation,
    TaskAuthorizationError,
    TaskEnvelope,
    TaskEvent,
    TaskNotFoundError,
    TaskRecord,
)

logger = logging.getLogger("multi_app")

MAX_RETAINED_TASKS = 512
MAX_REJECTED_AUDIT = 64


def _agent_owner(agent: Any) -> str:
    return str(agent.cfg.owner or agent.roster.owner_of(agent.name) or "")


def _agent_required_inputs(agent: Any) -> tuple[str, ...]:
    raw = getattr(agent.cfg, "required_inputs", ()) or ()
    return tuple(str(x).strip() for x in raw if str(x).strip())


def _compact(text: str, *, limit: int = 160) -> str:
    collapsed = " ".join((text or "").split()).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def build_agent_skill_descriptor(agent: Any) -> dict[str, Any]:
    """Build a machine-readable skill & input-contract descriptor for one agent."""
    cfg = agent.cfg
    req_inputs = _agent_required_inputs(agent)
    properties: dict[str, Any] = {
        "goal": {
            "type": "string",
            "description": "Task instruction or objective to delegate.",
        },
        "done_criteria": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Explicit acceptance criteria.",
        },
        "context_urls": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Related PR, issue, or documentation URLs.",
        },
    }
    for field_name in req_inputs:
        properties.setdefault(
            field_name,
            {
                "type": "string",
                "description": f"Required input parameter '{field_name}'.",
            },
        )
    return {
        "id": agent.name,
        "name": agent.name,
        "description": effective_card(cfg.persona, cfg.card)
        or f"{agent.name} specialist agent",
        "runtime": cfg.runtime,
        "supports_local_tools": cfg.runtime != "openai",
        "auto_routing": bool(cfg.auto_routing),
        "auto_routing_cache_policy": str(
            getattr(cfg, "auto_routing_cache_policy", "auto") or "auto"
        ),
        "reply_language": cfg.reply_language,
        "required_inputs": list(req_inputs),
        "paused": bool(getattr(agent, "paused", False)),
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": ["goal", *req_inputs],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": [
                        "completed",
                        "blocked",
                        "needs_clarification",
                        "failed",
                    ],
                },
                "reply_text": {"type": "string"},
                "handoff_result": {"type": "object"},
                "artifacts": {"type": "array", "items": {"type": "object"}},
            },
        },
    }


class _GatewayProgressSink:
    """Forwards ``AgentRunner`` progress signals into ``TaskRecord`` & SSE queues."""

    def __init__(
        self, gateway: TaskGateway, record: TaskRecord
    ) -> None:
        self._gw = gateway
        self._rec = record

    async def on_queued(self, session_key: SessionKey) -> None:
        self._gw._append_event(
            self._rec,
            "task_queued",
            {"session": session_key.thread_key},
        )

    async def on_started(
        self, session_key: SessionKey, *, runtime: str
    ) -> None:
        self._rec.state = "working"
        self._rec.updated_at = time.time()
        self._gw._append_event(
            self._rec,
            "task_working",
            {"session": session_key.thread_key, "runtime": runtime},
        )

    async def on_event(
        self, session_key: SessionKey, kind: str, payload: dict[str, Any]
    ) -> None:
        del session_key
        self._gw._append_event(self._rec, kind, payload)

    async def on_completed(
        self, session_key: SessionKey, outcome: RunnerTurnOutcome
    ) -> None:
        del session_key
        self._rec.outcome = outcome
        self._rec.state = (
            "completed" if outcome.status == "completed" else "failed"
        )
        self._rec.updated_at = time.time()
        self._gw._append_event(
            self._rec,
            f"task_{self._rec.state}",
            {
                "status": outcome.status,
                "handoff_result": outcome.handoff_result.to_dict(),
                "duration_ms": outcome.duration_ms,
                "input_tokens": outcome.input_tokens,
            },
        )


class TaskGateway:
    """Central hexagonal port coordinating external & internal agent delegations."""

    def __init__(
        self,
        agents: list[Any],
        *,
        team_name: str = "SlackAIAgentTeam",
        webhook_sender: Callable[[str, bytes, dict[str, str]], Any]
        | None = None,
    ) -> None:
        self._agents_list = agents
        self._team_name = team_name
        self._tasks: dict[str, TaskRecord] = {}
        self._task_order: list[str] = []
        self._idempotency_index: dict[tuple[str, str], str] = {}
        self._subscribers: dict[str, set[asyncio.Queue[TaskEvent | None]]] = {}
        self._webhook_sender = webhook_sender
        self._audit_seq = 0
        self._deduplicated_hits: dict[str, int] = {}
        self._preflight_rejections: dict[str, int] = {}
        self._authz_denials: dict[str, int] = {}
        self._rejected_audit: list[dict[str, Any]] = []

    @property
    def agents_by_name(self) -> dict[str, Any]:
        return {a.name: a for a in self._agents_list}

    def list_visible_agents(
        self, principal: CallerPrincipal | None = None
    ) -> list[Any]:
        if principal is None:
            return list(self._agents_list)
        return [
            a
            for a in self._agents_list
            if principal.can_invoke(a.name, agent_owner=_agent_owner(a))
        ]

    def build_agent_card(
        self,
        *,
        base_url: str = "",
        principal: CallerPrincipal | None = None,
    ) -> dict[str, Any]:
        """Return an A2A-compatible ``/.well-known/agent.json`` capability card."""
        root = base_url.rstrip("/")
        visible = self.list_visible_agents(principal)
        return {
            "protocolVersion": "a2a/1.0",
            "name": self._team_name,
            "description": (
                "Multi-agent engineering team supporting Slack HANDOFF v2, "
                "Google A2A HTTP tasks + SSE streaming, and Model Context Protocol (MCP)."
            ),
            "url": f"{root}/v1/tasks" if root else "/v1/tasks",
            "endpoints": {
                "agentCard": "/.well-known/agent.json",
                "agents": "/v1/agents",
                "tasks": "/v1/tasks",
                "mcp": "/mcp",
            },
            "capabilities": {
                "streaming": True,
                "pushNotifications": True,
                "stateTransitionHistory": True,
                "idempotency": True,
                "inputContractPreflight": True,
                "promptCacheHysteresis": True,
            },
            "authentication": {
                "schemes": ["Bearer"],
                "header": "Authorization",
                "callerTokenEnvPrefix": "SLACK_AGENT_CALLER_TOKEN_<CALLER_ID>",
            },
            "defaultInputModes": ["text/plain", "application/json"],
            "defaultOutputModes": ["text/markdown", "application/json"],
            "skills": [build_agent_skill_descriptor(a) for a in visible],
        }

    def _record_rejected_audit(
        self,
        *,
        envelope: TaskEnvelope,
        principal: CallerPrincipal,
        agent_owner: str,
        error_code: str,
        summary: str,
    ) -> None:
        self._audit_seq += 1
        now_wall = time.time()
        audit_id = f"rej-{int(now_wall * 1000)}-{self._audit_seq}"
        self._rejected_audit.append(
            {
                "id": audit_id,
                "task_id": audit_id,
                "target_agent": envelope.target_agent,
                "agent_owner": agent_owner,
                "caller_id": principal.caller_id,
                "caller_kind": principal.kind,
                "transport": envelope.transport,
                "conversation_id": envelope.conversation_id,
                "goal": _compact(envelope.goal, limit=160),
                "state": "failed",
                "created_at": round(now_wall, 4),
                "updated_at": round(now_wall, 4),
                "deduplicated": False,
                "cancellable": False,
                "duration_ms": 0,
                "input_tokens": 0,
                "error_code": error_code,
                "route_model": "",
                "route_difficulty": "",
                "kept_for_cache": False,
                "summary": _compact(summary, limit=180),
            }
        )
        if len(self._rejected_audit) > MAX_REJECTED_AUDIT:
            del self._rejected_audit[
                : len(self._rejected_audit) - MAX_REJECTED_AUDIT
            ]

    def _append_event(
        self, record: TaskRecord, kind: str, payload: dict[str, Any]
    ) -> None:
        evt = TaskEvent(
            seq=len(record.events) + 1,
            at=time.time(),
            kind=kind,
            payload=payload,
        )
        record.events.append(evt)
        for queue in list(self._subscribers.get(record.task_id, ())):
            queue.put_nowait(evt)
            if record.is_terminal:
                queue.put_nowait(None)

    def _evict_if_needed(self) -> None:
        while len(self._task_order) > MAX_RETAINED_TASKS:
            oldest_id = self._task_order.pop(0)
            rec = self._tasks.get(oldest_id)
            if rec is not None and not rec.is_terminal:
                # Keep active tasks; rotate to back
                self._task_order.append(oldest_id)
                break
            self._tasks.pop(oldest_id, None)
            self._subscribers.pop(oldest_id, None)
            if rec is not None and rec.envelope.idempotency_key:
                self._idempotency_index.pop(
                    (rec.caller_id, rec.envelope.idempotency_key), None
                )

    async def submit_task(
        self,
        envelope: TaskEnvelope,
        principal: CallerPrincipal,
        *,
        wait: bool = True,
        timeout: float = 300.0,
    ) -> TaskRecord:
        """Validate, deduplicate, and dispatch ``envelope`` via ``AgentRunner``."""
        agent = self.agents_by_name.get(envelope.target_agent)
        if agent is None:
            raise KeyError(f"unknown target_agent: {envelope.target_agent!r}")
        owner = _agent_owner(agent)
        if not principal.can_invoke(agent.name, agent_owner=owner):
            self._authz_denials[agent.name] = (
                self._authz_denials.get(agent.name, 0) + 1
            )
            msg = (
                f"caller {principal.caller_id!r} is not authorized to invoke "
                f"{agent.name!r}"
            )
            self._record_rejected_audit(
                envelope=envelope,
                principal=principal,
                agent_owner=owner,
                error_code="forbidden",
                summary=msg,
            )
            raise TaskAuthorizationError(msg)

        # 1. Idempotency deduplication
        if envelope.idempotency_key:
            idem_tuple = (principal.caller_id, envelope.idempotency_key)
            existing_id = self._idempotency_index.get(idem_tuple)
            if existing_id and existing_id in self._tasks:
                self._deduplicated_hits[agent.name] = (
                    self._deduplicated_hits.get(agent.name, 0) + 1
                )
                existing = self._tasks[existing_id]
                if wait and not existing.is_terminal:
                    await asyncio.wait_for(
                        existing.done_event.wait(), timeout=timeout
                    )
                dedup_copy = TaskRecord(
                    task_id=existing.task_id,
                    envelope=existing.envelope,
                    caller_id=existing.caller_id,
                    caller_kind=existing.caller_kind,
                    agent_owner=existing.agent_owner,
                    state=existing.state,
                    created_at=existing.created_at,
                    updated_at=existing.updated_at,
                    events=list(existing.events),
                    outcome=existing.outcome,
                    deduplicated=True,
                )
                dedup_copy.done_event.set()
                return dedup_copy

        # 2. Fast-fail input contract preflight BEFORE reserving quota or LLM
        req_inputs = _agent_required_inputs(agent)
        missing = validate_agent_input_contract(
            req_inputs,
            text="\n".join([envelope.goal, *envelope.context_urls]),
            inputs=envelope.inputs,
        )
        if missing:
            self._preflight_rejections[agent.name] = (
                self._preflight_rejections.get(agent.name, 0) + 1
            )
            exc = InputContractViolation(agent.name, missing)
            self._record_rejected_audit(
                envelope=envelope,
                principal=principal,
                agent_owner=owner,
                error_code="missing_required_inputs",
                summary=str(exc),
            )
            raise exc

        # 3. Create TaskRecord and dispatch background coroutine
        record = TaskRecord(
            task_id=envelope.task_id,
            envelope=envelope,
            caller_id=principal.caller_id,
            caller_kind=principal.kind,
            agent_owner=owner,
            state="submitted",
        )
        self._tasks[record.task_id] = record
        self._task_order.append(record.task_id)
        if envelope.idempotency_key:
            self._idempotency_index[
                (principal.caller_id, envelope.idempotency_key)
            ] = record.task_id
        self._evict_if_needed()

        self._append_event(
            record,
            "task_submitted",
            {
                "task_id": record.task_id,
                "target_agent": agent.name,
                "caller_id": principal.caller_id,
                "transport": envelope.transport,
            },
        )

        runner = getattr(agent, "runner", None) or AgentRunner(agent)
        if envelope.transport == "mcp":
            session_key = SessionKey.for_mcp(
                caller_id=principal.caller_id,
                conversation_id=envelope.conversation_id or envelope.task_id,
            )
        else:
            session_key = SessionKey.for_a2a(
                caller_id=principal.caller_id,
                conversation_id=envelope.conversation_id or envelope.task_id,
            )

        runner_req = RunnerTurnRequest(
            task_id=envelope.task_id,
            session_key=session_key,
            caller_id=principal.caller_id,
            caller_kind=principal.kind,
            instruction=envelope.goal,
            context_block=envelope.context_block,
            done_criteria=envelope.done_criteria,
            context_urls=envelope.context_urls,
            inputs=dict(envelope.inputs),
            idempotency_key=envelope.idempotency_key,
            difficulty_hint=envelope.difficulty_hint,
            external_untrusted=principal.external_untrusted,
        )
        sink = _GatewayProgressSink(self, record)

        async def _run_lifecycle() -> None:
            try:
                outcome = await runner.execute(runner_req, sink=sink)
                await self._mirror_to_slack_if_requested(agent, record, outcome)
                await self._dispatch_webhook_if_requested(record)
            except asyncio.CancelledError:
                record.state = "canceled"
                record.updated_at = time.time()
                self._append_event(
                    record,
                    "task_canceled",
                    {"task_id": record.task_id},
                )
                await self._dispatch_webhook_if_requested(record)
                raise
            except Exception as exc:
                logger.exception(
                    "gateway task %s crashed unexpectedly", record.task_id
                )
                record.state = "failed"
                record.updated_at = time.time()
                self._append_event(
                    record,
                    "task_failed",
                    {"error": type(exc).__name__},
                )
                await self._dispatch_webhook_if_requested(record)
            finally:
                record.done_event.set()
                for q in list(self._subscribers.get(record.task_id, ())):
                    q.put_nowait(None)

        record.bg_task = asyncio.create_task(_run_lifecycle())
        if wait:
            await asyncio.wait_for(record.done_event.wait(), timeout=timeout)
        return record

    @staticmethod
    def _serialize_monitor_task(rec: TaskRecord) -> dict[str, Any]:
        out = rec.outcome
        route = (out.route if out is not None and out.route else None) or {}
        receipt = out.handoff_result if out is not None else None
        return {
            "id": rec.task_id,
            "task_id": rec.task_id,
            "target_agent": rec.envelope.target_agent,
            "agent_owner": rec.agent_owner,
            "caller_id": rec.caller_id,
            "caller_kind": rec.caller_kind,
            "transport": rec.envelope.transport,
            "conversation_id": rec.envelope.conversation_id,
            "goal": _compact(rec.envelope.goal, limit=160),
            "state": rec.state,
            "created_at": round(rec.created_at, 4),
            "updated_at": round(rec.updated_at, 4),
            "deduplicated": rec.deduplicated,
            "cancellable": not rec.is_terminal,
            "duration_ms": int(out.duration_ms if out is not None else 0),
            "input_tokens": int(out.input_tokens if out is not None else 0),
            "error_code": str(out.error_code if out is not None else ""),
            "route_model": str(
                route.get("model")
                or (receipt.route_model if receipt is not None else "")
                or ""
            ),
            "route_difficulty": str(
                route.get("difficulty")
                or (receipt.route_difficulty if receipt is not None else "")
                or ""
            ),
            "kept_for_cache": bool(
                route.get("kept_for_cache")
                or route.get("kept_effort_for_cache")
            ),
            "summary": _compact(
                receipt.summary if receipt is not None else "", limit=180
            ),
        }

    def status_snapshot(
        self,
        *,
        visible_agent_names: set[str] | None = None,
        gcfg: Any = None,
        limit_tasks: int = 40,
    ) -> dict[str, Any]:
        """Build an owner-scoped real-time telemetry & task snapshot for /state."""
        visible_records = [
            rec
            for rec in self._tasks.values()
            if visible_agent_names is None
            or rec.envelope.target_agent in visible_agent_names
        ]
        visible_rejected = [
            item
            for item in self._rejected_audit
            if visible_agent_names is None
            or item.get("target_agent") in visible_agent_names
        ]

        ext_bot_tasks: list[dict[str, Any]] = []
        slack_accepted = 0
        slack_denied_acl = 0
        slack_denied_rounds = 0
        slack_preflight_rej = 0
        for agent in self._agents_list:
            if (
                visible_agent_names is not None
                and agent.name not in visible_agent_names
            ):
                continue
            tracker = getattr(agent, "_external_bot_rounds", None)
            if tracker is None or not hasattr(tracker, "snapshot"):
                continue
            snap = tracker.snapshot()
            slack_accepted += int(snap.get("accepted_calls") or 0)
            slack_denied_acl += int(snap.get("denied_acl") or 0)
            slack_denied_rounds += int(snap.get("denied_round_limit") or 0)
            slack_preflight_rej += int(snap.get("preflight_rejected") or 0)
            ext_bot_tasks.extend(snap.get("tasks") or [])

        by_transport: dict[str, int] = {
            "a2a": 0,
            "mcp": 0,
            "external_bot": len(ext_bot_tasks),
        }
        by_state: dict[str, int] = {
            "submitted": 0,
            "working": 0,
            "completed": 0,
            "failed": 0,
            "canceled": 0,
        }

        monitor_items: list[dict[str, Any]] = []
        durations: list[int] = []
        total_tokens = 0

        for rec in visible_records:
            tr = str(rec.envelope.transport or "a2a")
            by_transport[tr] = by_transport.get(tr, 0) + 1
            by_state[rec.state] = by_state.get(rec.state, 0) + 1
            serialized = self._serialize_monitor_task(rec)
            monitor_items.append(serialized)
            if serialized["duration_ms"] > 0:
                durations.append(serialized["duration_ms"])
            total_tokens += serialized["input_tokens"]

        for rej in visible_rejected:
            tr = str(rej.get("transport") or "a2a")
            by_transport[tr] = by_transport.get(tr, 0) + 1
            by_state["failed"] = by_state.get("failed", 0) + 1
            monitor_items.append(dict(rej))

        for bot_item in ext_bot_tasks:
            st_key = str(bot_item.get("state") or "completed")
            by_state[st_key] = by_state.get(st_key, 0) + 1
            dur = int(bot_item.get("duration_ms") or 0)
            if dur > 0:
                durations.append(dur)
            total_tokens += int(bot_item.get("input_tokens") or 0)
            monitor_items.append(dict(bot_item))

        monitor_items.sort(
            key=lambda x: (
                -float(x.get("created_at") or 0.0),
                str(x.get("task_id") or ""),
            )
        )
        capped_items = monitor_items[: max(1, min(100, int(limit_tasks)))]

        def _sum_agent_counter(counter: dict[str, int]) -> int:
            if visible_agent_names is None:
                return sum(counter.values())
            return sum(
                v for k, v in counter.items() if k in visible_agent_names
            )

        dedup_hits = _sum_agent_counter(self._deduplicated_hits)
        preflight_rej = (
            _sum_agent_counter(self._preflight_rejections)
            + slack_preflight_rej
        )
        authz_denials = (
            _sum_agent_counter(self._authz_denials)
            + slack_denied_acl
            + slack_denied_rounds
        )

        raw_caller_bots = getattr(gcfg, "trusted_caller_bots", None) or {}
        raw_ext_callers = getattr(gcfg, "external_callers", None) or {}
        caller_bot_policies: list[dict[str, Any]] = []
        for bid in sorted(raw_caller_bots):
            pol = raw_caller_bots[bid]
            allowed = sorted(getattr(pol, "allowed_agents", ()) or ())
            if visible_agent_names is not None and allowed:
                allowed = [a for a in allowed if a in visible_agent_names]
                if not allowed:
                    continue
            caller_bot_policies.append(
                {
                    "bot_id": bid,
                    "allowed_agents": allowed,
                    "max_rounds_per_thread": int(
                        getattr(pol, "max_rounds_per_thread", 4) or 4
                    ),
                }
            )

        external_caller_policies: list[dict[str, Any]] = []
        for cid in sorted(raw_ext_callers):
            pol = raw_ext_callers[cid]
            allowed = sorted(getattr(pol, "allowed_agents", ()) or ())
            if visible_agent_names is not None and allowed:
                allowed = [a for a in allowed if a in visible_agent_names]
                if not allowed:
                    continue
            external_caller_policies.append(
                {
                    "caller_id": cid,
                    "allowed_agents": allowed,
                    "description": str(getattr(pol, "description", "") or ""),
                }
            )

        active_tasks = by_state.get("submitted", 0) + by_state.get("working", 0)
        total_calls = sum(by_transport.values())
        avg_duration_ms = (
            int(round(sum(durations) / len(durations))) if durations else 0
        )

        return {
            "retained_tasks": len(visible_records),
            "total_calls": total_calls,
            "active_tasks": active_tasks,
            "completed_tasks": by_state.get("completed", 0),
            "failed_tasks": by_state.get("failed", 0),
            "canceled_tasks": by_state.get("canceled", 0),
            "deduplicated_hits": dedup_hits,
            "preflight_rejections": preflight_rej,
            "authz_denials": authz_denials,
            "total_input_tokens": total_tokens,
            "avg_duration_ms": avg_duration_ms,
            "by_transport": by_transport,
            "by_state": by_state,
            "trusted_caller_bots": [p["bot_id"] for p in caller_bot_policies],
            "external_callers": [
                p["caller_id"] for p in external_caller_policies
            ],
            "caller_bot_policies": caller_bot_policies,
            "external_caller_policies": external_caller_policies,
            "tasks": capped_items,
        }

    def get_task(
        self, task_id: str, principal: CallerPrincipal
    ) -> TaskRecord:
        record = self._tasks.get(task_id)
        if record is None:
            raise TaskNotFoundError(task_id)
        if not principal.can_inspect_task(
            record_caller_id=record.caller_id,
            agent_owner=record.agent_owner,
        ):
            raise TaskAuthorizationError("forbidden")
        return record

    def list_tasks(
        self, principal: CallerPrincipal, *, limit: int = 50
    ) -> list[TaskRecord]:
        visible = [
            rec
            for rec in reversed(list(self._tasks.values()))
            if principal.can_inspect_task(
                record_caller_id=rec.caller_id,
                agent_owner=rec.agent_owner,
            )
        ]
        return visible[: max(1, min(200, int(limit)))]

    async def cancel_task(
        self, task_id: str, principal: CallerPrincipal
    ) -> TaskRecord:
        record = self.get_task(task_id, principal)
        if record.is_terminal:
            return record
        if record.bg_task is not None and not record.bg_task.done():
            record.bg_task.cancel()
            try:
                await record.bg_task
            except (asyncio.CancelledError, Exception):
                pass
        else:
            record.state = "canceled"
            record.updated_at = time.time()
            self._append_event(
                record, "task_canceled", {"task_id": record.task_id}
            )
            record.done_event.set()
        return record

    async def subscribe_events(
        self, task_id: str, principal: CallerPrincipal
    ) -> AsyncIterator[TaskEvent]:
        """Replay existing task events then stream live updates until terminal."""
        record = self.get_task(task_id, principal)
        queue: asyncio.Queue[TaskEvent | None] = asyncio.Queue()
        seen_seq = 0
        for evt in list(record.events):
            seen_seq = evt.seq
            yield evt
        if record.is_terminal:
            return
        subs = self._subscribers.setdefault(task_id, set())
        subs.add(queue)
        try:
            # Catch any events appended between replay snapshot and registration
            for evt in list(record.events):
                if evt.seq > seen_seq:
                    seen_seq = evt.seq
                    yield evt
            if record.is_terminal:
                return
            while True:
                item = await queue.get()
                if item is None:
                    break
                if item.seq > seen_seq:
                    seen_seq = item.seq
                    yield item
        finally:
            subs.discard(queue)

    async def _mirror_to_slack_if_requested(
        self,
        agent: Any,
        record: TaskRecord,
        outcome: RunnerTurnOutcome,
    ) -> None:
        channel = record.envelope.slack_mirror_channel
        if not channel or getattr(agent, "app", None) is None:
            return
        try:
            post_body = append_handoff_result(
                f"🔗 *[External {record.envelope.transport.upper()} Task "
                f"`{record.task_id}` via `{record.caller_id}`]*\n"
                f"{outcome.reply_text}",
                outcome.handoff_result,
            )
            await agent._post_result(
                channel,
                record.envelope.slack_mirror_thread_ts or None,
                post_body,
            )
        except Exception:
            logger.warning(
                "failed to mirror task %s to Slack channel %s",
                record.task_id,
                channel,
                exc_info=True,
            )

    async def _dispatch_webhook_if_requested(
        self, record: TaskRecord
    ) -> None:
        url = record.envelope.webhook_url
        if not url or not url.lower().startswith(("http://", "https://")):
            return
        body_bytes = json.dumps(
            record.to_dict(include_artifacts=True),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-SAT-Task-Id": record.task_id,
            "X-SAT-Task-State": record.state,
        }
        secret = record.envelope.webhook_secret
        if secret:
            sig = hmac.new(
                secret.encode("utf-8"), body_bytes, hashlib.sha256
            ).hexdigest()
            headers["X-SAT-Signature-256"] = f"sha256={sig}"

        try:
            if self._webhook_sender is not None:
                res = self._webhook_sender(url, body_bytes, headers)
                if asyncio.iscoroutine(res):
                    await res
                return
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=10.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, data=body_bytes, headers=headers):
                    pass
        except Exception:
            logger.warning(
                "webhook delivery failed for task %s -> %s",
                record.task_id,
                url,
                exc_info=True,
            )
