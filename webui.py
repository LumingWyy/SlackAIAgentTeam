"""Agent config Web UI (local-only).

Run `python webui.py` and open http://127.0.0.1:8765.
- List agents from agents.yaml and token configuration status
- Add agents / edit personas. Writes are atomic (tmp + rename) and serialized by a
  lock; agents.yaml.bak keeps one backup generation. safe_dump re-serializes, so
  YAML comments are lost.
- Saving config triggers a best-effort hot reload of the running multi_app
  (admin POST /reload); adding/removing agents still needs a restart.
- Hot-swaps done from the monitor (model / runtime / effort / reply language) are
  persisted back to agents.yaml so they survive a restart.
- Slack App setup wizard:
  auto-generate manifest -> copy -> create on api.slack.com -> paste tokens -> verify -> save to .env
- Auth tab: Claude OAuth, Codex device login, GitHub device login + GH_TOKEN
  write/import (host keychain does not enter the Docker container)
- Tokens are handled only on 127.0.0.1; external traffic is limited to Slack API verification calls

Security: do not expose on LAN (bind is fixed to 127.0.0.1).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pty
import re
import secrets
import shutil
import sys
import tempfile
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable

import yaml
from aiohttp import ClientSession, web

from control_auth import (
    ControlAuthenticator,
    ControlPrincipal,
    require_slack_human_id,
)
from local_config import ensure_agents_config
from multi_core import (
    canonical_github_repo,
    default_slack_token_env_names,
    github_repo_from_remote,
)

logger = logging.getLogger("webui")

# Empty string is a deliberate "engine default" for these keys — persist it so
# restart does not re-merge team defaults over the user's choice.
_EXPLICIT_EMPTY_KEYS = frozenset(
    {"claude_model", "codex_model", "openai_model", "effort"}
)

BASE_DIR = Path(__file__).resolve().parent
AGENTS_YAML = Path(
    os.environ.get("AGENTS_CONFIG") or BASE_DIR / "agents.yaml"
).expanduser()
ENV_FILE = Path(
    os.environ.get("AGENT_ENV_FILE") or BASE_DIR / ".env"
).expanduser()
MANIFEST_TEMPLATE = BASE_DIR / "slack-app-manifest-agent.yaml"

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")
REQ_INPUT_FIELD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
CALLER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SLACK_BOT_ID_RE = re.compile(r"^B[A-Z0-9]+$")
CALLER_TOKEN_SECRET_RE = re.compile(r"\A[\x21-\x7e]{24,512}\Z")

# Running multi_app admin API (source for monitor / hot-swap model)
ADMIN_BASE = os.environ.get("ADMIN_BASE", "http://127.0.0.1:8766")
CODEX_CONFIG = Path(os.path.expanduser("~/.codex/config.toml"))
CLAUDE_SETTINGS = [
    Path(os.path.expanduser("~/.claude/settings.json")),
    Path(os.path.expanduser("~/.claude.json")),
]

# Claude Code CLI model aliases (--model; always tracks the latest for each family)
CLAUDE_ALIASES = ["default", "fable", "opus", "sonnet", "haiku"]

# reasoning effort choices (per-runtime subsets; "" = engine default)
CLAUDE_EFFORTS = ["", "low", "medium", "high", "xhigh", "max"]
CODEX_EFFORTS = ["", "minimal", "low", "medium", "high", "xhigh"]
OPENAI_EFFORTS = ["", "none", "low", "medium", "high", "xhigh", "max"]
# Built-in catalog for official OpenAI + common CLI Proxy (Grok / Antigravity) models.
# Free-form model ids are always allowed; this list only seeds the dropdown.
OPENAI_MODELS = [
    "",
    "gpt-5.6-sol",
    "grok-4.5",
    "gemini-3.1-pro",
    "gemini-3.5-flash",
    "gemini-3-pro-preview",
]
DEFAULT_OPENAI_MODEL = "gpt-5.6-sol"

# Model list cache ((claude_list, codex_list, source)), reused within TTL
_models_cache: dict[str, Any] = {}
_CONTROL_AUTHORIZATION: ContextVar[str] = ContextVar(
    "webui_control_authorization", default=""
)
_CONTROL_PRINCIPAL_KEY = web.RequestKey(
    "control_principal", ControlPrincipal
)


def _roster_path(raw: dict[str, Any]) -> Path | None:
    configured: Any = os.environ.get("ROSTER_CONFIG") or raw.get("roster")
    if isinstance(configured, dict):
        configured = configured.get("path")
    value = str(configured or "").strip()
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = AGENTS_YAML.parent / path
    return path.resolve()


def _read_roster(raw: dict[str, Any]) -> dict[str, Any]:
    path = _roster_path(raw)
    if path is None:
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise RuntimeError(f"cannot read roster {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise RuntimeError("roster root must be a mapping")
    return loaded


def _roster_entry(
    name: str, raw: dict[str, Any]
) -> dict[str, Any] | None:
    for entry in _read_roster(raw).get("agents") or []:
        if isinstance(entry, dict) and str(entry.get("name") or "") == name:
            return entry
    return None


def _entry_owner(
    entry: dict[str, Any], raw: dict[str, Any] | None = None
) -> str:
    values = {
        str(entry.get(key) or "").strip()
        for key in ("owner", "owner_user_id", "owner_slack_user_id")
        if str(entry.get(key) or "").strip()
    }
    if len(values) > 1:
        raise RuntimeError(
            f"agent {entry.get('name') or '(unknown)'} owner aliases conflict"
        )
    owner = next(iter(values), "")
    if not owner and raw is not None:
        roster_entry = _roster_entry(
            str(entry.get("name") or ""), raw
        )
        if roster_entry is not None:
            owner = str(roster_entry.get("owner") or "").strip()
    if owner:
        require_slack_human_id(
            owner,
            field_name=f"agent {entry.get('name') or '(unknown)'} owner",
        )
    return owner


def _env_node_id() -> str:
    """AGENT_NODE_ID as multi_app sees it: the process env wins over .env."""
    return str(
        os.environ.get("AGENT_NODE_ID")
        or read_env_file().get("AGENT_NODE_ID")
        or ""
    )


def _local_entries(raw: dict[str, Any]) -> list[dict[str, Any]]:
    node_cfg = raw.get("node") or {}
    if not isinstance(node_cfg, dict):
        raise RuntimeError("node must be a mapping")
    node_id = str(node_cfg.get("id") or _env_node_id()).strip()
    separate_roster = _roster_path(raw) is not None
    result: list[dict[str, Any]] = []
    for entry in raw.get("agents") or []:
        if not isinstance(entry, dict):
            raise RuntimeError("each agent entry must be a mapping")
        explicit = entry.get("local") if "local" in entry else None
        if explicit is not None and not isinstance(explicit, bool):
            raise RuntimeError(
                f"agent {entry.get('name')}: local must be a boolean"
            )
        local = True if separate_roster else (
            explicit
            if explicit is not None
            else (
                str(entry.get("node_id") or "").strip() == node_id
                if node_id
                else True
            )
        )
        if local:
            result.append(entry)
    return result


def _build_webui_authenticator(
    raw: dict[str, Any],
    environ: dict[str, str],
) -> ControlAuthenticator:
    roster_raw = _read_roster(raw)
    access_source = roster_raw if roster_raw else raw
    access = access_source.get("access") or {}
    if not isinstance(access, dict):
        raise RuntimeError("access must be a mapping")
    admin_values = access.get(
        "admins", access_source.get("admins")
    ) or []
    if not isinstance(admin_values, list):
        raise RuntimeError("access.admins must be a list")
    admins = {
        require_slack_human_id(item, field_name="access admin")
        for item in admin_values
    }

    security = raw.get("security") or {}
    if not isinstance(security, dict):
        raise RuntimeError("security must be a mapping")
    mode = str(security.get("control_auth") or "auto").strip().lower()
    if mode not in {"auto", "required", "legacy-localhost"}:
        raise RuntimeError(
            "security.control_auth must be auto, required, or "
            "legacy-localhost"
        )

    all_entries = raw.get("agents") or []
    owners_by_name = {
        str(entry.get("name") or ""): _entry_owner(entry, raw)
        for entry in all_entries
        if isinstance(entry, dict)
    }
    owner_mode = any(owners_by_name.values())
    node_cfg = raw.get("node") or {}
    node_id = str(
        (node_cfg.get("id") if isinstance(node_cfg, dict) else "")
        or _env_node_id()
    ).strip()
    local_entries = _local_entries(raw)
    distributed = bool(node_id) or len(local_entries) != len(all_entries)
    if owner_mode or distributed:
        missing = sorted(
            name for name, owner in owners_by_name.items() if not owner
        )
        if missing:
            raise RuntimeError(
                "owner is required for every agent in owner/distributed mode: "
                + ", ".join(missing)
            )
    if distributed and mode == "legacy-localhost":
        raise RuntimeError(
            "distributed mode cannot use legacy-localhost control auth"
        )
    required = mode == "required" or (
        mode == "auto" and (owner_mode or distributed)
    )
    local_owners = {
        _entry_owner(entry, raw)
        for entry in local_entries
        if _entry_owner(entry, raw)
    }
    return ControlAuthenticator.from_environment(
        owner_user_ids=local_owners,
        admin_user_ids=admins,
        required=required,
        environ=environ,
    )


def _principal(request: web.Request | None) -> ControlPrincipal:
    if request is None:
        return ControlPrincipal(user_id="", is_admin=True, legacy=True)
    return request[_CONTROL_PRINCIPAL_KEY]


def _visible_entries(
    request: web.Request | None, raw: dict[str, Any]
) -> list[dict[str, Any]]:
    actor = _principal(request)
    return [
        entry
        for entry in raw.get("agents") or []
        if isinstance(entry, dict)
        and (actor.is_admin or actor.user_id == _entry_owner(entry, raw))
    ]


def _require_agent_access(
    request: web.Request,
    name: str,
    raw: dict[str, Any],
    *,
    allow_admin_create: bool = False,
) -> dict[str, Any] | None:
    entry = next(
        (
            item
            for item in raw.get("agents") or []
            if isinstance(item, dict) and item.get("name") == name
        ),
        None,
    )
    actor = _principal(request)
    if entry is None:
        if actor.is_admin and allow_admin_create:
            return None
        raise web.HTTPForbidden(text="forbidden")
    if not actor.is_admin and actor.user_id != _entry_owner(entry, raw):
        raise web.HTTPForbidden(text="forbidden")
    return entry


# ---------------------------------------------------------------------------
# Storage layer
# ---------------------------------------------------------------------------


# Serializes every read-modify-write of agents.yaml / .env within this process
# (concurrent POSTs would otherwise lose updates between read_yaml and write_yaml)
_CONFIG_LOCK = asyncio.Lock()


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    """Write via a temp file + os.replace so a crash never leaves a torn file.

    mode: chmod applied to the new file; None = keep the existing file's mode
    (0o644 for a new file).
    """
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_yaml() -> dict[str, Any]:
    with open(AGENTS_YAML, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def write_yaml(data: dict[str, Any]) -> None:
    """Write agents.yaml atomically; backup to agents.yaml.bak first (single generation)."""
    if AGENTS_YAML.exists():
        shutil.copy2(AGENTS_YAML, AGENTS_YAML.parent / "agents.yaml.bak")
    text = yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False, default_flow_style=False
    )
    _atomic_write(AGENTS_YAML, text)


def read_env_file() -> dict[str, str]:
    """Parse .env (KEY=VALUE lines; no expansion beyond quotes)."""
    result: dict[str, str] = {}
    if not ENV_FILE.exists():
        return result
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        result[key.strip()] = value.strip().strip("'\"")
    return result


def upsert_env(updates: dict[str, str]) -> None:
    """Update/append .env keys; keep existing lines and comments; backup to .env.bak.

    Atomic write with 0o600 (tokens must never be world-readable, even transiently).
    """
    lines: list[str] = []
    if ENV_FILE.exists():
        shutil.copy2(ENV_FILE, ENV_FILE.parent / ".env.bak")
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        replaced = False
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
                replaced = True
        if not replaced:
            out.append(line)
    if remaining:
        out.append("")
        out.extend(f"{k}={v}" for k, v in remaining.items())
    _atomic_write(ENV_FILE, "\n".join(out) + "\n", mode=0o600)


def token_env_names(
    entry: dict[str, Any], defaults: dict[str, Any] | None = None
) -> tuple[str, str]:
    defaults = defaults or {}
    default_bot, default_app = default_slack_token_env_names(entry["name"])
    bot = (
        entry.get("bot_token_env")
        or defaults.get("bot_token_env")
        or default_bot
    )
    app = (
        entry.get("app_token_env")
        or defaults.get("app_token_env")
        or default_app
    )
    return bot, app


def build_manifest(name: str, description: str) -> str:
    with open(MANIFEST_TEMPLATE, encoding="utf-8") as f:
        manifest = yaml.safe_load(f)
    manifest["display_information"]["name"] = f"Agent ({name})"
    manifest["features"]["bot_user"]["display_name"] = name
    if description:
        agent_view = manifest.get("features", {}).get("agent_view")
        if agent_view is not None:
            agent_view["agent_description"] = description
    return yaml.safe_dump(
        manifest, allow_unicode=True, sort_keys=False, default_flow_style=False
    )


# ---------------------------------------------------------------------------
# Slack token verification
# ---------------------------------------------------------------------------


async def validate_tokens(bot_token: str, app_token: str) -> dict[str, Any]:
    """auth.test verifies xoxb; apps.connections.open verifies xapp. Returns a detail dict."""
    result: dict[str, Any] = {"bot_ok": False, "app_ok": False}
    async with ClientSession() as session:
        if bot_token:
            async with session.post(
                "https://slack.com/api/auth.test",
                headers={"Authorization": f"Bearer {bot_token}"},
            ) as resp:
                data = await resp.json()
            result["bot_ok"] = bool(data.get("ok"))
            result["bot_detail"] = (
                f"{data.get('team', '')} / {data.get('user', '')}"
                if data.get("ok")
                else data.get("error", "unknown")
            )
        if app_token:
            async with session.post(
                "https://slack.com/api/apps.connections.open",
                headers={"Authorization": f"Bearer {app_token}"},
            ) as resp:
                data = await resp.json()
            result["app_ok"] = bool(data.get("ok"))
            result["app_detail"] = (
                "connections:write OK" if data.get("ok") else data.get("error", "unknown")
            )
    return result


# ---------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------


def _resolve_openai_base_url(entry: dict, defaults: dict, env: dict) -> str:
    """Resolve openai_base_url: agent → defaults → .env/process OPENAI_BASE_URL."""
    if "openai_base_url" in entry:
        return str(entry.get("openai_base_url") or "").strip().rstrip("/")
    if "openai_base_url" in defaults:
        return str(defaults.get("openai_base_url") or "").strip().rstrip("/")
    return str(
        env.get("OPENAI_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or ""
    ).strip().rstrip("/")


def _parse_required_inputs_payload(raw_val: Any) -> list[str]:
    if raw_val is None or raw_val == "":
        return []
    if isinstance(raw_val, str):
        tokens = [p.strip() for p in re.split(r"[,\s]+", raw_val) if p.strip()]
    elif isinstance(raw_val, list):
        tokens = [str(p).strip() for p in raw_val if str(p).strip()]
    else:
        raise ValueError("required_inputs must be a list or comma-separated string")
    out: list[str] = []
    for item in tokens:
        if not REQ_INPUT_FIELD_RE.fullmatch(item):
            raise ValueError(f"invalid required_inputs field: {item!r}")
        if item not in out:
            out.append(item)
    return out


def _normalize_agent_required_inputs(
    entry: dict[str, Any], defaults: dict[str, Any]
) -> list[str]:
    src = (
        entry.get("required_inputs")
        if "required_inputs" in entry
        else defaults.get("required_inputs")
    )
    if not isinstance(src, list):
        return []
    out: list[str] = []
    for item in src:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _format_state_gateway_acl(
    raw: dict[str, Any],
    env: dict[str, str],
    *,
    visible_agent_names: set[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ext_out: list[dict[str, Any]] = []
    raw_ext = raw.get("external_callers")
    ext_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_ext, dict):
        for cid, val in raw_ext.items():
            ext_items.append((str(cid).strip().lower(), val if isinstance(val, dict) else {}))
    elif isinstance(raw_ext, list):
        for item in raw_ext:
            if isinstance(item, str):
                ext_items.append((item.strip().lower(), {}))
            elif isinstance(item, dict):
                cid = str(item.get("caller_id") or item.get("id") or "").strip().lower()
                ext_items.append((cid, item))
    for cid, body in ext_items:
        if not cid:
            continue
        allowed = [
            str(a).strip()
            for a in (body.get("allowed_agents") or [])
            if str(a).strip()
        ]
        if visible_agent_names is not None:
            if allowed:
                allowed = [a for a in allowed if a in visible_agent_names]
                if not allowed:
                    continue
            else:
                allowed = sorted(visible_agent_names)
        tok_env = f"SLACK_AGENT_CALLER_TOKEN_{cid.upper()}"
        tok_set = bool(env.get(tok_env) or os.environ.get(tok_env))
        ext_out.append(
            {
                "caller_id": cid,
                "allowed_agents": allowed,
                "description": str(body.get("description") or ""),
                "token_env": tok_env,
                "token_set": tok_set,
            }
        )

    bots_out: list[dict[str, Any]] = []
    raw_bots = raw.get("trusted_caller_bots")
    bot_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_bots, dict):
        for bid, val in raw_bots.items():
            bot_items.append((str(bid).strip(), val if isinstance(val, dict) else {}))
    elif isinstance(raw_bots, list):
        for item in raw_bots:
            if isinstance(item, str):
                bot_items.append((item.strip(), {}))
            elif isinstance(item, dict):
                bid = str(item.get("bot_id") or item.get("id") or "").strip()
                bot_items.append((bid, item))
    for bid, body in bot_items:
        if not bid:
            continue
        allowed = [
            str(a).strip()
            for a in (body.get("allowed_agents") or [])
            if str(a).strip()
        ]
        if visible_agent_names is not None:
            if allowed:
                allowed = [a for a in allowed if a in visible_agent_names]
                if not allowed:
                    continue
            else:
                allowed = sorted(visible_agent_names)
        try:
            max_rounds = int(body.get("max_rounds_per_thread", 4) or 4)
        except (TypeError, ValueError):
            max_rounds = 4
        bots_out.append(
            {
                "bot_id": bid,
                "allowed_agents": allowed,
                "max_rounds_per_thread": max(1, min(50, max_rounds)),
            }
        )
    return ext_out, bots_out


def _gateway_client_hints(*, include_host_paths: bool) -> dict[str, Any]:
    """Client connection metadata for WebUI MCP JSON & A2A curl generators."""
    base_url = (
        str(ADMIN_BASE or "http://127.0.0.1:8766").strip().rstrip("/")
        or "http://127.0.0.1:8766"
    )
    venv_py = BASE_DIR / ".venv" / "bin" / "python"
    if include_host_paths:
        py_cmd = str(venv_py) if venv_py.exists() else sys.executable
        stdio_info: dict[str, Any] = {
            "command": py_cmd,
            "args": [str(BASE_DIR / "multi_app.py"), "--mcp-stdio"],
            "cwd": str(BASE_DIR),
        }
    else:
        stdio_info = {
            "command": "python3",
            "args": ["multi_app.py", "--mcp-stdio"],
        }
    return {
        "gateway_base_url": base_url,
        "mcp_stdio": stdio_info,
    }


async def h_state(request: web.Request) -> web.Response:
    raw = read_yaml()
    env = read_env_file()
    defaults = raw.get("defaults") or {}
    default_runtime = defaults.get("runtime") or "claude"
    global_repo = (raw.get("github") or {}).get("repo")
    default_base_url = _resolve_openai_base_url({}, defaults, env)
    visible_entries = _visible_entries(request, raw)
    agents = []
    for entry in visible_entries:
        bot_env, app_env = token_env_names(entry, defaults)
        openai_key_env = (
            entry.get("openai_api_key_env")
            or defaults.get("openai_api_key_env")
            or "OPENAI_API_KEY"
        )
        base_url = _resolve_openai_base_url(entry, defaults, env)
        if "auto_routing" in entry and entry.get("auto_routing") is not None:
            auto_routing = bool(entry.get("auto_routing"))
        elif (
            "auto_routing" in defaults
            and defaults.get("auto_routing") is not None
        ):
            auto_routing = bool(defaults.get("auto_routing"))
        else:
            auto_routing = False
        cache_policy = str(
            entry.get("auto_routing_cache_policy")
            or defaults.get("auto_routing_cache_policy")
            or "auto"
        ).strip().lower()
        agents.append(
            {
                "name": entry.get("name"),
                "owner": _entry_owner(entry, raw),
                "runtime": entry.get("runtime") or default_runtime,
                "optional": bool(entry.get("optional", False)),
                "auto_routing": auto_routing,
                "auto_routing_cache_policy": cache_policy,
                "auto_routing_tiers": (
                    entry.get("auto_routing_tiers")
                    or defaults.get("auto_routing_tiers")
                    or {}
                ),
                "required_inputs": _normalize_agent_required_inputs(
                    entry, defaults
                ),
                "required_inputs_explicit": _normalize_agent_required_inputs(
                    entry, {}
                ),
                "persona": entry.get("persona") or "",
                "card": entry.get("card") or "",
                "workspace": entry.get("workspace") or "",
                "github_repo_explicit": str(entry.get("github_repo") or ""),
                "github_repo": (
                    entry.get("github_repo")
                    if "github_repo" in entry
                    else defaults.get("github_repo", global_repo)
                )
                or "",
                "allowed_tools": entry.get("allowed_tools"),
                "max_turns": entry.get("max_turns"),
                "bot_env": bot_env,
                "app_env": app_env,
                "bot_set": bool(env.get(bot_env) or os.environ.get(bot_env)),
                "app_set": bool(env.get(app_env) or os.environ.get(app_env)),
                "openai_api_key_env": openai_key_env,
                "openai_api_key_set": bool(
                    env.get(openai_key_env) or os.environ.get(openai_key_env)
                ),
                "openai_base_url": base_url,
            }
        )
    can_edit_acl = _principal_controls_node(request, raw)
    vis_names = (
        None
        if can_edit_acl
        else {str(a.get("name") or "") for a in agents if a.get("name")}
    )
    ext_callers_state, caller_bots_state = _format_state_gateway_acl(
        raw, env, visible_agent_names=vis_names
    )
    return web.json_response(
        {
            "agents": agents,
            "defaults": raw.get("defaults") or {},
            "budget": raw.get("budget") or {},
            "github": raw.get("github") or {},
            "openai_base_url": default_base_url,
            "can_edit_gateway_acl": can_edit_acl,
            "external_callers": ext_callers_state,
            "trusted_caller_bots": caller_bots_state,
            **_gateway_client_hints(include_host_paths=can_edit_acl),
        }
    )


async def h_manifest(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    raw = read_yaml()
    _require_agent_access(request, name, raw)
    persona = ""
    for entry in raw.get("agents") or []:
        if entry.get("name") == name:
            persona = (entry.get("persona") or "").strip().splitlines()
            persona = persona[0] if persona else ""
            break
    manifest = build_manifest(name, persona)
    if request.query.get("format") == "json":
        # For Slack's prefilled create link:
        # https://api.slack.com/apps?new_app=1&manifest_json=<url-encoded>
        return web.json_response({"manifest": yaml.safe_load(manifest)})
    return web.Response(text=manifest, content_type="text/plain")


async def h_validate(request: web.Request) -> web.Response:
    body = await request.json()
    result = await validate_tokens(
        (body.get("bot_token") or "").strip(), (body.get("app_token") or "").strip()
    )
    return web.json_response(result)


async def h_save_tokens(request: web.Request) -> web.Response:
    body = await request.json()
    name = (body.get("name") or "").strip()
    bot_token = (body.get("bot_token") or "").strip()
    app_token = (body.get("app_token") or "").strip()
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    raw = read_yaml()
    _require_agent_access(request, name, raw)
    if not (bot_token.startswith("xoxb-") and app_token.startswith("xapp-")):
        return web.json_response(
            {"ok": False, "error": "token の形式が不正です (xoxb-/xapp-)"}
        )
    check = await validate_tokens(bot_token, app_token)
    if not (check["bot_ok"] and check["app_ok"]):
        return web.json_response({"ok": False, "error": "検証に失敗しました", **check})
    async with _CONFIG_LOCK:
        raw = read_yaml()
        _require_agent_access(request, name, raw)
        entry = next(
            (e for e in raw.get("agents") or [] if e.get("name") == name),
            {"name": name},
        )
        bot_env, app_env = token_env_names(
            entry, raw.get("defaults") or {}
        )
        upsert_env({bot_env: bot_token, app_env: app_token})
    return web.json_response({"ok": True, **check})


async def h_save_agent(request: web.Request) -> web.Response:
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not NAME_RE.match(name):
        return web.json_response(
            {"ok": False, "error": "name は英小文字始まり [a-z0-9_]{1,16}"}
        )
    runtime = (body.get("runtime") or "").strip().lower()
    if runtime and runtime not in {"claude", "codex", "openai"}:
        return web.json_response(
            {
                "ok": False,
                "error": "runtime は claude / codex / openai のみ",
            }
        )
    async with _CONFIG_LOCK:
        raw = read_yaml()
        existing = _require_agent_access(
            request, name, raw, allow_admin_create=True
        )
        actor = _principal(request)
        agents: list[dict[str, Any]] = raw.setdefault("agents", [])
        has_owner_mode = any(
            isinstance(a, dict) and _entry_owner(a, raw) for a in agents
        )
        explicit_owner = ""
        if "owner" in body and str(body.get("owner") or "").strip():
            if not actor.is_admin:
                raise web.HTTPForbidden(text="forbidden")
            try:
                explicit_owner = require_slack_human_id(
                    str(body.get("owner") or ""), field_name="owner"
                )
            except RuntimeError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        entry = existing
        if entry is None:
            entry = {"name": name}
            if explicit_owner:
                entry["owner"] = explicit_owner
            elif has_owner_mode and actor.user_id:
                entry["owner"] = actor.user_id
            agents.append(entry)
        elif explicit_owner:
            entry["owner"] = explicit_owner
        if runtime:
            entry["runtime"] = runtime
        entry["optional"] = bool(body.get("optional", True))
        persona = (body.get("persona") or "").strip()
        if persona:
            entry["persona"] = persona + "\n"
        # Optional L1 teammate card (empty / omitted → omit key → persona first line)
        if "card" in body:
            card = (body.get("card") or "").strip()
            if card:
                entry["card"] = card
            else:
                entry.pop("card", None)
        for key in ("workspace", "max_turns"):
            value = body.get(key)
            if value in (None, ""):
                entry.pop(key, None)
            else:
                entry[key] = int(value) if key == "max_turns" else str(value)
        if "auto_routing" in body:
            entry["auto_routing"] = bool(body.get("auto_routing"))
        if "auto_routing_cache_policy" in body:
            cp = str(body.get("auto_routing_cache_policy") or "").strip().lower()
            if cp:
                entry["auto_routing_cache_policy"] = cp
            else:
                entry.pop("auto_routing_cache_policy", None)
        if "auto_routing_tiers" in body:
            tiers = body.get("auto_routing_tiers")
            if isinstance(tiers, dict) and tiers:
                entry["auto_routing_tiers"] = tiers
            elif tiers in ({}, None, ""):
                entry.pop("auto_routing_tiers", None)
        if "required_inputs" in body:
            try:
                req_in = _parse_required_inputs_payload(body.get("required_inputs"))
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
            if req_in:
                entry["required_inputs"] = req_in
            else:
                entry.pop("required_inputs", None)
        tools = body.get("allowed_tools")
        if isinstance(tools, list) and tools:
            entry["allowed_tools"] = [str(t) for t in tools]
        elif tools in ([], ""):
            entry.pop("allowed_tools", None)
        write_yaml(raw)
    return web.json_response({"ok": True, "reload": await _admin_reload()})


async def h_update_agent_auto_routing(request: web.Request) -> web.Response:
    """Persist per-agent auto_routing in agents.yaml and trigger hot reload."""
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    raw = read_yaml()
    if _require_agent_access(request, name, raw) is None:
        return web.json_response({"ok": False, "error": "unknown agent"}, status=404)
    body = await request.json()
    async with _CONFIG_LOCK:
        raw = read_yaml()
        entry = _require_agent_access(request, name, raw)
        if entry is None:
            return web.json_response({"ok": False, "error": "unknown agent"}, status=404)
        enabled = bool(
            body.get(
                "enabled",
                body.get("auto_routing", entry.get("auto_routing", False)),
            )
        )
        entry["auto_routing"] = enabled
        if "auto_routing_cache_policy" in body or "cache_policy" in body:
            cp = str(
                body.get(
                    "auto_routing_cache_policy", body.get("cache_policy")
                )
                or ""
            ).strip().lower()
            if cp:
                entry["auto_routing_cache_policy"] = cp
            else:
                entry.pop("auto_routing_cache_policy", None)
        if "auto_routing_tiers" in body:
            tiers = body.get("auto_routing_tiers")
            if isinstance(tiers, dict) and tiers:
                entry["auto_routing_tiers"] = tiers
            elif tiers in ({}, None, ""):
                entry.pop("auto_routing_tiers", None)
        write_yaml(raw)
    return web.json_response(
        {
            "ok": True,
            "auto_routing": enabled,
            "auto_routing_cache_policy": entry.get(
                "auto_routing_cache_policy", "auto"
            ),
            "reload": await _admin_reload(),
        }
    )


async def h_update_persona(request: web.Request) -> web.Response:
    """Update an existing agent's persona and optional card; keep other fields."""
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    raw = read_yaml()
    _require_agent_access(request, name, raw)
    body = await request.json()
    persona = (body.get("persona") or "").strip()
    async with _CONFIG_LOCK:
        raw = read_yaml()
        entry = _require_agent_access(request, name, raw)
        if entry is None:
            return web.json_response({"ok": False, "error": "unknown agent"})
        if persona:
            entry["persona"] = persona + "\n"
        else:
            entry.pop("persona", None)
        # card is optional in the body; when provided, write or clear it
        if "card" in body:
            card = (body.get("card") or "").strip()
            if card:
                entry["card"] = card
            else:
                entry.pop("card", None)
        if "required_inputs" in body:
            try:
                req_in = _parse_required_inputs_payload(body.get("required_inputs"))
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
            if req_in:
                entry["required_inputs"] = req_in
            else:
                entry.pop("required_inputs", None)
        write_yaml(raw)
    return web.json_response({"ok": True, "reload": await _admin_reload()})


