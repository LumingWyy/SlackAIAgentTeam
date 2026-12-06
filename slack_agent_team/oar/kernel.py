"""OAR-inspired Session Kernel, Record Stream, Honest Controls & Failure Classes.

Directly implements the core architectural contracts of ``@botiverse/oar``:
- **Dense Monotonic Record Stream**: Every runtime observation (``frame``) and
  control exchange (``request`` / ``response``) is recorded in one ordered
  stream with dense ``seq``, ``session_id``, and ``agent_path`` attribution
  (``()`` = root agent, ``("subagent-name",)`` = delegated child).
- **Pre-Retention Redaction**: ``redact_payload`` scrubs tokens/keys BEFORE a
  record is retained or emitted to subscribers.
- **Strict Option Validation**: ``validate_session_options`` raises
  ``UnsupportedOptionError`` naming the exact option if a runtime cannot honor
  it — never silently dropping unsupported options.
- **Honest Control Outcomes**: ``prompt``, ``steer``, ``queue``, ``withdraw``,
  ``abort``, and ``dispose`` return a record-backed ``ControlOutcome``
  (``accepted`` or ``rejected`` with a typed ``RejectionCode``).
- **Typed Failure Classes & Advice**: ``FailureClass`` + ``failure_advice``
  replace string-scraping heuristics for retry/cooldown decisions.
"""

from __future__ import annotations

import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from slack_agent_team.memory.workspace_memory import redact_memory_secrets

ControlAction = Literal[
    "prompt", "steer", "queue", "withdraw", "abort", "dispose"
]
RejectionCode = Literal[
    "paused",
    "shutting_down",
    "queue_full",
    "quota_exhausted",
    "busy_no_steer",
    "idle_cannot_steer",
    "nothing_to_withdraw",
    "disposed",
    "unsupported_action",
]
FailureClass = Literal[
    "rate_limited",
    "auth_failed",
    "billing_exhausted",
    "context_overflow",
    "timeout",
    "aborted",
    "transport_error",
    "internal_error",
]
RecordType = Literal["frame", "request", "response"]

_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "bot_token",
        "app_token",
        "authorization",
        "bearer",
        "openai_api_key",
        "password",
        "secret",
        "token",
    }
)


class UnsupportedOptionError(ValueError):
    """Raised before opening a session when a runtime cannot honor an option."""

    def __init__(self, runtime: str, option: str, reason: str = "") -> None:
        self.runtime = str(runtime)
        self.option = str(option)
        detail = f" ({reason})" if reason else ""
        super().__init__(
            f"runtime {runtime!r} does not support option {option!r}{detail}"
        )


@dataclass(frozen=True)
class FailureAdvice:
    """Retry and escalation guidance derived from a typed ``FailureClass``."""

    failure_class: FailureClass
    retryable: bool
    recommended_backoff_seconds: float
    requires_human_action: bool


def classify_failure_class(
    category_or_error: str,
    *,
    timed_out: bool = False,
    aborted: bool = False,
    rate_limited: bool = False,
) -> FailureClass:
    """Map runtime failure signals into OAR's canonical ``FailureClass``."""
    if aborted:
        return "aborted"
    if timed_out:
        return "timeout"
    if rate_limited:
        return "rate_limited"
    lowered = str(category_or_error or "").strip().lower()
    if lowered in {"rate_limit", "rate_limited", "429", "overloaded"}:
        return "rate_limited"
    if lowered in {"auth", "auth_failed", "unauthorized", "401", "403"}:
        return "auth_failed"
    if lowered in {"billing", "billing_exhausted", "quota", "insufficient_quota"}:
        return "billing_exhausted"
    if lowered in {"context_length", "context_overflow", "prompt_too_long"}:
        return "context_overflow"
    if lowered in {"network", "transport", "transport_error", "connection"}:
        return "transport_error"
    return "internal_error"


def failure_advice(failure_class: FailureClass) -> FailureAdvice:
    """Return structured retry/human-escalation policy for a ``FailureClass``."""
    table: dict[FailureClass, FailureAdvice] = {
        "rate_limited": FailureAdvice("rate_limited", True, 60.0, False),
        "transport_error": FailureAdvice("transport_error", True, 5.0, False),
        "timeout": FailureAdvice("timeout", False, 0.0, False),
        "aborted": FailureAdvice("aborted", False, 0.0, False),
        "context_overflow": FailureAdvice("context_overflow", False, 0.0, False),
        "auth_failed": FailureAdvice("auth_failed", False, 0.0, True),
        "billing_exhausted": FailureAdvice(
            "billing_exhausted", False, 0.0, True
        ),
        "internal_error": FailureAdvice("internal_error", False, 0.0, False),
    }
    return table[failure_class]


@dataclass(frozen=True)
class SessionCapabilities:
    """Per-runtime declared session capabilities (OAR capability matrix)."""

    runtime: str
    supports_steer: bool = False
    supports_queue: bool = True
    supports_withdraw: bool = True
    supports_native_compaction: bool = False
    supports_local_tools: bool = True
    supports_mcp_tools: bool = True
    supports_images: bool = True
    attribution_tier: Literal["full_subagent_tree", "flat_root"] = "flat_root"
    refused_options: frozenset[str] = frozenset()


