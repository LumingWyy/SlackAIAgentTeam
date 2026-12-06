"""Hexagonal transport adapters: Slack, Google A2A HTTP, and MCP."""

from slack_agent_team.transports.a2a_http import register_a2a_routes
from slack_agent_team.transports.mcp_server import (
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS_SCHEMA,
    McpServerDispatcher,
    register_mcp_http_routes,
    run_stdio_mcp_bridge,
)
from slack_agent_team.transports.slack_adapter import (
    ExternalBotRoundTracker,
    check_slack_input_contract,
    evaluate_external_bot_call,
    format_preflight_rejection_reply,
    maybe_attach_slack_handoff_receipt,
    wrap_external_bot_instruction,
)

__all__ = [
    "ExternalBotRoundTracker",
    "MCP_PROTOCOL_VERSION",
    "MCP_TOOLS_SCHEMA",
    "McpServerDispatcher",
    "check_slack_input_contract",
    "evaluate_external_bot_call",
    "format_preflight_rejection_reply",
    "maybe_attach_slack_handoff_receipt",
    "register_a2a_routes",
    "register_mcp_http_routes",
    "run_stdio_mcp_bridge",
    "wrap_external_bot_instruction",
]