async def h_update_agent_required_inputs(request: web.Request) -> web.Response:
    """Update an agent's zero-token required_inputs contract and hot reload."""
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    raw = read_yaml()
    if _require_agent_access(request, name, raw) is None:
        return web.json_response({"ok": False, "error": "unknown agent"}, status=404)
    body = await request.json()
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "JSON object required"}, status=400)
    try:
        req_in = _parse_required_inputs_payload(body.get("required_inputs"))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    async with _CONFIG_LOCK:
        raw = read_yaml()
        entry = _require_agent_access(request, name, raw)
        if entry is None:
            return web.json_response({"ok": False, "error": "unknown agent"}, status=404)
        if req_in:
            entry["required_inputs"] = req_in
        else:
            entry.pop("required_inputs", None)
        write_yaml(raw)
    return web.json_response(
        {
            "ok": True,
            "required_inputs": req_in,
            "reload": await _admin_reload(),
        }
    )


async def h_save_gateway_config(request: web.Request) -> web.Response:
    """Persist global external_callers & trusted_caller_bots + optional .env tokens."""
    if not _principal_controls_node(request, read_yaml()):
        raise web.HTTPForbidden(text="forbidden")
    body = await request.json()
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "JSON object required"}, status=400)

    ext_yaml: dict[str, dict[str, Any]] | None = None
    env_updates: dict[str, str] = {}
    generated_tokens: dict[str, str] = {}

    if "external_callers" in body:
        raw_ext = body.get("external_callers")
        if raw_ext is None:
            raw_ext = []
        if not isinstance(raw_ext, list):
            return web.json_response(
                {"ok": False, "error": "external_callers must be a list"},
                status=400,
            )
        ext_yaml = {}
        seen_cids: set[str] = set()
        for item in raw_ext:
            if not isinstance(item, dict):
                return web.json_response(
                    {"ok": False, "error": "each external_callers entry must be an object"},
                    status=400,
                )
            cid = str(item.get("caller_id") or "").strip().lower()
            if not cid or not CALLER_ID_RE.fullmatch(cid):
                return web.json_response(
                    {"ok": False, "error": f"invalid caller_id: {cid!r}"},
                    status=400,
                )
            if cid in seen_cids:
                return web.json_response(
                    {"ok": False, "error": f"duplicate caller_id: {cid!r}"},
                    status=400,
                )
            seen_cids.add(cid)
            raw_allowed = item.get("allowed_agents") or []
            if isinstance(raw_allowed, str):
                raw_allowed = [x.strip() for x in re.split(r"[,\s]+", raw_allowed) if x.strip()]
            if not isinstance(raw_allowed, list):
                return web.json_response(
                    {"ok": False, "error": f"caller {cid}: allowed_agents must be a list"},
                    status=400,
                )
            allowed_clean: list[str] = []
            for ag in raw_allowed:
                ag_name = str(ag).strip()
                if not ag_name:
                    continue
                if not NAME_RE.fullmatch(ag_name):
                    return web.json_response(
                        {"ok": False, "error": f"caller {cid}: invalid agent name {ag_name!r}"},
                        status=400,
                    )
                if ag_name not in allowed_clean:
                    allowed_clean.append(ag_name)
            desc = str(item.get("description") or "").strip()
            pol_dict: dict[str, Any] = {}
            if allowed_clean:
                pol_dict["allowed_agents"] = allowed_clean
            if desc:
                pol_dict["description"] = desc
            ext_yaml[cid] = pol_dict

            tok_env_name = f"SLACK_AGENT_CALLER_TOKEN_{cid.upper()}"
            has_inline_tok = "token" in item and bool(str(item.get("token") or "").strip())
            if item.get("generate_token") is True or has_inline_tok:
                if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9_]{0,63}$", cid):
                    return web.json_response(
                        {
                            "ok": False,
                            "error": f"caller {cid}: use letters, digits, and '_' only when storing a .env token",
                        },
                        status=400,
                    )
            if item.get("generate_token") is True:
                gen_val = f"sat_{secrets.token_urlsafe(28)}"
                env_updates[tok_env_name] = gen_val
                generated_tokens[cid] = gen_val
            elif has_inline_tok:
                tok_val = str(item.get("token") or "").strip()
                if not CALLER_TOKEN_SECRET_RE.fullmatch(tok_val):
                    return web.json_response(
                        {
                            "ok": False,
                            "error": f"caller {cid}: token must be >=24 printable non-whitespace ASCII characters",
                        },
                        status=400,
                    )
                env_updates[tok_env_name] = tok_val

    bots_yaml: dict[str, dict[str, Any]] | None = None
    if "trusted_caller_bots" in body:
        raw_bots = body.get("trusted_caller_bots")
        if raw_bots is None:
            raw_bots = []
        if not isinstance(raw_bots, list):
            return web.json_response(
                {"ok": False, "error": "trusted_caller_bots must be a list"},
                status=400,
            )
        bots_yaml = {}
        seen_bids: set[str] = set()
        for item in raw_bots:
            if not isinstance(item, dict):
                return web.json_response(
                    {"ok": False, "error": "each trusted_caller_bots entry must be an object"},
                    status=400,
                )
            bid = str(item.get("bot_id") or "").strip()
            if not bid or not SLACK_BOT_ID_RE.fullmatch(bid):
                return web.json_response(
                    {"ok": False, "error": f"invalid Slack bot_id (expected B[A-Z0-9]+): {bid!r}"},
                    status=400,
                )
            if bid in seen_bids:
                return web.json_response(
                    {"ok": False, "error": f"duplicate Slack bot_id: {bid!r}"},
                    status=400,
                )
            seen_bids.add(bid)
            raw_allowed = item.get("allowed_agents") or []
            if isinstance(raw_allowed, str):
                raw_allowed = [x.strip() for x in re.split(r"[,\s]+", raw_allowed) if x.strip()]
            if not isinstance(raw_allowed, list):
                return web.json_response(
                    {"ok": False, "error": f"bot {bid}: allowed_agents must be a list"},
                    status=400,
                )
            allowed_clean = []
            for ag in raw_allowed:
                ag_name = str(ag).strip()
                if not ag_name:
                    continue
                if not NAME_RE.fullmatch(ag_name):
                    return web.json_response(
                        {"ok": False, "error": f"bot {bid}: invalid agent name {ag_name!r}"},
                        status=400,
                    )
                if ag_name not in allowed_clean:
                    allowed_clean.append(ag_name)
            try:
                rounds = int(item.get("max_rounds_per_thread", 4))
            except (TypeError, ValueError):
                return web.json_response(
                    {"ok": False, "error": f"bot {bid}: max_rounds_per_thread must be an integer"},
                    status=400,
                )
            if rounds < 1 or rounds > 50:
                return web.json_response(
                    {"ok": False, "error": f"bot {bid}: max_rounds_per_thread must be between 1 and 50"},
                    status=400,
                )
            pol_dict = {"max_rounds_per_thread": rounds}
            if allowed_clean:
                pol_dict["allowed_agents"] = allowed_clean
            bots_yaml[bid] = pol_dict

    async with _CONFIG_LOCK:
        raw = read_yaml()
        if not _principal_controls_node(request, raw):
            raise web.HTTPForbidden(text="forbidden")
        if ext_yaml is not None:
            if ext_yaml:
                raw["external_callers"] = ext_yaml
            else:
                raw.pop("external_callers", None)
        if bots_yaml is not None:
            if bots_yaml:
                raw["trusted_caller_bots"] = bots_yaml
            else:
                raw.pop("trusted_caller_bots", None)
        write_yaml(raw)
        if env_updates:
            upsert_env(env_updates)
        env_after = read_env_file()
        ext_state, bots_state = _format_state_gateway_acl(
            raw, env_after, visible_agent_names=None
        )

    reload_res = await _admin_reload()
    ct_info = (
        reload_res.get("caller_tokens")
        if isinstance(reload_res, dict)
        else None
    )
    caller_tokens_reloaded = bool(
        env_updates
        and isinstance(reload_res, dict)
        and reload_res.get("ok")
        and isinstance(ct_info, dict)
        and ct_info.get("reloaded") is True
    )
    return web.json_response(
        {
            "ok": True,
            "external_callers": ext_state,
            "trusted_caller_bots": bots_state,
            "generated_tokens": generated_tokens,
            "caller_tokens_reloaded": caller_tokens_reloaded,
            "token_restart_hint": bool(
                env_updates and not caller_tokens_reloaded
            ),
            **_gateway_client_hints(include_host_paths=True),
            "reload": reload_res,
        }
    )


