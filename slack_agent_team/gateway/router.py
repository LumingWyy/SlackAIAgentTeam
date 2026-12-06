"""Protocol-agnostic TaskGateway: Agent Card discovery, preflight, SSE & Webhooks.

Unifies A2A HTTP, MCP, and programmatic task invocations onto ``AgentRunner``:
- Generates machine-readable Google A2A ``/.well-known/agent.json`` capability
  cards and JSON Schema input contracts directly from live agent configs.
- Enforces caller ACL, idempotency deduplication, and zero-token input contract
  preflight (``validate_agent_input_contract``) before waking any LLM.
- Tracks task lifecycle (``submitted`` -> ``working`` -> ``completed`` |
  ``failed`` | ``canceled``), fans out OAR frames to live SSE subscribers,
  optionally mirrors results + ``HANDOFF_RESULT`` to Slack, and dispatches
  HMAC-SHA256 signed push webhooks.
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


def _agent_owner(agent: Any) -> str:
    return str(agent.cfg.owner or agent.roster.owner_of(agent.name) or "")


def _agent_required_inputs(agent: Any) -> tuple[str, ...]:
    raw = getattr(agent.cfg, "required_inputs", ()) or ()
    return tuple(str(x).strip() for x in raw if str(x).strip())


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
            raise TaskAuthorizationError(
                f"caller {principal.caller_id!r} is not authorized to invoke {agent.name!r}"
            )

        # 1. Idempotency deduplication
        if envelope.idempotency_key:
            idem_tuple = (principal.caller_id, envelope.idempotency_key)
            existing_id = self._idempotency_index.get(idem_tuple)
            if existing_id and existing_id in self._tasks:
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
            raise InputContractViolation(agent.name, missing)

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
