"""Scoped authentication & authorization for external and internal callers.

Supports:
- Existing ``ControlAuthenticator`` owner & admin Bearers (plus ``legacy-localhost``).
- Scoped external caller Bearers via ``SLACK_AGENT_CALLER_TOKEN_<CALLER_ID>``
  paired with optional ``external_callers`` policies in ``agents.yaml``
  (restricting ``allowed_agents`` without granting control-plane reload/stop rights).
- Local ``stdio`` MCP principal with explicit ``allowed_agents`` scoping.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from control_auth import ControlAuthenticator

CallerKind = Literal[
    "admin",
    "owner",
    "legacy_local",
    "external_token",
    "external_slack_bot",
    "mcp_local",
]

CALLER_TOKEN_ENV_PREFIX = "SLACK_AGENT_CALLER_TOKEN_"
MIN_CALLER_TOKEN_LEN = 24
_CALLER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@dataclass(frozen=True)
class ExternalCallerPolicy:
    """Declarative ACL for one named external API / MCP caller."""

    caller_id: str
    allowed_agents: frozenset[str] = frozenset()
    description: str = ""

    def allows_agent(self, agent_name: str) -> bool:
        return not self.allowed_agents or agent_name in self.allowed_agents


@dataclass(frozen=True)
class CallerPrincipal:
    """Verified identity invoking ``TaskGateway``."""

    caller_id: str
    kind: CallerKind
    allowed_agents: frozenset[str] = frozenset()
    owner_user_id: str = ""
    is_admin: bool = False
    external_untrusted: bool = True

    def can_invoke(self, agent_name: str, *, agent_owner: str = "") -> bool:
        if self.is_admin or self.kind == "legacy_local":
            return True
        if self.kind == "owner":
            return bool(self.owner_user_id and self.owner_user_id == agent_owner)
        if not self.allowed_agents:
            return True
        return agent_name in self.allowed_agents

    def can_inspect_task(
        self,
        *,
        record_caller_id: str,
        agent_owner: str = "",
    ) -> bool:
        if self.is_admin or self.kind == "legacy_local":
            return True
        if self.kind == "owner" and self.owner_user_id and self.owner_user_id == agent_owner:
            return True
        return self.caller_id == record_caller_id


def scrub_caller_token_envs(environ: MutableMapping[str, str]) -> list[str]:
    """Remove ``SLACK_AGENT_CALLER_TOKEN_*`` secrets from child environments."""
    removed: list[str] = []
    for key in sorted(list(environ.keys())):
        if key.startswith(CALLER_TOKEN_ENV_PREFIX):
            environ.pop(key, None)
            removed.append(key)
    return removed


def resolve_caller_env_path(
    config_path: str = "agents.yaml",
    env_path: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the `.env` file paired with ``config_path`` or ``AGENT_ENV_FILE``."""
    if env_path is not None and str(env_path).strip():
        return Path(env_path).expanduser()
    src = os.environ if environ is None else environ
    override = str(src.get("AGENT_ENV_FILE") or "").strip()
    if override:
        return Path(override).expanduser()
    cfg_parent = Path(config_path).expanduser().resolve().parent
    return cfg_parent / ".env"


def read_caller_env_entries(
    env_path: str | os.PathLike[str] | None,
) -> dict[str, str]:
    """Read ``SLACK_AGENT_CALLER_TOKEN_*`` raw entries from a ``.env`` file."""
    if env_path is None or not str(env_path).strip():
        return {}
    p = Path(env_path).expanduser()
    if not p.is_file():
        return {}
    entries: dict[str, str] = {}
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if not key.startswith(CALLER_TOKEN_ENV_PREFIX):
            continue
        val = value.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        entries[key] = val
    return entries


def _extract_caller_tokens(source: Mapping[str, str | None]) -> dict[str, str]:
    """Validate and normalize ``SLACK_AGENT_CALLER_TOKEN_<ID>`` entries."""
    tokens: dict[str, str] = {}
    seen_secrets: set[str] = set()
    for env_key, raw_secret in sorted(source.items()):
        if not env_key.startswith(CALLER_TOKEN_ENV_PREFIX):
            continue
        caller_key = env_key[len(CALLER_TOKEN_ENV_PREFIX) :].strip().lower()
        if not caller_key or not _CALLER_ID_RE.fullmatch(caller_key):
            raise RuntimeError(
                f"invalid external caller env name: {env_key}"
            )
        secret = (raw_secret or "").strip()
        if not secret:
            continue
        if len(secret) < MIN_CALLER_TOKEN_LEN or any(
            ord(ch) <= 32 or ord(ch) == 127 for ch in secret
        ):
            raise RuntimeError(
                f"{env_key} must be at least {MIN_CALLER_TOKEN_LEN} "
                "non-whitespace printable characters"
            )
        if secret in seen_secrets:
            raise RuntimeError(
                f"duplicate external caller token in {env_key}"
            )
        seen_secrets.add(secret)
        tokens[caller_key] = secret
    return tokens


