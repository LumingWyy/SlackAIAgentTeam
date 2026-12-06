"""Hexagonal & modular package architecture for SlackAIAgentTeam.

Subpackages:
- ``contracts``: Shared domain types, lifecycle policies, frontier & draft contracts.
- ``config``: Agent/global/roster configuration models, YAML loader, OpenTeamFormat v1alpha1.
- ``runtime``: Pluggable runtime drivers, adaptive difficulty & Magpie cache-hysteresis router, quotas, prompts.
- ``engine``: Transport-independent ``SessionKey`` & ``AgentRunner`` execution core.
- ``gateway``: Protocol-neutral ``TaskGateway``, ``GatewayAuthenticator``, ``TaskEnvelope`` & SSE/Webhook fan-out.
- ``transports``: Inbound/outbound protocol adapters (Slack ``trusted_caller_bots`` + ``HANDOFF_RESULT``, Google A2A HTTP, MCP JSON-RPC 2.0).
- ``memory``: Persistent per-agent workspace ``MEMORY.md`` & Constructed Wake Context recycling.
- ``coordination``: ``SeenFrontier`` attestation, ``HeldDraftStore``, ``ReminderScheduler``, lifecycle reducer.
- ``oar``: OAR session kernel, append-only frame reducer, failure-class advisor & capability probes.
- ``admin_api``: Local HTTP control plane + A2A / MCP task gateway endpoints.
"""

from __future__ import annotations

__version__ = "2.1.0"
