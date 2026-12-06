"""SeenFrontier attestation & HeldDraft store for freshness interrupts.

Modeled directly on Raft's ``SeenFrontier`` and ``heldDrafts``:
1. ``SeenFrontierRegistry`` records exact evidence of which Slack messages
   were shown to the model per ``(agent, team_id, channel_id, thread_ts)``,
   and attests outbound replies against the current transcript high-water mark.
2. When mid-turn arrivals cause the freshness gate to withdraw (``NO_REPLY``)
   or supersede a draft, ``HeldDraftStore`` preserves a bounded, TTL-expiring
   ``HeldDraft`` so work is inspectable and resumable on the next wake rather
   than silently lost, while ``/state`` exposes only counts and timestamps
   (never draft content).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from typing import Any

from slack_agent_team.contracts import HeldDraft, SeenFrontier

DEFAULT_HELD_DRAFT_TTL_SECONDS = 6 * 3600
DEFAULT_MAX_HELD_DRAFTS_PER_AGENT = 32
DEFAULT_MAX_HELD_DRAFT_CHARS = 16_000


def _ts_float(ts: str) -> float:
    try:
        return float(ts or "0")
    except (TypeError, ValueError):
        return 0.0


class SeenFrontierRegistry:
    """Track model-visible message boundaries per conversation/thread."""

    def __init__(self, *, max_entries: int = 1024) -> None:
        self._max_entries = max(16, int(max_entries))
        self._frontiers: dict[tuple[str, str, str, str], SeenFrontier] = {}

    @staticmethod
    def _key(
        agent: str, team_id: str, channel_id: str, thread_ts: str
    ) -> tuple[str, str, str, str]:
        return (
            str(agent),
            str(team_id or ""),
            str(channel_id),
            str(thread_ts),
        )

    def record_seen(
        self,
        *,
        agent: str,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        message_timestamps: Iterable[str],
        now: float | None = None,
    ) -> SeenFrontier:
        """Advance the model-seen high-water mark from messages shown in prompt."""
        key = self._key(agent, team_id, channel_id, thread_ts)
        previous = self._frontiers.get(key)
        high_water = previous.high_water_ts if previous is not None else "0"
        count = previous.seen_count if previous is not None else 0
        seen_batch = [str(ts) for ts in message_timestamps if str(ts).strip()]
        for ts in seen_batch:
            if _ts_float(ts) > _ts_float(high_water):
                high_water = ts
        frontier = SeenFrontier(
            agent=key[0],
            team_id=key[1],
            channel_id=key[2],
            thread_ts=key[3],
            high_water_ts=high_water,
            seen_count=count + len(seen_batch),
            held_boundary_ts=(
                previous.held_boundary_ts if previous is not None else ""
            ),
            attested_at=float(now if now is not None else time.time()),
        )
        self._put(key, frontier)
        return frontier

    def record_held_interrupt(
        self,
        *,
        agent: str,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        interrupted_by_ts: str,
        shown_to_model: bool,
        now: float | None = None,
    ) -> SeenFrontier:
        """Record a freshness interrupt; advance high-water only if shown to model."""
        key = self._key(agent, team_id, channel_id, thread_ts)
        previous = self._frontiers.get(
            key,
            SeenFrontier(
                agent=key[0],
                team_id=key[1],
                channel_id=key[2],
                thread_ts=key[3],
            ),
        )
        high_water = previous.high_water_ts
        if shown_to_model and _ts_float(interrupted_by_ts) > _ts_float(
            high_water
        ):
            high_water = str(interrupted_by_ts)
        frontier = SeenFrontier(
            agent=key[0],
            team_id=key[1],
            channel_id=key[2],
            thread_ts=key[3],
            high_water_ts=high_water,
            seen_count=previous.seen_count + (1 if shown_to_model else 0),
            held_boundary_ts=str(interrupted_by_ts or ""),
            attested_at=float(now if now is not None else time.time()),
        )
        self._put(key, frontier)
        return frontier

    def get(
        self, *, agent: str, team_id: str, channel_id: str, thread_ts: str
    ) -> SeenFrontier | None:
        return self._frontiers.get(
            self._key(agent, team_id, channel_id, thread_ts)
        )

    def clear_thread(
        self, *, agent: str, channel_id: str, thread_ts: str
    ) -> int:
        doomed = [
            key
            for key in self._frontiers
            if key[0] == agent and key[2] == channel_id and key[3] == thread_ts
        ]
        for key in doomed:
            self._frontiers.pop(key, None)
        return len(doomed)

    def clear_agent(self, agent: str) -> int:
        doomed = [key for key in self._frontiers if key[0] == agent]
        for key in doomed:
            self._frontiers.pop(key, None)
        return len(doomed)

    def snapshot(self, *, agent: str | None = None) -> dict[str, int]:
        items = [
            f
            for f in self._frontiers.values()
            if agent is None or f.agent == agent
        ]
        return {
            "tracked_threads": len(items),
            "held_boundaries": sum(
                1 for item in items if bool(item.held_boundary_ts)
            ),
        }

    def _put(
        self, key: tuple[str, str, str, str], value: SeenFrontier
    ) -> None:
        if key in self._frontiers:
            self._frontiers.pop(key, None)
        elif len(self._frontiers) >= self._max_entries:
            oldest_key = next(iter(self._frontiers))
            self._frontiers.pop(oldest_key, None)
        self._frontiers[key] = value


class HeldDraftStore:
    """Bounded per-agent/thread held draft store."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_HELD_DRAFT_TTL_SECONDS,
        max_per_agent: int = DEFAULT_MAX_HELD_DRAFTS_PER_AGENT,
        max_chars: int = DEFAULT_MAX_HELD_DRAFT_CHARS,
    ) -> None:
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self.max_per_agent = max(1, int(max_per_agent))
        self.max_chars = max(256, int(max_chars))
        self._drafts: dict[tuple[str, str], HeldDraft] = {}
        self._total_held: int = 0
        self._total_resumed: int = 0

    def save(
        self,
        *,
        agent: str,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        thread_key: str,
        content: str,
        baseline_ts: str = "",
        interrupted_by_ts: str = "",
        reason: str = "freshness_withdrawn",
        now: float | None = None,
    ) -> HeldDraft | None:
        text = str(content or "").strip()
        if not text:
            return None
        ts_now = float(now if now is not None else time.time())
        self.prune(now=ts_now)
        if len(text) > self.max_chars:
            text = text[: self.max_chars] + "\n…[truncated]"
        draft = HeldDraft(
            draft_id=uuid.uuid4().hex[:16],
            agent=str(agent),
            team_id=str(team_id or ""),
            channel_id=str(channel_id),
            thread_ts=str(thread_ts),
            thread_key=str(thread_key),
            content=text,
            baseline_ts=str(baseline_ts or ""),
            interrupted_by_ts=str(interrupted_by_ts or ""),
            reason=str(reason or "freshness_withdrawn"),
            created_at=ts_now,
            expires_at=ts_now + self.ttl_seconds,
        )
        key = (draft.agent, draft.thread_key)
        self._drafts.pop(key, None)
        agent_keys = [k for k in self._drafts if k[0] == draft.agent]
        while len(agent_keys) >= self.max_per_agent:
            evict_key = min(
                agent_keys, key=lambda k: self._drafts[k].created_at
            )
            self._drafts.pop(evict_key, None)
            agent_keys.remove(evict_key)
        self._drafts[key] = draft
        self._total_held += 1
        return draft

    def peek(
        self, agent: str, thread_key: str, *, now: float | None = None
    ) -> HeldDraft | None:
        ts_now = float(now if now is not None else time.time())
        draft = self._drafts.get((agent, thread_key))
        if draft is None:
            return None
        if draft.expires_at <= ts_now:
            self._drafts.pop((agent, thread_key), None)
            return None
        return draft

    def consume(
        self, agent: str, thread_key: str, *, now: float | None = None
    ) -> HeldDraft | None:
        draft = self.peek(agent, thread_key, now=now)
        if draft is None:
            return None
        self._drafts.pop((agent, thread_key), None)
        self._total_resumed += 1
        return draft

    def discard_thread(self, agent: str, thread_key: str) -> bool:
        return self._drafts.pop((agent, thread_key), None) is not None

    def discard_agent(self, agent: str) -> int:
        doomed = [k for k in self._drafts if k[0] == agent]
        for key in doomed:
            self._drafts.pop(key, None)
        return len(doomed)

    def prune(self, *, now: float | None = None) -> int:
        ts_now = float(now if now is not None else time.time())
        expired = [
            key
            for key, draft in self._drafts.items()
            if draft.expires_at <= ts_now
        ]
        for key in expired:
            self._drafts.pop(key, None)
        return len(expired)

    def snapshot(
        self, *, agent: str | None = None, now: float | None = None
    ) -> dict[str, Any]:
        self.prune(now=now)
        active = [
            draft
            for draft in self._drafts.values()
            if agent is None or draft.agent == agent
        ]
        return {
            "active_count": len(active),
            "total_held": self._total_held,
            "total_resumed": self._total_resumed,
        }
