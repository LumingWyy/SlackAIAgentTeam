"""Pure observation folds over OAR RecordEnvelopes (@botiverse/oar/observe).

Derives read-only UI and telemetry views (tool activity, replay-safety, token
usage, conversation turns, and session health) from ``RecordEnvelope`` streams
without maintaining a separate mutable source of truth.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from multi_core import is_side_effect_tool
from slack_agent_team.oar.kernel import FailureClass, RecordEnvelope


@dataclass(frozen=True)
class ToolActivityView:
    total_calls: int = 0
    root_calls: int = 0
    subagent_calls: int = 0
    side_effect_calls: int = 0
    tools: tuple[str, ...] = ()

    @property
    def replay_safe(self) -> bool:
        return self.side_effect_calls == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_calls": self.total_calls,
            "root_calls": self.root_calls,
            "subagent_calls": self.subagent_calls,
            "side_effect_calls": self.side_effect_calls,
            "replay_safe": self.replay_safe,
            "tools": list(self.tools),
        }


@dataclass(frozen=True)
class UsageView:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_tokens: int = 0
    total_tokens: int = 0
    turns: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_tokens": self.cache_tokens,
            "total_tokens": self.total_tokens,
            "turns": self.turns,
        }


@dataclass(frozen=True)
class SessionView:
    session_id: str
    last_seq: int
    status: str
    completed_turns: int
    failed_turns: int
    accepted_controls: int
    rejected_controls: int
    last_failure_class: FailureClass | None
    tool_activity: ToolActivityView
    usage: UsageView

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "last_seq": self.last_seq,
            "status": self.status,
            "completed_turns": self.completed_turns,
            "failed_turns": self.failed_turns,
            "accepted_controls": self.accepted_controls,
            "rejected_controls": self.rejected_controls,
            "last_failure_class": self.last_failure_class,
            "tool_activity": self.tool_activity.to_dict(),
            "usage": self.usage.to_dict(),
        }


def fold_tool_activity(records: Iterable[RecordEnvelope]) -> ToolActivityView:
    """Fold ``tool_call_started`` frames into attributed tool activity stats."""
    total = 0
    root = 0
    subagent = 0
    side_effect = 0
    seen_tools: list[str] = []

    for rec in records:
        if rec.record_type != "frame" or rec.kind != "tool_call_started":
            continue
        tool_name = str(rec.payload.get("tool") or "").strip()
        total += 1
        if rec.agent_path:
            subagent += 1
        else:
            root += 1
        if tool_name and is_side_effect_tool(tool_name):
            side_effect += 1
        if tool_name and tool_name not in seen_tools:
            seen_tools.append(tool_name)

    return ToolActivityView(
        total_calls=total,
        root_calls=root,
        subagent_calls=subagent,
        side_effect_calls=side_effect,
        tools=tuple(seen_tools),
    )


def fold_usage(records: Iterable[RecordEnvelope]) -> UsageView:
    """Fold ``usage_reported`` frames into cumulative session usage."""
    inp = 0
    out = 0
    cache = 0
    tot = 0
    turns = 0
    for rec in records:
        if rec.record_type != "frame" or rec.kind != "usage_reported":
            continue
        inp += int(rec.payload.get("input_tokens") or 0)
        out += int(rec.payload.get("output_tokens") or 0)
        cache += int(rec.payload.get("cache_tokens") or 0)
        tot += int(rec.payload.get("total_tokens") or 0)
        turns += 1
    return UsageView(
        input_tokens=inp,
        output_tokens=out,
        cache_tokens=cache,
        total_tokens=tot,
        turns=turns,
    )


def fold_session_view(
    records: Iterable[RecordEnvelope], *, session_id: str = ""
) -> SessionView:
    """Fold an ordered ``RecordEnvelope`` stream into a complete ``SessionView``."""
    items = list(records)
    sid = session_id or (items[0].session_id if items else "")
    last_seq = items[-1].seq if items else 0
    status = "idle"
    completed = 0
    failed = 0
    accepted = 0
    rejected = 0
    last_failure: FailureClass | None = None

    for rec in items:
        if rec.record_type == "frame":
            if rec.kind == "turn_started" and not rec.agent_path:
                status = "running"
            elif rec.kind == "turn_completed" and not rec.agent_path:
                status = "idle"
                completed += 1
            elif rec.kind == "turn_failed" and not rec.agent_path:
                status = "failed"
                failed += 1
                fc = rec.payload.get("failure_class")
                if isinstance(fc, str):
                    last_failure = fc  # type: ignore[assignment]
        elif rec.record_type == "response":
            if rec.kind.endswith(".accepted"):
                accepted += 1
                if rec.kind == "control.dispose.accepted":
                    status = "disposed"
                elif rec.kind == "control.abort.accepted" and status == "running":
                    status = "aborted"
            elif rec.kind.endswith(".rejected"):
                rejected += 1

    return SessionView(
        session_id=sid,
        last_seq=last_seq,
        status=status,
        completed_turns=completed,
        failed_turns=failed,
        accepted_controls=accepted,
        rejected_controls=rejected,
        last_failure_class=last_failure,
        tool_activity=fold_tool_activity(items),
        usage=fold_usage(items),
    )
