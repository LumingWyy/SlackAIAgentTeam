"""Owner token quota accounting and node concurrency/workspace admission."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from state_store import StateStore

logger = logging.getLogger("multi_app")


@dataclass(frozen=True)
class ProviderTokenUsage:
    """One provider-reported usage result with explicit accounting quality."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_tokens: int = 0
    total_tokens: int = 0
    complete: bool = False

    def normalized(self) -> "ProviderTokenUsage":
        values = (
            self.input_tokens,
            self.output_tokens,
            self.cache_tokens,
            self.total_tokens,
        )
        if any(isinstance(value, bool) or int(value) < 0 for value in values):
            raise ValueError("provider token usage must be non-negative")
        return ProviderTokenUsage(
            input_tokens=int(self.input_tokens),
            output_tokens=int(self.output_tokens),
            cache_tokens=int(self.cache_tokens),
            total_tokens=int(self.total_tokens),
            complete=bool(self.complete),
        )


def claude_result_usage(usage: dict | None) -> ProviderTokenUsage:
    """Provider usage from a Claude ``ResultMessage.usage`` mapping."""
    usage = usage or {}
    direct_input = int(usage.get("input_tokens") or 0)
    cache_tokens = sum(
        int(usage.get(key) or 0)
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens")
    )
    output_tokens = int(usage.get("output_tokens") or 0)
    return ProviderTokenUsage(
        input_tokens=direct_input + cache_tokens,
        output_tokens=output_tokens,
        cache_tokens=cache_tokens,
        total_tokens=direct_input + cache_tokens + output_tokens,
        complete="input_tokens" in usage and "output_tokens" in usage,
    )


@dataclass
class QuotaReservation:
    reservation_id: str
    utc_day: str
    owner: str
    agent_name: str
    runtime: str
    reserved_tokens: int
    persisted: bool
    started: bool = False
    done: bool = False


