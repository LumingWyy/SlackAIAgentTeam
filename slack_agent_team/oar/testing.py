"""Scripted Testing Runtime (@botiverse/oar/testing equivalent).

Exercises ``SessionKernel``, option refusal, ``agent_path`` subagent
attribution, credential redaction, and ``observe`` view folds with zero binary,
zero login, and deterministic in-memory execution.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from slack_agent_team.oar.kernel import (
    RUNTIME_CAPABILITIES,
    ControlOutcome,
    FailureClass,
    RecordEnvelope,
    SessionCapabilities,
    SessionKernel,
    validate_session_options,
)
from slack_agent_team.oar.observe import SessionView, fold_session_view


@dataclass(frozen=True)
class ScriptedToolCall:
    tool: str
    agent_path: tuple[str, ...] = ()
    input_summary: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScriptedTurnResult:
    text: str = ""
    tool_calls: Sequence[ScriptedToolCall] = ()
    input_tokens: int = 100
    output_tokens: int = 25
    cache_tokens: int = 0
    failure_class: FailureClass | None = None
    error_message: str = ""


class ScriptedSession:
    """In-memory sealed OAR session backed by a real ``SessionKernel``."""

    def __init__(
        self,
        *,
        kernel: SessionKernel,
        turn_fn: Callable[[str, dict[str, Any]], ScriptedTurnResult],
        options: dict[str, Any],
    ) -> None:
        self._kernel = kernel
        self._turn_fn = turn_fn
        self.options = dict(options)

    @property
    def id(self) -> str:
        return self._kernel.session_id

    @property
    def kernel(self) -> SessionKernel:
        return self._kernel

    def events(
        self, listener: Callable[[RecordEnvelope], None]
    ) -> Callable[[], None]:
        return self._kernel.subscribe(listener)

    def records(self) -> tuple[RecordEnvelope, ...]:
        return self._kernel.records()

    def view(self) -> SessionView:
        return fold_session_view(self._kernel.records(), session_id=self.id)

    def prompt(
        self,
        text: str,
        *,
        paused: bool = False,
        shutting_down: bool = False,
        quota_exhausted: bool = False,
    ) -> tuple[ControlOutcome, str]:
        outcome = self._kernel.control(
            "prompt",
            payload={"prompt_preview": text[:160]},
            paused=paused,
            shutting_down=shutting_down,
            quota_exhausted=quota_exhausted,
        )
        if not outcome.accepted:
            return outcome, ""

        self._kernel.append_frame("turn_started", {"prompt_chars": len(text)})
        result = self._turn_fn(text, self.options)
        for tc in result.tool_calls:
            self._kernel.append_frame(
                "tool_call_started",
                {"tool": tc.tool, **tc.input_summary},
                agent_path=tc.agent_path,
            )
            self._kernel.append_frame(
                "tool_call_completed",
                {"tool": tc.tool},
                agent_path=tc.agent_path,
            )
        if result.text:
            self._kernel.append_frame("text_delta", {"text": result.text})
        total = result.input_tokens + result.output_tokens
        self._kernel.append_frame(
            "usage_reported",
            {
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "cache_tokens": result.cache_tokens,
                "total_tokens": total,
            },
        )
        if result.failure_class is not None:
            self._kernel.append_frame(
                "turn_failed",
                {
                    "failure_class": result.failure_class,
                    "error": result.error_message,
                },
            )
            return outcome, ""
        self._kernel.append_frame(
            "turn_completed", {"reply_chars": len(result.text)}
        )
        return outcome, result.text

    def dispose(self) -> ControlOutcome:
        return self._kernel.control("dispose")


class ScriptedRuntime:
    """Provider-free scripted runtime implementing OAR's capability & kernel contract."""

    def __init__(
        self,
        turn_fn: Callable[[str, dict[str, Any]], ScriptedTurnResult],
        *,
        runtime_id: str = "claude",
        capabilities: SessionCapabilities | None = None,
    ) -> None:
        self.id = runtime_id
        self.capabilities = capabilities or RUNTIME_CAPABILITIES.get(
            runtime_id, RUNTIME_CAPABILITIES["claude"]
        )
        self._turn_fn = turn_fn

    def session(
        self,
        options: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> ScriptedSession:
        opts = dict(options or {})
        caps = validate_session_options(
            self.id, opts, capabilities=self.capabilities
        )
        kernel = SessionKernel(session_id=session_id, capabilities=caps)
        return ScriptedSession(
            kernel=kernel, turn_fn=self._turn_fn, options=opts
        )
