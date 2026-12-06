# Repository Guidelines

## Project Structure & Module Organization

`multi_app.py` is the runtime entry point and wires Slack Socket Mode to the modular `slack_agent_team/` package:
- `slack_agent_team/contracts.py`: Raft-inspired shared domain types (`SeenFrontier`, `HeldDraft`, `AgentReminder`, `AgentLifecycleSnapshot`, `ConstructedWakeBriefing`).
- `slack_agent_team/config/`: `AgentConfig` / `GlobalConfig` / `Roster` models, credential-free YAML validation, and `OpenTeamFormat` (`openteamformat.org/v1alpha1`) importer/exporter (`import-otf` / `export-otf` in `team_init.py`).
- `slack_agent_team/runtime/`: Owner token quotas & `NodeRuntimeLimiter` (`quotas.py`), declarative runtime driver registry (`drivers.py`), and system prompt builders (`prompts.py`).
- `slack_agent_team/oar/`: Open Agent Runtime (`@botiverse/oar`) kernel (`SessionKernel`, dense monotonic `RecordEnvelope` stream with root/subagent `agent_path` attribution and pre-retention redaction, honest `ControlOutcome`, `UnsupportedOptionError`, `observe.py` pure view folds, `orientation.py` `/runtimes` probe, and `testing.py` `ScriptedRuntime`).
- `slack_agent_team/memory/`: Bounded symlink-safe per-agent `MEMORY.md` (`workspace_memory.py`) and cross-runtime Constructed Wake Context & deterministic rollover (`wake_recycle.py`).
- `slack_agent_team/coordination/`: `SeenFrontierRegistry` & `HeldDraftStore`, durable `ReminderScheduler`, and pure `reduce_agent_lifecycle`.
- `slack_agent_team/admin_api.py` & `slack_agent_team/webui_assets/index.html`: Local control-plane HTTP routes (`/healthz`, `/runtimes`, `/state`, `/reload`) and extracted SPA assets for `webui.py`.

Keep pure parsing, activation, budgeting, and formatting logic in `multi_core.py`; `webui.py` serves the local configuration and monitoring console. Agent definitions live in `agents.yaml` (local and gitignored); `agents.example.yaml` is the tracked template. Tests mirror these boundaries in `tests/` (`test_multi_core.py`, `test_multi_app_config.py`, `test_webui.py`, `test_raft_and_oar_architecture.py`, `test_open_team_format.py`). Docker support is defined by `Dockerfile` and `docker-compose.yml`.

## Build, Test, and Development Commands

- `.venv/bin/python -m pip install -r requirements.txt` installs local dependencies.
- `make run` starts the multi-agent Slack process from the local virtual environment.
- `make webui` serves the console at `http://127.0.0.1:8765`.
- `make test` runs the full pytest suite; use `.venv/bin/python -m pytest tests/test_multi_core.py -q` for a focused run.
- `make build` builds the container image, and `make up`, `make logs`, and `make down` manage it.
- `make test-docker` verifies the suite inside the image. Run `make help` for all supported targets.

## Coding Style & Naming Conventions

Use four-space indentation and follow the existing PEP 8-style layout. Name functions and variables `snake_case`, classes `PascalCase`, and constants `UPPER_SNAKE_CASE`. Add type hints to public data flows and short docstrings where behavior or precedence is non-obvious. Keep pure parsing, activation, budgeting, and formatting logic in `multi_core.py`; isolate network and process side effects in integration modules. No formatter or linter is pinned, so match nearby import grouping and line wrapping.

## Testing Guidelines

Tests use pytest 8+. Name files `test_<area>.py` and functions `test_<behavior>`. Add regression coverage for every bug fix, including failure paths and configuration precedence. Prefer fixtures such as `tmp_path` and `monkeypatch` over real credentials or external Slack calls. There is no documented coverage percentage; reviewers expect relevant tests to pass locally and, for image changes, in Docker.

## Commit & Pull Request Guidelines

Recent history follows Conventional Commit-style subjects: `feat:`, `feat(webui):`, `fix(webui):`, `test:`, and `chore:`. Keep commits focused and use an imperative summary. Pull requests should explain the user-visible change, link the issue when applicable, list verification commands, and include screenshots for console UI changes. Call out configuration, manifest, scope, or credential-handling changes explicitly.

## Security & Configuration

Copy `.env.example` for local setup and never commit `.env`, tokens, auth files, or generated backups. Keep secrets in environment variables; `agents.yaml` should reference token variable names, not token values. Never commit `agents.yaml`; put shared defaults in `agents.example.yaml` without personal paths or repos. Preserve localhost-only bindings for the web UI and admin API unless a security review approves broader exposure.
