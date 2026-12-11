"""Credential-free and runtime configuration loader for SlackAIAgentTeam."""

from __future__ import annotations

import copy
import logging
import os
import re
from collections.abc import MutableMapping
from typing import Any

import yaml

from control_auth import require_slack_human_id
from multi_core import (
    CallerBotPolicy,
    ProjectPolicy,
    canonical_github_repo,
    default_slack_token_env_names,
    effective_card,
    parse_skills,
)
from slack_agent_team.config.models import (
    AgentConfig,
    CredentialFreeConfig,
    DailyDigestConfig,
    GlobalConfig,
    LogicalAgentConfig,
    TeamSyncConfig,
)
from slack_agent_team.gateway.auth import ExternalCallerPolicy
from slack_agent_team.runtime.adaptive_router import (
    merge_auto_routing_tiers,
    normalize_auto_routing_tiers,
    normalize_cache_affinity_policy,
)
from slack_agent_team.runtime.drivers import (
    ALL_EFFORTS,
    DEFAULT_OPENAI_MODEL,
    LOCAL_OPENAI_API_KEY_PLACEHOLDER,
    normalize_openai_base_url,
)
from worktree_manager import (
    WorktreeError,
    discover_repo_spec,
    normalize_worktree_root,
    validate_base_ref_text,
    validate_max_per_repo,
)

logger = logging.getLogger("multi_app")

_ROSTER_TOP_LEVEL_KEYS = {
    "version",
    "access",
    "admins",
    "projects",
    "quotas",
    "team",
    "agents",
}
_ROSTER_AGENT_KEYS = {
    "name",
    "slack_user_id",
    "slack_bot_id",
    "owner",
    "node_id",
    "card",
    "persona",
    "team_role",
    "proxy",
}
_ROSTER_IDENTITY_ALIASES = {
    "owner": ("owner", "owner_user_id", "owner_slack_user_id"),
    "slack_user_id": ("slack_user_id", "user_id"),
    "slack_bot_id": ("slack_bot_id", "bot_id"),
    "node_id": ("node_id",),
    "card": ("card",),
}


