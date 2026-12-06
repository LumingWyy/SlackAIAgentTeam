"""Author-owned Agent Reminders & Watchdog (inspired by Raft ReminderRuntime).

Agents can schedule bounded follow-up wake-ups in a Slack thread by emitting a
top-level line outside code fences/blockquotes:

    REMINDER {"delay_seconds": 300, "note": "Check CI checks on PR #42"}

Safety invariants:
- Delay is clamped/validated to ``[MIN_REMINDER_DELAY_SECONDS, MAX_REMINDER_DELAY_SECONDS]``.
- At most ``MAX_ACTIVE_REMINDERS_PER_THREAD`` armed reminders per ``(agent, thread)``.
- Envelopes are stripped from the human-facing Slack message (replaced with a
  concise ⏰ confirmation badge) and never parsed from ``[guest]`` or ``[feed]``.
- Persisted to ``StateStore`` (when available) so reminders survive restarts.
- ``!reset <@agent>`` cancels armed reminders for that thread.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

from slack_agent_team.contracts import AgentReminder

MIN_REMINDER_DELAY_SECONDS = 10
MAX_REMINDER_DELAY_SECONDS = 86_400
MAX_ACTIVE_REMINDERS_PER_THREAD = 5
MAX_REMINDER_NOTE_CHARS = 400

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_REMINDER_LINE_RE = re.compile(r"^\s*REMINDER\s+(\{.*\})\s*$")


@dataclass(frozen=True)
class ReminderEnvelope:
    delay_seconds: int
    note: str


def parse_reminder_envelopes(text: str) -> list[ReminderEnvelope]:
    """Extract valid top-level ``REMINDER {...}`` directives outside code fences/quotes."""
    if not text or "REMINDER" not in text:
        return []
    found: list[ReminderEnvelope] = []
    fence_char = ""
    fence_len = 0
    for raw_line in text.splitlines():
        fence_match = _FENCE_RE.match(raw_line)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char = ""
                fence_len = 0
            continue
        if fence_char or raw_line.lstrip().startswith(">"):
            continue
        match = _REMINDER_LINE_RE.match(raw_line)
        if not match:
            continue
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        raw_delay = payload.get("delay_seconds")
        if isinstance(raw_delay, bool) or not isinstance(
            raw_delay, (int, float)
        ):
            continue
        delay = int(raw_delay)
        if (
            delay < MIN_REMINDER_DELAY_SECONDS
            or delay > MAX_REMINDER_DELAY_SECONDS
        ):
            continue
        note = str(payload.get("note") or "").strip()
        if not note:
            continue
        if len(note) > MAX_REMINDER_NOTE_CHARS:
            note = note[:MAX_REMINDER_NOTE_CHARS]
        found.append(ReminderEnvelope(delay_seconds=delay, note=note))
    return found


def strip_reminder_envelopes(text: str) -> str:
    """Remove top-level ``REMINDER {...}`` lines from outbound Slack text."""
    if not text or "REMINDER" not in text:
        return text
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for raw_line in text.splitlines():
        fence_match = _FENCE_RE.match(raw_line)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char = ""
                fence_len = 0
            kept.append(raw_line)
            continue
        if (
            not fence_char
            and not raw_line.lstrip().startswith(">")
            and _REMINDER_LINE_RE.match(raw_line)
        ):
            continue
        kept.append(raw_line)
    return "\n".join(kept).strip()


class ReminderScheduler:
    """In-memory + SQLite-backed reminder queue with atomic due claiming."""

    def __init__(self, store: Any | None = None) -> None:
        self._store = store if store is not None and store.enabled else None
        self._reminders: dict[str, AgentReminder] = {}
        self._fired_total = 0
        self._cancelled_total = 0
        if self._store is not None and hasattr(
            self._store, "load_armed_reminders"
        ):
            for row in self._store.load_armed_reminders():
                reminder = AgentReminder(
                    reminder_id=str(row["reminder_id"]),
                    agent=str(row["agent"]),
                    team_id=str(row["team_id"]),
                    channel_id=str(row["channel_id"]),
                    thread_ts=str(row["thread_ts"]),
                    note=str(row["note"]),
                    fire_at=float(row["fire_at"]),
                    created_at=float(row["created_at"]),
                    version=int(row.get("version", 1)),
                    arm_state="armed",
                )
                self._reminders[reminder.reminder_id] = reminder

    def schedule(
        self,
        *,
        agent: str,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        delay_seconds: int,
        note: str,
        now: float | None = None,
    ) -> AgentReminder | None:
        if (
            isinstance(delay_seconds, bool)
            or int(delay_seconds) < MIN_REMINDER_DELAY_SECONDS
            or int(delay_seconds) > MAX_REMINDER_DELAY_SECONDS
        ):
            raise ValueError(
                f"delay_seconds must be within [{MIN_REMINDER_DELAY_SECONDS}, "
                f"{MAX_REMINDER_DELAY_SECONDS}]"
            )
        clean_note = str(note or "").strip()[:MAX_REMINDER_NOTE_CHARS]
        if not clean_note:
            raise ValueError("reminder note cannot be empty")
        active_in_thread = [
            r
            for r in self._reminders.values()
            if r.agent == agent
            and r.channel_id == channel_id
            and r.thread_ts == thread_ts
            and r.arm_state == "armed"
        ]
        if len(active_in_thread) >= MAX_ACTIVE_REMINDERS_PER_THREAD:
            return None
        ts_now = float(now if now is not None else time.time())
        reminder = AgentReminder(
            reminder_id=uuid.uuid4().hex[:16],
            agent=str(agent),
            team_id=str(team_id or ""),
            channel_id=str(channel_id),
            thread_ts=str(thread_ts),
            note=clean_note,
            fire_at=ts_now + int(delay_seconds),
            created_at=ts_now,
            version=1,
            arm_state="armed",
        )
        self._reminders[reminder.reminder_id] = reminder
        if self._store is not None and hasattr(self._store, "save_reminder"):
            self._store.save_reminder(reminder)
        return reminder

    def claim_due(
        self, *, agent: str | None = None, now: float | None = None
    ) -> list[AgentReminder]:
        """Atomically transition due ``armed`` reminders into ``firing``."""
        ts_now = float(now if now is not None else time.time())
        due: list[AgentReminder] = []
        for rid, item in sorted(
            self._reminders.items(), key=lambda kv: kv[1].fire_at
        ):
            if item.arm_state != "armed":
                continue
            if agent is not None and item.agent != agent:
                continue
            if item.fire_at > ts_now:
                continue
            claimed = AgentReminder(
                reminder_id=item.reminder_id,
                agent=item.agent,
                team_id=item.team_id,
                channel_id=item.channel_id,
                thread_ts=item.thread_ts,
                note=item.note,
                fire_at=item.fire_at,
                created_at=item.created_at,
                version=item.version + 1,
                arm_state="firing",
            )
            self._reminders[rid] = claimed
            due.append(claimed)
        return due

    def complete(self, reminder_id: str) -> bool:
        item = self._reminders.pop(reminder_id, None)
        if item is None:
            return False
        self._fired_total += 1
        if self._store is not None and hasattr(self._store, "delete_reminder"):
            self._store.delete_reminder(reminder_id)
        return True

    def cancel_thread(
        self, *, agent: str, channel_id: str, thread_ts: str
    ) -> int:
        doomed = [
            rid
            for rid, item in self._reminders.items()
            if item.agent == agent
            and item.channel_id == channel_id
            and item.thread_ts == thread_ts
        ]
        for rid in doomed:
            self._reminders.pop(rid, None)
            if self._store is not None and hasattr(
                self._store, "delete_reminder"
            ):
                self._store.delete_reminder(rid)
        self._cancelled_total += len(doomed)
        return len(doomed)

    def list_thread(
        self, *, agent: str, channel_id: str, thread_ts: str
    ) -> list[AgentReminder]:
        return sorted(
            (
                item
                for item in self._reminders.values()
                if item.agent == agent
                and item.channel_id == channel_id
                and item.thread_ts == thread_ts
                and item.arm_state == "armed"
            ),
            key=lambda r: r.fire_at,
        )

    def snapshot(self, *, agent: str | None = None) -> dict[str, int]:
        armed = sum(
            1
            for item in self._reminders.values()
            if item.arm_state == "armed"
            and (agent is None or item.agent == agent)
        )
        firing = sum(
            1
            for item in self._reminders.values()
            if item.arm_state == "firing"
            and (agent is None or item.agent == agent)
        )
        return {
            "armed": armed,
            "firing": firing,
            "fired_total": self._fired_total,
            "cancelled_total": self._cancelled_total,
        }