class OwnerQuotaTracker:
    """Process-shared owner usage ledger with atomic daily reservations."""

    def __init__(
        self,
        daily_limits: dict[str, int],
        reservation_tokens: dict[str, int],
        *,
        store: StateStore | None = None,
        clock: Any | None = None,
    ) -> None:
        self._store = store if store is not None and store.enabled else None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._memory_usage: dict[
            tuple[str, str, str, str], dict[str, int]
        ] = {}
        self._memory_reservations: dict[str, QuotaReservation] = {}
        self.preflight_limits(daily_limits, reservation_tokens)
        self._daily_limits = dict(daily_limits)
        self._reservation_tokens = dict(reservation_tokens)
        if self._store is not None:
            recovered = self._store.recover_owner_quota_reservations()
            if recovered["settled"] or recovered["released"]:
                logger.warning(
                    "recovered stale owner quota reservations: "
                    "settled=%d released=%d",
                    recovered["settled"],
                    recovered["released"],
                )

    def preflight_limits(
        self,
        daily_limits: dict[str, int],
        reservation_tokens: dict[str, int],
    ) -> None:
        if daily_limits and self._store is None:
            raise RuntimeError(
                "finite owner quotas require an enabled SQLite StateStore; "
                "STATE_DB cannot be empty or unavailable"
            )

    def set_limits(
        self,
        daily_limits: dict[str, int],
        reservation_tokens: dict[str, int],
    ) -> None:
        self.preflight_limits(daily_limits, reservation_tokens)
        self._daily_limits = dict(daily_limits)
        self._reservation_tokens = dict(reservation_tokens)

    def _utc_day(self) -> str:
        value = self._clock()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            value = value.astimezone(timezone.utc)
            return value.date().isoformat()
        return str(value)

    @staticmethod
    def _usage_key(
        utc_day: str, owner: str, agent_name: str, runtime: str
    ) -> tuple[str, str, str, str]:
        return utc_day, owner, agent_name, runtime

    def _memory_row(
        self, utc_day: str, owner: str, agent_name: str, runtime: str
    ) -> dict[str, int]:
        key = self._usage_key(utc_day, owner, agent_name, runtime)
        return self._memory_usage.setdefault(
            key,
            {
                "total_tokens": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_tokens": 0,
                "turns": 0,
                "completed_turns": 0,
                "estimated_turns": 0,
                "errors": 0,
                "denied": 0,
            },
        )

    def _memory_add(
        self,
        *,
        utc_day: str,
        owner: str,
        agent_name: str,
        runtime: str,
        usage: ProviderTokenUsage,
        estimated: bool,
        error: bool,
        denied: int = 0,
        turn: bool = True,
    ) -> None:
        row = self._memory_row(utc_day, owner, agent_name, runtime)
        row["total_tokens"] += usage.total_tokens
        row["input_tokens"] += usage.input_tokens
        row["output_tokens"] += usage.output_tokens
        row["cache_tokens"] += usage.cache_tokens
        row["denied"] += denied
        if turn:
            row["turns"] += 1
            row["completed_turns"] += 0 if estimated else 1
            row["estimated_turns"] += 1 if estimated else 0
            row["errors"] += 1 if error else 0

    def _raw_snapshot(self, owner: str, utc_day: str) -> dict[str, Any]:
        if self._store is not None:
            return self._store.owner_usage_snapshot(owner, utc_day)
        rows = [
            (key, value)
            for key, value in self._memory_usage.items()
            if key[0] == utc_day and key[1] == owner
        ]
        fields = (
            "total_tokens",
            "input_tokens",
            "output_tokens",
            "cache_tokens",
            "turns",
            "completed_turns",
            "estimated_turns",
            "errors",
            "denied",
        )
        result = {
            field: sum(row[field] for _key, row in rows)
            for field in fields
        }
        result["active_reserved_tokens"] = sum(
            reservation.reserved_tokens
            for reservation in self._memory_reservations.values()
            if reservation.utc_day == utc_day
            and reservation.owner == owner
            and not reservation.done
        )
        result["breakdown"] = [
            {
                "agent": key[2],
                "runtime": key[3],
                **{field: row[field] for field in fields},
            }
            for key, row in sorted(rows)
        ]
        return result

    def snapshot(self, owner: str) -> dict[str, Any]:
        utc_day = self._utc_day()
        result = self._raw_snapshot(owner, utc_day)
        limit = self._daily_limits.get(owner)
        reservation = self._reservation_tokens.get(owner, 0)
        committed = (
            int(result["total_tokens"])
            + int(result["active_reserved_tokens"])
        )
        remaining = None if limit is None else max(0, limit - committed)
        exhausted = bool(
            limit is not None and committed + reservation > limit
        )
        return {
            "owner": owner,
            "utc_day": utc_day,
            **result,
            "daily_total_token_limit": limit,
            "reservation_tokens": reservation,
            "remaining_total_tokens": remaining,
            "quota_exhausted": exhausted,
            "accounting": (
                "provider reported input/output/cache; estimated turns "
                "settle at least the reservation"
            ),
        }

    def allows(self, owner: str) -> bool:
        return not self.snapshot(owner)["quota_exhausted"]

    def reserve(
        self,
        owner: str,
        *,
        agent_name: str = "",
        runtime: str = "",
    ) -> QuotaReservation | None:
        utc_day = self._utc_day()
        limit = self._daily_limits.get(owner)
        reserved = self._reservation_tokens.get(owner, 0)
        if limit is not None and self._store is None:
            raise RuntimeError(
                "finite owner quotas require an enabled SQLite StateStore; "
                "refusing process-local quota enforcement"
            )
        reservation = QuotaReservation(
            reservation_id=uuid.uuid4().hex,
            utc_day=utc_day,
            owner=owner,
            agent_name=agent_name,
            runtime=runtime,
            reserved_tokens=reserved,
            persisted=bool(self._store is not None and limit is not None),
        )
        if limit is None:
            self._memory_reservations[reservation.reservation_id] = reservation
            return reservation
        if self._store is not None:
            accepted = self._store.reserve_owner_quota(
                reservation_id=reservation.reservation_id,
                utc_day=utc_day,
                owner=owner,
                agent=agent_name,
                runtime=runtime,
                daily_limit=limit,
                reservation_tokens=reserved,
            )
            return reservation if accepted else None

        current = self._raw_snapshot(owner, utc_day)
        if (
            int(current["total_tokens"])
            + int(current["active_reserved_tokens"])
            + reserved
            > limit
        ):
            self._memory_add(
                utc_day=utc_day,
                owner=owner,
                agent_name=agent_name,
                runtime=runtime,
                usage=ProviderTokenUsage(),
                estimated=False,
                error=False,
                denied=1,
                turn=False,
            )
            return None
        self._memory_reservations[reservation.reservation_id] = reservation
        return reservation

    def mark_started(self, reservation: QuotaReservation) -> None:
        if reservation.done or reservation.started:
            return
        if reservation.persisted:
            if self._store is None or not self._store.mark_owner_quota_started(
                reservation.reservation_id
            ):
                raise RuntimeError("quota reservation disappeared before start")
        reservation.started = True

    def release(self, reservation: QuotaReservation) -> None:
        if reservation.done:
            return
        if reservation.started:
            raise RuntimeError(
                "started quota reservation must be settled, not released"
            )
        if reservation.persisted:
            if self._store is None:
                raise RuntimeError("quota persistence unavailable")
            self._store.release_owner_quota(reservation.reservation_id)
        else:
            self._memory_reservations.pop(
                reservation.reservation_id, None
            )
        reservation.done = True

    def settle(
        self,
        reservation: QuotaReservation,
        usage: ProviderTokenUsage,
        *,
        error: bool = False,
    ) -> None:
        if reservation.done:
            return
        if not reservation.started:
            raise RuntimeError("quota settlement requires a started runtime")
        normalized = usage.normalized()
        estimated = not normalized.complete
        if estimated and normalized.total_tokens < reservation.reserved_tokens:
            normalized = replace(
                normalized,
                total_tokens=reservation.reserved_tokens,
            )
        if reservation.persisted:
            if self._store is None:
                raise RuntimeError("quota persistence unavailable")
            self._store.settle_owner_quota(
                reservation.reservation_id,
                total_tokens=normalized.total_tokens,
                input_tokens=normalized.input_tokens,
                output_tokens=normalized.output_tokens,
                cache_tokens=normalized.cache_tokens,
                estimated=estimated,
                error=error,
            )
        else:
            self._memory_reservations.pop(
                reservation.reservation_id, None
            )
            self._memory_add(
                utc_day=reservation.utc_day,
                owner=reservation.owner,
                agent_name=reservation.agent_name,
                runtime=reservation.runtime,
                usage=normalized,
                estimated=estimated,
                error=error,
            )
        reservation.done = True

    def settle_error(self, reservation: QuotaReservation) -> None:
        self.settle(
            reservation,
            ProviderTokenUsage(
                total_tokens=reservation.reserved_tokens,
                complete=False,
            ),
            error=True,
        )

    def finalize(self, reservation: QuotaReservation) -> None:
        if reservation.done:
            return
        if reservation.started:
            self.settle_error(reservation)
        else:
            self.release(reservation)

    def record(
        self,
        owner: str,
        *,
        total_tokens: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_tokens: int = 0,
        agent_name: str = "",
        runtime: str = "",
        estimated: bool = False,
        error: bool = False,
    ) -> None:
        usage = ProviderTokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_tokens=cache_tokens,
            total_tokens=total_tokens,
            complete=not estimated,
        ).normalized()
        utc_day = self._utc_day()
        if self._store is not None:
            self._store.record_owner_usage(
                utc_day=utc_day,
                owner=owner,
                agent=agent_name,
                runtime=runtime,
                total_tokens=usage.total_tokens,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_tokens=usage.cache_tokens,
                estimated=estimated,
                error=error,
            )
        else:
            self._memory_add(
                utc_day=utc_day,
                owner=owner,
                agent_name=agent_name,
                runtime=runtime,
                usage=usage,
                estimated=estimated,
                error=error,
            )


