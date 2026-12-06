"""Raft-inspired shared contracts for SlackAIAgentTeam.

Mirrors the contract-first design of ``@botiverse/raft-shared``:
- ``SeenFrontier`` & ``HeldDraft``: attested model-visibility watermarks and
  resumable/inspectable held drafts on freshness interrupts.
- ``AgentReminder``: author-owned scheduled wake-ups for durable follow-up.
- ``AgentLifecycleSnapshot`` / ``AgentLifecycleEvent`` / ``AgentLifecyclePlan``:
  deterministic reducer contracts separating product lifecycle semantics from I/O.
- ``RuntimeLifecyclePolicy`` & ``ConstructedWakeBriefing``: normalized runtime
  capabilities and session-recycling context panels.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

RuntimeLifecycleMode = Literal["persistent_session", "per_turn"]
AgentLifecycleState = Literal[
    "starting",
    "running_idle",
    "working",
    "cooldown_waiting",
    "paused",
    "draining",
    "offline",
]
AgentActivityKind = Literal[
    "connected",
    "disconnected",
    "turn_started",
    "turn_completed",
    "turn_failed",
    "freshness_held",
    "session_recycled",
    "cooldown_entered",
    "paused",
    "resumed",
    "patrol_claimed",
    "reminder_armed",
    "reminder_fired",
    "draining",
]


@dataclass(frozen=True)
class RuntimeLifecyclePolicy:
    """Declarative runtime driver capabilities (inspired by Raft daemon drivers)."""

    name: str
    mode: RuntimeLifecycleMode
    supports_local_tools: bool
    supports_outbox: bool
    supports_constructed_wake_context: bool
    valid_efforts: frozenset[str]
    default_model: str = ""


@dataclass(frozen=True)
class SeenFrontier:
    """Per-(agent, team, channel, thread) evidence of model-visible messages.

    A send attests ``high_water_ts`` and ``seen_count``; a freshness interrupt
    records ``held_boundary_ts`` only after unread messages are shown to the model.
    """

    agent: str
    team_id: str
    channel_id: str
    thread_ts: str
    high_water_ts: str = "0"
    seen_count: int = 0
    held_boundary_ts: str = ""
    attested_at: float = 0.0


@dataclass(frozen=True)
class HeldDraft:
    """Draft preserved when a freshness gate holds or withdraws an outbound reply."""

    draft_id: str
    agent: str
    team_id: str
    channel_id: str
    thread_ts: str
    thread_key: str
    content: str = field(repr=False)
    baseline_ts: str = ""
    interrupted_by_ts: str = ""
    reason: str = "freshness_withdrawn"
    created_at: float = 0.0
    expires_at: float = 0.0


@dataclass(frozen=True)
class AgentReminder:
    """Author-owned scheduled wake-up for an agent in a specific Slack thread."""

    reminder_id: str
    agent: str
    team_id: str
    channel_id: str
    thread_ts: str
    note: str = field(repr=False)
    fire_at: float = 0.0
    created_at: float = 0.0
    version: int = 1
    arm_state: Literal["armed", "firing", "fired", "cancelled"] = "armed"


@dataclass(frozen=True)
class AgentLifecycleSnapshot:
    """Point-in-time input to ``reduce_agent_lifecycle``."""

    agent: str
    connected: bool = False
    paused: bool = False
    shutting_down: bool = False
    active_turns: int = 0
    cooldown_remaining: float = 0.0


@dataclass(frozen=True)
class AgentLifecycleEvent:
    """Canonical lifecycle transition signal."""

    kind: AgentActivityKind
    at: float
    thread_key: str = ""
    detail: str = ""


@dataclass(frozen=True)
class AgentActivityRecord:
    """Redacted, public-safe activity entry for ``/state`` and WebUI."""

    kind: AgentActivityKind
    state: AgentLifecycleState
    at: float
    thread_key: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "state": self.state,
            "at": self.at,
            "thread_key": self.thread_key,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AgentLifecyclePlan:
    """Output of ``reduce_agent_lifecycle``: pure projection + wake eligibility."""

    state: AgentLifecycleState
    wake_eligible: bool
    activity: AgentActivityRecord | None = None


@dataclass(frozen=True)
class ConstructedWakeBriefing:
    """Reconstructed initial context panel for session recycling / runtime switches."""

    reason: str
    memory_block: str = ""
    summary_block: str = ""
    held_draft_hint: str = ""
    estimated_tokens: int = 0

    def render(self, *, locale: str = "ja") -> str:
        sections: list[str] = []
        if self.memory_block:
            header = {
                "zh": "持久化工作区记忆 (MEMORY.md):",
                "en": "Workspace memory (MEMORY.md):",
            }.get(locale, "ワークスペース記憶 (MEMORY.md):")
            sections.append(f"{header}\n{self.memory_block}")
        if self.summary_block:
            header = {
                "zh": "前序会话交接摘要 (Constructed Wake Context):",
                "en": "Prior session summary (Constructed Wake Context):",
            }.get(locale, "前セッションからの引き継ぎ要約:")
            sections.append(f"{header}\n{self.summary_block}")
        if self.held_draft_hint:
            sections.append(self.held_draft_hint)
        return "\n---\n".join(sections)