async def _inspect_workspace(path: str) -> dict[str, Any]:
    """Git facts about a local directory: is it a repo, its branch and origin."""
    rc, out, _err = await _run(
        ["git", "-C", path, "rev-parse", "--is-inside-work-tree"], timeout=10
    )
    if rc != 0 or out.strip() != "true":
        return {"git": False, "branch": "", "origin_repo": ""}
    # symbolic-ref also names the unborn branch of a repo with no commits yet
    rc, out, _err = await _run(
        ["git", "-C", path, "symbolic-ref", "--quiet", "--short", "HEAD"], timeout=10
    )
    branch = out.strip() if rc == 0 else ""
    rc, out, _err = await _run(
        ["git", "-C", path, "remote", "get-url", "origin"], timeout=10
    )
    origin = out.strip() if rc == 0 else ""
    return {
        "git": True,
        "branch": branch,
        "origin_repo": (github_repo_from_remote(origin) or "") if origin else "",
    }


# Folder picking for the workspace editor. A browser cannot hand back an
# absolute directory path, so the local console either shows the OS folder
# dialog itself or lists directories for an in-page browser.
_PICK_LOCK = asyncio.Lock()
_DIR_LIST_LIMIT = 300
_MAC_PICK_SCRIPT = (
    "on run argv",
    "tell application (path to frontmost application as text)",
    "activate",
    "set picked to choose folder with prompt (item 2 of argv) "
    "default location (POSIX file (item 1 of argv))",
    "end tell",
    "return POSIX path of picked",
    "end run",
)


def _home_dir() -> str:
    return os.path.realpath(os.path.expanduser("~"))


def _display_path(path: str) -> str:
    """``~/…`` for paths under the home directory, as agents.yaml writes them."""
    home = _home_dir()
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _start_dir(raw: str) -> str:
    """An existing directory to open a picker at (falls back to home)."""
    candidate = os.path.realpath(os.path.expanduser(str(raw or "").strip() or "~"))
    while candidate and not os.path.isdir(candidate):
        parent = os.path.dirname(candidate)
        if parent == candidate:
            break
        candidate = parent
    return candidate if os.path.isdir(candidate) else _home_dir()


def _folder_dialog_argv(start: str, prompt: str) -> list[str] | None:
    """Command that shows the OS folder dialog, or None when there is none."""
    if sys.platform == "darwin" and shutil.which("osascript"):
        argv = ["osascript"]
        for line in _MAC_PICK_SCRIPT:
            argv += ["-e", line]
        return argv + [start, prompt]
    if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
        if shutil.which("zenity"):
            return ["zenity", "--file-selection", "--directory",
                    f"--title={prompt}", f"--filename={start}/"]
        if shutil.which("kdialog"):
            return ["kdialog", "--getexistingdirectory", start, "--title", prompt]
    return None