def _read_yaml_mapping(path: str, *, label: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except OSError as exc:
        raise RuntimeError(f"cannot read {label} {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"{label} root must be a mapping")
    return raw


def _resolve_roster_path(
    config_path: str,
    local_raw: dict[str, Any],
    explicit_path: str | None,
) -> str:
    configured: Any = explicit_path
    if configured is None:
        configured = local_raw.get("roster")
    if configured is None:
        configured = os.environ.get("ROSTER_CONFIG")
    if isinstance(configured, dict):
        configured = configured.get("path")
    value = str(configured or "").strip()
    if not value:
        return ""
    value = os.path.expanduser(value)
    if not os.path.isabs(value):
        value = os.path.join(
            os.path.dirname(os.path.abspath(config_path)), value
        )
    return os.path.realpath(os.path.abspath(value))


def _roster_scalar(
    entry: dict[str, Any], aliases: tuple[str, ...], *, agent_name: str
) -> str:
    values = {
        str(entry.get(key) or "").strip()
        for key in aliases
        if str(entry.get(key) or "").strip()
    }
    if len(values) > 1:
        raise RuntimeError(
            f"agent {agent_name}: {aliases[0]} aliases conflict"
        )
    return next(iter(values), "")


def _validate_roster(raw: dict[str, Any]) -> list[dict[str, Any]]:
    unknown_top = sorted(set(raw) - _ROSTER_TOP_LEVEL_KEYS)
    if unknown_top:
        raise RuntimeError(
            "roster contains unsupported top-level fields: "
            + ", ".join(unknown_top)
        )
    version = raw.get("version", 1)
    if version != 1:
        raise RuntimeError("roster.version must be 1")
    agents_raw = raw.get("agents") or []
    if not isinstance(agents_raw, list) or not agents_raw:
        raise RuntimeError("roster agents list is empty")

    normalized: list[dict[str, Any]] = []
    names: set[str] = set()
    user_ids: set[str] = set()
    bot_ids: set[str] = set()
    for raw_entry in agents_raw:
        if not isinstance(raw_entry, dict):
            raise RuntimeError("each roster agent must be a mapping")
        unknown = sorted(set(raw_entry) - _ROSTER_AGENT_KEYS)
        if unknown:
            raise RuntimeError(
                "roster agent contains forbidden secret/runtime fields: "
                + ", ".join(unknown)
            )
        name = str(raw_entry.get("name") or "").strip()
        if not name:
            raise RuntimeError("roster agent name is required")
        user_id = str(raw_entry.get("slack_user_id") or "").strip()
        bot_id = str(raw_entry.get("slack_bot_id") or "").strip()
        owner = str(raw_entry.get("owner") or "").strip()
        node_id = str(raw_entry.get("node_id") or "").strip()
        if not user_id or not bot_id or not owner or not node_id:
            raise RuntimeError(
                f"roster agent {name} requires slack_user_id, slack_bot_id, "
                "owner, and node_id"
            )
        if not re.fullmatch(r"U[A-Z0-9]+", user_id):
            raise RuntimeError(
                f"roster agent {name}: invalid slack_user_id {user_id}"
            )
        if not re.fullmatch(r"B[A-Z0-9]+", bot_id):
            raise RuntimeError(
                f"roster agent {name}: invalid slack_bot_id {bot_id}"
            )
        require_slack_human_id(owner, field_name=f"roster agent {name} owner")
        for value, seen, field_name in (
            (name, names, "agent name"),
            (user_id, user_ids, "slack_user_id"),
            (bot_id, bot_ids, "slack_bot_id"),
        ):
            if value in seen:
                raise RuntimeError(f"duplicate roster {field_name}: {value}")
            seen.add(value)
        team_role = str(raw_entry.get("team_role") or "").strip().lower()
        if team_role not in {"", "leader", "member"}:
            raise RuntimeError(
                f"roster agent {name}: team_role must be leader or member"
            )
        proxy_raw = raw_entry.get("proxy", False)
        if not isinstance(proxy_raw, bool):
            raise RuntimeError(f"roster agent {name}: proxy must be a boolean")
        normalized.append(
            {
                "name": name,
                "slack_user_id": user_id,
                "slack_bot_id": bot_id,
                "owner": owner,
                "node_id": node_id,
                "card": str(raw_entry.get("card") or "").strip(),
                "persona": str(raw_entry.get("persona") or "").strip(),
                "team_role": team_role,
                "proxy": proxy_raw,
            }
        )
    owner_nodes: dict[str, set[str]] = {}
    for entry in normalized:
        owner_nodes.setdefault(entry["owner"], set()).add(entry["node_id"])
    split_owners = {
        owner: nodes
        for owner, nodes in owner_nodes.items()
        if len(nodes) > 1
    }
    if split_owners:
        details = "; ".join(
            f"owner {owner} has multiple node_id values: "
            + ", ".join(sorted(nodes))
            for owner, nodes in sorted(split_owners.items())
        )
        raise RuntimeError(details)
    return normalized


def _merge_separate_roster(
    local_raw: dict[str, Any],
    roster_raw: dict[str, Any],
) -> dict[str, Any]:
    roster_agents = _validate_roster(roster_raw)
    local_agents = local_raw.get("agents") or []
    if not isinstance(local_agents, list) or not local_agents:
        raise RuntimeError("agents.yaml agents list is empty")
    roster_by_name = {entry["name"]: entry for entry in roster_agents}
    local_by_name: dict[str, dict[str, Any]] = {}
    for entry in local_agents:
        if not isinstance(entry, dict):
            raise RuntimeError("each local agent entry must be a mapping")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise RuntimeError("local agent name is required")
        if name in local_by_name:
            raise RuntimeError(f"duplicate local agent name: {name}")
        roster_entry = roster_by_name.get(name)
        if roster_entry is None:
            raise RuntimeError(f"local agent {name} is not present in roster")
        for canonical, aliases in _ROSTER_IDENTITY_ALIASES.items():
            local_value = _roster_scalar(entry, aliases, agent_name=name)
            if local_value and local_value != roster_entry[canonical]:
                raise RuntimeError(
                    f"agent {name}: local {canonical} conflicts with roster"
                )
        local_by_name[name] = entry

    merged = copy.deepcopy(local_raw)
    merged.pop("roster", None)
    for shared_key in ("access", "admins", "projects", "quotas", "team"):
        if shared_key not in roster_raw:
            continue
        if (
            shared_key in local_raw
            and local_raw[shared_key] != roster_raw[shared_key]
        ):
            raise RuntimeError(
                f"local {shared_key} conflicts with shared roster"
            )
        merged[shared_key] = copy.deepcopy(roster_raw[shared_key])

    merged_agents: list[dict[str, Any]] = []
    for roster_entry in roster_agents:
        local_entry = local_by_name.get(roster_entry["name"])
        if local_entry is None:
            entry = copy.deepcopy(roster_entry)
            entry["local"] = False
        else:
            entry = {
                **copy.deepcopy(roster_entry),
                **copy.deepcopy(local_entry),
            }
            entry["owner"] = roster_entry["owner"]
            entry["slack_user_id"] = roster_entry["slack_user_id"]
            entry["slack_bot_id"] = roster_entry["slack_bot_id"]
            entry["node_id"] = roster_entry["node_id"]
            entry["card"] = roster_entry["card"]
            if roster_entry.get("team_role"):
                entry["team_role"] = roster_entry["team_role"]
            if roster_entry.get("proxy"):
                entry["proxy"] = True
            entry["local"] = True
        merged_agents.append(entry)
    merged["agents"] = merged_agents
    return merged


def _string_set(value: Any, *, field_name: str) -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        raise RuntimeError(f"{field_name} must be a list")
    return frozenset(str(item).strip() for item in value if str(item).strip())


def _parse_projects(
    raw_projects: Any,
) -> tuple[dict[str, ProjectPolicy], dict[str, ProjectPolicy]]:
    if raw_projects is None:
        return {}, {}
    if isinstance(raw_projects, dict):
        entries = []
        for project_id, body in raw_projects.items():
            if not isinstance(body, dict):
                raise RuntimeError(f"project {project_id} must be a mapping")
            entries.append({"id": str(project_id), **body})
    elif isinstance(raw_projects, list):
        entries = raw_projects
    else:
        raise RuntimeError("projects must be a list or mapping")

    by_id: dict[str, ProjectPolicy] = {}
    by_channel: dict[str, ProjectPolicy] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError("each project must be a mapping")
        project_id = str(entry.get("id") or entry.get("name") or "").strip()
        if not project_id:
            raise RuntimeError("project id is required")
        if project_id in by_id:
            raise RuntimeError(f"duplicate project id: {project_id}")
        channels = _string_set(
            entry.get("channels", entry.get("channel_ids")),
            field_name=f"project {project_id}.channels",
        )
        members = _string_set(
            entry.get("members", entry.get("member_user_ids")),
            field_name=f"project {project_id}.members",
        )
        agents = _string_set(
            entry.get("agents", entry.get("allowed_agent_ids")),
            field_name=f"project {project_id}.agents",
        )
        admins = _string_set(
            entry.get("admins", entry.get("admin_user_ids")),
            field_name=f"project {project_id}.admins",
        )
        for admin in admins:
            require_slack_human_id(
                admin, field_name=f"project {project_id} admin"
            )
        policy = ProjectPolicy(
            project_id=project_id,
            channel_ids=channels,
            member_user_ids=members,
            agent_ids=agents,
            admin_user_ids=admins,
        )
        by_id[project_id] = policy
        for channel in channels:
            if channel in by_channel:
                raise RuntimeError(
                    f"Slack channel {channel} is assigned to multiple projects"
                )
            by_channel[channel] = policy
    return by_id, by_channel


def _parse_owner_quotas(
    raw_quotas: Any,
) -> tuple[dict[str, int], dict[str, int]]:
    if raw_quotas is None:
        return {}, {}
    if not isinstance(raw_quotas, dict):
        raise RuntimeError("quotas must be a mapping")
    unknown = sorted(
        set(raw_quotas) - {"daily_total_tokens", "reservation_tokens"}
    )
    if unknown:
        raise RuntimeError(
            "quotas contains unsupported fields: " + ", ".join(unknown)
        )
    raw_limits = raw_quotas.get("daily_total_tokens")
    if raw_limits is None:
        raw_limits = {}
    raw_reservations = raw_quotas.get("reservation_tokens")
    if not isinstance(raw_limits, dict):
        raise RuntimeError("quotas.daily_total_tokens must be a mapping")
    if raw_limits and raw_reservations is None:
        raise RuntimeError(
            "quotas.reservation_tokens is required for every limited owner"
        )
    if raw_reservations is None:
        raw_reservations = {}
    if not isinstance(raw_reservations, dict):
        raise RuntimeError("quotas.reservation_tokens must be a mapping")

    limits: dict[str, int] = {}
    reservations: dict[str, int] = {}
    for field_name, source, target in (
        ("daily_total_tokens", raw_limits, limits),
        ("reservation_tokens", raw_reservations, reservations),
    ):
        for owner, value in source.items():
            owner_id = require_slack_human_id(
                str(owner), field_name=f"quotas.{field_name} owner"
            )
            if isinstance(value, bool) or not isinstance(value, int):
                raise RuntimeError(
                    f"quotas.{field_name}.{owner_id} must be an integer"
                )
            if value <= 0:
                raise RuntimeError(
                    f"quotas.{field_name}.{owner_id} must be positive"
                )
            target[owner_id] = value
    if set(limits) != set(reservations):
        raise RuntimeError(
            "quotas.daily_total_tokens and reservation_tokens must list "
            "the same owners"
        )
    too_large = sorted(
        owner
        for owner, reserved in reservations.items()
        if reserved > limits[owner]
    )
    if too_large:
        raise RuntimeError(
            "quota reservation_tokens cannot exceed daily_total_tokens: "
            + ", ".join(too_large)
        )
    return limits, reservations


_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _parse_team_sync_config(raw_team: Any) -> TeamSyncConfig:
    if raw_team is None:
        return TeamSyncConfig()
    if not isinstance(raw_team, dict):
        raise RuntimeError("team must be a mapping")
    unknown = sorted(
        set(raw_team)
        - {
            "leaders",
            "members",
            "bus_channel",
            "allow_team_dm",
            "confirm_on_commitment",
            "bus_timeout_seconds",
            "daily_digest",
        }
    )
    if unknown:
        raise RuntimeError(
            "team contains unsupported fields: " + ", ".join(unknown)
        )
    leaders = _string_set(raw_team.get("leaders"), field_name="team.leaders")
    for uid in leaders:
        require_slack_human_id(uid, field_name="team.leaders")
    members = _string_set(raw_team.get("members"), field_name="team.members")
    for uid in members:
        require_slack_human_id(uid, field_name="team.members")
    bus_channel = str(raw_team.get("bus_channel") or "").strip()
    if bus_channel and not re.fullmatch(r"[CG][A-Z0-9]{6,}", bus_channel):
        raise RuntimeError(
            f"team.bus_channel must be a Slack channel id (got: {bus_channel!r})"
        )
    if "allow_team_dm" in raw_team:
        if not isinstance(raw_team["allow_team_dm"], bool):
            raise RuntimeError("team.allow_team_dm must be a boolean")
        allow_team_dm = raw_team["allow_team_dm"]
    else:
        allow_team_dm = bool(leaders or members or bus_channel)

    confirm_raw = raw_team.get("confirm_on_commitment", True)
    if not isinstance(confirm_raw, bool):
        raise RuntimeError("team.confirm_on_commitment must be a boolean")

    timeout_raw = raw_team.get("bus_timeout_seconds", 90)
    if (
        isinstance(timeout_raw, bool)
        or not isinstance(timeout_raw, int)
        or not (5 <= timeout_raw <= 600)
    ):
        raise RuntimeError(
            "team.bus_timeout_seconds must be an integer between 5 and 600"
        )

    raw_digest = raw_team.get("daily_digest")
    if raw_digest is None:
        digest_cfg = DailyDigestConfig()
    else:
        if not isinstance(raw_digest, dict):
            raise RuntimeError("team.daily_digest must be a mapping")
        unknown_digest = sorted(
            set(raw_digest)
            - {
                "enabled",
                "recipient_user_id",
                "member_time",
                "leader_time",
                "timezone",
                "attach_html",
                "write_memory",
            }
        )
        if unknown_digest:
            raise RuntimeError(
                "team.daily_digest contains unsupported fields: "
                + ", ".join(unknown_digest)
            )
        enabled = raw_digest.get("enabled", False)
        if not isinstance(enabled, bool):
            raise RuntimeError("team.daily_digest.enabled must be a boolean")
        recipient_user_id = str(
            raw_digest.get("recipient_user_id") or ""
        ).strip()
        if recipient_user_id:
            require_slack_human_id(
                recipient_user_id,
                field_name="team.daily_digest.recipient_user_id",
            )
        member_time = str(raw_digest.get("member_time") or "18:25").strip()
        leader_time = str(raw_digest.get("leader_time") or "18:30").strip()
        for label, val in (
            ("member_time", member_time),
            ("leader_time", leader_time),
        ):
            if not _HHMM_RE.fullmatch(val):
                raise RuntimeError(
                    f"team.daily_digest.{label} must be HH:MM (got: {val!r})"
                )
        tz_name = str(raw_digest.get("timezone") or "Asia/Tokyo").strip()
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(tz_name)
        except Exception as exc:
            raise RuntimeError(
                f"team.daily_digest.timezone is invalid: {tz_name!r}"
            ) from exc
        attach_html = raw_digest.get("attach_html", True)
        write_memory = raw_digest.get("write_memory", True)
        if not isinstance(attach_html, bool) or not isinstance(
            write_memory, bool
        ):
            raise RuntimeError(
                "team.daily_digest.attach_html and write_memory must be booleans"
            )
        digest_cfg = DailyDigestConfig(
            enabled=enabled,
            recipient_user_id=recipient_user_id,
            member_time=member_time,
            leader_time=leader_time,
            timezone=tz_name,
            attach_html=attach_html,
            write_memory=write_memory,
        )

    return TeamSyncConfig(
        leaders=leaders,
        members=members,
        bus_channel=bus_channel,
        allow_team_dm=allow_team_dm,
        confirm_on_commitment=confirm_raw,
        bus_timeout_seconds=timeout_raw,
        daily_digest=digest_cfg,
    )


def _parse_worktree_globals(raw: dict[str, Any]) -> tuple[str, str, int]:
    worktrees = raw.get("worktrees")
    if worktrees is None:
        worktrees = {}
    if not isinstance(worktrees, dict):
        raise RuntimeError("worktrees must be a mapping")
    unknown = sorted(set(worktrees) - {"root", "base_ref", "max_per_repo"})
    if unknown:
        raise RuntimeError(
            "worktrees contains unsupported fields: " + ", ".join(unknown)
        )

    root_raw = (
        worktrees["root"]
        if "root" in worktrees
        else os.environ.get("WORKTREE_ROOT", "")
    )
    base_ref_raw = (
        worktrees["base_ref"]
        if "base_ref" in worktrees
        else os.environ.get("WORKTREE_BASE_REF", "")
    )
    maximum_raw: Any = (
        worktrees["max_per_repo"]
        if "max_per_repo" in worktrees
        else os.environ.get("WORKTREE_MAX_PER_REPO", "")
    )

    try:
        root = (
            normalize_worktree_root(root_raw)
            if str(root_raw or "").strip()
            else ""
        )
        base_ref = (
            validate_base_ref_text(base_ref_raw)
            if str(base_ref_raw or "").strip()
            else ""
        )
        if maximum_raw == "" or maximum_raw is None:
            maximum = 0
        else:
            if "max_per_repo" not in worktrees and isinstance(
                maximum_raw, str
            ):
                if not re.fullmatch(r"[0-9]+", maximum_raw):
                    raise WorktreeError(
                        "worktree max_per_repo must be an integer"
                    )
                maximum_raw = int(maximum_raw)
            maximum = validate_max_per_repo(maximum_raw)
    except WorktreeError as exc:
        raise RuntimeError(str(exc)) from exc
    return root, base_ref, maximum


def parse_global_config(raw: dict[str, Any]) -> GlobalConfig:
    budget_cfg = raw.get("budget") or {}
    max_agent_rounds = int(budget_cfg.get("max_agent_rounds", 8))

    github_cfg = raw.get("github") or {}
    if not isinstance(github_cfg, dict):
        github_cfg = {}
    github_repo_raw = github_cfg.get("repo")
    github_repo: str | None = None
    if github_repo_raw is not None and github_repo_raw != "":
        try:
            github_repo = canonical_github_repo(str(github_repo_raw))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
    patrol_channel_raw = github_cfg.get("patrol_channel")
    patrol_channel: str | None = (
        str(patrol_channel_raw).strip() if patrol_channel_raw else None
    ) or None

    trusted_feed_bots: set[str] = set()
    raw_feed = raw.get("trusted_feed_bots")
    if isinstance(raw_feed, list):
        for x in raw_feed:
            s = str(x).strip()
            if s:
                trusted_feed_bots.add(s)

    trusted_caller_bots: dict[str, CallerBotPolicy] = {}
    raw_caller_bots = raw.get("trusted_caller_bots")
    if raw_caller_bots is not None:
        if isinstance(raw_caller_bots, dict):
            caller_bot_items: list[tuple[str, dict[str, Any]]] = [
                (str(bid).strip(), body if isinstance(body, dict) else {})
                for bid, body in raw_caller_bots.items()
            ]
            for bid, body in raw_caller_bots.items():
                if body is not None and not isinstance(body, dict):
                    raise RuntimeError(
                        f"trusted_caller_bots.{bid} must be a mapping"
                    )
        elif isinstance(raw_caller_bots, list):
            caller_bot_items = []
            for item in raw_caller_bots:
                if isinstance(item, str):
                    caller_bot_items.append((item.strip(), {}))
                elif isinstance(item, dict):
                    caller_bot_items.append(
                        (str(item.get("bot_id") or item.get("id") or "").strip(), item)
                    )
                else:
                    raise RuntimeError(
                        "each trusted_caller_bots entry must be a bot_id string or mapping"
                    )
        else:
            raise RuntimeError("trusted_caller_bots must be a mapping or list")
        for bot_id, body in caller_bot_items:
            if not re.fullmatch(r"B[A-Z0-9]+", bot_id):
                raise RuntimeError(
                    f"trusted_caller_bots has invalid Slack bot_id: {bot_id!r}"
                )
            if bot_id in trusted_caller_bots:
                raise RuntimeError(
                    f"duplicate trusted_caller_bots bot_id: {bot_id}"
                )
            allowed = _string_set(
                body.get("allowed_agents"),
                field_name=f"trusted_caller_bots.{bot_id}.allowed_agents",
            )
            rounds_raw = body.get("max_rounds_per_thread", 2)
            if isinstance(rounds_raw, bool) or not isinstance(rounds_raw, int) or rounds_raw < 1:
                raise RuntimeError(
                    f"trusted_caller_bots.{bot_id}.max_rounds_per_thread must be an integer >= 1"
                )
            trusted_caller_bots[bot_id] = CallerBotPolicy(
                bot_id=bot_id,
                allowed_agents=allowed,
                max_rounds_per_thread=rounds_raw,
            )

    external_callers: dict[str, ExternalCallerPolicy] = {}
    raw_ext_callers = raw.get("external_callers")
    if raw_ext_callers is not None:
        if isinstance(raw_ext_callers, dict):
            ext_items: list[tuple[str, dict[str, Any]]] = []
            for cid, body in raw_ext_callers.items():
                if body is not None and not isinstance(body, dict):
                    raise RuntimeError(
                        f"external_callers.{cid} must be a mapping"
                    )
                ext_items.append((str(cid).strip(), body or {}))
        elif isinstance(raw_ext_callers, list):
            ext_items = []
            for item in raw_ext_callers:
                if not isinstance(item, dict):
                    raise RuntimeError(
                        "each external_callers entry must be a mapping"
                    )
                ext_items.append(
                    (str(item.get("caller_id") or item.get("id") or "").strip(), item)
                )
        else:
            raise RuntimeError("external_callers must be a mapping or list")
        for raw_cid, body in ext_items:
            cid = raw_cid.lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", cid):
                raise RuntimeError(
                    f"external_callers has invalid caller_id: {raw_cid!r}"
                )
            if cid in external_callers:
                raise RuntimeError(f"duplicate external_callers id: {cid}")
            allowed = _string_set(
                body.get("allowed_agents"),
                field_name=f"external_callers.{cid}.allowed_agents",
            )
            external_callers[cid] = ExternalCallerPolicy(
                caller_id=cid,
                allowed_agents=allowed,
                description=str(body.get("description") or "").strip(),
            )

    node_cfg = raw.get("node") or {}
    if not isinstance(node_cfg, dict):
        raise RuntimeError("node must be a mapping")
    node_id = str(
        node_cfg.get("id") or os.environ.get("AGENT_NODE_ID") or ""
    ).strip()
    node_max_concurrency = int(
        node_cfg.get(
            "max_concurrency",
            os.environ.get("NODE_MAX_CONCURRENCY", "2"),
        )
    )
    if node_max_concurrency < 1:
        raise RuntimeError("node.max_concurrency must be >= 1")
    node_max_queue = int(
        node_cfg.get(
            "max_queue",
            os.environ.get("NODE_MAX_QUEUE", "10"),
        )
    )
    if node_max_queue < 0:
        raise RuntimeError("node.max_queue must be >= 0")
    projects, projects_by_channel = _parse_projects(raw.get("projects"))

    access_cfg = raw.get("access") or {}
    if not isinstance(access_cfg, dict):
        raise RuntimeError("access must be a mapping")
    admin_user_ids = _string_set(
        access_cfg.get("admins", raw.get("admins")),
        field_name="access.admins",
    )
    for admin in admin_user_ids:
        require_slack_human_id(admin, field_name="access admin")

    security_cfg = raw.get("security") or {}
    if not isinstance(security_cfg, dict):
        raise RuntimeError("security must be a mapping")
    control_auth_mode = str(
        security_cfg.get("control_auth") or "auto"
    ).strip().lower()
    if control_auth_mode not in {"auto", "required", "legacy-localhost"}:
        raise RuntimeError(
            "security.control_auth must be auto, required, or "
            "legacy-localhost"
        )

    allowed_user_ids = frozenset(
        item.strip()
        for item in os.environ.get("ALLOWED_SLACK_USERS", "").split(",")
        if item.strip()
    )
    quota_limits, quota_reservations = _parse_owner_quotas(
        raw.get("quotas")
    )
    (
        worktree_root,
        worktree_base_ref,
        worktree_max_per_repo,
    ) = _parse_worktree_globals(raw)
    team_sync = _parse_team_sync_config(raw.get("team"))

    return GlobalConfig(
        max_agent_rounds=max_agent_rounds,
        github_repo=github_repo,
        patrol_channel=patrol_channel,
        trusted_feed_bots=trusted_feed_bots,
        trusted_caller_bots=trusted_caller_bots,
        external_callers=external_callers,
        node_id=node_id,
        node_max_concurrency=node_max_concurrency,
        node_max_queue=node_max_queue,
        projects=projects,
        projects_by_channel=projects_by_channel,
        admin_user_ids=admin_user_ids,
        allowed_user_ids=allowed_user_ids,
        control_auth_mode=control_auth_mode,
        owner_daily_total_token_limits=quota_limits,
        owner_quota_reservation_tokens=quota_reservations,
        worktree_root=worktree_root,
        worktree_base_ref=worktree_base_ref,
        worktree_max_per_repo=worktree_max_per_repo,
        team_sync=team_sync,
    )


def _warn_card_length(name: str, card: str) -> None:
    if not card:
        return
    n_chars = len(card)
    n_lines = len(card.splitlines())
    if n_chars > 400 or n_lines > 6:
        logger.warning(
            "agent %s card is long (%d chars, %d lines); "
            "recommend ≤400 chars / ≤6 lines",
            name,
            n_chars,
            n_lines,
        )


_MCP_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _parse_mcp_servers(
    raw_mcp: Any, *, agent_name: str
) -> dict[str, dict[str, Any]]:
    if raw_mcp is None:
        return {}
    if not isinstance(raw_mcp, dict):
        raise RuntimeError(f"agent {agent_name}: mcp_servers must be a mapping")
    normalized: dict[str, dict[str, Any]] = {}
    for raw_key, body in raw_mcp.items():
        server_name = str(raw_key or "").strip()
        if not _MCP_SERVER_NAME_RE.fullmatch(server_name):
            raise RuntimeError(
                f"agent {agent_name}: invalid mcp_servers name {raw_key!r}"
            )
        if not isinstance(body, dict):
            raise RuntimeError(
                f"agent {agent_name}: mcp_servers.{server_name} must be a mapping"
            )
        raw_type = str(body.get("type") or "").strip().lower()
        if not raw_type:
            raw_type = "http" if body.get("url") else "stdio"
        if raw_type not in {"http", "sse", "stdio"}:
            raise RuntimeError(
                f"agent {agent_name}: mcp_servers.{server_name}.type must be "
                f"http, sse, or stdio (got: {raw_type!r})"
            )
        if raw_type in {"http", "sse"}:
            url = str(body.get("url") or "").strip()
            if not url or not url.startswith(("http://", "https://")):
                raise RuntimeError(
                    f"agent {agent_name}: mcp_servers.{server_name}.url must "
                    "start with http:// or https://"
                )
            spec: dict[str, Any] = {"type": raw_type, "url": url}
            raw_headers = body.get("headers")
            if raw_headers is not None:
                if not isinstance(raw_headers, dict):
                    raise RuntimeError(
                        f"agent {agent_name}: mcp_servers.{server_name}.headers "
                        "must be a mapping"
                    )
                spec["headers"] = {
                    str(k): str(v) for k, v in raw_headers.items() if str(k).strip()
                }
            normalized[server_name] = spec
        else:
            command = str(body.get("command") or "").strip()
            if not command:
                raise RuntimeError(
                    f"agent {agent_name}: mcp_servers.{server_name}.command is required"
                )
            spec = {"type": "stdio", "command": command}
            raw_args = body.get("args")
            if raw_args is not None:
                if not isinstance(raw_args, list):
                    raise RuntimeError(
                        f"agent {agent_name}: mcp_servers.{server_name}.args must be a list"
                    )
                spec["args"] = [str(a) for a in raw_args]
            raw_env = body.get("env")
            if raw_env is not None:
                if not isinstance(raw_env, dict):
                    raise RuntimeError(
                        f"agent {agent_name}: mcp_servers.{server_name}.env must be a mapping"
                    )
                spec["env"] = {str(k): str(v) for k, v in raw_env.items()}
            normalized[server_name] = spec
    return normalized


def parse_agent_fields(
    entry: dict[str, Any],
    defaults: dict[str, Any],
    global_github_repo: str | None = None,
    *,
    worktree_root: str = "",
    worktree_base_ref: str = "",
    worktree_max_per_repo: int = 0,
    discover_fn: Any = None,
) -> dict[str, Any]:
    del discover_fn  # reserved for callers passing custom discovery
    name = str(entry["name"])
    default_bot_env, default_app_env = default_slack_token_env_names(name)

    bot_token_env = str(
        entry.get("bot_token_env")
        or defaults.get("bot_token_env")
        or default_bot_env
    ).strip()
    app_token_env = str(
        entry.get("app_token_env")
        or defaults.get("app_token_env")
        or default_app_env
    ).strip()
    for field_name, env_name in (
        ("bot_token_env", bot_token_env),
        ("app_token_env", app_token_env),
    ):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
            raise RuntimeError(
                f"agent {name}: {field_name} is not a valid environment "
                f"variable name (got: {env_name})"
            )

    configured_local: bool | None = None
    if "local" in entry and entry.get("local") is not None:
        if not isinstance(entry.get("local"), bool):
            raise RuntimeError(f"agent {name}: local must be a boolean")
        configured_local = entry["local"]

    if "github_repo" in entry:
        github_repo_raw = entry.get("github_repo")
    elif "github_repo" in defaults:
        github_repo_raw = defaults.get("github_repo")
    else:
        github_repo_raw = global_github_repo
    github_repo: str | None = None
    if github_repo_raw is not None and github_repo_raw != "":
        try:
            github_repo = canonical_github_repo(str(github_repo_raw))
        except ValueError as exc:
            raise RuntimeError(f"agent {name}: {exc}") from exc

    if "workspace" in entry and entry["workspace"]:
        workspace = entry["workspace"]
    elif "workspace" in defaults and defaults["workspace"]:
        workspace = defaults["workspace"]
    else:
        workspace = os.environ.get("CLAUDE_WORKSPACE") or os.getcwd()
    workspace = os.path.expanduser(str(workspace))
    workspace_mode = str(
        entry.get("workspace_mode")
        if "workspace_mode" in entry
        else defaults.get("workspace_mode", "serial")
    ).strip().lower()
    if workspace_mode not in {"serial", "thread_worktree"}:
        raise RuntimeError(
            f"agent {name}: workspace_mode must be serial or "
            f"thread_worktree (got: {workspace_mode})"
        )
    if workspace_mode == "thread_worktree":
        for field_name, value in (
            ("worktrees.root", worktree_root),
            ("worktrees.base_ref", worktree_base_ref),
            ("worktrees.max_per_repo", worktree_max_per_repo),
        ):
            if not value:
                raise RuntimeError(
                    f"agent {name}: {field_name} is required when "
                    "workspace_mode is thread_worktree"
                )

    allowed_tools = list(
        entry.get("allowed_tools")
        if "allowed_tools" in entry
        else defaults.get(
            "allowed_tools",
            ["Read", "Glob", "Grep", "WebSearch", "Edit", "Write", "Bash"],
        )
    )
    max_turns = int(
        entry["max_turns"]
        if "max_turns" in entry
        else defaults.get("max_turns", 25)
    )
    if "context_rollover_tokens" in entry:
        context_rollover_tokens = int(entry["context_rollover_tokens"])
    elif "context_rollover_tokens" in defaults:
        context_rollover_tokens = int(defaults["context_rollover_tokens"])
    else:
        context_rollover_tokens = 60000
    if "patrol_interval" in entry:
        patrol_interval = int(entry["patrol_interval"])
    elif "patrol_interval" in defaults:
        patrol_interval = int(defaults["patrol_interval"])
    else:
        patrol_interval = 0

    raw_patrol_labels = (
        entry["patrol_labels"]
        if "patrol_labels" in entry
        else defaults.get("patrol_labels", [])
    )
    if isinstance(raw_patrol_labels, str):
        raw_patrol_labels = [raw_patrol_labels]
    if not isinstance(raw_patrol_labels, list) or not all(
        isinstance(label, str)
        and label.strip()
        and len(label.strip()) <= 50
        and "\n" not in label
        for label in raw_patrol_labels
    ):
        raise RuntimeError(
            f"agent {name}: patrol_labels must be a list of GitHub label names "
            "(1-50 characters each)"
        )
    patrol_labels = [label.strip() for label in raw_patrol_labels]

    if "claude_timeout" in entry:
        claude_timeout = int(entry["claude_timeout"])
    elif "claude_timeout" in defaults:
        claude_timeout = int(defaults["claude_timeout"])
    else:
        claude_timeout = 900

    runtime = str(
        entry.get("runtime") or defaults.get("runtime") or "claude"
    ).strip().lower()
    if runtime not in {"claude", "codex", "openai"}:
        raise RuntimeError(
            f"agent {name}: runtime must be claude, codex, or openai "
            f"(got: {runtime})"
        )

    if "codex_model" in entry:
        codex_model = str(entry.get("codex_model") or "").strip()
    elif "codex_model" in defaults:
        codex_model = str(defaults.get("codex_model") or "").strip()
    else:
        codex_model = ""
    if "claude_model" in entry:
        claude_model = str(entry.get("claude_model") or "").strip()
    elif "claude_model" in defaults:
        claude_model = str(defaults.get("claude_model") or "").strip()
    else:
        claude_model = ""
    if "openai_model" in entry:
        openai_model = str(entry.get("openai_model") or "").strip()
    elif "openai_model" in defaults:
        openai_model = str(defaults.get("openai_model") or "").strip()
    else:
        openai_model = DEFAULT_OPENAI_MODEL

    if "openai_base_url" in entry:
        openai_base_url = normalize_openai_base_url(
            str(entry.get("openai_base_url") or ""), agent_name=name
        )
    elif "openai_base_url" in defaults:
        openai_base_url = normalize_openai_base_url(
            str(defaults.get("openai_base_url") or ""), agent_name=name
        )
    else:
        openai_base_url = normalize_openai_base_url(
            os.environ.get("OPENAI_BASE_URL", ""), agent_name=name
        )
    openai_api_key_env = str(
        entry.get("openai_api_key_env")
        or defaults.get("openai_api_key_env")
        or "OPENAI_API_KEY"
    ).strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", openai_api_key_env):
        raise RuntimeError(
            f"agent {name}: openai_api_key_env is not a valid environment "
            f"variable name (got: {openai_api_key_env})"
        )

    reply_language = str(
        entry.get("reply_language")
        or defaults.get("reply_language")
        or "日本語"
    ).strip()
    if "effort" in entry:
        effort = str(entry.get("effort") or "").strip().lower()
    elif "effort" in defaults:
        effort = str(defaults.get("effort") or "").strip().lower()
    else:
        effort = ""
    if effort and effort not in ALL_EFFORTS:
        raise RuntimeError(
            f"agent {name}: effort must be one of {sorted(ALL_EFFORTS)} "
            f"(got: {effort})"
        )

    def _parse_auto_routing_bool(raw_val: Any) -> bool:
        if isinstance(raw_val, bool):
            return raw_val
        if isinstance(raw_val, str):
            lowered = raw_val.strip().lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
        raise RuntimeError(
            f"agent {name}: auto_routing must be a boolean (got: {raw_val!r})"
        )

    if "auto_routing" in entry and entry.get("auto_routing") is not None:
        auto_routing = _parse_auto_routing_bool(entry.get("auto_routing"))
    elif (
        "auto_routing" in defaults
        and defaults.get("auto_routing") is not None
    ):
        auto_routing = _parse_auto_routing_bool(defaults.get("auto_routing"))
    elif os.environ.get("AUTO_ROUTING", "").strip():
        auto_routing = _parse_auto_routing_bool(os.environ.get("AUTO_ROUTING"))
    else:
        auto_routing = False

    if (
        "auto_routing_cache_policy" in entry
        and entry.get("auto_routing_cache_policy") is not None
    ):
        raw_cache_policy = entry.get("auto_routing_cache_policy")
    elif (
        "auto_routing_cache_policy" in defaults
        and defaults.get("auto_routing_cache_policy") is not None
    ):
        raw_cache_policy = defaults.get("auto_routing_cache_policy")
    elif os.environ.get("AUTO_ROUTING_CACHE_POLICY", "").strip():
        raw_cache_policy = os.environ.get("AUTO_ROUTING_CACHE_POLICY")
    else:
        raw_cache_policy = "auto"
    auto_routing_cache_policy = normalize_cache_affinity_policy(
        raw_cache_policy, agent_name=name
    )

    try:
        default_tiers = normalize_auto_routing_tiers(
            defaults.get("auto_routing_tiers"),
            agent_name=f"{name} (defaults)",
        )
        entry_tiers = normalize_auto_routing_tiers(
            entry.get("auto_routing_tiers"),
            agent_name=name,
        )
        auto_routing_tiers = merge_auto_routing_tiers(
            default_tiers, entry_tiers
        )
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        skills = parse_skills(
            entry["skills"] if "skills" in entry else defaults.get("skills"),
            agent=name,
        )
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    codex_sandbox = str(
        entry.get("codex_sandbox")
        or defaults.get("codex_sandbox")
        or "workspace-write"
    ).strip()
    if codex_sandbox not in {
        "read-only",
        "workspace-write",
        "danger-full-access",
    }:
        raise RuntimeError(
            f"agent {name}: codex_sandbox must be read-only / workspace-write / "
            f"danger-full-access (got: {codex_sandbox})"
        )
    raw_required_inputs = (
        entry.get("required_inputs")
        if "required_inputs" in entry
        else defaults.get("required_inputs", [])
    )
    if raw_required_inputs is None:
        raw_required_inputs = []
    if not isinstance(raw_required_inputs, list):
        raise RuntimeError(
            f"agent {name}: required_inputs must be a list of field names"
        )
    required_inputs: list[str] = []
    for req_field in raw_required_inputs:
        fname = str(req_field or "").strip()
        if not fname or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", fname):
            raise RuntimeError(
                f"agent {name}: invalid required_inputs field {req_field!r}"
            )
        if fname not in required_inputs:
            required_inputs.append(fname)

    persona = str(entry.get("persona") or "").strip()
    card = str(entry.get("card") or "").strip()
    _warn_card_length(name, card)

    owner_values = {
        str(entry.get(key) or "").strip()
        for key in ("owner", "owner_user_id", "owner_slack_user_id")
        if str(entry.get(key) or "").strip()
    }
    if len(owner_values) > 1:
        raise RuntimeError(f"agent {name}: owner aliases conflict")
    owner_user_id = next(iter(owner_values), "")
    if owner_user_id:
        require_slack_human_id(
            owner_user_id, field_name=f"agent {name} owner"
        )

    memory_scope = str(
        entry.get("memory_scope")
        if "memory_scope" in entry
        else defaults.get("memory_scope", "own")
    ).strip().lower()
    if memory_scope not in {"own", "all"}:
        raise RuntimeError(
            f"agent {name}: memory_scope must be own or all (got: {memory_scope!r})"
        )
    default_mcp = _parse_mcp_servers(
        defaults.get("mcp_servers"), agent_name=f"defaults({name})"
    )
    agent_mcp = _parse_mcp_servers(
        entry.get("mcp_servers"), agent_name=name
    )
    mcp_servers = {**default_mcp, **agent_mcp}
    team_role = str(entry.get("team_role") or "").strip().lower()
    if team_role not in {"", "leader", "member"}:
        raise RuntimeError(
            f"agent {name}: team_role must be leader or member (got: {team_role!r})"
        )
    proxy_raw = entry.get("proxy", False)
    if not isinstance(proxy_raw, bool):
        raise RuntimeError(f"agent {name}: proxy must be a boolean")

    return {
        "name": name,
        "optional": bool(entry.get("optional", False)),
        "persona": persona,
        "card": card,
        "workspace": workspace,
        "workspace_mode": workspace_mode,
        "worktree_root": worktree_root,
        "worktree_base_ref": worktree_base_ref,
        "worktree_max_per_repo": worktree_max_per_repo,
        "github_repo": github_repo,
        "bot_token_env": bot_token_env,
        "app_token_env": app_token_env,
        "local": configured_local,
        "allowed_tools": allowed_tools,
        "max_turns": max_turns,
        "context_rollover_tokens": context_rollover_tokens,
        "patrol_interval": patrol_interval,
        "patrol_labels": patrol_labels,
        "claude_timeout": claude_timeout,
        "runtime": runtime,
        "codex_model": codex_model,
        "codex_sandbox": codex_sandbox,
        "claude_model": claude_model,
        "openai_model": openai_model,
        "openai_base_url": openai_base_url,
        "openai_api_key_env": openai_api_key_env,
        "reply_language": reply_language,
        "effort": effort,
        "auto_routing": auto_routing,
        "auto_routing_cache_policy": auto_routing_cache_policy,
        "auto_routing_tiers": auto_routing_tiers,
        "required_inputs": tuple(required_inputs),
        "skills": skills,
        "owner": owner_user_id,
        "owner_user_id": owner_user_id,
        "node_id": str(entry.get("node_id") or "").strip(),
        "configured_user_id": str(
            entry.get("slack_user_id") or entry.get("user_id") or ""
        ).strip(),
        "configured_bot_id": str(
            entry.get("slack_bot_id") or entry.get("bot_id") or ""
        ).strip(),
        "team_role": team_role,
        "proxy": proxy_raw,
        "memory_scope": memory_scope,
        "mcp_servers": mcp_servers,
    }


def parse_credential_free_config(
    raw: Any,
    *,
    discover_repo_spec_fn: Any = discover_repo_spec,
) -> CredentialFreeConfig:
    if not isinstance(raw, dict):
        raise RuntimeError("agents.yaml root must be a mapping")

    defaults = raw.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise RuntimeError("defaults must be a mapping")
    default_secret_keys = {
        key
        for key in ("bot_token", "app_token", "openai_api_key")
        if key in defaults
    }
    if default_secret_keys:
        raise RuntimeError(
            "agent secrets must use environment-variable references: "
            + ", ".join(sorted(default_secret_keys))
        )

    agents_raw = raw.get("agents") or []
    if not isinstance(agents_raw, list) or not agents_raw:
        raise RuntimeError("agents.yaml agents list is empty")

    global_config = parse_global_config(raw)
    parsed: dict[str, dict[str, Any]] = {}
    for entry in agents_raw:
        if not isinstance(entry, dict):
            raise RuntimeError("each agent entry must be a mapping")
        secret_keys = {
            key
            for key in ("bot_token", "app_token", "openai_api_key")
            if key in entry
        }
        if secret_keys:
            raise RuntimeError(
                "agent secrets must use environment-variable references: "
                + ", ".join(sorted(secret_keys))
            )
        fields = parse_agent_fields(
            entry,
            defaults,
            global_config.github_repo,
            worktree_root=global_config.worktree_root,
            worktree_base_ref=global_config.worktree_base_ref,
            worktree_max_per_repo=global_config.worktree_max_per_repo,
        )
        name = fields["name"]
        if name in parsed:
            raise RuntimeError(f"duplicate agent name: {name}")
        parsed[name] = fields

    requested_local: dict[str, bool] = {}
    logical_agents: list[LogicalAgentConfig] = []
    for name, fields in parsed.items():
        configured_local = fields["local"]
        if configured_local is not None:
            is_local = configured_local
        elif global_config.node_id:
            if not fields["node_id"]:
                raise RuntimeError(
                    f"agent {name}: node ownership is ambiguous; set node_id "
                    "or explicit local: true/false"
                )
            is_local = fields["node_id"] == global_config.node_id
        else:
            is_local = True
        requested_local[name] = is_local
        if not is_local and (
            not fields["configured_user_id"]
            or not fields["configured_bot_id"]
        ):
            raise RuntimeError(
                f"remote agent {name} requires slack_user_id and slack_bot_id"
            )
        resolved_team_role = fields["team_role"]
        if not resolved_team_role and fields["owner_user_id"]:
            if fields["owner_user_id"] in global_config.team_sync.leaders:
                resolved_team_role = "leader"
            elif fields["owner_user_id"] in global_config.team_sync.members:
                resolved_team_role = "member"
            fields["team_role"] = resolved_team_role
        logical_agents.append(
            LogicalAgentConfig(
                name=name,
                slack_user_id=fields["configured_user_id"],
                slack_bot_id=fields["configured_bot_id"],
                owner_user_id=fields["owner_user_id"],
                node_id=fields["node_id"],
                card=effective_card(fields["persona"], fields["card"]),
                local=is_local,
                team_role=resolved_team_role,
                proxy=bool(fields["proxy"]),
            )
        )

    if not any(requested_local.values()):
        raise RuntimeError("no agents assigned to this node")

    for name, fields in parsed.items():
        if (
            requested_local[name]
            and fields["workspace_mode"] == "thread_worktree"
        ):
            try:
                discover_repo_spec_fn(
                    workspace=fields["workspace"],
                    worktree_root=fields["worktree_root"],
                    base_ref=fields["worktree_base_ref"],
                    max_per_repo=fields["worktree_max_per_repo"],
                )
            except WorktreeError as exc:
                raise RuntimeError(f"agent {name}: {exc}") from exc

    owner_mode = any(item.owner_user_id for item in logical_agents)
    distributed_mode = bool(global_config.node_id) or any(
        not item.local for item in logical_agents
    )
    if owner_mode or distributed_mode:
        missing_owner = sorted(
            item.name for item in logical_agents if not item.owner_user_id
        )
        if missing_owner:
            raise RuntimeError(
                "owner is required for every agent in owner/distributed mode: "
                + ", ".join(missing_owner)
            )

    configured_owners = {
        item.owner_user_id for item in logical_agents if item.owner_user_id
    }
    unknown_quota_owners = sorted(
        set(global_config.owner_daily_total_token_limits)
        - configured_owners
    )
    if unknown_quota_owners:
        raise RuntimeError(
            "quota references unknown owner: "
            + ", ".join(unknown_quota_owners)
        )
    if (
        distributed_mode
        and global_config.control_auth_mode == "legacy-localhost"
    ):
        raise RuntimeError(
            "distributed mode cannot use legacy-localhost control auth"
        )
    global_config.owner_mode = owner_mode
    global_config.distributed_mode = distributed_mode
    global_config.control_auth_required = (
        global_config.control_auth_mode == "required"
        or (
            global_config.control_auth_mode == "auto"
            and (owner_mode or distributed_mode)
        )
    )

    effective_allowlist = set(global_config.allowed_user_ids)
    privileged_ids = set(global_config.admin_user_ids)
    privileged_ids.update(
        admin
        for policy in global_config.projects.values()
        for admin in policy.admin_user_ids
    )
    privileged_ids.update(
        item.owner_user_id
        for item in logical_agents
        if item.owner_user_id
    )
    if effective_allowlist:
        outside = sorted(privileged_ids - effective_allowlist)
        if outside:
            raise RuntimeError(
                "owner/admin IDs are outside ALLOWED_SLACK_USERS allowlist: "
                + ", ".join(outside)
            )

    logical_by_name = {item.name: item for item in logical_agents}
    for policy in global_config.projects.values():
        permitted_humans = (
            set(policy.member_user_ids)
            | set(policy.admin_user_ids)
            | set(global_config.admin_user_ids)
        )
        inconsistent = sorted(
            item.owner_user_id
            for name in policy.agent_ids
            if (item := logical_by_name.get(name)) is not None
            and item.owner_user_id
            and item.owner_user_id not in permitted_humans
        )
        if inconsistent:
            raise RuntimeError(
                f"project {policy.project_id} owner is outside project "
                "member/admin allowlist: "
                + ", ".join(inconsistent)
            )

    token_env_owners: dict[str, tuple[str, str]] = {}
    for name, fields in parsed.items():
        if not requested_local[name]:
            continue
        for field_name in ("bot_token_env", "app_token_env"):
            env_name = fields[field_name]
            previous = token_env_owners.get(env_name)
            if previous is not None:
                previous_name, previous_field = previous
                raise RuntimeError(
                    f"duplicate Slack token env {env_name}: "
                    f"{previous_name}.{previous_field}, {name}.{field_name}; "
                    "set explicit unique bot_token_env/app_token_env values"
                )
            token_env_owners[env_name] = (name, field_name)

    for attr in ("slack_user_id", "slack_bot_id"):
        seen_ids: dict[str, str] = {}
        for item in logical_agents:
            slack_id = getattr(item, attr)
            if not slack_id:
                continue
            previous = seen_ids.get(slack_id)
            if previous is not None:
                raise RuntimeError(
                    f"duplicate {attr} {slack_id}: {previous}, {item.name}"
                )
            seen_ids[slack_id] = item.name

    logical_names = set(parsed)
    for policy in global_config.projects.values():
        unknown = set(policy.agent_ids) - logical_names
        if unknown:
            raise RuntimeError(
                f"project {policy.project_id} references unknown agents: "
                + ", ".join(sorted(unknown))
            )
    for bot_id, bot_policy in global_config.trusted_caller_bots.items():
        unknown = set(bot_policy.allowed_agents) - logical_names
        if unknown:
            raise RuntimeError(
                f"trusted_caller_bots.{bot_id} references unknown agents: "
                + ", ".join(sorted(unknown))
            )
    for cid, ext_policy in global_config.external_callers.items():
        unknown = set(ext_policy.allowed_agents) - logical_names
        if unknown:
            raise RuntimeError(
                f"external_callers.{cid} references unknown agents: "
                + ", ".join(sorted(unknown))
            )

    global_config.logical_agents = logical_agents
    return CredentialFreeConfig(
        agent_fields=parsed,
        global_config=global_config,
        requested_local=requested_local,
    )


def load_credential_free_config(
    path: str = "agents.yaml",
    *,
    roster_path: str | None = None,
    discover_repo_spec_fn: Any = discover_repo_spec,
) -> CredentialFreeConfig:
    local_raw = _read_yaml_mapping(path, label="agents config")
    resolved_roster = _resolve_roster_path(path, local_raw, roster_path)
    if not resolved_roster:
        return parse_credential_free_config(
            local_raw, discover_repo_spec_fn=discover_repo_spec_fn
        )

    roster_raw = _read_yaml_mapping(resolved_roster, label="roster")
    normalized = parse_credential_free_config(
        _merge_separate_roster(local_raw, roster_raw),
        discover_repo_spec_fn=discover_repo_spec_fn,
    )
    local_owners = {
        item.owner_user_id
        for item in normalized.global_config.logical_agents
        if item.local
    }
    if len(local_owners) != 1:
        raise RuntimeError(
            "separate roster requires a single owner for all local agents"
        )
    normalized.global_config.roster_path = resolved_roster
    normalized.global_config.separate_roster = True
    return normalized


def load_agents_config(
    path: str = "agents.yaml",
    *,
    roster_path: str | None = None,
    discover_repo_spec_fn: Any = discover_repo_spec,
) -> tuple[list[AgentConfig], GlobalConfig]:
    normalized = load_credential_free_config(
        path,
        roster_path=roster_path,
        discover_repo_spec_fn=discover_repo_spec_fn,
    )
    gcfg = normalized.global_config
    configs: list[AgentConfig] = []
    actual_local: dict[str, bool] = {}

    for name, fields in normalized.agent_fields.items():
        bot_token_env = fields["bot_token_env"]
        app_token_env = fields["app_token_env"]

        requested_local = normalized.requested_local[name]
        if not requested_local:
            actual_local[name] = False
            continue

        bot_token = os.environ.get(bot_token_env)
        app_token = os.environ.get(app_token_env)
        openai_api_key = os.environ.get(fields["openai_api_key_env"], "")
        openai_base_url = str(fields.get("openai_base_url") or "")
        openai_ready = bool(openai_api_key) or bool(openai_base_url)
        has_runtime_tokens = bool(
            bot_token
            and app_token
            and (fields["runtime"] != "openai" or openai_ready)
        )
        actual_local[name] = has_runtime_tokens
        if not bot_token or not app_token:
            missing_env = bot_token_env if not bot_token else app_token_env
            if fields["optional"]:
                logger.warning(
                    "agent %s skipped: missing env var %s", name, missing_env
                )
                continue
            raise RuntimeError(f"missing env var: {missing_env}")
        if fields["runtime"] == "openai" and not openai_ready:
            missing_env = fields["openai_api_key_env"]
            if fields["optional"]:
                logger.warning(
                    "agent %s skipped: missing env var %s "
                    "(or set openai_base_url for a local CLI Proxy)",
                    name,
                    missing_env,
                )
                continue
            raise RuntimeError(
                f"missing env var: {missing_env} "
                f"(or set openai_base_url for a local CLI Proxy)"
            )
        if (
            fields["runtime"] == "openai"
            and not openai_api_key
            and openai_base_url
        ):
            openai_api_key = LOCAL_OPENAI_API_KEY_PLACEHOLDER

        configs.append(
            AgentConfig(
                bot_token=bot_token,
                app_token=app_token,
                openai_api_key=openai_api_key,
                **fields,
            )
        )

    if not configs:
        raise RuntimeError("no valid agents (tokens not set)")

    gcfg.logical_agents = [
        LogicalAgentConfig(
            name=item.name,
            slack_user_id=item.slack_user_id,
            slack_bot_id=item.slack_bot_id,
            owner_user_id=item.owner_user_id,
            node_id=item.node_id,
            card=item.card,
            local=actual_local.get(item.name, False),
            team_role=item.team_role,
            proxy=item.proxy,
        )
        for item in gcfg.logical_agents
    ]
    return configs, gcfg


def scrub_openai_api_key_envs(
    configs: list[AgentConfig], env: MutableMapping[str, str]
) -> list[str]:
    names = {
        cfg.openai_api_key_env for cfg in configs if cfg.openai_api_key
    }
    removed: list[str] = []
    for name in sorted(names):
        if name in env:
            env.pop(name)
            removed.append(name)
    return removed