RUNTIME_CAPABILITIES: dict[str, SessionCapabilities] = {
    "claude": SessionCapabilities(
        runtime="claude",
        supports_steer=False,
        supports_queue=True,
        supports_withdraw=True,
        supports_native_compaction=False,
        supports_local_tools=True,
        supports_mcp_tools=True,
        supports_images=True,
        attribution_tier="full_subagent_tree",
        refused_options=frozenset({"codex_sandbox", "openai_base_url"}),
    ),
    "codex": SessionCapabilities(
        runtime="codex",
        supports_steer=False,
        supports_queue=True,
        supports_withdraw=True,
        supports_native_compaction=True,
        supports_local_tools=True,
        supports_mcp_tools=True,
        supports_images=True,
        attribution_tier="flat_root",
        refused_options=frozenset({"skills", "openai_base_url"}),
    ),
    "openai": SessionCapabilities(
        runtime="openai",
        supports_steer=False,
        supports_queue=True,
        supports_withdraw=True,
        supports_native_compaction=False,
        supports_local_tools=False,
        supports_mcp_tools=False,
        supports_images=False,
        attribution_tier="flat_root",
        refused_options=frozenset(
            {"cwd_tools", "allowed_tools", "skills", "codex_sandbox"}
        ),
    ),
}


def validate_session_options(
    runtime: str,
    options: dict[str, Any],
    *,
    capabilities: SessionCapabilities | None = None,
) -> SessionCapabilities:
    """Validate explicit session options up front; refuse unsupported ones."""
    caps = capabilities or RUNTIME_CAPABILITIES.get(str(runtime).lower())
    if caps is None:
        raise ValueError(f"unknown runtime {runtime!r}")
    for key, value in options.items():
        if value is None or value == "" or value == () or value == []:
            continue
        if key in caps.refused_options:
            raise UnsupportedOptionError(caps.runtime, key)
    return caps


def redact_payload(value: Any) -> Any:
    """Recursively redact credentials before record retention/publication."""
    if isinstance(value, str):
        return redact_memory_secrets(value)
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _SENSITIVE_FIELD_NAMES:
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_payload(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [redact_payload(item) for item in value]
    return value


@dataclass(frozen=True)
class RecordEnvelope:
    """Single ordered evidence record in an OAR SessionKernel stream."""

    seq: int
    session_id: str
    record_type: RecordType
    kind: str
    agent_path: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)
    request_seq: int | None = None
    span_id: str = ""
    received_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "record_type": self.record_type,
            "kind": self.kind,
            "agent_path": list(self.agent_path),
            "payload": dict(self.payload),
            "request_seq": self.request_seq,
            "span_id": self.span_id,
            "received_at": self.received_at,
        }


@dataclass(frozen=True)
class ControlOutcome:
    """Honest, record-backed outcome of a session control call."""

    status: Literal["accepted", "rejected"]
    action: ControlAction
    request_seq: int
    response_seq: int
    code: RejectionCode | None = None
    reason: str = ""

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"