async def h_pick_dir(request: web.Request) -> web.Response:
    """Show the OS folder dialog on this machine and return the chosen path."""
    body = await request.json() if request.can_read_body else {}
    start = _start_dir(str((body or {}).get("start") or ""))
    argv = _folder_dialog_argv(start, "Choose the agent workspace")
    if argv is None:
        return web.json_response({"ok": False, "error": "unavailable"})
    if _PICK_LOCK.locked():
        return web.json_response({"ok": False, "error": "busy"})
    async with _PICK_LOCK:
        rc, out, _err = await _run(argv, timeout=300)
    path = out.strip().rstrip(os.sep) or ""
    if rc != 0 or not path:
        # cancel (osascript -128 / zenity 1) or timeout
        return web.json_response({"ok": False, "error": "cancelled"})
    path = os.path.realpath(path)
    return web.json_response({"ok": True, "path": _display_path(path)})


async def h_list_dirs(request: web.Request) -> web.Response:
    """Subdirectories of one directory under home, for the in-page browser.

    Names only, never file contents; hidden directories are skipped and
    anything outside the home directory is refused.
    """
    home = _home_dir()
    path = os.path.realpath(os.path.expanduser(request.query.get("path") or "~"))
    if path != home and not path.startswith(home + os.sep):
        return web.json_response({"ok": False, "error": "outside home directory"})
    if not os.path.isdir(path):
        return web.json_response({"ok": False, "error": "directory does not exist"})
    dirs: list[dict[str, Any]] = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                    continue
                dirs.append(
                    {
                        "name": entry.name,
                        "path": _display_path(entry.path),
                        "git": os.path.exists(os.path.join(entry.path, ".git")),
                    }
                )
    except OSError:
        return web.json_response({"ok": False, "error": "directory is not readable"})
    dirs.sort(key=lambda item: item["name"].lower())
    parent = os.path.dirname(path)
    return web.json_response(
        {
            "ok": True,
            "path": _display_path(path),
            "parent": _display_path(parent) if path != home else "",
            "git": os.path.exists(os.path.join(path, ".git")),
            "dirs": dirs[:_DIR_LIST_LIMIT],
            "truncated": len(dirs) > _DIR_LIST_LIMIT,
            "picker": _folder_dialog_argv(path, "") is not None,
        }
    )


_REPO_LIST_LIMIT = 200


async def _gh_status() -> dict[str, Any]:
    """Whether this machine has gh and which account it is signed in as."""
    rc, out, err = await _run(["gh", "api", "user", "--jq", ".login"], timeout=15)
    if rc == -1 and err.endswith("not found"):
        return {"installed": False, "logged_in": False, "login": ""}
    login = out.strip() if rc == 0 else ""
    return {"installed": True, "logged_in": bool(login), "login": login}


async def h_github_status(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, **await _gh_status()})


def _gh_error(err: str, rc: int) -> str:
    if rc == -1:
        return "gh is not installed or timed out"
    line = (err or "").strip().splitlines()
    return (line[-1] if line else "gh failed")[:200]


async def h_github_repos(request: web.Request) -> web.Response:
    """Repositories the local gh account can see, for the repo picker.

    ``owner`` picks a user/org (default: the signed-in user); the response
    also lists the owners to switch between.
    """
    gh = await _gh_status()
    if not gh["logged_in"]:
        return web.json_response({"ok": False, "gh": gh,
            "error": "gh is not installed" if not gh["installed"] else "gh is not signed in"})
    login = gh["login"]
    rc, out, _err = await _run(
        ["gh", "api", "user/orgs", "--jq", ".[].login"], timeout=15
    )
    owners = [login] + (
        [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []
    )
    owner = str(request.query.get("owner") or login).strip()
    if owner not in owners:
        return web.json_response({"ok": False, "error": "unknown owner", "owners": owners})
    rc, out, err = await _run(
        [
            "gh", "repo", "list", owner,
            "--limit", str(_REPO_LIST_LIMIT),
            "--json", "nameWithOwner,description,isPrivate,isArchived,updatedAt",
        ],
        timeout=30,
    )
    if rc != 0:
        return web.json_response(
            {"ok": False, "error": _gh_error(err, rc), "owners": owners, "owner": owner}
        )
    try:
        items = json.loads(out or "[]")
    except ValueError:
        return web.json_response({"ok": False, "error": "gh returned malformed JSON"})
    repos = [
        {
            "name": str(item.get("nameWithOwner") or ""),
            "description": str(item.get("description") or "")[:200],
            "private": bool(item.get("isPrivate")),
            "archived": bool(item.get("isArchived")),
            "updated": str(item.get("updatedAt") or ""),
        }
        for item in items
        if isinstance(item, dict) and item.get("nameWithOwner")
    ]
    repos.sort(key=lambda repo: repo["updated"], reverse=True)
    return web.json_response(
        {"ok": True, "owner": owner, "owners": owners, "repos": repos}
    )


async def h_github_create_repo(request: web.Request) -> web.Response:
    """Create one GitHub repository (private unless asked) with the local gh."""
    body = await request.json()
    try:
        repo = canonical_github_repo(str(body.get("repo") or "").strip())
    except ValueError:
        return web.json_response({"ok": False, "error": "repo must be OWNER/REPO"})
    visibility = "--public" if body.get("public") else "--private"
    rc, out, err = await _run(["gh", "repo", "create", repo, visibility], timeout=60)
    if rc != 0:
        return web.json_response({"ok": False, "error": _gh_error(err, rc)})
    url = next(
        (line.strip() for line in out.splitlines() if line.strip().startswith("https://")),
        f"https://github.com/{repo}",
    )
    return web.json_response({"ok": True, "repo": repo, "url": url})


async def _repo_reachable(repo: str) -> bool | None:
    """Whether the local gh account can see ``repo``; None when unknown."""
    if not repo:
        return None
    rc, _out, _err = await _run(
        ["gh", "repo", "view", repo, "--json", "nameWithOwner"], timeout=15
    )
    if rc == -1:  # gh missing or timed out
        return None
    return rc == 0


async def h_update_workspace(request: web.Request) -> web.Response:
    """Check (``dry_run``) or save one agent's local workspace and GitHub repo.

    ``github_repo`` omitted leaves the setting alone; an empty string clears
    the agent's own value so it inherits defaults / github.repo again. The
    response reports what the directory's git origin points at, and whether
    it disagrees with the effective repo (preflight would disable GitHub).
    """
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    raw = read_yaml()
    if _require_agent_access(request, name, raw) is None:
        return web.json_response({"ok": False, "error": "unknown agent"})
    body = await request.json()
    workspace = str(body.get("workspace") or "").strip()
    if not workspace:
        return web.json_response({"ok": False, "error": "workspace is required"})
    expanded = os.path.expanduser(workspace)
    if not os.path.isabs(expanded):
        return web.json_response(
            {"ok": False, "error": "use an absolute path or ~/…"}
        )
    path = os.path.realpath(expanded)
    if not os.path.isdir(path):
        return web.json_response(
            {"ok": False, "error": "directory does not exist", "path": path}
        )
    repo_given = "github_repo" in body
    repo = str(body.get("github_repo") or "").strip()
    if repo:
        try:
            repo = canonical_github_repo(repo)
        except ValueError:
            return web.json_response(
                {"ok": False, "error": "github_repo must be OWNER/REPO"}
            )
    entry = _require_agent_access(request, name, raw) or {}
    defaults = raw.get("defaults") or {}
    inherited = str(
        defaults.get("github_repo", (raw.get("github") or {}).get("repo")) or ""
    )
    if repo_given:
        effective = repo or inherited
    else:
        effective = str(entry.get("github_repo") or inherited)
    facts, gh = await asyncio.gather(_inspect_workspace(path), _gh_status())
    # an unsigned gh cannot see any repo: report that, not "repo unreachable"
    reachable = await _repo_reachable(effective) if gh["logged_in"] else None
    result: dict[str, Any] = {
        "ok": True,
        "path": path,
        **facts,
        "gh": gh,
        "github_repo": effective,
        "repo_reachable": reachable,
        "mismatch": bool(
            facts["origin_repo"]
            and effective
            and facts["origin_repo"].lower() != effective.lower()
        ),
    }
    if body.get("dry_run"):
        return web.json_response(result)
    async with _CONFIG_LOCK:
        raw = read_yaml()
        entry = _require_agent_access(request, name, raw)
        if entry is None:
            return web.json_response({"ok": False, "error": "unknown agent"})
        entry["workspace"] = workspace
        if repo_given:
            if repo:
                entry["github_repo"] = repo
            else:
                entry.pop("github_repo", None)
        write_yaml(raw)
    result["reload"] = await _admin_reload()
    return web.json_response(result)


def _anthropic_key() -> str:
    """Get a usable ANTHROPIC_API_KEY from the environment or .env (comment lines ignored)."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key.startswith("sk-ant-"):
        return key
    env = read_env_file()
    key = (env.get("ANTHROPIC_API_KEY") or "").strip()
    return key if key.startswith("sk-ant-") else ""


def _read_claude_current() -> str:
    """Read Claude Code current default model from ~/.claude/settings.json (e.g. claude-fable-5[1m])."""
    for path in CLAUDE_SETTINGS:
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                model = (data.get("model") or "").strip() if isinstance(data, dict) else ""
                if model:
                    return model
        except (OSError, ValueError):
            continue
    return ""


def _dedup(seq: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


async def _fetch_claude_models() -> tuple[list[str], str, str]:
    """Return (model candidates [empty string first], source label, current default model).

    Current default = model from ~/.claude/settings.json (used when agent model is empty).
    Candidates = current default + CLI aliases (fable/opus/sonnet/haiku) + (if key) Anthropic /v1/models.
    """
    current = _read_claude_current()
    base = _dedup([""] + ([current] if current else []) + CLAUDE_ALIASES)
    key = _anthropic_key()
    if key:
        try:
            async with ClientSession() as session:
                async with session.get(
                    "https://api.anthropic.com/v1/models?limit=100",
                    headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                    timeout=8,
                ) as resp:
                    data = await resp.json()
            ids = [m["id"] for m in data.get("data", []) if m.get("id")]
            if ids:
                return _dedup(base + ids), "settings.json + Anthropic API", current
        except Exception:
            pass
    src = "~/.claude/settings.json + CLI aliases" if current else "CLI aliases (API key not set)"
    return base, src, current


def _read_codex_config() -> tuple[str, str, dict[str, str]]:
    """Read ~/.codex/config.toml: return (current model, current effort, migration map old->new)."""
    model = effort = ""
    migrations: dict[str, str] = {}
    try:
        if CODEX_CONFIG.exists():
            text = CODEX_CONFIG.read_text(encoding="utf-8")
            m = re.search(r'(?m)^\s*model\s*=\s*"([^"]+)"', text)
            model = m.group(1) if m else ""
            e = re.search(
                r'(?m)^\s*model_reasoning_effort\s*=\s*"([^"]+)"', text
            )
            effort = e.group(1) if e else ""
            # [notice.model_migrations] section: "old" = "new"
            seg = re.search(
                r"\[notice\.model_migrations\](.*?)(?:\n\[|\Z)", text, re.S
            )
            if seg:
                for old, new in re.findall(
                    r'"?([\w.\-]+)"?\s*=\s*"([^"]+)"', seg.group(1)
                ):
                    migrations[old] = new
    except OSError:
        pass
    return model, effort, migrations


def _codex_models() -> tuple[list[str], str, str]:
    """Return (candidates [incl. empty string], source, current default).

    Accuracy: only real info from config -- current model + migration map **target** models
    (deprecated old names are omitted; if selected, codex migrates automatically).
    """
    model, _effort, migrations = _read_codex_config()
    source = "~/.codex/config.toml" if model else "builtin"
    # Prefer migration targets (new models); drop deprecated old names
    targets = list(dict.fromkeys(migrations.values()))
    candidates = ([model] if model else []) + targets
    # Drop old names deprecated by migration
    candidates = [c for c in candidates if c not in migrations]
    merged = _dedup([""] + candidates)
    return merged, source, model


def _codex_default_effort() -> str:
    _model, effort, _mig = _read_codex_config()
    return effort


async def _fetch_openai_compatible_models(
    base_url: str, api_key: str = ""
) -> tuple[list[str], str]:
    """GET {base_url}/models from an OpenAI-compatible endpoint (CLI Proxy).

    Returns (model_ids, source_label). On failure returns ([], "").
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return [], ""
    url = f"{base}/models"
    headers: dict[str, str] = {}
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with ClientSession() as session:
            async with session.get(
                url, headers=headers, timeout=5
            ) as resp:
                if resp.status >= 400:
                    logger.debug(
                        "openai-compatible /models %s -> %s", url, resp.status
                    )
                    return [], ""
                data = await resp.json(content_type=None)
    except Exception as exc:  # noqa: BLE001 — best-effort catalog enrich
        logger.debug("openai-compatible /models failed for %s: %s", url, exc)
        return [], ""
    ids: list[str] = []
    items = data.get("data") if isinstance(data, dict) else None
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                mid = str(item.get("id") or "").strip()
                if mid:
                    ids.append(mid)
            elif isinstance(item, str) and item.strip():
                ids.append(item.strip())
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, str) and item.strip():
                ids.append(item.strip())
            elif isinstance(item, dict):
                mid = str(item.get("id") or "").strip()
                if mid:
                    ids.append(mid)
    # De-dupe preserving order
    seen: set[str] = set()
    ordered: list[str] = []
    for mid in ids:
        if mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    source = f"proxy {base}"
    return ordered, source


def _openai_api_key_for_models(env: dict) -> str:
    """Pick a key for proxy /models (env file or process env)."""
    for name in (
        "OPENAI_API_KEY",
        "CLIPROXY_API_KEY",
    ):
        val = (env.get(name) or os.environ.get(name) or "").strip()
        if val:
            return val
    return ""