@dataclass(eq=False)
class RuntimeAdmission:
    """One reserved runtime job, either runnable now or truly waiting."""

    token: int
    agent_name: str
    workspace: str
    state: str
    ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    released: bool = False


class NodeRuntimeLimiter:
    """Schedule engine work under exact node queue and workspace limits."""

    def __init__(
        self, max_concurrency: int = 2, max_queue: int = 10
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        if max_queue < 0:
            raise ValueError("max_queue must be >= 0")
        self.max_concurrency = max_concurrency
        self.max_queue = max_queue
        self._next_token = 1
        self._admissions: dict[int, RuntimeAdmission] = {}
        self._waiting: list[RuntimeAdmission] = []
        self._active_workspaces: set[str] = set()
        self._running_total = 0

    def _can_run(self, workspace: str) -> bool:
        return (
            self._running_total < self.max_concurrency
            and workspace not in self._active_workspaces
        )

    def _mark_running(self, admission: RuntimeAdmission) -> None:
        admission.state = "running"
        self._running_total += 1
        self._active_workspaces.add(admission.workspace)
        admission.ready.set()

    def _promote_waiters(self) -> None:
        while self._running_total < self.max_concurrency:
            candidate_index = next(
                (
                    index
                    for index, admission in enumerate(self._waiting)
                    if admission.workspace not in self._active_workspaces
                ),
                None,
            )
            if candidate_index is None:
                return
            admission = self._waiting.pop(candidate_index)
            self._mark_running(admission)

    def try_admit(
        self, agent_name: str, workspace: str
    ) -> RuntimeAdmission | None:
        workspace_key = os.path.realpath(workspace)
        token = self._next_token
        self._next_token += 1
        admission = RuntimeAdmission(
            token=token,
            agent_name=agent_name,
            workspace=workspace_key,
            state="queued",
        )
        if self._can_run(workspace_key):
            self._admissions[token] = admission
            self._mark_running(admission)
            return admission
        if len(self._waiting) >= self.max_queue:
            return None
        self._admissions[token] = admission
        self._waiting.append(admission)
        return admission

    def release_admission(self, admission: RuntimeAdmission) -> None:
        current = self._admissions.get(admission.token)
        if current is not admission or admission.released:
            return
        if admission.state == "queued":
            try:
                self._waiting.remove(admission)
            except ValueError:
                pass
        elif admission.state == "running":
            self._running_total = max(0, self._running_total - 1)
            self._active_workspaces.discard(admission.workspace)
        admission.state = "released"
        admission.released = True
        self._admissions.pop(admission.token, None)
        admission.ready.set()
        self._promote_waiters()

    @asynccontextmanager
    async def slot(
        self,
        agent_name: str,
        workspace: str,
        *,
        admission: RuntimeAdmission | None = None,
    ):
        workspace_key = os.path.realpath(workspace)
        reservation = admission or self.try_admit(agent_name, workspace_key)
        if reservation is None:
            raise RuntimeError(
                "node runtime queue is full; no waiting position available"
            )
        if (
            self._admissions.get(reservation.token) is not reservation
            or reservation.agent_name != agent_name
            or reservation.workspace != workspace_key
        ):
            raise RuntimeError("invalid or mismatched runtime admission")
        try:
            await reservation.ready.wait()
            if reservation.released:
                raise RuntimeError("runtime admission released before execution")
            yield reservation
        finally:
            self.release_admission(reservation)

    async def sleep_released(
        self, admission: RuntimeAdmission, seconds: float
    ) -> None:
        if (
            admission.released
            or admission.state != "running"
            or self._admissions.get(admission.token) is not admission
        ):
            await asyncio.sleep(seconds)
            return
        self._running_total = max(0, self._running_total - 1)
        self._active_workspaces.discard(admission.workspace)
        admission.state = "paused"
        admission.ready.clear()
        self._promote_waiters()
        await asyncio.sleep(seconds)
        if admission.released:
            raise RuntimeError("runtime admission released while paused")
        if self._can_run(admission.workspace):
            self._mark_running(admission)
        else:
            admission.state = "queued"
            self._waiting.insert(0, admission)
        await admission.ready.wait()
        if admission.released:
            raise RuntimeError("runtime admission released while paused")

    def snapshot(self, agent_name: str) -> dict[str, int]:
        queued = sum(
            admission.agent_name == agent_name
            and admission.state == "queued"
            for admission in self._admissions.values()
        )
        running = sum(
            admission.agent_name == agent_name
            and admission.state == "running"
            for admission in self._admissions.values()
        )
        paused = sum(
            admission.agent_name == agent_name
            and admission.state == "paused"
            for admission in self._admissions.values()
        )
        return {
            "queued": queued,
            "running": running,
            "paused": paused,
            "node_max_concurrency": self.max_concurrency,
            "node_max_queue": self.max_queue,
            "node_admitted": len(self._admissions),
            "node_capacity": self.max_concurrency + self.max_queue,
            "node_running": self._running_total,
        }
