# SlackAgentTeam (multi_app)

**Languages:** [English](README.md) · [日本語](README.ja.md) · [中文](README.zh.md)

Multi-agent Slack bots powered by local Claude Code, Codex CLI, or the OpenAI Responses API. Each agent is a separate Slack App (own bot identity and tokens). Mention-driven handoffs, turn budgets to prevent loops, context continuation, and GitHub Issues + push handoffs for multi-machine collaboration.

## Architecture

Multiple agents run Socket Mode in one Python process. In channels, an agent speaks only when `@`-mentioned. Agents can hand work off by mentioning each other in replies. Pure logic (sender classification, activation, turn budget, dedup, prompts) lives in `multi_core.py`; Slack / Claude / Codex wiring is in `multi_app.py`.

## Files

| File | Role |
|------|------|
| `multi_app.py` | Multi-agent entry: Socket Mode wiring and runtime orchestration facade |
| `slack_agent_team/` | Modular core package (Hexagonal + Raft + OAR): `engine` (`AgentRunner`, transport-independent `SessionKey`), `gateway` (`TaskGateway`, scoped `GatewayAuthenticator`), `transports` (`slack_adapter`, Google A2A `a2a_http`, JSON-RPC `mcp_server`), `contracts`, `config` (incl. `OpenTeamFormat v1alpha1` import/export), `runtime` (quotas, concurrency limiter, driver registry, prompts), `oar` (`SessionKernel` monotonic record stream, subagent attribution, pre-retention redaction, typed control outcomes, pure `observe` folds, `/runtimes` orientation), `memory` (persistent `MEMORY.md` & Constructed Wake Context), `coordination` (`SeenFrontier`, `HeldDraftStore`, durable `REMINDER` scheduler, lifecycle reducer), `admin_api`, `webui_assets` |
| `multi_core.py` | Pure logic layer (no slack/claude package deps) |
| `state_store.py` | SQLite thread-state persistence (sessions / summaries survive restarts) |
| `issue_claim.py` | Host-side GitHub issue claim tool (v2 lease: `claim` / `renew` / `release` / `verify`) |
| `agent_guard.py`, `agent_guard_bin/` | `gh` / `git` guard on the agent PATH: agents open PRs, humans merge |
| `agents.yaml` | This machine's agent definitions (`card` / persona, ownership, node, projects, workspaces, repos). Local and gitignored like `.env`; created from `agents.example.yaml` on first run |
| `agents.example.yaml` | Tracked template for `agents.yaml` (no personal workspaces or repos) |
| `team_init.py` / `team.example.yaml` | Generate a multi-person team's roster and per-person configs from one file |
| `templates/repo-AGENTS.md` | Starting point for the target repository's `AGENTS.md` (detailed agent rules) |
| `agents.distributed.example.yaml` | Two humans × two local agents distributed example |
| `slack-app-manifest-agent.yaml` | Slack App manifest template (one App per agent) |
| `.env.example` | Env var template (multi-agent tokens) |
| `webui.py` | Local console (agent CRUD, local workspace, Slack App wizard, live monitor, hot-swap) |
| `.claude/skills/slack-app-setup/` | Claude Code skill: an agent drives the browser through Slack App setup; the human only confirms |

## Agent roles

Each agent has two persona layers in `agents.yaml`:

- **`card` (L1, optional)** — teammate-facing interface (when to call me / what to hand off / what I deliver / what not to ask). Shown in `!roles`, each agent’s system-prompt peer roster, and the webui. Prefer ≤6 lines / 400 chars (soft warning only).
- **`persona` (L2)** — self-facing behaviour constraints; can be long. Injected only into that agent’s own system prompt.
- **Fallback:** empty/missing `card` → first line of `persona` (legacy behaviour). `defaults.card` is ignored (card is always per-agent). Hot-reloadable without restart.

| name | Responsibility | optional | Token env vars |
|------|----------------|----------|----------------|
| `dev` | Implement / fix / smoke-check; then `@reviewer` / `@qa` as needed | no | `DEV_SLACK_BOT_TOKEN` / `DEV_SLACK_APP_TOKEN` |
| `reviewer` | Code review; LGTM or concrete notes; re-assign `@dev` if needed | no | `REVIEWER_SLACK_BOT_TOKEN` / `REVIEWER_SLACK_APP_TOKEN` |
| `pm` | Requirements, task split; one `@` handoff at a time; report to humans (no code) | yes | `PM_SLACK_BOT_TOKEN` / `PM_SLACK_APP_TOKEN` |
| `qa` | Test perspective; run pytest etc.; fail back to `@dev` with repro steps | yes | `QA_SLACK_BOT_TOKEN` / `QA_SLACK_APP_TOKEN` |
| `designer` | UI/UX proposals and review; hand specs to `@dev` for implementation | yes | `DESIGNER_SLACK_BOT_TOKEN` / `DESIGNER_SLACK_APP_TOKEN` |
| `dx` | Thread traffic control & agent health (`!status` / `!reset`); read-only tools | yes | `DX_SLACK_BOT_TOKEN` / `DX_SLACK_APP_TOKEN` |

`dx` `allowed_tools` is limited to `[Read, Glob, Grep]`.

## Runtime: claude / codex / openai

Each agent can pick an engine (`runtime` field: agent → defaults → `claude`):

```yaml
agents:
  - name: dev
    runtime: codex          # this agent uses Codex CLI
    codex_sandbox: workspace-write   # read-only | workspace-write | danger-full-access
    # codex_model: gpt-5.2-codex     # omit = CLI default model
  - name: reviewer          # omit → claude
  - name: planner
    runtime: openai
    openai_model: gpt-5.6-sol
    openai_api_key_env: ALICE_OPENAI_API_KEY  # env name only, never the key
  - name: grok-reviewer
    runtime: openai
    openai_model: grok-4.5
    # Point at a local OpenAI-compatible proxy (CLIProxyAPI / Antigravity bridge):
    openai_base_url: http://127.0.0.1:8317/v1
```

| Item | claude | codex | openai |
|------|--------|-------|--------|
| Execution | claude-agent-sdk | local `codex exec --json` | OpenAI Responses API (official or CLI Proxy) |
| Thread continuity | session resume | thread resume | `previous_response_id` |
| System prompt | SDK option | prepended on new session | sent as `instructions` each turn |
| Local tools | Claude Code tools | local Codex sandbox | **none**; text analysis, review, and handoff only |
| Timeout / budget | `claude_timeout` and turn budget apply to every runtime | same | same |
| Model | `claude_model` | `codex_model` | `openai_model` (default `gpt-5.6-sol`; free-form, e.g. `grok-4.5`) |
| Credential | local Claude auth/key | local Codex login | local env, default `OPENAI_API_KEY` |
| Endpoint | — | — | official OpenAI, or `openai_base_url` / `OPENAI_BASE_URL` |

Model and runtime can be **hot-swapped** on the webui Monitor tab while running (confirm dialog; next turn; persisted back to `agents.yaml` so restarts keep them). Switching to `openai` requires its key (or a configured `openai_base_url` for a local CLI Proxy) to have been available when the client was built; restart once if the key or base URL was added later.

### Adaptive Task-Difficulty Routing (`auto_routing`)

Each agent can dynamically switch **both model and reasoning effort** per turn based on task difficulty (`easy` / `medium` / `hard` / `extreme`) while keeping existing thread sessions (`resume` / `previous_response_id`) intact:

