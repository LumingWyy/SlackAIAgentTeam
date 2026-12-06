"""Modular package architecture for SlackAIAgentTeam (inspired by raft.build).

Subpackages:
- ``contracts``: Shared domain types, lifecycle policies, frontier & draft contracts.
- ``config``: Agent/global/roster configuration models, YAML loader, OpenTeamFormat v1alpha1.
- ``runtime``: Pluggable runtime drivers, owner token quotas, node concurrency admission, prompts.
- ``memory``: Persistent per-agent workspace ``MEMORY.md`` & Constructed Wake Context recycling.
- ``coordination``: ``SeenFrontier`` attestation, ``HeldDraftStore``, ``ReminderScheduler``, lifecycle reducer.
- ``admin_api``: Local HTTP control plane (``/healthz``, ``/state``, ``/reload``, agent controls).
"""

from __future__ import annotations

__version__ = "2.0.0"