async def h_models(request: web.Request) -> web.Response:
    """Model candidates for UI dropdowns -- prefer real sources, fall back on failure, 60s cache."""
    import time as _t

    now = _t.monotonic()
    actor = _principal(request)
    use_shared_cache = actor.is_admin
    if (
        use_shared_cache
        and _models_cache
        and now - _models_cache.get("t", 0) < 60
    ):
        return web.json_response(_models_cache["payload"])
    claude, claude_src, claude_cur = await _fetch_claude_models()
    codex, codex_src, codex_cur = _codex_models()

    env = read_env_file()
    raw = read_yaml()
    visible = _visible_entries(request, raw)
    defaults = raw.get("defaults") or {}
    base_url = _resolve_openai_base_url({}, defaults, env)
    # Also try first agent-level base_url if defaults empty
    if not base_url:
        for entry in visible:
            base_url = _resolve_openai_base_url(entry, defaults, env)
            if base_url:
                break
    proxy_models, proxy_src = await _fetch_openai_compatible_models(
        base_url, _openai_api_key_for_models(env)
    )
    openai_list: list[str] = []
    seen_m: set[str] = set()
    for mid in OPENAI_MODELS + proxy_models:
        if mid not in seen_m:
            seen_m.add(mid)
            openai_list.append(mid)
    openai_src = (
        f"{proxy_src} + built-in" if proxy_src else "OpenAI / CLI Proxy catalog"
    )

    payload = {
        "claude": claude,
        "codex": codex,
        "openai": openai_list,
        "sources": {
            "claude": claude_src,
            "codex": codex_src,
            "openai": openai_src,
        },
        "current": {
            "claude": claude_cur,
            "codex": codex_cur,
            "openai": DEFAULT_OPENAI_MODEL,
        },
        "efforts": {
            "claude": CLAUDE_EFFORTS,
            "codex": CODEX_EFFORTS,
            "openai": OPENAI_EFFORTS,
        },
        "effort_default": {
            "claude": "",
            "codex": _codex_default_effort(),
            "openai": "",
        },
        "openai_base_url": base_url,
    }
    if use_shared_cache:
        _models_cache["t"] = now
        _models_cache["payload"] = payload
    return web.json_response(payload)


async def h_live_state(request: web.Request) -> web.Response:
    """Proxy the running multi_app /state (live monitor data source).

    When disconnected return online=False so the UI shows offline rather than an error.
    """
    try:
        authorization = _CONTROL_AUTHORIZATION.get()
        headers = (
            {"Authorization": authorization}
            if authorization
            else None
        )
        async with ClientSession() as session:
            async with session.get(
                f"{ADMIN_BASE}/state",
                headers=headers,
                timeout=3,
            ) as resp:
                payload = await resp.json()
                # Keep owner isolation at both control-plane hops. The runtime
                # API already scopes /state, but the WebUI must not become a
                # cross-owner disclosure path if an older/misconfigured
                # upstream returns a broader payload.
                actor = _principal(request)
                if (
                    isinstance(payload, dict)
                    and not actor.is_admin
                    and not actor.legacy
                ):
                    agents = payload.get("agents")
                    own_agent_names: set[str] = set()
                    if isinstance(agents, list):
                        scoped_agents = [
                            item
                            for item in agents
                            if isinstance(item, dict)
                            and item.get("owner") == actor.user_id
                        ]
                        payload["agents"] = scoped_agents
                        own_agent_names = {
                            str(item.get("name") or "")
                            for item in scoped_agents
                            if item.get("name")
                        }
                    usage = payload.get("owner_usage")
                    if isinstance(usage, dict):
                        own = usage.get(actor.user_id)
                        payload["owner_usage"] = (
                            {actor.user_id: own}
                            if isinstance(own, dict)
                            else {}
                        )
                    worktrees = payload.get("worktrees")
                    if isinstance(worktrees, list):
                        payload["worktrees"] = [
                            item
                            for item in worktrees
                            if isinstance(item, dict)
                            and item.get("owner") == actor.user_id
                        ]
                    gateway = payload.get("gateway")
                    if isinstance(gateway, dict):
                        payload["gateway"] = _scope_gateway_payload(
                            gateway,
                            owner_id=actor.user_id,
                            own_agent_names=own_agent_names,
                        )
                return web.json_response(payload)
    except Exception:
        return web.json_response(
            {
                "online": False,
                "agents": [],
                "owner_usage": {},
                "worktrees": [],
                "gateway": {
                    "retained_tasks": 0,
                    "total_calls": 0,
                    "active_tasks": 0,
                    "by_transport": {"a2a": 0, "mcp": 0, "external_bot": 0},
                    "by_state": {},
                    "tasks": [],
                },
            }
        )


ISSUES_CACHE_TTL_SECONDS = 30.0
# "Refresh now" skips the cache, but never re-runs gh more often than this.
ISSUES_MIN_REFRESH_SECONDS = 5.0
ISSUES_CACHE_MAX = 64
_issues_cache: dict[str, Any] = {}
# cache key -> the gh fetch already running for it (singleflight)
_issues_inflight: dict[str, asyncio.Future] = {}


def _configured_github_repos(
    raw: dict[str, Any],
    entries: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return distinct effective per-agent repos in deterministic order."""
    defaults = raw.get("defaults") or {}
    global_repo = (raw.get("github") or {}).get("repo")
    repos: list[str] = []
    for entry in (
        raw.get("agents") or [] if entries is None else entries
    ):
        if not isinstance(entry, dict):
            continue
        if "github_repo" in entry:
            value = entry.get("github_repo")
        elif "github_repo" in defaults:
            value = defaults.get("github_repo")
        else:
            value = global_repo
        if not value:
            continue
        repo = canonical_github_repo(str(value))
        if repo not in repos:
            repos.append(repo)
    return repos


async def _kill_and_reap_subprocess(proc: Any) -> None:
    """Kill a child if still running and always wait away its process handle."""
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def _finish_subprocess_cleanup(proc: Any) -> None:
    """Shield process reaping from request cancellation and loop shutdown."""
    cleanup_coro = _kill_and_reap_subprocess(proc)
    try:
        cleanup = asyncio.create_task(cleanup_coro)
    except BaseException:
        cleanup_coro.close()
        while True:
            try:
                await _kill_and_reap_subprocess(proc)
                return
            except asyncio.CancelledError:
                continue
            except BaseException:
                logger.warning(
                    "failed inline subprocess reap", exc_info=True
                )
                return
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    try:
        cleanup.result()
    except BaseException:
        logger.warning("failed to reap subprocess", exc_info=True)


async def _gh_issues(repo: str) -> tuple[list[dict], str]:
    """`gh issue list` for open issues (task board). Returns (issues, error)."""
    import asyncio

    proc = await asyncio.create_subprocess_exec(
        "gh", "issue", "list", "--repo", repo, "--state", "open",
        "--limit", "30", "--json", "number,title,state,labels,assignees,url",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=10)
    except BaseException as exc:
        await _finish_subprocess_cleanup(proc)
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return [], "gh issue list timeout"
        raise
    if proc.returncode != 0:
        return [], (err.decode(errors="replace").strip() or "gh error")
    try:
        raw = json.loads(out.decode(errors="replace") or "[]")
    except ValueError:
        return [], "failed to parse gh output"
    issues = [
        {
            "number": it.get("number"),
            "title": it.get("title") or "",
            "url": it.get("url") or "",
            "labels": [lb.get("name") for lb in (it.get("labels") or [])],
            "assignees": [a.get("login") for a in (it.get("assignees") or [])],
        }
        for it in raw
    ]
    return issues, ""


def _starts_on_this_node(
    entry: dict[str, Any],
    defaults: dict[str, Any],
    env: dict[str, str],
    local_names: set[str],
) -> bool:
    """Whether multi_app on this node would start ``entry`` (mirrors startup).

    Remote entries never run here; an optional entry is skipped when a Slack
    token, or an OpenAI runtime's key / base URL, is missing.
    """
    if entry.get("name") not in local_names:
        return False
    if not entry.get("optional"):
        return True

    def present(name: str) -> bool:
        return bool(env.get(name) or os.environ.get(name))

    if not all(present(name) for name in token_env_names(entry, defaults)):
        return False
    runtime = str(
        entry.get("runtime") or defaults.get("runtime") or "claude"
    ).strip().lower()
    if runtime != "openai":
        return True
    key_env = (
        entry.get("openai_api_key_env")
        or defaults.get("openai_api_key_env")
        or "OPENAI_API_KEY"
    )
    return present(key_env) or bool(
        _resolve_openai_base_url(entry, defaults, env)
    )


async def _fetch_issues_payload(repos: list[str]) -> dict[str, Any]:
    import time as _t

    results = await asyncio.gather(*(_gh_issues(repo) for repo in repos))
    issues: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for repo, (repo_issues, error) in zip(repos, results):
        issues.extend({**issue, "repo": repo} for issue in repo_issues)
        if error:
            errors.append({"repo": repo, "error": error})
    return {
        "repo": ", ".join(repos),
        "repos": repos,
        "issues": issues,
        "error": "; ".join(f"{e['repo']}: {e['error']}" for e in errors),
        "errors": errors,
        "fetched_at": int(_t.time()),
    }


async def h_issues(request: web.Request) -> web.Response:
    """Monitor open issues across the repos of agents this node runs (30s cache).

    ``?refresh=1`` bypasses the cache (at most every 5s). One repo failing
    never hides the others: ``errors`` lists each failure next to the issues.
    """
    import time as _t

    try:
        raw = read_yaml()
        defaults = raw.get("defaults") or {}
        env = read_env_file()
        local_names = {entry.get("name") for entry in _local_entries(raw)}
        entries = [
            entry
            for entry in _visible_entries(request, raw)
            if _starts_on_this_node(entry, defaults, env, local_names)
        ]
        repos = _configured_github_repos(raw, entries)
    except (ValueError, RuntimeError) as exc:
        return web.json_response(
            {"repo": "", "repos": [], "issues": [], "error": str(exc)}
        )
    if not repos:
        return web.json_response(
            {
                "repo": "",
                "repos": [],
                "issues": [],
                "error": "no agent github_repo configured",
            }
        )
    now = _t.monotonic()
    expired = [
        key
        for key, value in _issues_cache.items()
        if now - float(value.get("t") or 0) >= ISSUES_CACHE_TTL_SECONDS
    ]
    for key in expired:
        _issues_cache.pop(key, None)
    cache_key = "\0".join(repos)
    c = _issues_cache.get(cache_key)
    refresh = request is not None and request.query.get("refresh") == "1"
    max_age = ISSUES_MIN_REFRESH_SECONDS if refresh else ISSUES_CACHE_TTL_SECONDS
    if c and now - c["t"] < max_age:
        return web.json_response(c["payload"])
    if not shutil.which("gh"):
        return web.json_response(
            {
                "repo": ", ".join(repos),
                "repos": repos,
                "issues": [],
                "error": "gh not installed",
            }
        )
    # Requests that miss the cache together (several pages, auto refresh and
    # "refresh now") share one fetch instead of each running gh per repo.
    inflight = _issues_inflight.get(cache_key)
    if inflight is None:
        inflight = asyncio.ensure_future(_fetch_issues_payload(repos))
        _issues_inflight[cache_key] = inflight

        def _done(future: asyncio.Future, key: str = cache_key) -> None:
            if _issues_inflight.get(key) is future:
                _issues_inflight.pop(key, None)

        inflight.add_done_callback(_done)
    # shield: one client going away must not cancel the fetch the others await
    payload = await asyncio.shield(inflight)
    _issues_cache[cache_key] = {"t": now, "payload": payload}
    while len(_issues_cache) > ISSUES_CACHE_MAX:
        oldest = min(
            _issues_cache,
            key=lambda key: float(_issues_cache[key].get("t") or 0),
        )
        _issues_cache.pop(oldest, None)
    return web.json_response(payload)


CHANNEL_RULES_TEMPLATE = BASE_DIR / "channel-rules-template.md"


async def h_channel_rules(request: web.Request) -> web.Response:
    """Shared channel-rules template (Slack topic/purpose); fills in the repo.

    The repo is the one the agents actually use (per-agent github_repo, else
    the shared default), filled in only when that is a single repo.
    """
    try:
        text = CHANNEL_RULES_TEMPLATE.read_text(encoding="utf-8")
    except OSError:
        return web.json_response({"template": "", "error": "template not found"})
    raw = read_yaml()
    try:
        repos = _configured_github_repos(raw, _visible_entries(request, raw))
    except ValueError:
        repos = []
    repo = repos[0] if len(repos) == 1 else ""
    if repo:
        text = text.replace("{{OWNER/REPO}}", repo)
    return web.json_response({"template": text, "repo": repo, "error": ""})


async def _admin_post(
    path: str, body: dict, *, timeout: float = 5
) -> tuple[dict, int]:
    """POST to the running multi_app admin API; returns (json, status).

    Connection failure → ({ok: False, error}, 502) so callers can degrade gracefully.
    """
    try:
        authorization = _CONTROL_AUTHORIZATION.get()
        headers = (
            {"Authorization": authorization}
            if authorization
            else None
        )
        async with ClientSession() as session:
            async with session.post(
                f"{ADMIN_BASE}{path}",
                json=body,
                headers=headers,
                timeout=timeout,
            ) as resp:
                return await resp.json(), resp.status
    except Exception as exc:
        return (
            {"ok": False, "error": f"multi_app に接続できません: {exc}"},
            502,
        )


async def _admin_reload() -> dict:
    """Best-effort hot reload of the running multi_app after a config save.

    Offline is not an error — the yaml is already written and applies on next start.
    """
    data, _status = await _admin_post("/reload", {})
    return data


def _persist_agent_fields_unlocked(name: str, updates: dict[str, Any]) -> bool:
    """Write hot-swapped fields to agents.yaml (caller must hold _CONFIG_LOCK).

    For model/effort, empty string is kept as an explicit engine-default override
    so load does not re-merge team defaults. Other empty values still pop the key.
    Returns False when the agent has no yaml entry (nothing persisted).
    """
    raw = read_yaml()
    entry = next(
        (e for e in raw.get("agents") or [] if e.get("name") == name), None
    )
    if entry is None:
        return False
    for key, value in updates.items():
        if value is None:
            entry.pop(key, None)
        elif value == "" and key not in _EXPLICIT_EMPTY_KEYS:
            entry.pop(key, None)
        else:
            entry[key] = value
    write_yaml(raw)
    return True


async def _persist_agent_fields(name: str, updates: dict[str, Any]) -> bool:
    """Write hot-swapped fields back to agents.yaml so they survive a restart."""
    async with _CONFIG_LOCK:
        return _persist_agent_fields_unlocked(name, updates)


async def _live_set_and_persist(
    request: web.Request,
    endpoint: str,
    to_updates: Callable[[dict], dict[str, Any]],
) -> web.Response:
    """Proxy a hot-swap POST to the admin API; on success persist to agents.yaml.

    Live apply and YAML write share _CONFIG_LOCK so concurrent POSTs cannot end
    with live=B / YAML=A. Disk failure after a successful live apply is reported
    via persisted=false + persist_error (caller can retry save).
    to_updates maps the admin response to yaml fields (the admin echoes the applied
    values, so what we persist is exactly what the process is running with).
    """
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    _require_agent_access(request, name, read_yaml())
    body = await request.json()
    async with _CONFIG_LOCK:
        data, status = await _admin_post(f"/agents/{name}/{endpoint}", body)
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            try:
                data["persisted"] = _persist_agent_fields_unlocked(
                    name, to_updates(data)
                )
            except Exception as exc:
                logger.exception(
                    "live set ok but yaml persist failed for %s/%s", name, endpoint
                )
                data["persisted"] = False
                data["persist_error"] = str(exc)
        return web.json_response(data, status=status)


async def h_live_set_model(request: web.Request) -> web.Response:
    return await _live_set_and_persist(
        request,
        "model",
        lambda d: {
            (
                "codex_model"
                if d.get("runtime") == "codex"
                else (
                    "openai_model"
                    if d.get("runtime") == "openai"
                    else "claude_model"
                )
            ): d.get("model") or ""
        },
    )


async def h_live_set_runtime(request: web.Request) -> web.Response:
    return await _live_set_and_persist(
        request, "runtime", lambda d: {"runtime": d.get("runtime")}
    )


async def h_live_restart(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    _require_agent_access(request, name, read_yaml())
    data, status = await _admin_post(f"/agents/{name}/restart", {})
    return web.json_response(data, status=status)


async def _live_agent_action(
    request: web.Request, action: str, *, timeout: float = 5
) -> web.Response:
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPBadRequest(text="invalid name")
    _require_agent_access(request, name, read_yaml())
    data, status = await _admin_post(
        f"/agents/{name}/{action}", {}, timeout=timeout
    )
    return web.json_response(data, status=status)


async def h_live_stop(request: web.Request) -> web.Response:
    """Stop an agent: running work is cancelled, new work refused until resumed."""
    # multi_app waits up to STOP_WAIT_SECONDS (20s) for cancelled work.
    return await _live_agent_action(request, "stop", timeout=30)


async def h_live_resume(request: web.Request) -> web.Response:
    return await _live_agent_action(request, "resume")


async def h_live_slack_identity(request: web.Request) -> web.Response:
    """Re-read what Slack shows for the agent's bot (display name, username, app)."""
    return await _live_agent_action(request, "slack-identity")


def _scope_gateway_payload(
    gateway: dict[str, Any],
    *,
    owner_id: str,
    own_agent_names: set[str],
) -> dict[str, Any]:
    """Defense-in-depth owner scoping for /state gateway telemetry."""
    raw_tasks = gateway.get("tasks")
    scoped_tasks = [
        item
        for item in (raw_tasks if isinstance(raw_tasks, list) else [])
        if isinstance(item, dict)
        and (
            item.get("agent_owner") == owner_id
            or (
                not item.get("agent_owner")
                and str(item.get("target_agent") or "") in own_agent_names
            )
        )
    ]
    by_transport = {"a2a": 0, "mcp": 0, "external_bot": 0}
    by_state = {
        "submitted": 0,
        "working": 0,
        "completed": 0,
        "failed": 0,
        "canceled": 0,
    }
    durations: list[int] = []
    tokens = 0
    for item in scoped_tasks:
        tr = str(item.get("transport") or "a2a")
        by_transport[tr] = by_transport.get(tr, 0) + 1
        st = str(item.get("state") or "completed")
        by_state[st] = by_state.get(st, 0) + 1
        dur = int(item.get("duration_ms") or 0)
        if dur > 0:
            durations.append(dur)
        tokens += int(item.get("input_tokens") or 0)
    bot_pols = [
        p
        for p in (gateway.get("caller_bot_policies") or [])
        if isinstance(p, dict)
        and set(p.get("allowed_agents") or ()) & own_agent_names
    ]
    ext_pols = [
        p
        for p in (gateway.get("external_caller_policies") or [])
        if isinstance(p, dict)
        and set(p.get("allowed_agents") or ()) & own_agent_names
    ]
    return {
        **gateway,
        "retained_tasks": sum(
            1 for t in scoped_tasks if t.get("transport") != "external_bot"
        ),
        "total_calls": len(scoped_tasks),
        "active_tasks": by_state["submitted"] + by_state["working"],
        "completed_tasks": by_state["completed"],
        "failed_tasks": by_state["failed"],
        "canceled_tasks": by_state["canceled"],
        "total_input_tokens": tokens,
        "avg_duration_ms": (
            int(round(sum(durations) / len(durations))) if durations else 0
        ),
        "by_transport": by_transport,
        "by_state": by_state,
        "trusted_caller_bots": [p.get("bot_id") for p in bot_pols if p.get("bot_id")],
        "external_callers": [p.get("caller_id") for p in ext_pols if p.get("caller_id")],
        "caller_bot_policies": bot_pols,
        "external_caller_policies": ext_pols,
        "tasks": scoped_tasks,
    }


async def h_live_remove_worktree(request: web.Request) -> web.Response:
    identity_digest = request.match_info["identity_digest"]
    if not re.fullmatch(r"[0-9a-f]{64}", identity_digest):
        raise web.HTTPBadRequest(text="invalid worktree identity")
    data, status = await _admin_post(
        f"/worktrees/{identity_digest}/remove", {}
    )
    return web.json_response(data, status=status)


async def h_live_gateway_tasks(request: web.Request) -> web.Response:
    limit_raw = request.query.get("limit", "50")
    try:
        limit = max(1, min(200, int(limit_raw)))
    except ValueError:
        limit = 50
    try:
        authorization = _CONTROL_AUTHORIZATION.get()
        headers = (
            {"Authorization": authorization} if authorization else None
        )
        async with ClientSession() as session:
            async with session.get(
                f"{ADMIN_BASE}/v1/tasks?limit={limit}",
                headers=headers,
                timeout=5,
            ) as resp:
                payload = await resp.json()
                actor = _principal(request)
                if (
                    isinstance(payload, dict)
                    and not actor.is_admin
                    and not actor.legacy
                ):
                    raw_cfg = read_yaml()
                    own_names = {
                        str(e.get("name") or "")
                        for e in _visible_entries(request, raw_cfg)
                        if e.get("name")
                    }
                    tasks = payload.get("tasks")
                    if isinstance(tasks, list):
                        payload["tasks"] = [
                            t
                            for t in tasks
                            if isinstance(t, dict)
                            and str(t.get("target_agent") or "") in own_names
                        ]
                return web.json_response(payload, status=resp.status)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "tasks": [], "error": f"multi_app に接続できません: {exc}"},
            status=502,
        )