class GatewayAuthenticator:
    """Constant-time authenticator unifying ControlAuthenticator + External Callers."""

    def __init__(
        self,
        control_auth: ControlAuthenticator,
        *,
        caller_tokens: Mapping[str, str] | None = None,
        caller_policies: Mapping[str, ExternalCallerPolicy] | None = None,
        base_caller_tokens: Mapping[str, str] | None = None,
    ) -> None:
        self._control_auth = control_auth
        self._caller_tokens = dict(caller_tokens or {})
        self._base_caller_tokens = (
            dict(base_caller_tokens)
            if base_caller_tokens is not None
            else dict(self._caller_tokens)
        )
        self._caller_policies = {
            k.lower(): v for k, v in (caller_policies or {}).items()
        }

    @classmethod
    def from_environment(
        cls,
        control_auth: ControlAuthenticator,
        *,
        caller_policies: Mapping[str, ExternalCallerPolicy] | None = None,
        environ: Mapping[str, str] | None = None,
        env_path: str | os.PathLike[str] | None = None,
    ) -> GatewayAuthenticator:
        source = os.environ if environ is None else environ
        tokens = _extract_caller_tokens(source)
        file_entries = read_caller_env_entries(env_path)
        file_caller_ids = {
            k[len(CALLER_TOKEN_ENV_PREFIX) :].strip().lower()
            for k in file_entries
            if k.startswith(CALLER_TOKEN_ENV_PREFIX)
        }
        base_tokens = {
            cid: secret
            for cid, secret in tokens.items()
            if cid not in file_caller_ids
        }
        normalized_policies = {
            k.lower(): v for k, v in (caller_policies or {}).items()
        }
        return cls(
            control_auth,
            caller_tokens=tokens,
            caller_policies=normalized_policies,
            base_caller_tokens=base_tokens,
        )

    def update_policies(
        self, caller_policies: Mapping[str, ExternalCallerPolicy] | None
    ) -> None:
        """Hot-update external caller ACL policies on live config reload."""
        self._caller_policies = {
            k.lower(): v for k, v in (caller_policies or {}).items()
        }

    def preflight_env_reload(
        self,
        env_path: str | os.PathLike[str] | None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Validate candidate caller tokens from ``.env`` without mutating state."""
        merged_raw: dict[str, str] = {
            f"{CALLER_TOKEN_ENV_PREFIX}{cid.upper()}": secret
            for cid, secret in self._base_caller_tokens.items()
        }
        file_entries = read_caller_env_entries(env_path)
        for env_key, raw_val in file_entries.items():
            merged_raw[env_key] = raw_val
        live_source = os.environ if environ is None else environ
        for env_key, raw_val in live_source.items():
            if env_key.startswith(CALLER_TOKEN_ENV_PREFIX):
                merged_raw[env_key] = raw_val
        return _extract_caller_tokens(merged_raw)

    def reload_from_env_file(
        self,
        env_path: str | os.PathLike[str] | None,
        *,
        caller_policies: Mapping[str, ExternalCallerPolicy] | None = None,
        environ: MutableMapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Atomically reload ``SLACK_AGENT_CALLER_TOKEN_*`` from ``.env`` & scrub env."""
        candidate_tokens = self.preflight_env_reload(
            env_path, environ=environ
        )
        old_tokens = self._caller_tokens
        added = sorted(set(candidate_tokens) - set(old_tokens))
        removed = sorted(set(old_tokens) - set(candidate_tokens))
        updated = sorted(
            cid
            for cid in (set(candidate_tokens) & set(old_tokens))
            if not hmac.compare_digest(candidate_tokens[cid], old_tokens[cid])
        )
        self._caller_tokens = candidate_tokens
        if caller_policies is not None:
            self.update_policies(caller_policies)
        target_env = os.environ if environ is None else environ
        scrub_caller_token_envs(target_env)
        return {
            "reloaded": True,
            "active_callers": sorted(candidate_tokens.keys()),
            "added": added,
            "updated": updated,
            "removed": removed,
        }

    def authenticate(self, authorization_header: str | None) -> CallerPrincipal | None:
        header = (authorization_header or "").strip()
        bearer_token = ""
        if header.lower().startswith("bearer "):
            bearer_token = header[7:].strip()

        # 1. Check scoped external caller tokens first (constant-time scan over all)
        matched_caller: str | None = None
        if bearer_token:
            token_bytes = bearer_token.encode("utf-8")
            for caller_id, expected in self._caller_tokens.items():
                if hmac.compare_digest(token_bytes, expected.encode("utf-8")):
                    matched_caller = caller_id
        if matched_caller is not None:
            policy = self._caller_policies.get(matched_caller)
            return CallerPrincipal(
                caller_id=matched_caller,
                kind="external_token",
                allowed_agents=(
                    policy.allowed_agents if policy is not None else frozenset()
                ),
                external_untrusted=True,
            )

        # 2. Fall back to ControlAuthenticator (admin / owner / legacy-localhost)
        ctrl = self._control_auth.authenticate(authorization_header)
        if ctrl is None:
            return None
        if ctrl.legacy:
            return CallerPrincipal(
                caller_id="local-operator",
                kind="legacy_local",
                is_admin=True,
                external_untrusted=False,
            )
        if ctrl.is_admin:
            return CallerPrincipal(
                caller_id=ctrl.user_id or "admin",
                kind="admin",
                owner_user_id=ctrl.user_id,
                is_admin=True,
                external_untrusted=False,
            )
        return CallerPrincipal(
            caller_id=ctrl.user_id,
            kind="owner",
            owner_user_id=ctrl.user_id,
            is_admin=False,
            external_untrusted=False,
        )
