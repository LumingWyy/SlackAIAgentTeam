"""Pure agent lifecycle reducer and bounded activity ring-buffer.

Inspired by Raft's ``agentLifecycleReducer.ts`` & ``agentActivityLogService``:
all product lifecycle state transitions are computed deterministically from a
point-in-time snapshot + canonical event, with deduplicated activity records
for ``/state`` observability (never storing raw message text or secrets).
"""

from __future__ import annotations

from collections import deque

from slack_agent_team.contracts import (
    AgentActivityKind,
    AgentActivityRecord,
    AgentLifecycleEvent,
    AgentLifecyclePlan,
    AgentLifecycleSnapshot,
    AgentLifecycleState,
)

DEFAULT_ACTIVITY_BUFFER_SIZE = 32


def derive_lifecycle_state(
    snapshot: AgentLifecycleSnapshot,
) -> AgentLifecycleState:
    """Compute canonical ``AgentLifecycleState`` from runtime facts."""
    if snapshot.shutting_down:
        return "draining"
    if snapshot.paused:
        return "paused"
    if not snapshot.connected:
        return "offline"
    if snapshot.cooldown_remaining > 0:
        return "cooldown_waiting"
    if snapshot.active_turns > 0:
        return "working"
    return "running_idle"


def reduce_agent_lifecycle(
    snapshot: AgentLifecycleSnapshot,
    event: AgentLifecycleEvent | None = None,
) -> AgentLifecyclePlan:
    """Pure reducer mapping ``(snapshot, event)`` -> ``AgentLifecyclePlan``."""
    state = derive_lifecycle_state(snapshot)
    wake_eligible = (
        snapshot.connected
        and not snapshot.paused
        and not snapshot.shutting_down
    )
    if event is None:
        return AgentLifecyclePlan(
            state=state,
            wake_eligible=wake_eligible,
            activity=None,
        )
    safe_detail = str(event.detail or "").strip()[:160]
    activity = AgentActivityRecord(
        kind=event.kind,
        state=state,
        at=float(event.at),
        thread_key=str(event.thread_key or ""),
        detail=safe_detail,
    )
    return AgentLifecyclePlan(
        state=state,
        wake_eligible=wake_eligible,
        activity=activity,
    )


class AgentLifecycleTracker:
    """Bounded per-agent lifecycle state & deduplicated activity log."""

    def __init__(
        self,
        agent: str,
        *,
        max_events: int = DEFAULT_ACTIVITY_BUFFER_SIZE,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        self.agent = agent
        self._max_events = max_events
        self._state: AgentLifecycleState = "starting"
        self._wake_eligible: bool = False
        self._events: deque[AgentActivityRecord] = deque(maxlen=max_events)
        self._last_dedupe_key: tuple[str, str, str, str] | None = None

    @property
    def state(self) -> AgentLifecycleState:
        return self._state

    def record(
        self,
        snapshot: AgentLifecycleSnapshot,
        *,
        kind: AgentActivityKind | None = None,
        at: float = 0.0,
        thread_key: str = "",
        detail: str = "",
    ) -> AgentLifecyclePlan:
        event = (
            AgentLifecycleEvent(
                kind=kind,
                at=at,
                thread_key=thread_key,
                detail=detail,
            )
            if kind is not None
            else None
        )
        plan = reduce_agent_lifecycle(snapshot, event)
        self._state = plan.state
        self._wake_eligible = plan.wake_eligible
        if plan.activity is not None:
            dedupe_key = (
                plan.activity.kind,
                plan.activity.state,
                plan.activity.thread_key,
                plan.activity.detail,
            )
            if dedupe_key != self._last_dedupe_key:
                self._events.append(plan.activity)
                self._last_dedupe_key = dedupe_key
        return plan

    def snapshot(
        self, current: AgentLifecycleSnapshot | None = None
    ) -> dict[str, object]:
        if current is not None:
            plan = reduce_agent_lifecycle(current)
            self._state = plan.state
            self._wake_eligible = plan.wake_eligible
        return {
            "state": self._state,
            "wake_eligible": self._wake_eligible,
            "recent_activity": [item.to_dict() for item in self._events],
        }