async def h_live_cancel_gateway_task(request: web.Request) -> web.Response:
    task_id = request.match_info["task_id"]
    if not TASK_ID_RE.fullmatch(task_id):
        raise web.HTTPBadRequest(text="invalid task_id")
    data, status = await _admin_post(f"/v1/tasks/{task_id}/cancel", {})
    return web.json_response(data, status=status)


async def h_live_set_reply_language(request: web.Request) -> web.Response:
    return await _live_set_and_persist(
        request,
        "reply_language",
        lambda d: {"reply_language": d.get("reply_language") or ""},
    )


async def h_live_set_effort(request: web.Request) -> web.Response:
    return await _live_set_and_persist(
        request, "effort", lambda d: {"effort": d.get("effort") or ""}
    )


def _auto_routing_yaml_updates(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    updates: dict[str, Any] = {"auto_routing": bool(data.get("auto_routing"))}
    cache_policy = data.get("auto_routing_cache_policy")
    if isinstance(cache_policy, str) and cache_policy:
        updates["auto_routing_cache_policy"] = cache_policy
    tiers = data.get("auto_routing_tiers")
    if isinstance(tiers, dict) and tiers:
        updates["auto_routing_tiers"] = tiers
    return updates


async def h_live_set_auto_routing(request: web.Request) -> web.Response:
    return await _live_set_and_persist(
        request,
        "auto_routing",
        _auto_routing_yaml_updates,
    )


async def h_live_set_all_auto_routing(request: web.Request) -> web.Response:
    """Toggle auto_routing across all manageable live agents and persist to YAML."""
    raw_check = read_yaml()
    visible = _visible_entries(request, raw_check)
    if not visible and (raw_check.get("agents") or []):
        raise web.HTTPForbidden(text="forbidden")
    body = await request.json()
    async with _CONFIG_LOCK:
        data, status = await _admin_post("/auto_routing", body)
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            try:
                enabled = bool(data.get("auto_routing"))
                cache_policy = data.get("auto_routing_cache_policy")
                updated_set = set(data.get("updated_agents") or [])
                raw = read_yaml()
                if _principal(request).is_admin or _principal(request).legacy:
                    defs = raw.setdefault("defaults", {})
                    defs["auto_routing"] = enabled
                    if isinstance(cache_policy, str) and cache_policy:
                        defs["auto_routing_cache_policy"] = cache_policy
                for entry in raw.get("agents") or []:
                    if entry.get("name") in updated_set:
                        entry["auto_routing"] = enabled
                        if isinstance(cache_policy, str) and cache_policy:
                            entry["auto_routing_cache_policy"] = cache_policy
                write_yaml(raw)
                data["persisted"] = True
            except Exception as exc:
                logger.exception("global auto_routing yaml persist failed")
                data["persisted"] = False
                data["persist_error"] = str(exc)
        return web.json_response(data, status=status)


async def h_live_reload(request: web.Request) -> web.Response:
    """Manually push agents.yaml (e.g. hand-edited) into the running multi_app."""
    if not _principal(request).is_admin:
        raise web.HTTPForbidden(text="forbidden")
    data, status = await _admin_post("/reload", {})
    return web.json_response(data, status=status)


# ---------------------------------------------------------------------------
# Credentials: Claude / Codex / GitHub sign-in
#
# Agents run in Docker when available (claude-home volume, ~/.codex mount,
# GH_TOKEN via env_file). WebUI drives the matching CLI through
# `docker compose exec`, falling back to a host install for `make run`.
#
# Flows
#   Claude : interactive OAuth — URL + pasted code (PTY kept alive for PKCE)
#   Codex  : device-code — show URL + one-time code, wait for browser approval
#   GitHub : host device-code — show URL + code, then write GH_TOKEN into .env
#            (container cannot use the host keychain; env is the reliable path)
#
# Security: argv is fixed. Caller-supplied secrets only reach a process via
# stdin (never argv / shell). Secrets written to .env are never echoed back.
# ---------------------------------------------------------------------------

COMPOSE_SERVICE = os.environ.get("COMPOSE_SERVICE", "multi-app")

# OSC (\x1b]…BEL/ST), CSI (\x1b[…), charset selects, and any other stray escape.
# The OSC-8 hyperlink wrapper carries the URL twice; dropping the OSC payload
# leaves the visible copy, which is what we parse.
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][B0]|\x1b."
)
_URL_RE = re.compile(r"https://[^\s\x00-\x20\"'<>]+")
# Printable ASCII, no whitespace — a pasted OAuth code or token, nothing that
# could inject a second line into the child's stdin.
_SECRET_RE = re.compile(r"\A[\x21-\x7e]{8,512}\Z")
# Device codes shown by Codex / GitHub (e.g. AB12-CD34, ABCDE-12345).
_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4,5}-[A-Z0-9]{4,5})\b")
_LOGIN_OK_RE = re.compile(
    r"(login successful|successfully logged in|logged in using|✓\s*logged in)",
    re.I,
)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _find_url(text: str, *needles: str) -> str:
    """First https URL containing any needle (case-sensitive)."""
    for url in _URL_RE.findall(text):
        if any(n in url for n in needles):
            return url.rstrip(").,;'\"")
    return ""


def _find_auth_url(text: str) -> str:
    """Claude OAuth authorize URL."""
    return _find_url(text, "/oauth/authorize")


def _find_device_code(text: str) -> str:
    m = _DEVICE_CODE_RE.search(text)
    return m.group(1) if m else ""


def _normalize_oauth_code(raw: str) -> str:
    """Accept a bare code or a full redirect/authorize URL containing code=."""
    s = (raw or "").strip()
    if not s:
        return ""
    # User sometimes pastes the whole callback / authorize URL.
    if "code=" in s:
        from urllib.parse import parse_qs, urlparse

        # Works for full URLs and bare query strings.
        query = s.split("?", 1)[-1] if "://" not in s and s.startswith("code=") else (
            urlparse(s).query if "://" in s else s
        )
        if "://" in s:
            qs = parse_qs(urlparse(s).query)
        elif "=" in s:
            qs = parse_qs(s if "code=" in s else query)
        else:
            qs = {}
        code = (qs.get("code") or [""])[0].strip()
        if code:
            return code
    # Drop accidental surrounding quotes / whitespace.
    return s.strip().strip("'\"")


