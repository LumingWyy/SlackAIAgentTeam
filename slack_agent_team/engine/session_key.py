"""Protocol-agnostic session & worktree identity for hexagonal transports.

Decouples conversation state and Git worktree coordinates from Slack-specific
``channel:thread_ts`` strings so ``Slack``, ``A2A HTTP``, and ``MCP`` callers
all map deterministically onto isolated sessions and worktrees without fake
Slack event dictionaries.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal

TransportKind = Literal["slack", "a2a", "mcp", "internal"]

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._:-]+")


def _clean_segment(value: str, *, fallback: str, max_len: int = 96) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", str(value or "").strip()).strip("_")
    return (cleaned[:max_len] if cleaned else fallback)


@dataclass(frozen=True)
class SessionKey:
    """Canonical conversation key across Slack, A2A HTTP, and MCP transports."""

    transport: TransportKind
    namespace: str
    scope_id: str
    conversation_id: str

    @classmethod
    def for_slack(
        cls,
        *,
        team_id: str,
        channel_id: str,
        root_thread_ts: str,
    ) -> SessionKey:
        return cls(
            transport="slack",
            namespace=str(team_id or ""),
            scope_id=str(channel_id or ""),
            conversation_id=str(root_thread_ts or ""),
        )

    @classmethod
    def for_a2a(
        cls,
        *,
        caller_id: str,
        conversation_id: str,
    ) -> SessionKey:
        return cls(
            transport="a2a",
            namespace="a2a",
            scope_id=_clean_segment(caller_id, fallback="caller"),
            conversation_id=_clean_segment(conversation_id, fallback="default"),
        )

    @classmethod
    def for_mcp(
        cls,
        *,
        caller_id: str,
        conversation_id: str,
    ) -> SessionKey:
        return cls(
            transport="mcp",
            namespace="mcp",
            scope_id=_clean_segment(caller_id, fallback="mcp_client"),
            conversation_id=_clean_segment(conversation_id, fallback="default"),
        )

    @property
    def thread_key(self) -> str:
        """In-memory & SQLite session key (preserves ``channel:ts`` for Slack)."""
        if self.transport == "slack":
            return f"{self.scope_id}:{self.conversation_id}"
        return f"{self.transport}:{self.scope_id}:{self.conversation_id}"

    @property
    def worktree_coords(self) -> tuple[str, str, str]:
        """Deterministic ``(team_id, channel_id, root_thread_ts)`` tuple for ``WorktreeManager.plan``."""
        if self.transport == "slack":
            return (self.namespace, self.scope_id, self.conversation_id)
        return (
            f"transport:{self.transport}",
            self.scope_id,
            self.conversation_id,
        )
