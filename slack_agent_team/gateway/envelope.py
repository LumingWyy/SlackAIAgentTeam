"""TaskEnvelope, TaskRecord & typed exceptions for the hexagonal TaskGateway."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from slack_agent_team.engine.runner import RunnerTurnOutcome
from slack_agent_team.engine.session_key import TransportKind

TaskLifecycleState = Literal[
    "submitted",
    "working",
    "completed",
    "failed",
    "canceled",
]


class InputContractViolation(ValueError):
    """Raised before LLM execution when required agent inputs are missing."""

    def __init__(self, agent_name: str, missing_fields: tuple[str, ...]):
        self.agent_name = agent_name
        self.missing_fields = missing_fields
        super().__init__(
            f"agent {agent_name!r} missing required inputs: "
            + ", ".join(missing_fields)
        )


class TaskAuthorizationError(PermissionError):
    """Raised when a caller lacks permission to invoke or inspect a task."""


class TaskNotFoundError(KeyError):
    """Raised when a requested task_id does not exist."""


def _extract_a2a_text(message_obj: Any) -> str:
    """Extract text from Google A2A ``message: {parts: [{type: 'text', text: ...}]}``."""
    if isinstance(message_obj, str):
        return message_obj.strip()
    if not isinstance(message_obj, dict):
        return ""
    parts = message_obj.get("parts")
    if isinstance(parts, list):
        texts: list[str] = []
        for part in parts:
            if isinstance(part, str) and part.strip():
                texts.append(part.strip())
            elif isinstance(part, dict):
                t = str(part.get("text") or "").strip()
                if t:
                    texts.append(t)
        return "\n".join(texts)
    return str(message_obj.get("text") or "").strip()


@dataclass(frozen=True)
class TaskEnvelope:
    """Protocol-agnostic inbound task delegation request."""

    task_id: str
    target_agent: str
    goal: str
    inputs: dict[str, Any] = field(default_factory=dict)
    done_criteria: tuple[str, ...] = ()
    context_urls: tuple[str, ...] = ()
    context_block: str = ""
    conversation_id: str = ""
    idempotency_key: str = ""
    difficulty_hint: str = ""
    webhook_url: str = ""
    webhook_secret: str = field(default="", repr=False)
    slack_mirror_channel: str = ""
    slack_mirror_thread_ts: str = ""
    transport: TransportKind = "a2a"

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        *,
        default_transport: TransportKind = "a2a",
    ) -> TaskEnvelope:
        if not isinstance(raw, dict):
            raise ValueError("task payload must be a JSON object")
        target = str(
            raw.get("target_agent")
            or raw.get("target_agent_id")
            or raw.get("agent")
            or raw.get("skill_id")
            or ""
        ).strip()
        goal = str(
            raw.get("goal")
            or raw.get("instruction")
            or raw.get("prompt")
            or _extract_a2a_text(raw.get("message"))
            or ""
        ).strip()
        if not target:
            raise ValueError("target_agent is required")
        if not goal:
            raise ValueError("goal (or message) is required")

        task_id = str(
            raw.get("task_id") or raw.get("id") or f"task-{uuid.uuid4().hex[:12]}"
        ).strip()
        raw_inputs = raw.get("inputs") or raw.get("metadata") or {}
        if not isinstance(raw_inputs, dict):
            raise ValueError("inputs must be a JSON object")
        inputs = {
            str(k).strip(): v
            for k, v in raw_inputs.items()
            if str(k).strip() and v is not None
        }
        if raw.get("artifact") and "artifact" not in inputs:
            inputs["artifact"] = str(raw["artifact"]).strip()
        if raw.get("pr_url") and "pr_url" not in inputs:
            inputs["pr_url"] = str(raw["pr_url"]).strip()
        if raw.get("head_sha") and "head_sha" not in inputs:
            inputs["head_sha"] = str(raw["head_sha"]).strip()

        raw_criteria = raw.get("done_criteria") or ()
        if isinstance(raw_criteria, str):
            done_criteria = (
                (raw_criteria.strip(),) if raw_criteria.strip() else ()
            )
        elif isinstance(raw_criteria, list):
            done_criteria = tuple(
                str(x).strip() for x in raw_criteria if str(x).strip()
            )
        else:
            done_criteria = ()

        raw_urls = raw.get("context_urls") or ()
        if isinstance(raw_urls, str):
            context_urls = (raw_urls.strip(),) if raw_urls.strip() else ()
        elif isinstance(raw_urls, list):
            context_urls = tuple(
                str(u).strip() for u in raw_urls if str(u).strip()
            )
        else:
            context_urls = ()

        push_cfg = raw.get("pushNotification") or {}
        webhook_url = str(
            raw.get("webhook_url")
            or (push_cfg.get("url") if isinstance(push_cfg, dict) else "")
            or ""
        ).strip()
        webhook_secret = str(
            raw.get("webhook_secret")
            or (push_cfg.get("token") if isinstance(push_cfg, dict) else "")
            or ""
        ).strip()

        return cls(
            task_id=task_id,
            target_agent=target,
            goal=goal,
            inputs=inputs,
            done_criteria=done_criteria,
            context_urls=context_urls,
            context_block=str(raw.get("context") or raw.get("context_block") or ""),
            conversation_id=str(
                raw.get("conversation_id")
                or raw.get("session_id")
                or task_id
            ).strip(),
            idempotency_key=str(raw.get("idempotency_key") or "").strip(),
            difficulty_hint=str(
                raw.get("difficulty") or raw.get("difficulty_hint") or ""
            )
            .strip()
            .lower(),
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
            slack_mirror_channel=str(
                raw.get("slack_mirror_channel") or ""
            ).strip(),
            slack_mirror_thread_ts=str(
                raw.get("slack_mirror_thread_ts") or ""
            ).strip(),
            transport=default_transport,
        )


@dataclass(frozen=True)
class TaskEvent:
    """Monotonic event entry streamed to SSE / webhook subscribers."""

    seq: int
    at: float
    kind: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": round(self.at, 4),
            "kind": self.kind,
            "payload": self.payload,
        }


@dataclass
class TaskRecord:
    """Live & retained state of one gateway task."""

    task_id: str
    envelope: TaskEnvelope
    caller_id: str
    caller_kind: str
    agent_owner: str = ""
    state: TaskLifecycleState = "submitted"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[TaskEvent] = field(default_factory=list)
    outcome: RunnerTurnOutcome | None = None
    deduplicated: bool = False
    bg_task: asyncio.Task[Any] | None = field(
        default=None, repr=False, compare=False
    )
    done_event: asyncio.Event = field(
        default_factory=asyncio.Event, repr=False, compare=False
    )

    @property
    def is_terminal(self) -> bool:
        return self.state in {"completed", "failed", "canceled"}

    def to_dict(self, *, include_artifacts: bool = True) -> dict[str, Any]:
        out = self.outcome
        payload: dict[str, Any] = {
            "id": self.task_id,
            "task_id": self.task_id,
            "target_agent": self.envelope.target_agent,
            "conversation_id": self.envelope.conversation_id,
            "caller_id": self.caller_id,
            "caller_kind": self.caller_kind,
            "transport": self.envelope.transport,
            "status": {
                "state": self.state,
                "updated_at": round(self.updated_at, 4),
            },
            "state": self.state,
            "created_at": round(self.created_at, 4),
            "updated_at": round(self.updated_at, 4),
            "deduplicated": self.deduplicated,
        }
        if self.envelope.idempotency_key:
            payload["idempotency_key"] = self.envelope.idempotency_key
        if out is not None:
            payload["reply_text"] = out.reply_text
            payload["handoff_result"] = out.handoff_result.to_dict()
            payload["duration_ms"] = out.duration_ms
            payload["input_tokens"] = out.input_tokens
            if out.route is not None:
                payload["route"] = out.route
            if out.error_code:
                payload["error_code"] = out.error_code
            if include_artifacts:
                payload["artifacts"] = [
                    a.to_dict(include_preview=True) for a in out.artifacts
                ]
        return payload