async def _run(
    argv: list[str], timeout: float = 15.0
) -> tuple[int, str, str]:
    """Run argv with no shell. Returns (rc, stdout, stderr); rc -1 on timeout / missing binary."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(BASE_DIR),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return -1, "", f"{argv[0]} not found"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException as exc:
        await _finish_subprocess_cleanup(proc)
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return -1, "", "timeout"
        raise
    return (
        proc.returncode or 0,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
    )


async def _compose_up() -> bool:
    rc, _, _ = await _run(
        ["docker", "compose", "exec", "-T", COMPOSE_SERVICE, "true"], timeout=20
    )
    return rc == 0


async def _cli_mode(binary: str) -> str:
    """Where a CLI lives for agents: "docker" | "host" | "none"."""
    if await _compose_up():
        return "docker"
    return "host" if shutil.which(binary) else "none"


def _cli_cmd(mode: str, binary: str, args: list[str], *, tty: bool) -> list[str]:
    if mode == "docker":
        return [
            "docker", "compose", "exec",
            "-it" if tty else "-T",
            COMPOSE_SERVICE, binary, *args,
        ]
    return [binary, *args]


# --- status probes (never raise; never return secrets) ----------------------

async def _claude_status(mode: str) -> dict[str, Any]:
    if mode == "none":
        return {
            "available": False,
            "logged_in": False,
            "auth_method": "",
            "error": "claude CLI not found (container down and no host install)",
        }
    rc, out, err = await _run(
        _cli_cmd(mode, "claude", ["auth", "status"], tty=False), timeout=30
    )
    try:
        data = json.loads(out.strip() or "{}")
    except json.JSONDecodeError:
        detail = (err or out).strip() or f"claude auth status failed (rc={rc})"
        return {
            "available": True,
            "logged_in": False,
            "auth_method": "",
            "error": detail[:300],
        }
    return {
        "available": True,
        "logged_in": bool(data.get("loggedIn")),
        "auth_method": str(data.get("authMethod") or ""),
        "error": "",
    }


async def _codex_status(mode: str) -> dict[str, Any]:
    if mode == "none":
        return {
            "available": False,
            "logged_in": False,
            "auth_method": "",
            "error": "codex CLI not found (container down and no host install)",
        }
    rc, out, err = await _run(
        _cli_cmd(mode, "codex", ["login", "status"], tty=False), timeout=30
    )
    text = (out or err).strip()
    low = text.lower()
    logged_in = rc == 0 and "not logged in" not in low and bool(text)
    return {
        "available": True,
        "logged_in": logged_in,
        "auth_method": text[:120] if logged_in else "",
        "error": "" if (logged_in or "not logged in" in low) else (text[:300] or f"rc={rc}"),
    }


def _gh_token_set() -> bool:
    return bool(read_env_file().get("GH_TOKEN") or os.environ.get("GH_TOKEN"))


async def _gh_host_status() -> dict[str, Any]:
    """Host `gh auth status` — used for device login + import."""
    if not shutil.which("gh"):
        return {"available": False, "logged_in": False, "user": "", "error": "gh not installed on this host"}
    rc, out, err = await _run(["gh", "auth", "status"], timeout=15)
    text = (out or err).strip()
    logged_in = rc == 0 and "logged in" in text.lower()
    user = ""
    m = re.search(r"account\s+(\S+)", text, re.I)
    if m:
        user = m.group(1).strip("()")
    return {
        "available": True,
        "logged_in": logged_in,
        "user": user,
        "error": "" if logged_in else (text[:300] or f"rc={rc}"),
    }


# --- PTY session ------------------------------------------------------------

class CliAuthSession:
    """One live CLI auth process held open across HTTP requests (PKCE / device)."""

    TTL_SECONDS = 900
    BUF_CAP = 256_000

    def __init__(self, kind: str, mode: str, argv: list[str]) -> None:
        self.kind = kind  # claude | codex | gh
        self.mode = mode
        self.argv = argv
        self.started = 0.0
        self.url = ""
        self.device_code = ""
        self.done = False
        self.exit_code: int | None = None
        self._buf = b""
        self._master = -1
        self._proc: asyncio.subprocess.Process | None = None
        self._event = asyncio.Event()
        self._watcher: asyncio.Task[None] | None = None
        self._git_answered = False

    @property
    def expired(self) -> bool:
        loop = asyncio.get_running_loop()
        return loop.time() - self.started > self.TTL_SECONDS

    def text(self) -> str:
        return _strip_ansi(self._buf.decode(errors="replace"))

    def _parse_progress(self) -> None:
        t = self.text()
        if self.kind == "claude":
            if not self.url:
                self.url = _find_auth_url(t)
        elif self.kind == "codex":
            if not self.url:
                self.url = _find_url(t, "auth.openai.com/codex/device", "auth.openai.com")
            if not self.device_code:
                self.device_code = _find_device_code(t)
        elif self.kind == "gh":
            if not self.url:
                self.url = _find_url(t, "github.com/login/device", "github.com/login")
            if not self.device_code:
                self.device_code = _find_device_code(t)
            # Skip the interactive "Authenticate Git …?" prompt.
            if not self._git_answered and "Authenticate Git" in t:
                try:
                    os.write(self._master, b"n\r")
                    self._git_answered = True
                except OSError:
                    pass

    def _on_readable(self) -> None:
        try:
            chunk = os.read(self._master, 65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            chunk = b""
        if not chunk:
            self._stop_reading()
        else:
            self._buf += chunk[: max(0, self.BUF_CAP - len(self._buf))]
            self._parse_progress()
        self._event.set()

    def _stop_reading(self) -> None:
        if self._master >= 0:
            try:
                asyncio.get_running_loop().remove_reader(self._master)
            except (OSError, RuntimeError):
                pass

    async def _wait_until(self, ready: Callable[[], bool], timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            self._event.clear()
            if ready():
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(self._event.wait(), remaining)
            except TimeoutError:
                return False

    async def start(self, ready: Callable[[], bool], timeout: float = 60.0) -> bool:
        """Spawn the CLI on a pty; return True when ready() is satisfied."""
        loop = asyncio.get_running_loop()
        self.started = loop.time()
        master, slave = pty.openpty()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.argv,
                cwd=str(BASE_DIR),
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        except OSError:
            os.close(master)
            os.close(slave)
            return False
        finally:
            os.close(slave)
        self._master = master
        os.set_blocking(master, False)
        loop.add_reader(master, self._on_readable)
        ok = await self._wait_until(ready, timeout)
        # Device flows keep running until the user finishes in the browser.
        if self.kind in {"codex", "gh"} and self._proc is not None:
            self._watcher = asyncio.create_task(self._watch_exit())
        return ok

    async def _watch_exit(self) -> None:
        if self._proc is None:
            return
        try:
            self.exit_code = await self._proc.wait()
        except Exception:
            self.exit_code = -1
        self.done = True
        self._event.set()

    async def submit_code(self, code: str, timeout: float = 90.0) -> tuple[bool, str]:
        """Feed a pasted OAuth code (Claude). Verifies via status + CLI text."""
        if self._proc is None or self._master < 0:
            return False, "login session is no longer running"
        try:
            os.write(self._master, code.encode() + b"\r")
        except OSError as exc:
            return False, f"could not reach the sign-in process: {exc}"
        try:
            await asyncio.wait_for(self._proc.wait(), timeout)
        except TimeoutError:
            # CLI may already have printed success while still hanging.
            tail = self.text().strip()
            if _LOGIN_OK_RE.search(tail):
                return True, "login successful"
            return False, "timed out waiting for sign-in to finish"
        self.done = True
        self.exit_code = self._proc.returncode
        # Prefer status, but accept CLI success banner (status can lag / flakily fail).
        for _ in range(4):
            status = await _claude_status(self.mode)
            if status["logged_in"]:
                return True, status["auth_method"] or "logged_in"
            await asyncio.sleep(0.4)
        tail = self.text().strip()
        if _LOGIN_OK_RE.search(tail):
            return True, "login successful"
        return False, (tail[-300:] or "sign-in did not complete")

    async def wait_done(self, timeout: float = 0.0) -> bool:
        """Wait until the device-code process exits. timeout=0 → non-blocking snapshot."""
        if self.done:
            return True
        if timeout <= 0:
            return False
        return await self._wait_until(lambda: self.done, timeout)

    async def close(self) -> None:
        if self._watcher is not None and not self._watcher.done():
            self._watcher.cancel()
            try:
                await self._watcher
            except (asyncio.CancelledError, Exception):
                pass
            self._watcher = None
        self._stop_reading()
        if self._proc is not None and self._proc.returncode is None:
            self._proc.kill()
            try:
                await asyncio.wait_for(self._proc.wait(), 5)
            except TimeoutError:
                pass
        if self._master >= 0:
            try:
                os.close(self._master)
            except OSError:
                pass
            self._master = -1


# Single-flight per provider (PKCE / device state is per-process).
_sessions: dict[str, CliAuthSession] = {}
_LOGIN_LOCK = asyncio.Lock()


async def _drop_session(kind: str) -> None:
    sess = _sessions.pop(kind, None)
    if sess is not None:
        await sess.close()


async def _drop_all_sessions() -> None:
    for kind in list(_sessions):
        await _drop_session(kind)


def _session_public(sess: CliAuthSession | None) -> dict[str, Any]:
    if sess is None or sess.expired:
        return {"pending": False}
    return {
        "pending": not sess.done,
        "done": sess.done,
        "url": sess.url,
        "device_code": sess.device_code,
        "mode": sess.mode,
    }


async def h_auth_state(request: web.Request) -> web.Response:
    """Credential status for the auth panel. Never returns secret values."""
    claude_mode = await _cli_mode("claude")
    codex_mode = await _cli_mode("codex")
    claude = await _claude_status(claude_mode)
    claude["mode"] = claude_mode
    codex = await _codex_status(codex_mode)
    codex["mode"] = codex_mode
    gh_host = await _gh_host_status()
    async with _LOGIN_LOCK:
        # Finalize completed device sessions so the badge flips without a second call.
        for kind, checker in (
            ("codex", lambda: _codex_status(codex_mode)),
            ("gh", None),
        ):
            sess = _sessions.get(kind)
            if sess is not None and sess.done:
                if kind == "codex":
                    st = await checker()  # type: ignore[misc]
                    if st["logged_in"]:
                        await _drop_session(kind)
                elif kind == "gh":
                    # Import host token into .env once device login finishes.
                    if shutil.which("gh"):
                        rc, out, err = await _run(["gh", "auth", "token"], timeout=15)
                        token = out.strip()
                        if rc == 0 and _SECRET_RE.match(token):
                            async with _CONFIG_LOCK:
                                upsert_env({"GH_TOKEN": token})
                    await _drop_session(kind)
        claude_pub = _session_public(_sessions.get("claude"))
        codex_pub = _session_public(_sessions.get("codex"))
        gh_pub = _session_public(_sessions.get("gh"))
    claude.update(claude_pub)
    codex.update(codex_pub)
    return web.json_response(
        {
            "claude": claude,
            "codex": codex,
            "gh": {
                "token_set": _gh_token_set(),
                "host_gh": bool(shutil.which("gh")),
                "host_logged_in": gh_host["logged_in"],
                "host_user": gh_host.get("user") or "",
                "available": bool(shutil.which("gh")),
                "error": gh_host.get("error") or "",
                **gh_pub,
            },
        }
    )


async def h_claude_login_start(request: web.Request) -> web.Response:
    async with _LOGIN_LOCK:
        await _drop_session("claude")
        mode = await _cli_mode("claude")
        if mode == "none":
            return web.json_response(
                {"ok": False, "error": "claude CLI not found"}, status=400
            )
        sess = CliAuthSession(
            "claude", mode, _cli_cmd(mode, "claude", ["auth", "login"], tty=True)
        )
        ok = await sess.start(lambda: bool(sess.url), timeout=60.0)
        if not ok or not sess.url:
            await sess.close()
            return web.json_response(
                {"ok": False, "error": "sign-in did not produce an authorize URL"},
                status=502,
            )
        _sessions["claude"] = sess
        return web.json_response({"ok": True, "url": sess.url, "mode": mode})


async def h_claude_login_code(request: web.Request) -> web.Response:
    body = await request.json()
    code = _normalize_oauth_code(str(body.get("code") or ""))
    if not _SECRET_RE.match(code):
        return web.json_response(
            {"ok": False, "error": "invalid code format"}, status=400
        )
    async with _LOGIN_LOCK:
        sess = _sessions.get("claude")
        if sess is None:
            return web.json_response(
                {"ok": False, "error": "no sign-in in progress"}, status=409
            )
        if sess.expired:
            await _drop_session("claude")
            return web.json_response(
                {"ok": False, "error": "sign-in expired; start again"}, status=409
            )
        ok, message = await sess.submit_code(code)
        await _drop_session("claude")
        # Re-check so the response can include verified status.
        mode = await _cli_mode("claude")
        status = await _claude_status(mode)
        if ok and not status["logged_in"]:
            # CLI said success; surface verified even if status JSON lags.
            status = {
                "available": True,
                "logged_in": True,
                "auth_method": message or "logged_in",
                "error": "",
                "mode": mode,
            }
        else:
            status["mode"] = mode
    return web.json_response(
        {"ok": ok, "message": message, "claude": status},
        status=200 if ok else 400,
    )


async def h_claude_login_cancel(request: web.Request) -> web.Response:
    async with _LOGIN_LOCK:
        await _drop_session("claude")
    return web.json_response({"ok": True})


async def h_codex_login_start(request: web.Request) -> web.Response:
    """Start Codex device-code login (works headless / inside Docker)."""
    async with _LOGIN_LOCK:
        await _drop_session("codex")
        mode = await _cli_mode("codex")
        if mode == "none":
            return web.json_response(
                {"ok": False, "error": "codex CLI not found"}, status=400
            )
        sess = CliAuthSession(
            "codex",
            mode,
            _cli_cmd(mode, "codex", ["login", "--device-auth"], tty=True),
        )
        ok = await sess.start(
            lambda: bool(sess.url and sess.device_code), timeout=45.0
        )
        if not ok:
            tail = sess.text().strip()[-200:]
            await sess.close()
            return web.json_response(
                {
                    "ok": False,
                    "error": tail or "device login did not produce a code",
                },
                status=502,
            )
        _sessions["codex"] = sess
        return web.json_response(
            {
                "ok": True,
                "url": sess.url,
                "device_code": sess.device_code,
                "mode": mode,
            }
        )


async def h_codex_login_wait(request: web.Request) -> web.Response:
    """Poll / short-wait for Codex device login completion."""
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        wait = min(max(float((body or {}).get("wait") or 0), 0.0), 25.0)
    except (TypeError, ValueError):
        wait = 0.0
    async with _LOGIN_LOCK:
        sess = _sessions.get("codex")
        if sess is None:
            mode = await _cli_mode("codex")
            st = await _codex_status(mode)
            st["mode"] = mode
            return web.json_response({"ok": st["logged_in"], "pending": False, "codex": st})
        if sess.expired:
            await _drop_session("codex")
            return web.json_response(
                {"ok": False, "pending": False, "error": "sign-in expired"}, status=409
            )
        if wait and not sess.done:
            # Release lock while waiting so status can be polled? Keep lock short —
            # wait outside by copying reference.
            pass
    # Wait outside the lock so concurrent /state can still read.
    if sess is not None and wait and not sess.done:
        await sess.wait_done(wait)
    async with _LOGIN_LOCK:
        sess = _sessions.get("codex")
        if sess is None:
            mode = await _cli_mode("codex")
            st = await _codex_status(mode)
            st["mode"] = mode
            return web.json_response({"ok": st["logged_in"], "pending": False, "codex": st})
        if not sess.done:
            return web.json_response(
                {
                    "ok": False,
                    "pending": True,
                    "url": sess.url,
                    "device_code": sess.device_code,
                }
            )
        mode = sess.mode
        await _drop_session("codex")
    # Verify after process exit.
    st = {"logged_in": False, "auth_method": "", "error": "", "available": True}
    for _ in range(5):
        st = await _codex_status(mode)
        if st["logged_in"]:
            break
        await asyncio.sleep(0.5)
    st["mode"] = mode
    ok = bool(st["logged_in"])
    return web.json_response(
        {"ok": ok, "pending": False, "codex": st, "message": st.get("auth_method") or ""},
        status=200 if ok else 400,
    )


async def h_codex_login_cancel(request: web.Request) -> web.Response:
    async with _LOGIN_LOCK:
        await _drop_session("codex")
    return web.json_response({"ok": True})


async def h_gh_login_start(request: web.Request) -> web.Response:
    """Start GitHub device login on the *host*, then we copy the token into .env."""
    if not shutil.which("gh"):
        return web.json_response(
            {"ok": False, "error": "gh not installed on this host"}, status=400
        )
    async with _LOGIN_LOCK:
        await _drop_session("gh")
        sess = CliAuthSession(
            "gh",
            "host",
            [
                "gh", "auth", "login",
                "-h", "github.com",
                "-p", "https",
                "-w",
                "--skip-ssh-key",
            ],
        )
        ok = await sess.start(
            lambda: bool(sess.url and sess.device_code), timeout=45.0
        )
        if not ok:
            tail = sess.text().strip()[-200:]
            await sess.close()
            return web.json_response(
                {
                    "ok": False,
                    "error": tail or "device login did not produce a code",
                },
                status=502,
            )
        _sessions["gh"] = sess
        return web.json_response(
            {
                "ok": True,
                "url": sess.url,
                "device_code": sess.device_code,
                "mode": "host",
            }
        )


async def h_gh_login_wait(request: web.Request) -> web.Response:
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        wait = min(max(float((body or {}).get("wait") or 0), 0.0), 25.0)
    except (TypeError, ValueError):
        wait = 0.0
    async with _LOGIN_LOCK:
        sess = _sessions.get("gh")
        if sess is None:
            host = await _gh_host_status()
            return web.json_response(
                {
                    "ok": _gh_token_set() or host["logged_in"],
                    "pending": False,
                    "gh": {
                        "token_set": _gh_token_set(),
                        "host_logged_in": host["logged_in"],
                        "host_user": host.get("user") or "",
                    },
                }
            )
        if sess.expired:
            await _drop_session("gh")
            return web.json_response(
                {"ok": False, "pending": False, "error": "sign-in expired"}, status=409
            )
    if sess is not None and wait and not sess.done:
        await sess.wait_done(wait)
    async with _LOGIN_LOCK:
        sess = _sessions.get("gh")
        if sess is None:
            return web.json_response({"ok": _gh_token_set(), "pending": False})
        if not sess.done:
            return web.json_response(
                {
                    "ok": False,
                    "pending": True,
                    "url": sess.url,
                    "device_code": sess.device_code,
                }
            )
        await _drop_session("gh")
    # Device finished — copy host token into .env for the container.
    rc, out, err = await _run(["gh", "auth", "token"], timeout=15)
    token = out.strip()
    if rc != 0 or not _SECRET_RE.match(token):
        detail = err.strip() or "gh auth token returned nothing after login"
        return web.json_response({"ok": False, "pending": False, "error": detail[:300]}, status=400)
    async with _CONFIG_LOCK:
        upsert_env({"GH_TOKEN": token})
    host = await _gh_host_status()
    return web.json_response(
        {
            "ok": True,
            "pending": False,
            "message": "GH_TOKEN written to .env",
            "gh": {
                "token_set": True,
                "host_logged_in": host["logged_in"],
                "host_user": host.get("user") or "",
            },
        }
    )


async def h_gh_login_cancel(request: web.Request) -> web.Response:
    async with _LOGIN_LOCK:
        await _drop_session("gh")
    return web.json_response({"ok": True})


async def h_gh_token(request: web.Request) -> web.Response:
    """Write GH_TOKEN to .env so the container's gh can authenticate."""
    body = await request.json()
    token = str(body.get("token") or "").strip()
    if not _SECRET_RE.match(token):
        return web.json_response(
            {"ok": False, "error": "invalid token format"}, status=400
        )
    async with _CONFIG_LOCK:
        upsert_env({"GH_TOKEN": token})
    return web.json_response({"ok": True})


