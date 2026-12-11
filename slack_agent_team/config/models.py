"""Configuration & Roster domain models for SlackAIAgentTeam."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from openai import AsyncOpenAI

from multi_core import CallerBotPolicy, ProjectPolicy
from slack_agent_team.gateway.auth import ExternalCallerPolicy
from slack_agent_team.runtime.drivers import DEFAULT_OPENAI_MODEL
from worktree_manager import RepoSpec, WorktreePlan


@dataclass
class AgentConfig:
    """Runtime config for a single agent."""

    name: str
    bot_token: str
    app_token: str
    persona: str
    workspace: str
    allowed_tools: list[str]
    max_turns: int
    github_repo: str | None = None
    bot_token_env: str = ""
    app_token_env: str = ""
    local: bool | None = None
    optional: bool = False
    context_rollover_tokens: int = 60000
    patrol_interval: int = 0
    patrol_labels: list[str] = field(default_factory=list)
    claude_timeout: int = 900
    runtime: str = "claude"
    codex_model: str = ""
    codex_sandbox: str = "workspace-write"
    claude_model: str = ""
    openai_model: str = DEFAULT_OPENAI_MODEL
    openai_base_url: str = ""
    openai_api_key_env: str = "OPENAI_API_KEY"
    openai_api_key: str = field(default="", repr=False)
    reply_language: str = "日本語"
    effort: str = ""
    skills: list[str] | str | None = None
    card: str = ""
    owner: str = ""
    owner_user_id: str = ""
    node_id: str = ""
    configured_user_id: str = ""
    configured_bot_id: str = ""
    workspace_mode: str = "serial"
    worktree_root: str = ""
    worktree_base_ref: str = ""
    worktree_max_per_repo: int = 0
    auto_routing: bool = False
    auto_routing_cache_policy: str = "auto"
    auto_routing_tiers: dict[str, dict[str, dict[str, str]]] = field(
        default_factory=dict
    )
    required_inputs: list[str] = field(default_factory=list)
    team_role: str = ""
    proxy: bool = False
    memory_scope: str = "own"
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            self.owner
            and self.owner_user_id
            and self.owner != self.owner_user_id
        ):
            raise ValueError("owner and owner_user_id conflict")
        canonical = self.owner or self.owner_user_id
        self.owner = canonical
        self.owner_user_id = canonical


@dataclass(frozen=True)
class ExecutionConfig:
    """Deep-frozen AgentConfig snapshot used by one admitted activation."""

    name: str
    bot_token: str = field(repr=False)
    app_token: str = field(repr=False)
    persona: str
    workspace: str
    allowed_tools: tuple[str, ...]
    max_turns: int
    github_repo: str | None
    bot_token_env: str
    app_token_env: str
    local: bool | None
    optional: bool
    context_rollover_tokens: int
    patrol_interval: int
    claude_timeout: int
    runtime: str
    codex_model: str
    codex_sandbox: str
    claude_model: str
    openai_model: str
    openai_base_url: str
    openai_api_key_env: str
    openai_api_key: str = field(repr=False)
    reply_language: str
    effort: str
    skills: tuple[str, ...] | str | None
    card: str
    owner: str
    owner_user_id: str
    node_id: str
    configured_user_id: str
    configured_bot_id: str
    workspace_mode: str
    worktree_root: str
    worktree_base_ref: str
    worktree_max_per_repo: int
    auto_routing: bool = False
    auto_routing_cache_policy: str = "auto"
    auto_routing_tiers: dict[str, dict[str, dict[str, str]]] = field(
        default_factory=dict,
        hash=False,
    )
    required_inputs: tuple[str, ...] = ()
    team_role: str = ""
    proxy: bool = False
    memory_scope: str = "own"
    mcp_servers: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        hash=False,
    )

    @classmethod
    def from_agent_config(cls, config: AgentConfig) -> ExecutionConfig:
        import copy

        return cls(
            name=config.name,
            bot_token=config.bot_token,
            app_token=config.app_token,
            persona=config.persona,
            workspace=config.workspace,
            allowed_tools=tuple(config.allowed_tools),
            max_turns=config.max_turns,
            github_repo=config.github_repo,
            bot_token_env=config.bot_token_env,
            app_token_env=config.app_token_env,
            local=config.local,
            optional=config.optional,
            context_rollover_tokens=config.context_rollover_tokens,
            patrol_interval=config.patrol_interval,
            claude_timeout=config.claude_timeout,
            runtime=config.runtime,
            codex_model=config.codex_model,
            codex_sandbox=config.codex_sandbox,
            claude_model=config.claude_model,
            openai_model=config.openai_model,
            openai_base_url=config.openai_base_url,
            openai_api_key_env=config.openai_api_key_env,
            openai_api_key=config.openai_api_key,
            reply_language=config.reply_language,
            effort=config.effort,
            skills=(
                "all"
                if config.skills == "all"
                else (
                    tuple(config.skills) if config.skills is not None else None
                )
            ),
            card=config.card,
            owner=config.owner,
            owner_user_id=config.owner_user_id,
            node_id=config.node_id,
            configured_user_id=config.configured_user_id,
            configured_bot_id=config.configured_bot_id,
            workspace_mode=config.workspace_mode,
            worktree_root=config.worktree_root,
            worktree_base_ref=config.worktree_base_ref,
            worktree_max_per_repo=config.worktree_max_per_repo,
            auto_routing=bool(config.auto_routing),
            auto_routing_cache_policy=str(
                getattr(config, "auto_routing_cache_policy", "auto") or "auto"
            ),
            auto_routing_tiers=copy.deepcopy(config.auto_routing_tiers),
            required_inputs=tuple(
                getattr(config, "required_inputs", ()) or ()
            ),
            team_role=str(getattr(config, "team_role", "") or ""),
            proxy=bool(getattr(config, "proxy", False)),
            memory_scope=str(getattr(config, "memory_scope", "own") or "own"),
            mcp_servers=copy.deepcopy(
                getattr(config, "mcp_servers", None) or {}
            ),
        )


@dataclass(frozen=True)
class ExecutionPlan:
    """Immutable scheduling and runtime identity for one Slack activation."""

    config: ExecutionConfig
    config_generation: int
    team_id: str
    channel_id: str
    root_thread_ts: str
    thread_key: str
    active_github_repo: str | None
    execution_path: str
    continuation_identity: str
    openai_client: AsyncOpenAI | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    repo_spec: RepoSpec | None = None
    worktree_plan: WorktreePlan | None = None


@dataclass(frozen=True)
class LogicalAgentConfig:
    """Credential-free team roster entry, present on every participating host."""

    name: str
    slack_user_id: str
    slack_bot_id: str
    owner_user_id: str
    node_id: str
    card: str
    local: bool
    team_role: str = ""
    proxy: bool = False

    @property
    def owner(self) -> str:
        return self.owner_user_id


@dataclass(frozen=True)
class DailyDigestConfig:
    """Per-node daily digest & #agent-bus rollup schedule."""

    enabled: bool = False
    recipient_user_id: str = ""
    member_time: str = "18:25"
    leader_time: str = "18:30"
    timezone: str = "Asia/Tokyo"
    attach_html: bool = True
    write_memory: bool = True