class SessionKernel:
    """Dense monotonic event/control kernel for one agent/thread session."""

    def __init__(
        self,
        session_id: str | None = None,
        *,
        capabilities: SessionCapabilities | None = None,
        max_records: int = 256,
    ) -> None:
        self.session_id = str(session_id or uuid.uuid4().hex[:16])
        self.capabilities = capabilities or RUNTIME_CAPABILITIES["claude"]
        self._max_records = max(16, int(max_records))
        self._next_seq = 1
        self._records: deque[RecordEnvelope] = deque(maxlen=self._max_records)
        self._subscribers: list[Callable[[RecordEnvelope], None]] = []
        self._active_turn = False
        self._queued_prompts = 0
        self._disposed = False

    @property
    def last_seq(self) -> int:
        return self._next_seq - 1

    @property
    def active_turn(self) -> bool:
        return self._active_turn

    @property
    def queued_prompts(self) -> int:
        return self._queued_prompts

    @property
    def disposed(self) -> bool:
        return self._disposed

    def subscribe(
        self, listener: Callable[[RecordEnvelope], None]
    ) -> Callable[[], None]:
        self._subscribers.append(listener)

        def _unsubscribe() -> None:
            try:
                self._subscribers.remove(listener)
            except ValueError:
                pass

        return _unsubscribe

    def records(self) -> tuple[RecordEnvelope, ...]:
        return tuple(self._records)

    def _emit(
        self,
        *,
        record_type: RecordType,
        kind: str,
        agent_path: tuple[str, ...] = (),
        payload: dict[str, Any] | None = None,
        request_seq: int | None = None,
        span_id: str = "",
        now: float | None = None,
    ) -> RecordEnvelope:
        seq = self._next_seq
        self._next_seq += 1
        safe_payload = redact_payload(payload or {})
        record = RecordEnvelope(
            seq=seq,
            session_id=self.session_id,
            record_type=record_type,
            kind=str(kind),
            agent_path=tuple(str(p) for p in agent_path),
            payload=safe_payload if isinstance(safe_payload, dict) else {},
            request_seq=request_seq,
            span_id=str(span_id or ""),
            received_at=float(now if now is not None else time.time()),
        )
        self._records.append(record)
        for listener in list(self._subscribers):
            listener(record)
        return record

    def append_frame(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        agent_path: tuple[str, ...] = (),
        span_id: str = "",
        now: float | None = None,
    ) -> RecordEnvelope:
        """Append a runtime observation frame (turn_started, tool_call_started, ...)."""
        if kind == "turn_started" and not agent_path:
            self._active_turn = True
        elif kind in {"turn_completed", "turn_failed"} and not agent_path:
            self._active_turn = False
        return self._emit(
            record_type="frame",
            kind=kind,
            agent_path=agent_path,
            payload=payload,
            span_id=span_id,
            now=now,
        )

    def control(
        self,
        action: ControlAction,
        *,
        payload: dict[str, Any] | None = None,
        paused: bool = False,
        shutting_down: bool = False,
        queue_full: bool = False,
        quota_exhausted: bool = False,
        now: float | None = None,
    ) -> ControlOutcome:
        """Record a control request and evaluate its honest accepted/rejected outcome."""
        ts_now = float(now if now is not None else time.time())
        req = self._emit(
            record_type="request",
            kind=f"control.{action}",
            payload=payload,
            now=ts_now,
        )

        def _reject(code: RejectionCode, reason: str) -> ControlOutcome:
            resp = self._emit(
                record_type="response",
                kind=f"control.{action}.rejected",
                payload={"code": code, "reason": reason},
                request_seq=req.seq,
                now=ts_now,
            )
            return ControlOutcome(
                status="rejected",
                action=action,
                request_seq=req.seq,
                response_seq=resp.seq,
                code=code,
                reason=reason,
            )

        def _accept(detail: dict[str, Any] | None = None) -> ControlOutcome:
            resp = self._emit(
                record_type="response",
                kind=f"control.{action}.accepted",
                payload=detail or {},
                request_seq=req.seq,
                now=ts_now,
            )
            return ControlOutcome(
                status="accepted",
                action=action,
                request_seq=req.seq,
                response_seq=resp.seq,
            )

        if self._disposed and action != "dispose":
            return _reject("disposed", "session is already disposed")

        if action == "dispose":
            self._disposed = True
            self._active_turn = False
            self._queued_prompts = 0
            return _accept()

        if action == "abort":
            was_active = self._active_turn
            self._active_turn = False
            return _accept({"interrupted_active_turn": was_active})

        if shutting_down:
            return _reject("shutting_down", "node is shutting down")
        if paused:
            return _reject("paused", "agent is paused by operator")

        if action == "prompt":
            if quota_exhausted:
                return _reject("quota_exhausted", "daily owner quota exhausted")
            if self._active_turn:
                return _reject("busy_no_steer", "a turn is already running")
            self._active_turn = True
            return _accept()

        if action == "steer":
            if not self.capabilities.supports_steer:
                return _reject(
                    "unsupported_action",
                    f"runtime {self.capabilities.runtime} does not support steer",
                )
            if not self._active_turn:
                return _reject("idle_cannot_steer", "no active turn to steer")
            return _accept()

        if action == "queue":
            if not self.capabilities.supports_queue:
                return _reject(
                    "unsupported_action",
                    f"runtime {self.capabilities.runtime} does not support queue",
                )
            if queue_full:
                return _reject("queue_full", "pending queue is full")
            self._queued_prompts += 1
            return _accept({"queued_prompts": self._queued_prompts})

        if action == "withdraw":
            if not self.capabilities.supports_withdraw:
                return _reject(
                    "unsupported_action",
                    f"runtime {self.capabilities.runtime} does not support withdraw",
                )
            if self._queued_prompts <= 0 and not self._active_turn:
                return _reject("nothing_to_withdraw", "nothing pending to withdraw")
            if self._queued_prompts > 0:
                self._queued_prompts -= 1
            return _accept({"remaining_queued": self._queued_prompts})

        return _reject("unsupported_action", f"unknown action {action!r}")

    def deliver(
        self,
        *,
        payload: dict[str, Any] | None = None,
        paused: bool = False,
        shutting_down: bool = False,
        queue_full: bool = False,
        quota_exhausted: bool = False,
        now: float | None = None,
    ) -> ControlOutcome:
        """OAR ``deliver()``: prompt when idle, steer if supported, else queue."""
        if not self._active_turn:
            return self.control(
                "prompt",
                payload=payload,
                paused=paused,
                shutting_down=shutting_down,
                queue_full=queue_full,
                quota_exhausted=quota_exhausted,
                now=now,
            )
        if self.capabilities.supports_steer:
            return self.control(
                "steer",
                payload=payload,
                paused=paused,
                shutting_down=shutting_down,
                now=now,
            )
        return self.control(
            "queue",
            payload=payload,
            paused=paused,
            shutting_down=shutting_down,
            queue_full=queue_full,
            now=now,
        )

    def drain_queued(self) -> int:
        count = self._queued_prompts
        self._queued_prompts = 0
        return count