async def h_gh_token_import(request: web.Request) -> web.Response:
    """Copy the host's `gh auth token` into .env (never sent to the browser)."""
    if not shutil.which("gh"):
        return web.json_response(
            {"ok": False, "error": "gh not installed on this host"}, status=400
        )
    rc, out, err = await _run(["gh", "auth", "token"], timeout=15)
    token = out.strip()
    if rc != 0 or not _SECRET_RE.match(token):
        detail = err.strip() or "gh auth token returned nothing (run GitHub sign-in first)"
        return web.json_response({"ok": False, "error": detail[:300]}, status=400)
    async with _CONFIG_LOCK:
        upsert_env({"GH_TOKEN": token})
    return web.json_response({"ok": True})


async def h_index(request: web.Request) -> web.Response:
    return web.Response(text=INDEX_HTML, content_type="text/html")


async def h_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


_INDEX_HTML_PATH = BASE_DIR / "slack_agent_team" / "webui_assets" / "index.html"
INDEX_HTML = _INDEX_HTML_PATH.read_text(encoding="utf-8")


@web.middleware
async def host_guard(request: web.Request, handler: Any) -> web.StreamResponse:
    """Accept only Host headers for 127.0.0.1 / localhost (mitigate DNS rebinding)."""
    host = (request.host or "").split(":")[0]
    if host not in {"127.0.0.1", "localhost"}:
        raise web.HTTPForbidden(text="forbidden host")
    return await handler(request)


@web.middleware
async def security_headers(
    request: web.Request, handler: Any
) -> web.StreamResponse:
    def harden(response: web.StreamResponse) -> web.StreamResponse:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "connect-src 'self'; img-src 'self' data:; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    try:
        response = await handler(request)
    except web.HTTPException as exc:
        harden(exc)
        raise
    except Exception:
        logger.exception(
            "unhandled webui request path=%s",
            request.path,
        )
        return harden(
            web.Response(
                status=500,
                text="internal server error",
                content_type="text/plain",
            )
        )
    return harden(response)


# Endpoints that act as this machine rather than as one agent: its AI and gh
# logins, its filesystem, its gh account's repositories. Only an admin, or the
# owner of every local agent, may use them.
_NODE_LEVEL_PREFIXES = ("/api/auth/", "/api/fs/", "/api/github/")


def _principal_controls_node(
    request: web.Request, raw: dict[str, Any]
) -> bool:
    actor = _principal(request)
    if actor.is_admin:
        return True
    local_owners = {
        owner
        for entry in _local_entries(raw)
        if (owner := _entry_owner(entry, raw))
    }
    return local_owners == {actor.user_id}


def make_app(
    *,
    authenticator: ControlAuthenticator | None = None,
) -> web.Application:
    if ensure_agents_config(AGENTS_YAML):
        logger.info("created %s from agents.example.yaml", AGENTS_YAML)
    if authenticator is None:
        env = read_env_file()
        env.update(os.environ)
        authenticator = _build_webui_authenticator(read_yaml(), env)
    # Keep control-plane credentials in the in-memory resolver only. WebUI
    # launches gh/git/Claude/Codex helpers, so its child environment must not
    # retain the bearer values either.
    authenticator.scrub_environment(os.environ)

    @web.middleware
    async def authenticate_control_request(
        request: web.Request, handler: Any
    ) -> web.StreamResponse:
        if request.path in {"/", "/healthz"}:
            return await handler(request)
        actor = authenticator.authenticate(
            request.headers.get("Authorization")
        )
        if actor is None:
            return web.json_response(
                {"ok": False, "error": "authentication required"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        request[_CONTROL_PRINCIPAL_KEY] = actor
        if (
            request.path.startswith(_NODE_LEVEL_PREFIXES)
            and not _principal_controls_node(request, read_yaml())
        ):
            raise web.HTTPForbidden(text="forbidden")
        authorization_token = _CONTROL_AUTHORIZATION.set(
            request.headers.get("Authorization", "")
        )
        try:
            return await handler(request)
        finally:
            _CONTROL_AUTHORIZATION.reset(authorization_token)

    app = web.Application(
        middlewares=[
            security_headers,
            host_guard,
            authenticate_control_request,
        ]
    )
    app.router.add_get("/", h_index)
    app.router.add_get("/healthz", h_health)
    app.router.add_get("/api/state", h_state)
    app.router.add_get("/api/models", h_models)
    app.router.add_get("/api/manifest/{name}", h_manifest)
    app.router.add_post("/api/validate", h_validate)
    app.router.add_post("/api/tokens", h_save_tokens)
    app.router.add_post("/api/gateway-config", h_save_gateway_config)
    app.router.add_post("/api/agents", h_save_agent)
    app.router.add_post("/api/agents/{name}/persona", h_update_persona)
    app.router.add_post(
        "/api/agents/{name}/required_inputs", h_update_agent_required_inputs
    )
    app.router.add_post("/api/agents/{name}/workspace", h_update_workspace)
    app.router.add_post(
        "/api/agents/{name}/auto_routing", h_update_agent_auto_routing
    )
    app.router.add_post("/api/fs/pick-dir", h_pick_dir)
    app.router.add_get("/api/fs/dirs", h_list_dirs)
    app.router.add_get("/api/github/status", h_github_status)
    app.router.add_get("/api/github/repos", h_github_repos)
    app.router.add_post("/api/github/repos", h_github_create_repo)
    app.router.add_get("/api/issues", h_issues)
    app.router.add_get("/api/channel-rules", h_channel_rules)
    app.router.add_get("/api/live/state", h_live_state)
    app.router.add_get("/api/live/gateway/tasks", h_live_gateway_tasks)
    app.router.add_post(
        "/api/live/gateway/tasks/{task_id}/cancel",
        h_live_cancel_gateway_task,
    )
    app.router.add_post(
        "/api/live/worktrees/{identity_digest}/remove",
        h_live_remove_worktree,
    )
    app.router.add_post("/api/live/reload", h_live_reload)
    app.router.add_post("/api/live/auto_routing", h_live_set_all_auto_routing)
    app.router.add_post("/api/live/{name}/model", h_live_set_model)
    app.router.add_post("/api/live/{name}/runtime", h_live_set_runtime)
    app.router.add_post("/api/live/{name}/restart", h_live_restart)
    app.router.add_post("/api/live/{name}/stop", h_live_stop)
    app.router.add_post("/api/live/{name}/resume", h_live_resume)
    app.router.add_post("/api/live/{name}/slack-identity", h_live_slack_identity)
    app.router.add_post("/api/live/{name}/reply_language", h_live_set_reply_language)
    app.router.add_post("/api/live/{name}/effort", h_live_set_effort)
    app.router.add_post(
        "/api/live/{name}/auto_routing", h_live_set_auto_routing
    )
    app.router.add_get("/api/auth/state", h_auth_state)
    app.router.add_post("/api/auth/claude/start", h_claude_login_start)
    app.router.add_post("/api/auth/claude/code", h_claude_login_code)
    app.router.add_post("/api/auth/claude/cancel", h_claude_login_cancel)
    app.router.add_post("/api/auth/codex/start", h_codex_login_start)
    app.router.add_post("/api/auth/codex/wait", h_codex_login_wait)
    app.router.add_post("/api/auth/codex/cancel", h_codex_login_cancel)
    app.router.add_post("/api/auth/gh/start", h_gh_login_start)
    app.router.add_post("/api/auth/gh/wait", h_gh_login_wait)
    app.router.add_post("/api/auth/gh/cancel", h_gh_login_cancel)
    app.router.add_post("/api/auth/gh-token", h_gh_token)
    app.router.add_post("/api/auth/gh-token/import", h_gh_token_import)
    return app


if __name__ == "__main__":
    port = int(os.environ.get("WEBUI_PORT", "8765"))
    print(f"⚙️  SlackAgentTeam config console: http://127.0.0.1:{port}")
    web.run_app(make_app(), host="127.0.0.1", port=port)