@dataclass(frozen=True)
class TeamSyncConfig:
    """Trusted Leader + Member multi-host team coordination policy."""

    leaders: frozenset[str] = frozenset()
    members: frozenset[str] = frozenset()
    bus_channel: str = ""
    allow_team_dm: bool = False
    confirm_on_commitment: bool = True
    bus_timeout_seconds: int = 90
    daily_digest: DailyDigestConfig = field(default_factory=DailyDigestConfig)

    @property
    def all_human_ids(self) -> frozenset[str]:
        return self.leaders | self.members


@dataclass
class GlobalConfig:
    """Process-level global config."""

    max_agent_rounds: int
    github_repo: str | None
    patrol_channel: str | None
    trusted_feed_bots: set[str] = field(default_factory=set)
    trusted_caller_bots: dict[str, CallerBotPolicy] = field(
        default_factory=dict
    )
    external_callers: dict[str, ExternalCallerPolicy] = field(
        default_factory=dict
    )
    node_id: str = ""
    node_max_concurrency: int = 2
    node_max_queue: int = 10
    logical_agents: list[LogicalAgentConfig] = field(default_factory=list)
    projects: dict[str, ProjectPolicy] = field(default_factory=dict)
    projects_by_channel: dict[str, ProjectPolicy] = field(default_factory=dict)
    admin_user_ids: frozenset[str] = frozenset()
    allowed_user_ids: frozenset[str] = frozenset()
    control_auth_mode: str = "auto"
    control_auth_required: bool = False
    owner_mode: bool = False
    distributed_mode: bool = False
    roster_path: str = ""
    separate_roster: bool = False
    owner_daily_total_token_limits: dict[str, int] = field(
        default_factory=dict
    )
    owner_quota_reservation_tokens: dict[str, int] = field(
        default_factory=dict
    )
    worktree_root: str = ""
    worktree_base_ref: str = ""
    worktree_max_per_repo: int = 0
    team_sync: TeamSyncConfig = field(default_factory=TeamSyncConfig)


@dataclass
class CredentialFreeConfig:
    """Fully normalized config whose semantics do not depend on credentials."""

    agent_fields: dict[str, dict[str, Any]]
    global_config: GlobalConfig
    requested_local: dict[str, bool]