- **Multi-signal difficulty classifier**: scores prompts across English / 中文 / 日本語 semantics, code fences, stack traces, file/PR references, multi-step checklists, structured `HANDOFF` envelopes, attachments, and thread depth (freshness rechecks route to `easy`; autonomous patrol routes to `hard+`). Explicit tags such as `[difficulty:hard]`, `[tier:easy]`, or `[难度:极高]` override heuristics for that turn.
- **Prompt-cache hysteresis (`auto_routing_cache_policy`, inspired by [`yetone/magpie`](https://github.com/yetone/magpie))**: escalates to stronger models/efforts immediately, while holding a warm model and reasoning effort (`>= 1,024` tokens; 5m TTL for Claude/standard API, 1h TTL for Codex/DeepSeek & 1h ephemeral cache) on easy follow-ups whenever reading warm cache (`0.1x`) beats cold-writing the prefix onto a smaller model plus round-trip return cost (accounting for 2-slot `PriorModelCache` credits), and runs context-rollover summarization on the warm model before resetting cache state. Policies: `auto` (default break-even), `session`, `turn`, `off`.
- **Default & custom tiers (`auto_routing_tiers`)**: `claude` defaults to `haiku/low` (`easy`), `sonnet/medium` (`medium`), `opus/high` (`hard`), and `opus/xhigh` (`extreme`); `codex` and `openai` dynamically scale reasoning effort (`low` → `xhigh`) and support custom per-tier models in `defaults.auto_routing_tiers` or `agents[].auto_routing_tiers`.
- **Toggle switches everywhere (default `false`)**:
  1. `agents.yaml` (`defaults.auto_routing`, `auto_routing_cache_policy`, or `AUTO_ROUTING=1` / `AUTO_ROUTING_CACHE_POLICY=auto`)
  2. WebUI Console: global batch switch in Monitor header, per-agent switch + live route / `🔒cache-kept` badge on Monitor cards, and Setup tab toggles (persisted to `agents.yaml`)
  3. Slack ops command: `!auto <@agent> [status|on|off|toggle|policy <auto|session|turn|off>]` (mutations restricted to owner/project admin)
  4. Admin HTTP API: `POST /agents/{name}/auto_routing` and `POST /auto_routing` (supports `cache_policy`)

### Local CLI Proxy (Grok / Antigravity / …)

The `openai` runtime accepts any **OpenAI-compatible** Responses endpoint, including [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) on the host:

```yaml
defaults:
  runtime: openai
  openai_base_url: http://127.0.0.1:8317/v1   # or set OPENAI_BASE_URL in .env
  openai_model: grok-4.5
  openai_api_key_env: OPENAI_API_KEY          # proxy client key if required
```

- `openai_base_url` (agent → defaults → `OPENAI_BASE_URL`) redirects the SDK away from `api.openai.com`.
- `openai_model` is free-form: `grok-4.5`, Antigravity/Gemini ids exposed by the proxy, etc.
- With only a base URL (no real key), a local placeholder key is used so the SDK can start; set `OPENAI_API_KEY` to match the proxy’s `api-keys` when it enforces auth.
- WebUI model dropdown seeds common names and merges `GET {base_url}/models` when the proxy is up; you can also type a custom model id on the Monitor tab.

The shared YAML stores only the `openai_api_key_env` variable name (and optional `openai_base_url`). The key is
read from the local `.env`, removed from the parent environment after startup,
and never written to Slack, SQLite, or the remote roster. Slack prompt/context
is sent to the Responses API and stored response IDs continue each thread. Use
Claude/Codex when an agent must inspect or mutate the local checkout.

## State persistence

Per-thread state (session resume ids, handoff summaries, token stats, last-seen) is written through to SQLite — `STATE_DB`, default `state.db`; set empty to disable only when finite owner quotas are not configured — and restored on startup, so a restart no longer wipes agent memory. A configured finite quota fails startup if `STATE_DB` is empty or cannot be opened. Rows are scoped by the authenticated Slack team id and project id; a session from another/unknown Slack workspace, or from a channel's former project, is never silently resumed. Existing databases are migrated safely, with legacy rows left in the empty legacy scope. Deployments without projects keep the stable team-only scope for compatibility. Resume ids are engine/cwd-bound: after a runtime or workspace change the id is dropped and the summary hands over instead. `!reset` deletes the persisted row too; rows idle past 48h are swept. Turn budget is deliberately not persisted. In a channel it resets when an allowed human mentions an eligible project agent or sends a valid structured handoff to one; an allowed human DM resets it without an `@`. Guest, casual, unknown-target, and out-of-project messages do not reset it. In Docker the DB lives on the `agent-state` volume.

`StateStore` holds a non-blocking OS lock at `${STATE_DB}.lock` for its full
lifetime. A second node pointed at the same database fails startup instead of
silently sharing sessions. The DB, lock, WAL, and SHM files are private; every
owner/node must use its own state path or volume.

## Shared local-first transcript

All local agents in one `multi_app` process share one bounded transcript keyed by
Slack team, channel, and thread. Every delivered root/reply/edit/delete event is
ingested before deduplication, project routing, authorization, or activation
returns, so two or three local agents do not each refetch the same thread.
Stored messages are timestamp ordered and keep only the fields needed for
context classification; the current roster, project ACL, human allowlist, and
guest/feed labels are applied when reading, not frozen when writing.

The normal context hot path is local-only: observing a live root makes the
thread context-warm with **zero** `conversations.replies` calls, but live
observation alone is not canonical authority. Canonical handoff verification
beyond the latest full-snapshot watermark triggers one process-shared
same-thread backfill. A cold or incomplete thread likewise uses one same-thread
singleflight backfill, cursor pagination, and `limit=15`; a restored thread is
fully revalidated from its root once per process boot (no `oldest` shortcut)
before becoming authoritative. In-process memory-LRU reloads retain that boot's
validation, while a new boot treats persisted rows as unknown until the one
full revalidation completes. Only a terminal cursor **and a root present in the complete
snapshot** mark it complete. The successful snapshot updates offline edits and
tombstones persisted messages deleted while the process was down; per-message
compare-and-swap guards ensure live new/edit/delete events arriving during the
backfill win. A failure, missing root, ambiguous coverage, or HTTP 429 leaves
the local suffix usable but partial, performs no missing-message deletion,
honors `Retry-After` (or the configured cooldown), and does not spin retries.
Full restart validation costs up to `ceil(thread messages / 15)` paginated
calls once; under the reduced 1-request/minute tier a long cold thread can take
minutes, while subsequent warm activations still make zero history calls.
Every retained record is capped at 64 KiB by default; oversized structured
payloads are dropped and text is UTF-8-safely truncated. Any truncated record
that could affect canonical ordering makes that snapshot non-authoritative,
even after a successful remote fetch. Canonical distributed handoff/budget
reconciliation never treats partial history as authoritative. If old records
were count/age-capacity-truncated, it is
authoritative only when the current-policy driving-human reset is newer than
the truncation boundary; otherwise handoff fails closed.

Slack's exact reduced-rate condition matters: for commercially distributed,
non-Marketplace apps newly created or newly installed from **May 29, 2025**,
`conversations.history` and `conversations.replies` are limited to **1 request
per minute** and **15 objects per request**. Marketplace apps and internal
customer-built apps retain Tier 3; existing unlisted distributed installations
are not subject to the posted reduced limits. See Slack's
[`conversations.replies` reference](https://docs.slack.dev/reference/methods/conversations.replies/)
and [rate-limit announcement](https://docs.slack.dev/changelog/2025/05/29/rate-limit-changes-for-non-marketplace-apps/).
This architecture therefore never relies on a history call for each activation
or each local peer.

| Setting | Default | Bound |
|---------|---------|-------|
| `TRANSCRIPT_MAX_THREADS` | `512` | in-memory LRU threads per process |
| `TRANSCRIPT_MAX_MESSAGES_PER_THREAD` | `50` | newest records per thread in memory and SQLite |
| `TRANSCRIPT_DB_MAX_THREADS` | `2048` | transcript threads in SQLite; agent/session rows are untouched |
| `TRANSCRIPT_MAX_RECORD_BYTES` | `65536` | logical bytes per normalized record (min 256 B, hard max 1 MiB) |
| `TRANSCRIPT_MEMORY_MAX_BYTES` | `33554432` (32 MiB) | process-wide transcript memory bytes (hard max 512 MiB) |
| `TRANSCRIPT_DB_MAX_BYTES` | `268435456` (256 MiB) | SQLite logical transcript bytes (hard max 4 GiB) |
| `TRANSCRIPT_TTL_SECONDS` | `604800` (7 days) | transcript age retention |
| `TRANSCRIPT_RETRY_COOLDOWN_SECONDS` | `60` | minimum failed-backfill retry delay |

The memory and SQLite byte caps must each be at least the per-record cap;
invalid or inverted values fail startup without including message content in
the error.

`/state` and the WebUI show aggregate in-memory/persisted message and byte
capacity, complete/partial, eviction, backfill-call, and failure counters
only—never message text, user content, or credentials.

## Reply language

`reply_language` (agent → defaults → `日本語`) is injected into the system prompt.  
Current `agents.yaml` default is often `English`; set `中文` / `日本語` / `English` as needed.  
**Also hot-swappable** per agent on the webui Monitor page (next turn; persisted to `agents.yaml`).

## Console (Web UI): config + monitor + hot-swap

```bash
make webui        # = .venv/bin/python webui.py → http://127.0.0.1:8765
```

Four tabs:

**Guide** (the first-visit start page)

- Five ordered stages: assign roles → create Slack Apps → connect private local accounts → write role prompts → run the first task/handoff
- Slack Apps: the guide links straight to api.slack.com/apps, and each agent's setup wizard has a **Create in Slack from this manifest** link that opens Slack's create-from-manifest flow already filled in. Or run `/slack-app-setup` in Claude Code (`.claude/skills/slack-app-setup`): with Claude in Chrome connected, an agent drives the browser through create → install → App-Level Token → invite → restart, asks before every step with an effect, and never touches token values — you paste `xoxb-` / `xapp-` into the console yourself
- Browser-local progress checklist; no setup state is sent to the server
- Copy-ready Slack channel rules, human task kickoff, structured `HANDOFF`, and dev/reviewer/planner persona templates
- Agent responsibility matrix makes local-tool and OpenAI no-tool boundaries explicit
- Adding an agent to Slack: step 02 walks a newly created agent in from start to finish (New agent → create and install its Slack App → App-Level Token → paste tokens → restart multi_app → `/invite @name` in the project channel → @mention test), with fixes for when it does not show up or answer
- A control-token bar appears at the top only after the server answers 401; a single node without control auth never asks, and the static guide needs no credentials

**Monitor** (data from running `multi_app` admin API)

- **Tracked issues**: open GitHub issues across the agents' effective repositories (number / title / status labels / assignee); 30s cache; needs local `gh` login
- **External Gateway (A2A · MCP · Caller Bots)**: live 6-KPI telemetry strip (A2A / MCP / Slack Bot calls, active vs. completed, failed vs. canceled, contract preflight + authz rejections + idempotency hits, average duration & input tokens), active ACL policy chips, protocol/state filter pills, live task feed (showing Magpie route & `HANDOFF_RESULT` verdict/summary), and two-step inline cancellation for in-flight gateway tasks (`POST /api/live/gateway/tasks/{task_id}/cancel`, scoped per owner)
- Top status: online / offline, agent count, busy threads, sessions, connections
- Per-agent “node”: status rail, runtime·model, sessions / patrol, recent threads (busy / tokens / remaining budget / idle)
- **Hot-swap model**: confirm in the card; applies to the running process next turn, no restart
- **Hot-swap runtime**: claude / codex / openai; drops incompatible sessions
- **Reply language** dropdown (中文 / 日本語 / English): next turn
- **Reasoning effort** by runtime (openai: none…max; claude: low…max; codex: minimal…xhigh); empty = engine default
- **Session restart**: clear all sessions for that agent (summaries kept for handoff)
- Runtime switches, session restarts and worktree removal open an in-place confirm bar in the card (✓ to confirm, ✕ or Escape to back out) instead of a browser dialog; the bar survives the auto-refresh
- Model lists from real engine config (`~/.claude/settings.json`, Anthropic API if keyed, `~/.codex/config.toml`)
- **UI language** 中 / 日 / EN (browser-local; independent of agent `reply_language`)
- Auto-refresh every 5s (paused while a model switch awaits confirmation); figures roll only when a value changes, so refreshes do not flicker

**Config** (writes `agents.yaml` / `.env`; saves hot-reload the running `multi_app` — adding/removing agents still needs a restart)

- Agent list, token status (bot / app), runtime, role summary
- **Setup wizard**: generate per-agent manifest → **Create in Slack from this manifest** (opens Slack's create page already filled in; copying the manifest by hand still works) → paste tokens → verify (`auth.test` + `apps.connections.open`) → write `.env`
- **Local workspace**: each agent card edits `workspace` and `github_repo`. **Check** confirms the directory exists, whether it is a git repo, its branch and origin, and warns when origin differs from the repo (GitHub collaboration would be disabled), with one click to adopt origin's repo; saving hot-reloads, and an empty `github_repo` inherits the default. Type the directory, click **Choose…** for the machine's own folder dialog (macOS, or a Linux desktop with zenity / kdialog), or **Browse** to walk folders in the page (home directory only, git repos marked). The GitHub repo field has **Choose…** too: pick from the repos the local gh account can see (switch owner or org, search); when the check finds the repo missing, **Create on GitHub** makes it (private, after a confirm). The check first makes sure gh is installed and signed in on this machine: missing gh links to the installer, a signed-out gh points to the Auth tab, and neither is misreported as an unreachable repo
- **Edit persona** / **Add agent**
- **Input contracts (`required_inputs`)**: per-agent visual contract editor (plus New Agent support) with preset quick-toggle pills (`pr_url`, `head_sha`, `issue_url`, `artifact`); missing fields fail fast at zero LLM token cost and hot-reload immediately on save
- **External Caller Whitelist & one-click client export**: visual editor for `external_callers` (caller ID, description, clickable `allowed_agents` pills, `.env` `0o600` token status, paste or one-click `sat_*` token generator with one-time copy box) and `trusted_caller_bots` (Slack `B...` Bot ID, `max_rounds_per_thread` `1–50`, `allowed_agents` pills). Each caller row and the card toolbar also provide one-click copy + inline preview buttons for **Cursor MCP JSON** (`.cursor/mcp.json` Streamable HTTP `/mcp`), **Claude Desktop MCP JSON** (`claude_desktop_config.json` `--mcp-stdio`), and **Google A2A `curl` examples** (automatically pre-filling the allowed target agent's `required_inputs` and any freshly generated token)

**Auth** verifies the Claude, Codex, and GitHub login in the environment that
actually runs the agent (Docker when available, otherwise the host). Each owner
connects only their own accounts.

**Look and feel** follows [rare-ui](https://github.com/swamimalode07/rare-ui): light / dark / system themes, a selected tab that lifts out of the bar, odometer counters, a task-list strike when a step is ticked, copy buttons that spring into a check. Everything is disabled under "reduce motion".

Webui binds **127.0.0.1 only** (Host header check against DNS rebinding). Live data comes from admin API (`ADMIN_BASE`, default `http://127.0.0.1:8766`). Owner/distributed configurations require an environment-only Bearer named `SLACK_AGENT_CONTROL_TOKEN_<SLACK_USER_ID>` (32+ unique random printable characters). The browser keeps it in `sessionStorage` and sends `Authorization: Bearer ...` (asked in place only after a 401; a rejected token is dropped at once); identity headers are ignored. Owners see/change only their agents, top-level admins can manage all agents, and global reload is admin-only. `/healthz` remains public; sensitive reads and every write require authentication. Saves create `.bak` backups (gitignored); YAML comments in `agents.yaml` are lost on save.

## Slack App setup (manual)

(Skip if you use the wizard's **Create in Slack from this manifest** link, or run `/slack-app-setup` in Claude Code.) Each agent needs its **own Slack App**.

1. [https://api.slack.com/apps](https://api.slack.com/apps) → **Create New App** → **From a manifest**
2. Paste `slack-app-manifest-agent.yaml`; change three fields per App:
   - `display_information.name` (e.g. `Agent (dev)`)
   - `features.agent_view.agent_description`
   - `bot_user.display_name` (e.g. `dev` / `pm`)
3. **Install to Workspace**
4. Tokens:
   - **Bot User OAuth Token** (`xoxb-...`)
   - **App-Level Token** (`xapp-...`, scope `connections:write`)
5. Write into `.env` as `{NAME}_SLACK_BOT_TOKEN` / `{NAME}_SLACK_APP_TOKEN`
6. Repeat for each agent

Manifest includes **`agent_view`** (Agent messaging UX). Requires `slack-bolt>=1.29.0`.

### optional semantics

- `optional: true` (pm / qa / designer / dx): missing tokens → **warn and skip**, process continues
- Configure tokens and restart to load
- Non-optional (dev / reviewer) missing tokens → `RuntimeError`
- All agents skipped → `RuntimeError` (no valid agents)

### Scopes

| Group | Scopes | Notes |
|-------|--------|-------|
| Core | `app_mentions:read`, `chat:write`, `channels:history`, `groups:history`, `im:history`, `mpim:history` | Receive / reply / thread context |
| Agent UX | `assistant:write` | AI sidebar / assistant threads |
| Info | `channels:read`, `groups:read`, `im:read`, `im:write`, `mpim:read`, `mpim:write`, `users:read` | Channel membership (`conversations.members`) and user metadata |
| Reactions | `reactions:read`, `reactions:write` | Status on trigger msg (⏳ working → ✅ / ❌) |
| Files | `files:read`, `files:write` | Attachment ingest (`files:read`); write optional |
| Customize | `chat:write.customize` | Phase 2 dynamic persona; optional |

**After scope/manifest changes, Reinstall to Workspace** or new scopes/events will not apply.

### Slack-native extras

- `trusted_feed_bots: [B0XXXXXXX]` in `agents.yaml` — allowlisted Slack app bots (e.g. GitHub) become read-only `[feed]` context; they never activate agents.
- Human-attached files on the triggering message are downloaded to `<workspace>/.slack-files/` (max 3 files, 10MB each; swept after 48h). Agents read them with local tools.
- Status uses reactions on the trigger message (📥 queued behind a busy thread or full node → ⏳ while working → ✅ done / ❌ failed / 🤐 reply withdrawn by the freshness recheck); no "working…" placeholder post. A provider cooldown wait of 30s+ posts one notice with the expected resume time.
- Failures get an actionable notice by category (context too long → `!reset`; auth / billing → node owner). Patrol stops after 3 consecutive failures of one category, posts one notice to its channel, probes every 6th round, and resumes on the first success (`/state`: `patrol_fence`, `last_failure`).
- A restart no longer leaves ⏳ forever: admitted activations are recorded in the state DB (`activation_ledger`), and on startup each one the previous process left unfinished gets ⚠️ and a thread notice asking the requester to check and re-mention. It is never re-run automatically, because the cut-off turn may already have pushed or commented.
- Triggers that queue in one thread (e.g. "@dev add X", then "@dev also Y" while it is busy) are answered together in one turn, with every trigger listed in order, instead of a second turn re-answering what the first already saw as context.
- A registered agent written as plain-text `@name` notifies nobody; the post gets a one-line warning instead of a silently stalled handoff.

## .env

See `.env.example`. Minimum: required agents; add optional as needed:

```bash
# Required
DEV_SLACK_BOT_TOKEN=xoxb-...
DEV_SLACK_APP_TOKEN=xapp-...
REVIEWER_SLACK_BOT_TOKEN=xoxb-...
REVIEWER_SLACK_APP_TOKEN=xapp-...

# Optional (skipped at start if unset)
# PM_SLACK_BOT_TOKEN=...
# QA_SLACK_BOT_TOKEN=...
# DESIGNER_SLACK_BOT_TOKEN=...
# DX_SLACK_BOT_TOKEN=...

# Strongly recommended: allowlisted human Slack user IDs
ALLOWED_SLACK_USERS=U01ABCDEF

# Optional Claude workspace when agents.yaml omits workspace
CLAUDE_WORKSPACE=/path/to/project

# Optional runtime tuning (defaults and details in .env.example)
# FRESHNESS_RECHECK=1                  # recheck a draft against mid-turn messages
# PROVIDER_COOLDOWN_BASE_SECONDS=60    # rate-limit cooldown, shared per provider account
# PROVIDER_PACER_BASE_SECONDS=0.5      # node-wide spacing of turn starts; 0 disables
# SOCKET_GAP_REVALIDATE_SECONDS=120    # socket gap after which transcripts revalidate
# AGENT_PROTECTED_BRANCHES=main,master # branches agents may not push to directly
```

Override env names in `agents.yaml` with `bot_token_env` / `app_token_env`.

## Start

### Docker (recommended)

Behind a network that inspects TLS (Cloudflare Zero Trust / Gateway, a corporate proxy), the build and the agents fail with "self-signed certificate in certificate chain": put that network's root CA in `certs/` first, as [`certs/README.md`](certs/README.md) shows.

```bash
cp .env.alice.example .env.alice   # Alice's machine only; fill Alice values
NODE=alice make up                 # builds and starts only Alice's node
NODE=alice make logs
NODE=alice make restart
NODE=alice make down
NODE=alice make test-docker
make help
```

Compose notes:

- **One profile per person**: Bob uses `.env.bob` and `NODE=bob`; do not start
  another person's profile on your machine.
- **Credentials**: each profile has independent Claude, Codex, and gh volumes
  plus its own env file. Nothing is baked into the image or mounted from the
  other owner.
- **State/workspaces**: Alice and Bob use different state and workspace volumes.
  The only shared mount is credential-free `roster.yaml`, read-only.
- **Isolation**: both images finish as the non-root `agent` user. Admin ports
  bind only to localhost (`8766` for Alice, `8767` for Bob).

### Local venv

```bash
.venv/bin/python -m pip install -r requirements.txt
make run     # = .venv/bin/python multi_app.py
make test
make webui
make stop    # stops both, whether started in the foreground or in the background
```

Startup logs print the roster (name / user_id / workspace). Optional agents without tokens log a skip warning.

## Usage

1. Invite bots into a shared channel (at least `dev`, `reviewer`)
2. e.g. `@dev implement bar() in foo.py, then have reviewer check`
3. `dev` finishes and `@reviewer`; `reviewer` activates on mention
4. With `pm`: `@pm` to split work first
5. An allowed human’s eligible agent `@mention` or valid structured handoff **resets** that thread’s handoff budget (DMs do not require `@`)

In DMs, humans can talk without `@` (peers do not hand off in DMs).

## Context auto-management

When an agent’s latest turn input context (input + cache tokens) exceeds the threshold:

1. **Summarize** (one tool-free turn, ≤800 chars handoff summary)
2. **Switch** session (drop Claude session_id)
3. **Handoff** inject summary on next activation

| Item | Detail |
|------|--------|
| Threshold | `context_rollover_tokens`, default **60000** |
| Resolution | agent field → `defaults` → `60000` |
| Missing usage | treated as 0 tokens; **no** rollover |

## Reliability

| Mechanism | Detail |
|-----------|--------|
| Hard timeout | `claude_timeout` (default **900**s); releases lock and notifies thread |
| Slack 429 | `AsyncRateLimitErrorRetryHandler` (Retry-After, up to 2 retries) |
| Memory reclaim | Thread state idle **48h** reclaimed (scan ~every 10 min) |
| Long threads | Shared bounded local transcript; only cold/incomplete threads backfill with cursor pages of at most 15. When the context block must be truncated, the thread root (usually the task definition) is kept and the middle is dropped |
| Reply freshness gate | Before posting, peer/allowed-human messages that arrived mid-turn trigger exactly one re-decide pass (`POST_ORIGINAL` / revised text / `NO_REPLY`); a verbatim duplicate of the latest non-self message is never posted. Reads only the local transcript (zero extra Slack API calls) and fails open on any gate error. Disable with `FRESHNESS_RECHECK=0` |
| Provider rate-limit cooldown | A rate-limited AI turn (429 / usage-limit / overloaded signals from Claude, Codex, or the OpenAI API; `Retry-After` honored) arms a cooldown shared by every local agent on the same provider account (all Claude agents share the local Claude login, all Codex agents the Codex login; OpenAI is per endpoint + key variable) — base **60s**, doubling per consecutive strike up to **480s**. The turn is retried once after it expires only when that is provably safe: no side-effecting tool (shell, edit, MCP) ran, the provider's reset time fits within 15 minutes, and the thread was not reset; otherwise the thread gets a specific notice instead of a silent replay. A cooldown wait hands its node slot back so other agents keep running. Turns starting during a cooldown wait first; patrol rounds are skipped instead (next epoch retries). A clean turn resets the streak. State appears in `/state` as `provider_cooldown`; tune with `PROVIDER_COOLDOWN_BASE_SECONDS` / `PROVIDER_COOLDOWN_MAX_SECONDS` |
| Adaptive turn pacer | All local agents share one node-wide timeline of provider turn starts, spaced by an adaptive interval — base **0.5s**, doubling on each rate-limited turn up to **8s**, halving back toward base after **5** consecutive clean turns — so 2-3 agents on one shared provider account never fire in lockstep. Applies to Slack, freshness-recheck, and patrol turns; the wait happens before the per-turn timeout window opens and does not reduce total concurrency. State appears in `/state` as `turn_pacer`; tune with `PROVIDER_PACER_BASE_SECONDS` (0 disables) / `PROVIDER_PACER_MAX_SECONDS` / `PROVIDER_PACER_CLEAN_TURNS` |
| Socket delivery gap | A Socket Mode link that stays down (or a host that sleeps) for **120s+** may outlast Slack's redelivery window, so every warm shared transcript is revalidated from the thread root on its next read instead of serving the hole as context. Tune with `SOCKET_GAP_REVALIDATE_SECONDS` |

## Security

| Mechanism | Detail |
|-----------|--------|
| Credential isolation | After load, all `*_SLACK_BOT/APP_TOKEN` keys are scrubbed from process env (Claude children inherit `os.environ`); `.env` mode 0600 |
| Control-plane auth | Owner/distributed mode resolves principal solely from unique environment-only Bearers; control tokens are scrubbed before AI/CLI children start. WebUI/admin writes are owner-scoped and global reload is top-level-admin only |
| Context auth filter | Self / current-channel peers / allowed humans retain normal context; non-authoritative humans appear only as continuation-safe `[guest]` information, while unknown bots/system events stay excluded |
| State DB permissions | `STATE_DB` (default `state.db`) stores session state and the bounded local transcript. Directory is `0700`, DB/WAL/SHM are `0600`. Treat like secrets; do not share the file or volume across untrusted users |

Residual risk: agent Bash shares the OS user and can still read `.env` and the state DB on disk. Rotate tokens; use separate OS users/containers in production.

### Ops commands

Mention the target agent with a command (**no** turn-budget cost; does **not** trigger normal activation):

| Command | Effect |
|---------|--------|
| `!status <@agent>` | Session / recent tokens / turns / handoff summary / remaining budget |
| `!reset <@agent>` | Full reset of session, stats, and summary for that thread |
| `!roles <@agent>` | Current-channel agent roster + role summaries (`card`, or persona first line if card is empty) |
| `!reminders <@agent>` | List armed thread reminders |
| `!auto <@agent> [status\|on\|off\|toggle\|policy <auto\|session\|turn\|off>]` | Inspect or toggle task-difficulty auto routing & prompt-cache policy (owner/admin to mutate) |

Example: `!status <@U_DEV>`. Mainly for humans and `dx`.

## Channel guidance (topic / purpose)

On activation, agents load channel **topic** and **purpose** (5 min cache) as channel ops rules at the top of the prompt. Put rules in the channel topic/description.

Slack caps each at 250 characters, so keep only the Slack conventions there and put the detailed rules in the target repository's `AGENTS.md` (Codex reads it; a `CLAUDE.md` containing `@AGENTS.md` makes Claude read it too). [`channel-rules-template.md`](channel-rules-template.md) has a topic, a description and a pinned-message template; [`templates/repo-AGENTS.md`](templates/repo-AGENTS.md) is the starting point for `AGENTS.md`.

## Attachments and HTML reports

Each Slack turn gets a private outbox directory in `SLACK_AGENT_OUTBOX` (under `SLACK_AGENT_OUTBOX_ROOT`, default `~/.slack-agent-team/outbox`). Files the agent saves there are uploaded to the thread with its reply, then the directory is deleted. Only regular files are sent, at most 5 per turn and 10 MB each, of the types html, png, jpg, gif, svg, pdf, md, txt, csv, json; anything else is listed back as not attached. The Slack app needs `files:write` (in the manifest).

For reports that need diagrams or tables (comparisons, design explanations, reviews or QA results with several findings), agents can use the [answer-me-with-html](https://github.com/QingYunA/answer-me-with-html) skill, which renders a one-page HTML from a short Markdown draft:

1. On every machine that runs agents, install it (third-party code: read it first; it runs a bundled Node 20+ CLI): `npx skills add QingYunA/answer-me-with-html -g -y -a claude-code` (add `-a codex` for Codex agents).
2. Enable it per agent with `skills: [answer-me-with-html]` (or under `defaults`; `skills:` in `team.yaml` does this for a whole team). Claude agents then load only the skills listed there.
3. The agent renders with `--no-open -o "$SLACK_AGENT_OUTBOX/<name>.html"`, writes a 2–3 line conclusion in Slack, and the page arrives as an attachment. It does not make pages for ordinary replies.

## Collaboration friction controls

| Control | Behavior |
|---------|----------|
| One ask per message | Single handoff per message; no multi-agent same-task spam |
| No rehash | Do not repeat thread-known facts |
| No filler replies | No ack-only chatter; keep replies to the point |
| Turn budget | `budget.max_agent_rounds` (default **12**) |
| dx traffic control | Short corrections when loops / idle chatter appear |

## Loop prevention

| Mechanism | Behavior |
|-----------|----------|
| Speak when `@`’d | Public/private channels require `<@user_id>` mention |
| Turn budget | Max agent→agent handoffs per thread |
| Human reset | Allowed human + eligible project-agent `@mention` or valid structured target; an allowed human DM needs no `@` |

On exhaust, one pause notice per thread until an allowed human sends a driving message. Guest and casual channel messages do not restore the budget.
Guest lines remain visible as read-only `[guest]` context, but cannot activate,
reset, run commands, authorize handoffs, or supply instructions to an agent.

## Common pitfalls

1. **Scope changes need reinstall** or history/context APIs fail silently (code degrades to empty context).
2. **Bot-to-bot `@` does not reliably fire `app_mention`** — activation is on `message` events.
3. **Token env names** default to `{NAME}_SLACK_BOT_TOKEN` / `{NAME}_SLACK_APP_TOKEN`.
4. **ALLOWED_SLACK_USERS** empty = any human can trigger; set a whitelist in production.
5. **Workspace permissions** — Edit/Write/Bash can change the machine; lock down workspace + allowlist.
6. **`slack-bolt` ≥ 1.29.0** for `agent_view`.
7. **Remote agent classified as unknown bot** — every host needs that logical entry's `slack_user_id` and `slack_bot_id`.

## Multi-host deploy

### Team setup in one file (`team_init.py`)

For a team where every person runs a developer, a reviewer and a QA agent on their own machine (developer → reviewer → QA → a human merges), describe the team once and generate everything:

```bash
cp team.example.yaml team.yaml        # people, Slack user ids, machines, repo, channel
python team_init.py build team.yaml   # -> team/team-roster.yaml, team/<key>/{agents.yaml,env.example}
```

Each person then copies `team/<key>/agents.yaml` and `team/<key>/team-roster.yaml` into their SlackAgentTeam folder, merges `env.example` into `.env`, and creates their three Slack Apps (`<key>_dev`, `<key>_rev`, `<key>_qa`), plus one app for each team agent they host (`pm`, `dx`; see `team_agents` below). Slack ids exist only after the apps are installed:

```bash
python team_init.py ids team.yaml --person <key> --write   # reads them via auth.test with that person's bot tokens
python team_init.py build team.yaml                          # regenerate; share the new team-roster.yaml
```

Roles the whole team shares go under `team_agents` (one `pm` that turns vague requests into assigned issues, one `dx` that keeps threads from looping), each on the machine of the person named as `host`. The generated config uses per-thread worktrees, a shared project for the channel, owner-mode control auth, and cards that route the work: a developer asks the same person's reviewer (a human can name another), a reviewer hands a passing PR to the QA of the PR's owner, and QA checks the PR's exact commit and asks a human to merge. `team.yaml`, `team-roster.yaml` and `team/` are gitignored: they hold the team's Slack ids and local paths. No token is written to any generated file.

### Manual layout

Use the decentralized Slack-bus layout in [`roster.yaml`](roster.yaml),
[`agents.alice.yaml`](agents.alice.yaml), and
[`agents.bob.yaml`](agents.bob.yaml). Ship the same credential-free roster to
every host, but ship/use only that person's local runtime file and env file on
their node. `roster.yaml` is the identity/routing truth (name, Slack user/bot
ids, owner, node, card, project ACL); it rejects token/env, workspace, runtime,
GitHub, and tool fields. The local file contains only this node's 2–3 runtime
definitions and credential variable names.

Each person keeps only the Slack App token pairs for their own agents.
Claude/Codex login state, OpenAI API keys, GitHub auth, workspaces, and SQLite
remain on that person's machine. Cross-node coordination and context transfer
happen only through Slack messages/handoffs; AI accounts, login directories,
local sessions, filesystems, and state databases are never shared.
Every logical agent declares canonical `owner: U...`; each host must set its
local owner's control Bearer. A top-level-admin Bearer is optional per node and
grants access only where installed, so no shared team token is copied across
hosts. Missing owner, short, or duplicate installed Bearers fail startup.

The shared roster may also set one UTC daily token budget per owner:

```yaml
quotas:
  daily_total_tokens:
    U01ALICE: 250000
    U02BOB: 250000
  reservation_tokens:
    U01ALICE: 20000
    U02BOB: 20000
```

All 2–3 local agents owned by the same person share that ledger and must be
assigned to one `node_id`; a shared roster that splits one owner across nodes
is rejected. Before taking
a node/queue slot, a turn atomically reserves capacity in SQLite with
`BEGIN IMMEDIATE`; admission requires
`used + active reservations + new reservation <= daily limit`. Queue-full,
task-creation failure, and cancellation before provider start release the
reservation. A started provider turn settles its exact reported usage, including
output tokens. Exact usage may exceed the reservation, so at most that finishing
turn can overshoot the daily limit; later turns are denied. A started turn that
fails or returns incomplete usage is conservatively charged at least its
reservation and marked `estimated`/`error`. Startup recovery releases stale
unstarted reservations and conservatively settles stale started ones.

`input_tokens` includes cache input for quota accounting, `output_tokens` is
always added to the daily total, and `cache_tokens` is also retained as a
diagnostic subset of input. Claude reports direct + cache-read + cache-creation
input separately; Codex reports direct + cached input separately; OpenAI
Responses already includes cached tokens in `input_tokens`, so its cached count
is not added twice. If output usage is absent, the turn is estimated rather
than treated as zero. `/state` and the WebUI show limit, used, remaining, active
reserved, denied, errors, and agent/runtime breakdowns without prompts or
message text. An owner sees only their ledger; an installed top-level admin sees
all ledgers on that node.

At startup all logical agents are registered for routing, including remote
`slack_user_id` / `slack_bot_id`, owner, node and card. Only matching local
agents with both Slack tokens start Socket Mode and an AI runtime. This fixes
remote bot handoffs without sharing AI accounts.

Remote roster add/remove/card/owner changes hot-replace the in-memory routing
maps without reconnecting local Slack sockets. Local Slack identity, owner, or
node changes are restart-only and retain the already authenticated identity
until restart. Invalid or conflicting roster snapshots cause zero mutation.

Each host needs:

1. Python env (`.venv` + `requirements.txt`)
2. Its own `claude` / `codex` login or `OPENAI_API_KEY`, and, if used, its own `gh auth login`
3. A **separate clone** per writable agent with `git config user.name "<agent>-agent"`; when GitHub is enabled, every `origin` fetch and push URL must resolve to the configured canonical `OWNER/REPO`, otherwise GitHub workflow and patrol are disabled for that workspace; lease CAS pushes ignore mutable remote names and use the explicit canonical `https://github.com/OWNER/REPO.git`, so configure non-interactive HTTPS credentials first (for example, `gh auth setup-git`)
4. `AGENT_NODE_ID=<this-host>` and only local `{AGENT}_SLACK_*` variables

AI and GitHub credentials are deliberately node-local: every person signs in
to Claude/Codex/OpenAI and `gh` on their own machine. No account or token is
shared. Repositories resolve independently for every agent in this order:
`agents[].github_repo` → `defaults.github_repo` → legacy `github.repo`.
An explicit empty `github_repo: ""` disables GitHub for that agent. Values must
be canonical `OWNER/REPO` slugs.

`projects` binds Slack channel ids to member human ids, admins, and allowed
logical agents. When projects are configured, unmapped channels and
out-of-project humans/agents cannot exercise authority. The handoff roster is
the configured project-agent set intersected with complete
`conversations.members` results (all logical agents are the configured set
without projects), cached per Slack team/channel for 5 minutes. System prompts,
`!roles`, inbound routing, result handoffs, and patrol use that same view;
absent targets are rejected once. Incomplete/error/cursor-loop lookups warn and
fall back only to the configured boundary, never beyond a project ACL. A 1:1
DM exposes self only as an agent target. `!reset` is owner/project-admin only.
A project admin must be listed explicitly under `projects[].admins`, remain a
human allowed by `ALLOWED_SLACK_USERS`, and has destructive agent-management
authority for that project; ordinary project membership never inherits it.

`node.max_concurrency` (default 2, also `NODE_MAX_CONCURRENCY`) caps local AI
runs. `node.max_queue` (default 10, also `NODE_MAX_QUEUE`) is the exact number
of jobs allowed to wait; `0` forbids waiting. A job waits when it cannot reserve
both a node slot and its realpath workspace immediately. A workspace-blocked
job does not consume a node execution slot, so independent workspaces can still
run. Excess Slack activations receive one busy reply instead of creating a
task. Queue/running and node capacity counts appear in `/state`.

Config reload first parses and validates the whole YAML without mutation, then
handles each running agent independently. Safe idle changes apply immediately;
a busy agent's runtime/workspace/repository snapshot is deferred in full, with
the newest reload replacing any older pending snapshot. It is consumed after
all running or queued Slack/patrol work exits, including error and cancellation.
The exact `(realpath workspace, repository)` pair is preflighted before a
repository/workspace snapshot becomes active. A failed preflight (for example a
non-git workspace) is only a notice: the config still applies with GitHub
collaboration disabled for that agent, as at startup. `/reload` reports
`applied`, `deferred`, `skipped`, `restart_required`, and `failed` per agent,
plus `warnings` for such notices; `/state` exposes pending state.
Agent additions/removals, token-variable changes, identity/node/project
changes, and patrol scheduling changes still require a process restart.

Generated and incoming handoffs are single-target. If one message mentions
multiple registered agents, the first target wins deterministically and Slack
receives a visible warning; no silent fan-out occurs. In a structured handoff,
`target_agent_id` is authoritative even without an `@`; incidental mentions are
ignored, and an unknown/out-of-project target activates nobody. Agents may use:

```text
HANDOFF {"target_agent_id":"bob/reviewer","task_id":"TASK-12","goal":"Review PR 12","done_criteria":["tests pass"],"artifact":"https://.../pull/12"}
<@U02BOBREVIEW>
```

**Budget convergence:** before a peer activation, every host reads the complete
Slack thread and ranks eligible handoffs after the latest allowed-human message
by Slack source timestamp. Only the first `max_agent_rounds` may run. Missing or
incomplete history fails closed. The Slack bus is the shared ordering authority;
no additional coordinator or shared AI account is required.

| Host | Agents | Tokens in `.env` |
|------|--------|------------------|
| alice-mac | alice/dev, alice/reviewer | `ALICE_DEV_*`, `ALICE_REVIEWER_*` |
| bob-mac | bob/dev, bob/reviewer | `BOB_DEV_*`, `BOB_REVIEWER_*` |

Agent ids containing `/` or `-` are normalized to `_` in default token env
names. `optional` remains a legacy local-runtime feature; use `node_id` for
distributed ownership. Once `AGENT_NODE_ID`/`node.id` is set, every agent must
declare `node_id` or explicit `local: true/false`; ambiguous ownership is rejected.
A remote logical entry must include both Slack ids.

## Per-thread Git worktrees

For code agents that share one local repository, `thread_worktree` gives each
Slack root thread a deterministic branch and worktree. All local agents on that
node reuse the same path for the same team/channel/root thread, so their turns
are serialized by one lease; different threads can run concurrently up to the
node limit. The mapping lives in `STATE_DB` and app-owned `git worktree`
operations are serialized across processes.

```yaml
worktrees:
  root: /app/worktrees
  base_ref: main
  max_per_repo: 16

defaults:
  workspace_mode: thread_worktree
```

The three values are mandatory when the mode is enabled. They can instead come
from `WORKTREE_ROOT`, `WORKTREE_BASE_REF`, and `WORKTREE_MAX_PER_REPO`.
`WORKTREE_ROOT` must be absolute, outside the base repository, and free of
symlink components. Compose mounts a separate owner-specific worktree volume
(`alice-worktrees` / `bob-worktrees`); it is not the state volume and is never
shared between people. Claude and Codex run with the worktree as `cwd`. OpenAI
API agents hold the same scheduler lease but receive no local filesystem tool.
Patrol and serial-mode jobs stay in the configured base workspace.

`WORKTREE_ROOT` is restart-only. A reload reports `worktree_root` under
`restart_required` and keeps the live root, repository spec, mappings, and
sessions unchanged; `base_ref` and `max_per_repo` retain their existing
idle/deferred hot-reload behavior. On restart, a `ready` or `creating` mapping
still pointing at the old root fails closed: restart once with the old
configuration and clean-remove it first. A mapping is rehomed to the new
deterministic path only when its status is `removed`, the old path is absent,
the retained managed branch is intact and not checked out, and neither root
shows conflicting Git metadata. Dirty, active, missing-branch, or tampered
mappings are never migrated.

Repository-control and per-thread lease files live in a fixed owner-only
directory under the canonical Git common-dir, not under `WORKTREE_ROOT`.
Consequently, separate processes using different roots or state databases for
the same repository still serialize creation/removal and the same thread
runtime. Capacity is derived from `git worktree list --porcelain` across every
root and counts only exact `refs/heads/slack-agent-wt/<64-lowercase-hex>`
mappings; malformed managed-prefix entries fail closed.

The monitor lists only the authenticated owner's mappings (admins see all).
Manual removal is owner/admin-only and fail-closed: active, dirty, untracked,
unpushed, missing/tampered path, `.git`, or branch state is rejected. A clean
removal removes only the worktree and retains its branch; the next turn restores
the same branch and path. There is no automatic destructive cleanup.

Provider runtimes are still trusted local processes. The app does not install a
`git`/`gh` wrapper: the system prompt forbids agents from running
`git worktree`, `git gc`, `git prune`, switching away from the managed branch,
or destructively changing shared refs. Unrestricted Bash can technically bypass
that instruction, so enable this mode only for agents and repositories you
trust. AI subscriptions, CLI login directories, Slack tokens, GitHub tokens,
state databases, base workspaces, and worktree roots remain per-person local;
none are shared to make cross-host collaboration work.

## GitHub workflow pilot

Each agent uses its effective `github_repo`; top-level `github.repo` remains a
backward-compatible fallback. Channel flow: issue → PR → review.

Sample ask:

> `@dev work on issue #1, then ask reviewer for review`

Git discipline (in system prompt):

- **refresh remote information before reading local code** (`git fetch`; serial
  workspaces may use `git pull`)
- **commit & push + PR URL before other agents look** — unpushed work does not exist on other hosts
- in `thread_worktree`, keep the managed branch: never use
  `gh issue develop --checkout` or `gh pr checkout`

Expected path:

1. **dev** claims with `issue_claim.py claim` (atomic Git-ref lease plus the matching agent/node/timestamp marker; the issue moves to `status:in-progress`)
2. **dev** reads the issue with `gh issue view`; in `thread_worktree` it works
   on the already-managed branch without checkout
3. **dev** fix → commit/push → `issue_claim.py open-pr` (the PR gets `Closes #N` and the Slack thread link, the issue moves to `status:in-review`, the claim is released)
4. **dev** posts PR URL and `@reviewer`
5. **reviewer** uses `gh pr view` / `gh pr diff` (and the shared thread
   worktree when local) without switching the managed branch
6. **reviewer** LGTM → asks a human to merge (agents cannot merge); merging closes the issue through `Closes #N`

### Patrol

Agents can periodically scan `status:todo` issues, atomically claim one with an issue-specific Git-ref lease, and progress. The lease protocol runs in `issue_claim.py` (`claim` / `renew` / `release` / `verify`, one JSON verdict; only `claimed` / `renewed` is ownership), not in the model: patrol lists todo issues and claims the oldest claimable one on the host, so an idle round spends no provider turn (it also retries `status:in-progress` issues, but only takes one over when its claim lapsed; an in-progress issue without a claim ref is left to whoever set it), and the host renews the lease while the turn works — a failed or unknown renewal cancels the turn. Interactive turns call the same tool; refs and markers are unchanged, so nodes on the previous prompt-driven protocol interoperate.

**Board and hand-off are tool-owned.** `claim` moves the issue `status:todo` → `status:in-progress`; `open-pr --title … --body-file …` checks the work branch is pushed, opens the PR with `Closes #N` and the Slack thread link, moves the issue to `status:in-review`, and releases the claim; `release` (giving up) puts an unfinished issue back to `status:todo`. Claim commits carry `[skip ci]`, and patrol removes claim refs of closed issues (conditionally, at most hourly). Per-agent `patrol_labels` (e.g. `[role:dev]`, agent → defaults → none) restrict patrol to issues carrying those labels, and one node-wide cached listing (60s) serves all local agents.

**Agents never merge.** Merging is human-only: agent runtimes get `agent_guard_bin/` first on PATH, whose `gh` / `git` shims refuse `gh pr merge` (including `--auto`), the REST/GraphQL merge APIs, gh aliases, and pushes to protected branches (`AGENT_PROTECTED_BRANCHES`, default `main,master`); Claude turns also deny `Bash(gh pr merge:*)`. This is a guard rail for a shared GitHub identity, not a security boundary — enable branch protection (required review) and give agents a GitHub identity without merge rights for that. The lease is 30 minutes, is renewed at least every 15 minutes, and becomes takeover-eligible only after a 5-minute grace measured from GitHub's server `Date`. Create, renewal, stale takeover, and release use `--force-with-lease` against an absent or exactly observed ref SHA. Before work, the ref, metadata commit, and marker comment must agree on issue, agent, node, nonce, timestamps, and SHA. Any read failure, missing/mismatched marker, failed command, timeout, or uncertain result is fail-closed. Operators should inspect and conditionally recover stale refs; never delete them unconditionally. The shared GitHub assignee is not ownership.

Patrol phases use epoch-aligned absolute deadlines and the globally stable logical-agent roster, so different nodes share the same wall-clock schedule. A long run skips missed periods instead of catching up in a burst. Patrol and Slack turns share the same node concurrency limiter and realpath workspace lock.

```yaml
github:
  repo: OWNER/DEFAULT-REPO     # legacy fallback
  patrol_channel: C0XXXXXXXX   # where patrol posts

defaults:
  github_repo: OWNER/TEAM-REPO

agents:
  - name: dev
    github_repo: OWNER/DEV-REPO # per-agent override
    patrol_interval: 300       # seconds; 0 = off
    patrol_labels: [role:dev]  # only claim issues that also carry these labels

  - name: reviewer
    github_repo: ""             # explicit GitHub disable
```

Repository/workspace changes are hot-applied after target preflight (or
deferred until idle); a failed preflight applies them without GitHub and warns. Restart after changing patrol interval/channel. Logs and
`/state` show active repository, pending config, and patrol state.

### External Agent Gateway (Hexagonal Architecture: Slack, Google A2A & MCP)

The execution core (`AgentRunner` + `SessionKey`) is transport-independent, allowing external orchestrators, IDEs, and third-party agents to invoke specialists through **Google A2A HTTP**, **MCP Server**, and **Slack Caller Bots** while sharing owner quotas, node concurrency limits, thread worktrees, OAR `SessionKernel` audit records, and Magpie prompt-cache hysteresis.

#### 1. Declarative Configuration (`agents.yaml` + `.env` or Web UI)

You can configure all three entry points visually in the Web UI (**Setup → External Caller Whitelist** and per-agent **Input contract** editors), or directly in `agents.yaml` and `.env`:

```yaml
# agents.yaml
external_callers:
  cursor_ide:
    description: "Cursor IDE MCP & A2A caller"
    allowed_agents: [dev, reviewer, qa]   # omit or [] to allow all local agents
  github_ci:
    description: "CI review pipeline"
    allowed_agents: [reviewer]

trusted_caller_bots:
  B01EXTORCH:
    allowed_agents: [dev, reviewer]
    max_rounds_per_thread: 4              # auto-resets when an authorized human speaks

agents:
  - name: reviewer
    runtime: claude
    required_inputs: [pr_url, head_sha]   # zero-token preflight contract
```

```bash
# .env (0600 permissions; >=24 printable non-whitespace ASCII chars, unique per caller)
# Scoped strictly to /v1/tasks and /mcp — never grants /reload, /stop, or control-plane access,
# and automatically scrubbed from child agent subprocess environments at startup.
SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE=<24+_char_secret_or_generate_in_webui>
SLACK_AGENT_CALLER_TOKEN_GITHUB_CI=<24+_char_secret_or_generate_in_webui>
```

#### 2. Google A2A-Compatible HTTP Gateway (`ADMIN_BIND:ADMIN_PORT`, default `127.0.0.1:8766`)

| Endpoint | Auth | Purpose |
|----------|------|---------|
| `GET /.well-known/agent.json` | Public | Agent Card discovery (protocol capabilities, skill cards, and per-agent `required_inputs` JSON Schemas) |
| `GET /v1/agents` | Caller / Owner Bearer | Authenticated specialist skill descriptors visible to the caller |
| `POST /v1/tasks` | Caller / Owner Bearer | Delegate a task (`wait: true` sync `200`, or `wait: false` async `202` with `task_id`) |
| `GET /v1/tasks` | Caller / Owner Bearer | List recent gateway tasks visible to this caller or agent owner |
| `GET /v1/tasks/{task_id}` | Caller / Owner Bearer | Poll task state, `output_text`, outbox `artifacts`, and structured `handoff_result` |
| `POST /v1/tasks/{task_id}/cancel` | Caller / Owner Bearer | Gracefully cancel an in-flight `submitted` or `working` task |
| `GET /v1/tasks/{task_id}/events` | Caller / Owner Bearer | Real-time SSE stream (`task.state`, OAR progress frames, terminal `task.completed` / `task.failed`) |

Example discovery and synchronous / asynchronous invocation (or click **Copy A2A curl example** in Web UI Setup to generate a command pre-filled with the target agent's `required_inputs`):

```bash
# 1. Discover Agent Card & skill input schemas
curl -sS http://127.0.0.1:8766/.well-known/agent.json | jq .

# 2. Synchronous delegation (wait=true) with structured inputs, idempotency, and warm session reuse
curl -sS -X POST http://127.0.0.1:8766/v1/tasks \
  -H "Authorization: Bearer ${SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE}" \
  -H "Content-Type: application/json" \
  -d '{
    "target_agent": "reviewer",
    "goal": "Review the PR diff for security and concurrency regressions",
    "inputs": {
      "pr_url": "https://github.com/acme/repo/pull/42",
      "head_sha": "abc1234"
    },
    "done_criteria": ["Check lock ordering", "Verify error handling"],
    "conversation_id": "pr-42-review",
    "idempotency_key": "pr-42-abc1234",
    "wait": true
  }'

# 3. Asynchronous delegation (wait=false -> 202 Accepted) + optional Slack thread mirror & HMAC webhook
# When webhook_secret is supplied, completion callbacks include header: X-SAT-Signature-256: sha256=<hmac>
curl -sS -X POST http://127.0.0.1:8766/v1/tasks \
  -H "Authorization: Bearer ${SLACK_AGENT_CALLER_TOKEN_GITHUB_CI}" \
  -H "Content-Type: application/json" \
  -d '{
    "target_agent": "reviewer",
    "goal": "Run deep regression review",
    "inputs": {"pr_url": "https://github.com/acme/repo/pull/42", "head_sha": "abc1234"},
    "slack_mirror": {"channel": "C0123456789"},
    "webhook_url": "https://ci.example.internal/hooks/agent-result",
    "webhook_secret": "hmac-shared-secret",
    "wait": false
  }'
```

#### 3. MCP Server (`POST /mcp` Streamable HTTP & `--mcp-stdio`)

`SlackAgentTeam` implements JSON-RPC 2.0 MCP (`2024-11-05` / `2025-03-26`) natively in both HTTP and stdio modes, exposing four tools:
- `list_team_agents`: inspect callable specialists, runtimes, tool capabilities, and `required_inputs`.
- `delegate_task`: delegate a task (`target_agent`, `goal`, `inputs`, `done_criteria`, `context_urls`, `conversation_id`, `idempotency_key`, `difficulty_hint`, `wait`) and receive its full reply + structured `HANDOFF_RESULT`.
- `get_task_result`: inspect or await (`wait: true`) an async `task_id`.
- `cancel_task`: cancel an in-flight `task_id`.

In **Web UI → Setup → External Caller Whitelist**, click **Copy Cursor MCP JSON** or **Copy Claude Desktop JSON** to copy ready-to-use configs (if you just clicked **Generate token** + **Save**, the newly generated `sat_*` token is filled in automatically):

- **Cursor / Claude Code / Streamable HTTP Host (`.cursor/mcp.json`)**:
  ```json
  {
    "mcpServers": {
      "slack-agent-team": {
        "url": "http://127.0.0.1:8766/mcp",
        "headers": {
          "Authorization": "Bearer <SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE>"
        }
      }
    }
  }
  ```
- **Claude Desktop / Local stdio Host (`claude_desktop_config.json`)**:
  ```json
  {
    "mcpServers": {
      "slack-agent-team": {
        "command": "/path/to/SlackAIAgentTeam/.venv/bin/python",
        "args": ["/path/to/SlackAIAgentTeam/multi_app.py", "--mcp-stdio"],
        "cwd": "/path/to/SlackAIAgentTeam"
      }
    }
  }
  ```

#### 4. Slack External Caller Bots (`trusted_caller_bots` + `HANDOFF` v2 / `HANDOFF_RESULT`)

External Slack Bots (`bot_id` starting with `B...`) listed under `trusted_caller_bots` can `@mention` allowed team agents in Slack channels or threads:
- **Prompt sandboxing & command guard**: external bot text is wrapped inside `<external_agent_request caller_bot_id="B...">...</external_agent_request>` untrusted-data tags, and `!status` / `!reset` / `!stop` operator commands from external bots are unconditionally blocked.
- **Per-thread loop cap**: `ExternalBotRoundTracker` enforces `max_rounds_per_thread` per Slack thread and resets the counter whenever an allowlisted human posts in that thread.
- **Structured `HANDOFF` v2 & `HANDOFF_RESULT` receipts**: external bots can pass `correlation_id` and `inputs` (e.g. `pr_url=...`) in a `HANDOFF` block; missing `required_inputs` return an immediate structured error without invoking the LLM, and every completed turn appends a column-0 machine-parseable `HANDOFF_RESULT {...}` line (`status`, `verdict`, `correlation_id`, `summary`, `artifacts`, `metrics`).

#### 5. Web UI Operations Summary

- **Setup (`团队构成`)**: configure per-agent `required_inputs` contracts, manage `external_callers` and `trusted_caller_bots`, generate `0600` `.env` caller tokens with one click, and copy/preview Cursor MCP JSON, Claude Desktop MCP JSON, and A2A `curl` commands.
- **Monitor (`监控`)**: track real-time A2A / MCP / Slack Caller Bot call counts, preflight & authz guard hits, latency/token metrics, filter live tasks by protocol or status, and cancel running external tasks with two-step inline confirmation.
