"""Hexagonal protocol-agnostic task gateway package."""

from slack_agent_team.gateway.auth import (
    CALLER_TOKEN_ENV_PREFIX,
    CallerKind,
    CallerPrincipal,
    ExternalCallerPolicy,
    GatewayAuthenticator,
    read_caller_env_entries,
    resolve_caller_env_path,
    scrub_caller_token_envs,
)
from slack_agent_team.gateway.envelope import (
    InputContractViolation,
    TaskAuthorizationError,
    TaskEnvelope,
    TaskEvent,
    TaskLifecycleState,
    TaskNotFoundError,
    TaskRecord,
)
from slack_agent_team.gateway.router import (
    TaskGateway,
    build_agent_skill_descriptor,
)

__all__ = [
    "CALLER_TOKEN_ENV_PREFIX",
    "CallerKind",
    "CallerPrincipal",
    "ExternalCallerPolicy",
    "GatewayAuthenticator",
    "InputContractViolation",
    "TaskAuthorizationError",
    "TaskEnvelope",
    "TaskEvent",
    "TaskGateway",
    "TaskLifecycleState",
    "TaskNotFoundError",
    "TaskRecord",
    "build_agent_skill_descriptor",
    "scrub_caller_token_envs",
]