class Roster:
    """In-process name ↔ Slack ID map for all agents."""

    def __init__(self) -> None:
        self._by_name: dict[str, LogicalAgentConfig] = {}
        self._bot_id_to_name: dict[str, str] = {}
        self._user_id_to_name: dict[str, str] = {}

    def add(
        self,
        name: str,
        user_id: str,
        bot_id: str,
        *,
        owner_user_id: str = "",
        node_id: str = "",
        card: str = "",
        local: bool = False,
        team_role: str = "",
        proxy: bool = False,
    ) -> None:
        previous = self._by_name.get(name)
        if previous is not None:
            if previous.slack_bot_id:
                self._bot_id_to_name.pop(previous.slack_bot_id, None)
            if previous.slack_user_id:
                self._user_id_to_name.pop(previous.slack_user_id, None)
            owner_user_id = owner_user_id or previous.owner_user_id
            node_id = node_id or previous.node_id
            card = card or previous.card
            local = local or previous.local
            team_role = team_role or previous.team_role
            proxy = proxy or previous.proxy
        item = LogicalAgentConfig(
            name=name,
            slack_user_id=user_id,
            slack_bot_id=bot_id,
            owner_user_id=owner_user_id,
            node_id=node_id,
            card=card,
            local=local,
            team_role=team_role,
            proxy=proxy,
        )
        self._by_name[name] = item
        if bot_id:
            self._bot_id_to_name[bot_id] = name
        if user_id:
            self._user_id_to_name[user_id] = name

    def replace(self, agents: list[LogicalAgentConfig]) -> None:
        by_name: dict[str, LogicalAgentConfig] = {}
        bot_ids: dict[str, str] = {}
        user_ids: dict[str, str] = {}
        for item in agents:
            if item.name in by_name:
                raise RuntimeError(f"duplicate roster agent name: {item.name}")
            if item.slack_bot_id and item.slack_bot_id in bot_ids:
                raise RuntimeError(
                    f"duplicate roster slack_bot_id: {item.slack_bot_id}"
                )
            if item.slack_user_id and item.slack_user_id in user_ids:
                raise RuntimeError(
                    f"duplicate roster slack_user_id: {item.slack_user_id}"
                )
            by_name[item.name] = item
            if item.slack_bot_id:
                bot_ids[item.slack_bot_id] = item.name
            if item.slack_user_id:
                user_ids[item.slack_user_id] = item.name
        self._by_name = by_name
        self._bot_id_to_name = bot_ids
        self._user_id_to_name = user_ids

    def peer_bot_ids(
        self,
        self_name: str,
        allowed_names: set[str] | frozenset[str] | None = None,
    ) -> set[str]:
        return {
            item.slack_bot_id
            for name, item in self._by_name.items()
            if name != self_name
            and item.slack_bot_id
            and (allowed_names is None or name in allowed_names)
        }

    def name_of_bot_id(self, bot_id: str) -> str | None:
        return self._bot_id_to_name.get(bot_id)

    def name_of_user_id(self, user_id: str) -> str | None:
        return self._user_id_to_name.get(user_id)

    def roster_line(
        self, allowed_names: set[str] | frozenset[str] | None = None
    ) -> str:
        parts = [
            f"{name} = <@{item.slack_user_id}>"
            for name, item in self._by_name.items()
            if item.slack_user_id
            and (allowed_names is None or name in allowed_names)
        ]
        return ", ".join(parts)

    def user_id_of(self, name: str) -> str | None:
        item = self._by_name.get(name)
        return item.slack_user_id if item and item.slack_user_id else None

    def all_user_ids(
        self, allowed_names: set[str] | frozenset[str] | None = None
    ) -> set[str]:
        return {
            item.slack_user_id
            for name, item in self._by_name.items()
            if item.slack_user_id
            and (allowed_names is None or name in allowed_names)
        }

    def owner_of(self, name: str) -> str:
        item = self._by_name.get(name)
        return item.owner_user_id if item else ""

    def team_role_of(self, name: str) -> str:
        item = self._by_name.get(name)
        return item.team_role if item else ""

    def is_proxy(self, name: str) -> bool:
        item = self._by_name.get(name)
        return bool(item.proxy) if item else False

    def proxy_names(self, *, team_role: str | None = None) -> list[str]:
        return [
            name
            for name, item in self._by_name.items()
            if item.proxy
            and (team_role is None or item.team_role == team_role)
        ]

    def entries(self) -> list[LogicalAgentConfig]:
        return list(self._by_name.values())

    def names(self) -> set[str]:
        return set(self._by_name)

    def first_user_id(
        self, allowed_names: set[str] | frozenset[str]
    ) -> str | None:
        for name, item in self._by_name.items():
            if name in allowed_names and item.slack_user_id:
                return item.slack_user_id
        return None
