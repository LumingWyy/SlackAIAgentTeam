"""Pluggable Runtime Driver specifications & registry (inspired by Raft daemon).

Normalizes capabilities, effort levels, model resolution, and continuation
identities across ``claude``, ``codex``, and ``openai`` runtimes while allowing
custom drivers to be registered cleanly.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from openai import AsyncOpenAI

from slack_agent_team.contracts import RuntimeLifecyclePolicy

CLAUDE_EFFORTS: set[str] = {"low", "medium", "high", "xhigh", "max"}
CODEX_EFFORTS: set[str] = {"minimal", "low", "medium", "high", "xhigh"}
OPENAI_EFFORTS: set[str] = {"none", "low", "medium", "high", "xhigh", "max"}
ALL_EFFORTS: set[str] = CLAUDE_EFFORTS | CODEX_EFFORTS | OPENAI_EFFORTS

DEFAULT_OPENAI_MODEL = "gpt-5.6-sol"
LOCAL_OPENAI_API_KEY_PLACEHOLDER = "sk-local"

CLAUDE_POLICY = RuntimeLifecyclePolicy(
    name="claude",
    mode="persistent_session",
    supports_local_tools=True,
    supports_outbox=True,
    supports_constructed_wake_context=True,
    valid_efforts=frozenset(CLAUDE_EFFORTS),
    default_model="",
)

CODEX_POLICY = RuntimeLifecyclePolicy(
    name="codex",
    mode="persistent_session",
    supports_local_tools=True,
    supports_outbox=True,
    supports_constructed_wake_context=True,
    valid_efforts=frozenset(CODEX_EFFORTS),
    default_model="",
)

OPENAI_POLICY = RuntimeLifecyclePolicy(
    name="openai",
    mode="per_turn",
    supports_local_tools=False,
    supports_outbox=False,
    supports_constructed_wake_context=True,
    valid_efforts=frozenset(OPENAI_EFFORTS),
    default_model=DEFAULT_OPENAI_MODEL,
)


class RuntimeDriverRegistry:
    """Registry of declarative runtime driver policies."""

    def __init__(self) -> None:
        self._policies: dict[str, RuntimeLifecyclePolicy] = {}
        for builtin in (CLAUDE_POLICY, CODEX_POLICY, OPENAI_POLICY):
            self.register(builtin)

    def register(self, policy: RuntimeLifecyclePolicy) -> None:
        key = str(policy.name or "").strip().lower()
        if not key:
            raise ValueError("runtime driver name is required")
        self._policies[key] = policy

    def get(self, runtime: str) -> RuntimeLifecyclePolicy:
        key = str(runtime or "").strip().lower()
        policy = self._policies.get(key)
        if policy is None:
            raise ValueError(
                f"unknown runtime {runtime!r}; registered: "
                f"{sorted(self._policies)}"
            )
        return policy

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._policies))

    def reconcile_effort(self, runtime: str, effort: str) -> str | None:
        policy = self.get(runtime)
        candidate = str(effort or "").strip().lower()
        return candidate if candidate in policy.valid_efforts else None

    def effective_model(self, config: Any) -> str:
        runtime = str(config.runtime)
        if runtime == "codex":
            return str(config.codex_model or "")
        if runtime == "openai":
            return str(config.openai_model or DEFAULT_OPENAI_MODEL)
        return str(config.claude_model or "")


DEFAULT_DRIVER_REGISTRY = RuntimeDriverRegistry()


def normalize_openai_base_url(value: str, *, agent_name: str = "") -> str:
    """Normalize an OpenAI-compatible base URL (CLI Proxy / official / other)."""
    url = (value or "").strip().rstrip("/")
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        where = f"agent {agent_name}: " if agent_name else ""
        raise RuntimeError(
            f"{where}openai_base_url must be an http(s) URL (got: {value!r})"
        )
    return url


def build_openai_client(
    *,
    api_key: str,
    base_url: str = "",
) -> AsyncOpenAI | None:
    """Build an AsyncOpenAI client for official API or local CLI Proxy."""
    key = (api_key or "").strip()
    base = normalize_openai_base_url(base_url)
    if not key and not base:
        return None
    if not key:
        key = LOCAL_OPENAI_API_KEY_PLACEHOLDER
    kwargs: dict[str, Any] = {"api_key": key}
    if base:
        kwargs["base_url"] = base
    return AsyncOpenAI(**kwargs)


def continuation_identity(config: Any) -> str:
    """Non-secret continuation identity for the configured runtime."""
    runtime = str(config.runtime)
    if runtime == "codex":
        sandbox = str(config.codex_sandbox or "workspace-write")
        return f"codex-v1:{sandbox}"
    if runtime == "openai":
        endpoint = (
            normalize_openai_base_url(str(config.openai_base_url or ""))
            or "https://api.openai.com/v1"
        )
        key = str(config.openai_api_key or "")
        if not key and config.openai_base_url:
            key = LOCAL_OPENAI_API_KEY_PLACEHOLDER
        credential_hash = hashlib.sha256(
            b"SAT-OPENAI-CREDENTIAL-v1\0" + key.encode("utf-8")
        ).hexdigest()
        material = "\0".join(
            (
                "SAT-OPENAI-CONTINUATION-v1",
                endpoint,
                str(config.openai_api_key_env or ""),
                credential_hash,
            )
        )
        return "openai-v1:" + hashlib.sha256(
            material.encode("utf-8")
        ).hexdigest()
    return "claude-v1"
