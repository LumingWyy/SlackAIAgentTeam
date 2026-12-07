"""Comprehensive unit and integration tests for the hexagonal architecture:
- HANDOFF v2 + HANDOFF_RESULT receipts + zero-token input contract preflight
- SessionKey + AgentRunner (warm prompt-cache continuation, outbox artifacts, quota & pause gates)
- Config parsing (trusted_caller_bots, external_callers, required_inputs) & GatewayAuthenticator ACL isolation
- Google A2A HTTP transport (/.well-known/agent.json, /v1/agents, /v1/tasks sync/async/idempotency/cancel/SSE/HMAC webhook)
- MCP JSON-RPC 2.0 Server (/mcp HTTP + stdio stream bridge)
- Slack external caller bot adapter (ACL, round cap, <external_agent_request> sandbox, !command block, HANDOFF_RESULT attachment)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web as aio_web
from aiohttp.test_utils import TestClient, TestServer

import multi_app
from control_auth import ControlAuthenticator
from multi_app import SlackAgent, build_admin_app, load_agents_config, reload_config
from multi_core import (
    CallerBotPolicy,
    HANDOFF_RESULT_PREFIX,
    HandoffResult,
    TurnBudget,
    append_handoff_result,
    parse_handoff,
    parse_handoff_result,
    validate_agent_input_contract,
)
from slack_agent_team.config import AgentConfig, GlobalConfig, LogicalAgentConfig, Roster
from slack_agent_team.engine import AgentRunner, RunnerTurnRequest, SessionKey
from slack_agent_team.gateway import (
    ExternalCallerPolicy,
    GatewayAuthenticator,
    TaskGateway,
    scrub_caller_token_envs,
)
from slack_agent_team.runtime import NodeRuntimeLimiter, OwnerQuotaTracker, ProviderTokenUsage
from slack_agent_team.transports import McpServerDispatcher, run_stdio_mcp_bridge


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_roster() -> Roster:
    roster = Roster()
    roster.replace(
        [
            LogicalAgentConfig(
                name="dev",
                slack_user_id="U01DEV",
                slack_bot_id="B01DEV",
                owner_user_id="U01OWNER",
                node_id="local",
                card="Lead developer",
                local=True,
            ),
            LogicalAgentConfig(
                name="reviewer",
                slack_user_id="U01REV",
                slack_bot_id="B01REV",
                owner_user_id="U01OWNER",
                node_id="local",
                card="Independent code reviewer",
                local=True,
            ),
        ]
    )
    return roster


def _make_agent(
    tmp_path: Path,
    name: str = "dev",
    *,
    user_id: str = "U01DEV",
    bot_id: str = "B01DEV",
    roster: Roster | None = None,
    required_inputs: tuple[str, ...] = (),
    caller_bots: dict[str, CallerBotPolicy] | None = None,
    quota_tracker: OwnerQuotaTracker | None = None,
) -> SlackAgent:
    ws = tmp_path / f"ws-{name}"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = AgentConfig(
        name=name,
        bot_token="xoxb-test",
        app_token="xapp-test",
        workspace=str(ws),
        persona=f"You are {name}.",
        allowed_tools=["Read"],
        max_turns=10,
        owner_user_id="U01OWNER",
        runtime="claude",
        claude_model="sonnet",
        effort="medium",
        auto_routing=True,
        auto_routing_cache_policy="auto",
        required_inputs=required_inputs,
    )
    ros = roster or _make_roster()
    agent = SlackAgent(
        cfg,
        budget=TurnBudget(6),
        roster=ros,
        allowed_humans={"U01OWNER"},
        role_lines={"dev": "Lead developer", "reviewer": "Independent code reviewer"},
        caller_bot_policies=caller_bots,
        runtime_limiter=NodeRuntimeLimiter(4, 8),
        quota_tracker=quota_tracker or OwnerQuotaTracker({}, {}),
    )
    agent.user_id = user_id
    agent.bot_id = bot_id
    agent.team_id = "T01TEAM"
    return agent


# ---------------------------------------------------------------------------
# 1. Protocol Contracts: HANDOFF v2 + HANDOFF_RESULT + Input Contract Preflight
# ---------------------------------------------------------------------------


def test_handoff_v2_and_handoff_result_roundtrip() -> None:
    msg = (
        "Please review this PR.\n"
        'HANDOFF {"target_agent_id": "reviewer", '
        '"goal": "Review PR #42", "done_criteria": ["Check auth"], '
        '"task_id": "task-42", "idempotency_key": "idem-42", '
        '"inputs": {"pr_url": "https://github.com/org/repo/pull/42", "head_sha": "abc1234def"}, '
        '"reply_to": "orchestrator-bot", '
        '"context_urls": ["https://github.com/org/repo/pull/42"]}'
    )
    parsed = parse_handoff(msg)
    assert parsed is not None
    assert parsed.target_agent_id == "reviewer"
    assert parsed.task_id == "task-42"
    assert parsed.idempotency_key == "idem-42"
    assert dict(parsed.inputs)["pr_url"] == "https://github.com/org/repo/pull/42"
    assert parsed.reply_to == "orchestrator-bot"

    missing_ok = validate_agent_input_contract(
        ("pr_url", "head_sha"), text=msg, handoff=parsed
    )
    assert missing_ok == ()

    missing_fail = validate_agent_input_contract(
        ("pr_url", "head_sha", "staging_env"), text=msg, handoff=parsed
    )
    assert missing_fail == ("staging_env",)

    receipt = HandoffResult(
        task_id="task-42",
        agent_id="reviewer",
        status="completed",
        summary="Verdict: PASS on PR #42",
        artifacts=("report.md",),
        idempotency_key="idem-42",
        route_model="sonnet",
        route_difficulty="hard",
    )
    combined = append_handoff_result("Verdict: PASS\nAll checks green.", receipt)
    assert f"\n{HANDOFF_RESULT_PREFIX}" in combined

    parsed_receipt = parse_handoff_result(combined)
    assert parsed_receipt is not None
    assert parsed_receipt.status == "completed"
    assert parsed_receipt.agent_id == "reviewer"
    assert parsed_receipt.task_id == "task-42"
    assert parsed_receipt.idempotency_key == "idem-42"
    assert parsed_receipt.artifacts == ("report.md",)
    assert parsed_receipt.route_model == "sonnet"
    assert parsed_receipt.route_difficulty == "hard"


# ---------------------------------------------------------------------------
# 2. Hexagonal Engine: SessionKey & AgentRunner (Warm Cache, Outbox, Gates)
# ---------------------------------------------------------------------------


def test_session_key_isolation_across_transports() -> None:
    slack_key = SessionKey.for_slack(
        team_id="T01", channel_id="C123", root_thread_ts="170000.001"
    )
    assert slack_key.thread_key == "C123:170000.001"
    assert slack_key.worktree_coords == ("T01", "C123", "170000.001")

    a2a_key = SessionKey.for_a2a(
        caller_id="orchestrator", conversation_id="conv-99"
    )
    mcp_key = SessionKey.for_mcp(
        caller_id="orchestrator", conversation_id="conv-99"
    )
    assert a2a_key.thread_key == "a2a:orchestrator:conv-99"
    assert mcp_key.thread_key == "mcp:orchestrator:conv-99"
    assert a2a_key.thread_key != mcp_key.thread_key


def test_agent_runner_warm_session_outbox_and_pause_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        agent = _make_agent(tmp_path, "dev")
        seen_sids: list[str] = []

        async def fake_run_claude(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del prompt, gen
            sid = agent.sessions.get(thread_key, "")
            seen_sids.append(sid)
            agent.sessions[thread_key] = sid or "claude-sess-warm-1"
            agent.thread_stats[thread_key] = {"input_tokens": 1200, "num_turns": 2}
            outbox = multi_app._CURRENT_OUTBOX.get()
            if outbox is not None:
                (Path(outbox) / "report.md").write_text(
                    "# Patch Report\n", encoding="utf-8"
                )
            return "Implemented feature cleanly."

        monkeypatch.setattr(agent, "_run_claude", fake_run_claude)

        sk = SessionKey.for_a2a(caller_id="cibot", conversation_id="pr-7")
        first = await agent.runner.execute(
            RunnerTurnRequest(
                task_id="t-1",
                session_key=sk,
                caller_id="cibot",
                caller_kind="external_token",
                instruction="Implement login endpoint",
            )
        )
        assert first.status == "completed"
        assert agent.sessions[sk.thread_key] == "claude-sess-warm-1"
        assert len(first.artifacts) == 1
        assert first.artifacts[0].name == "report.md"

        # Follow-up turn on same SessionKey reuses warm session_id!
        second = await agent.runner.execute(
            RunnerTurnRequest(
                task_id="t-2",
                session_key=sk,
                caller_id="cibot",
                caller_kind="external_token",
                instruction="Add unit test",
            )
        )
        assert second.status == "completed"
        assert seen_sids == ["", "claude-sess-warm-1"]

        # Paused agent rejects execution cleanly without invoking provider
        agent.set_paused(True)
        paused_out = await agent.runner.execute(
            RunnerTurnRequest(
                task_id="t-3",
                session_key=sk,
                caller_id="cibot",
                caller_kind="external_token",
                instruction="Should not run",
            )
        )
        assert paused_out.status == "blocked"
        assert paused_out.error_code == "agent_stopped"
        assert len(seen_sids) == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Config Loader + Scoped GatewayAuthenticator Security Boundary
# ---------------------------------------------------------------------------


def test_config_loader_and_gateway_auth_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dev = tmp_path / "ws-dev"
    ws_rev = tmp_path / "ws-rev"
    ws_dev.mkdir()
    ws_rev.mkdir()

    cfg_file = tmp_path / "agents.yaml"
    cfg_file.write_text(
        f"""
security:
  owner_mode: single
  control_auth_mode: token
  admin_users: [U01ADMIN]
trusted_caller_bots:
  B01EXTORCH:
    allowed_agents: [reviewer]
    max_rounds_per_thread: 2
external_callers:
  cursor_client:
    allowed_agents: [reviewer]
    description: External IDE MCP client
agents:
  - name: dev
    workspace: {ws_dev}
    owner: U01ADMIN
    persona: Dev specialist
  - name: reviewer
    workspace: {ws_rev}
    owner: U01ADMIN
    persona: Code reviewer
    required_inputs: [pr_url, head_sha]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEV_SLACK_BOT_TOKEN", "xoxb-dev")
    monkeypatch.setenv("DEV_SLACK_APP_TOKEN", "xapp-dev")
    monkeypatch.setenv("REVIEWER_SLACK_BOT_TOKEN", "xoxb-rev")
    monkeypatch.setenv("REVIEWER_SLACK_APP_TOKEN", "xapp-rev")

    admin_secret = "admin_secret_token_1234567890_abcdef"
    ext_secret = "cursor_caller_secret_1234567890_abcdef"
    env = {
        "SLACK_AGENT_CONTROL_TOKEN_U01ADMIN": admin_secret,
        "SLACK_AGENT_CALLER_TOKEN_CURSOR_CLIENT": ext_secret,
    }

    configs, gcfg = load_agents_config(str(cfg_file))
    assert "B01EXTORCH" in gcfg.trusted_caller_bots
    assert gcfg.trusted_caller_bots["B01EXTORCH"].allowed_agents == frozenset({"reviewer"})
    assert gcfg.trusted_caller_bots["B01EXTORCH"].max_rounds_per_thread == 2
    assert "cursor_client" in gcfg.external_callers
    assert gcfg.external_callers["cursor_client"].allowed_agents == frozenset({"reviewer"})

    by_name = {c.name: c for c in configs}
    assert by_name["reviewer"].required_inputs == ("pr_url", "head_sha")

    ctrl_auth = ControlAuthenticator.from_environment(
        owner_user_ids={"U01ADMIN"},
        admin_user_ids={"U01ADMIN"},
        required=True,
        environ=env,
    )
    gw_auth = GatewayAuthenticator.from_environment(
        ctrl_auth,
        caller_policies=gcfg.external_callers,
        environ=env,
    )
    # External token resolves to external_token principal with restricted ACL, NOT admin!
    ext_principal = gw_auth.authenticate(f"Bearer {ext_secret}")
    assert ext_principal is not None
    assert ext_principal.kind == "external_token"
    assert ext_principal.is_admin is False
    assert ext_principal.can_invoke("reviewer") is True
    assert ext_principal.can_invoke("dev") is False

    # ControlAuthenticator rejects external caller token completely!
    assert ctrl_auth.authenticate(f"Bearer {ext_secret}") is None

    # Scrubbing removes SLACK_AGENT_CALLER_TOKEN_* from child env
    mutable_env = dict(env)
    removed = scrub_caller_token_envs(mutable_env)
    assert removed == ["SLACK_AGENT_CALLER_TOKEN_CURSOR_CLIENT"]
    assert "SLACK_AGENT_CALLER_TOKEN_CURSOR_CLIENT" not in mutable_env


# ---------------------------------------------------------------------------
# 4. Google A2A HTTP Transport (/.well-known/agent.json, /v1/tasks, SSE, Webhook)
# ---------------------------------------------------------------------------


def test_a2a_http_discovery_sync_async_idempotency_preflight_sse_and_webhook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        roster = _make_roster()
        dev = _make_agent(
            tmp_path, "dev", user_id="U01DEV", bot_id="B01DEV", roster=roster
        )
        reviewer = _make_agent(
            tmp_path,
            "reviewer",
            user_id="U01REV",
            bot_id="B01REV",
            roster=roster,
            required_inputs=("pr_url",),
        )

        call_count = 0

        async def fake_claude_rev(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del prompt, gen
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.03)
            reviewer.sessions[thread_key] = reviewer.sessions.get(thread_key) or "rev-sess-1"
            reviewer.thread_stats[thread_key] = {"input_tokens": 500, "num_turns": 1}
            return "Verdict: PASS\nReviewed commit cleanly."

        monkeypatch.setattr(reviewer, "_run_claude", fake_claude_rev)

        webhook_received: list[tuple[dict[str, str], bytes]] = []

        async def h_webhook_sink(req: aio_web.Request) -> aio_web.Response:
            raw = await req.read()
            webhook_received.append((dict(req.headers), raw))
            return aio_web.json_response({"received": True})

        sink_app = aio_web.Application()
        sink_app.router.add_post("/hook", h_webhook_sink)

        admin_secret = "admin_token_super_secret_1234567890"
        caller_secret = "caller_token_orchestrator_1234567890"
        env = {
            "SLACK_AGENT_CONTROL_TOKEN_U01OWNER": admin_secret,
            "SLACK_AGENT_CALLER_TOKEN_ORCH": caller_secret,
        }
        gcfg = GlobalConfig(
            max_agent_rounds=8,
            github_repo=None,
            patrol_channel=None,
            admin_user_ids=frozenset({"U01OWNER"}),
            control_auth_required=True,
            external_callers={
                "orch": ExternalCallerPolicy(
                    caller_id="orch",
                    allowed_agents=frozenset({"reviewer"}),
                )
            },
        )
        ctrl_auth = ControlAuthenticator.from_environment(
            owner_user_ids={"U01OWNER"},
            admin_user_ids={"U01OWNER"},
            required=True,
            environ=env,
        )
        gw_auth = GatewayAuthenticator.from_environment(
            ctrl_auth,
            caller_policies=gcfg.external_callers,
            environ=env,
        )

        app = build_admin_app(
            [dev, reviewer],
            gcfg,
            authenticator=ctrl_auth,
            gateway_authenticator=gw_auth,
        )

        async with TestServer(sink_app) as sink_srv, TestClient(TestServer(app)) as client:
            # 1. Anonymous Agent Card discovery works without auth
            card_resp = await client.get("/.well-known/agent.json")
            assert card_resp.status == 200
            card = await card_resp.json()
            assert card["capabilities"]["streaming"] is True
            skill_ids = {s["id"] for s in card["skills"]}
            assert {"dev", "reviewer"} == skill_ids

            # 2. External caller token CANNOT access control-plane /state or /reload
            forb_state = await client.get(
                "/state", headers={"Authorization": f"Bearer {caller_secret}"}
            )
            assert forb_state.status == 401
            forb_reload = await client.post(
                "/reload", headers={"Authorization": f"Bearer {caller_secret}"}
            )
            assert forb_reload.status == 401

            # Admin token CAN access /state and sees gateway summary
            adm_state = await client.get(
                "/state", headers={"Authorization": f"Bearer {admin_secret}"}
            )
            assert adm_state.status == 200
            assert "gateway" in (await adm_state.json())

            # 3. External caller CAN list permitted agents (/v1/agents) -> only reviewer
            agents_resp = await client.get(
                "/v1/agents", headers={"Authorization": f"Bearer {caller_secret}"}
            )
            assert agents_resp.status == 200
            agents_body = await agents_resp.json()
            assert [a["id"] for a in agents_body["agents"]] == ["reviewer"]

            # 4. Invoking disallowed agent ('dev') returns 403 forbidden
            denied_resp = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json={"target_agent": "dev", "goal": "Write code"},
            )
            assert denied_resp.status == 403

            # 5. Missing required_inputs ('pr_url') fast-fails with 400 and ZERO provider calls
            bad_contract = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json={"target_agent": "reviewer", "goal": "Review PR without link"},
            )
            assert bad_contract.status == 400
            bad_json = await bad_contract.json()
            assert bad_json["error_code"] == "missing_required_inputs"
            assert bad_json["missing_fields"] == ["pr_url"]
            assert call_count == 0

            # 6. Async submission (wait=false) + idempotency_key deduplication + SSE + Webhook
            webhook_url = str(sink_srv.make_url("/hook"))
            webhook_secret = "whsec_test_987654321"
            submit_payload = {
                "target_agent": "reviewer",
                "goal": "Review PR #99",
                "inputs": {"pr_url": "https://github.com/org/repo/pull/99"},
                "idempotency_key": "idem-pr-99",
                "conversation_id": "conv-pr-99",
                "wait": False,
                "webhook_url": webhook_url,
                "webhook_secret": webhook_secret,
            }
            async_resp = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json=submit_payload,
            )
            assert async_resp.status == 202
            task_id = (await async_resp.json())["task"]["task_id"]

            # Duplicate retry with same idempotency_key returns exact same task_id without re-running!
            dup_resp = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json=submit_payload,
            )
            assert (await dup_resp.json())["task"]["task_id"] == task_id

            # Stream SSE events until terminal state
            sse_resp = await client.get(
                f"/v1/tasks/{task_id}/events",
                headers={"Authorization": f"Bearer {caller_secret}"},
            )
            assert sse_resp.status == 200
            assert "text/event-stream" in sse_resp.headers.get("Content-Type", "")
            raw_sse = (await sse_resp.read()).decode("utf-8")
            assert "event: task_completed" in raw_sse
            assert call_count == 1

            # Poll GET /v1/tasks/{task_id} and verify structured handoff_result
            final_resp = await client.get(
                f"/v1/tasks/{task_id}",
                headers={"Authorization": f"Bearer {caller_secret}"},
            )
            assert final_resp.status == 200
            task_data = (await final_resp.json())["task"]
            assert task_data["state"] == "completed"
            assert task_data["handoff_result"]["status"] == "completed"
            assert "Verdict: PASS" in task_data["handoff_result"]["summary"]

            # Verify HMAC-SHA256 signed webhook arrived
            for _ in range(25):
                if webhook_received:
                    break
                await asyncio.sleep(0.02)
            assert len(webhook_received) == 1
            wh_headers, wh_body = webhook_received[0]
            expected_sig = (
                "sha256="
                + hmac.new(
                    webhook_secret.encode("utf-8"), wh_body, hashlib.sha256
                ).hexdigest()
            )
            assert wh_headers.get("X-SAT-Signature-256") == expected_sig

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. MCP Server Transport (Streamable HTTP /mcp + Stdio JSON-RPC Bridge)
# ---------------------------------------------------------------------------


def test_mcp_http_and_stdio_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        agent = _make_agent(tmp_path, "dev")

        async def fake_claude_dev(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del prompt, gen
            agent.sessions[thread_key] = agent.sessions.get(thread_key) or "mcp-sess-1"
            agent.thread_stats[thread_key] = {"input_tokens": 300, "num_turns": 1}
            return "Fixed issue #12 and ran pytest."

        monkeypatch.setattr(agent, "_run_claude", fake_claude_dev)

        gcfg = GlobalConfig(
            max_agent_rounds=8,
            github_repo=None,
            patrol_channel=None,
            control_auth_required=False,
        )
        app = build_admin_app([agent], gcfg)

        async with TestClient(TestServer(app)) as client:
            # 1. MCP initialize
            init_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
            )
            assert init_resp.status == 200
            init_body = await init_resp.json()
            assert init_body["result"]["protocolVersion"] == "2024-11-05"

            # 2. MCP notification returns 202 empty
            notif_resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            assert notif_resp.status == 202

            # 3. tools/list exposes all 4 specialist MCP tools
            list_resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            tools = (await list_resp.json())["result"]["tools"]
            assert {t["name"] for t in tools} == {
                "list_team_agents",
                "delegate_task",
                "get_task_result",
                "cancel_task",
            }

            # 4. tools/call delegate_task
            call_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "delegate_task",
                        "arguments": {
                            "target_agent": "dev",
                            "goal": "Fix bug #12",
                            "conversation_id": "mcp-conv-1",
                        },
                    },
                },
            )
            call_json = await call_resp.json()
            res = call_json["result"]
            assert res["isError"] is False
            assert res["structuredContent"]["ok"] is True
            assert (
                res["structuredContent"]["task"]["handoff_result"]["status"]
                == "completed"
            )

        # 5. Verify newline-delimited stdio MCP bridge
        gw = TaskGateway([agent])
        dispatcher = McpServerDispatcher(gw)
        in_stream = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "list_team_agents", "arguments": {}},
                }
            )
            + "\n"
        )
        out_stream = io.StringIO()
        await run_stdio_mcp_bridge(
            dispatcher,
            reader_stream=in_stream,
            writer_stream=out_stream,
        )
        stdio_reply = json.loads(out_stream.getvalue().strip())
        assert stdio_reply["id"] == 10
        assert (
            stdio_reply["result"]["structuredContent"]["agents"][0]["id"]
            == "dev"
        )

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Slack Adapter: trusted_caller_bots, Sandbox, Preflight & HANDOFF_RESULT
# ---------------------------------------------------------------------------


def test_slack_external_caller_bot_acl_rounds_sandbox_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        roster = _make_roster()
        caller_policies = {
            "B01EXTCALLER": CallerBotPolicy(
                bot_id="B01EXTCALLER",
                allowed_agents=frozenset({"reviewer"}),
                max_rounds_per_thread=1,
            )
        }
        reviewer = _make_agent(
            tmp_path,
            "reviewer",
            user_id="U01REV",
            bot_id="B01REV",
            roster=roster,
            required_inputs=("pr_url",),
            caller_bots=caller_policies,
        )
        dev = _make_agent(
            tmp_path,
            "dev",
            user_id="U01DEV",
            bot_id="B01DEV",
            roster=roster,
            caller_bots=caller_policies,
        )

        fake_client = AsyncMock()
        fake_client.conversations_members = AsyncMock(
            return_value={
                "members": ["U01DEV", "U01REV", "U01OWNER"],
                "response_metadata": {},
            }
        )
        fake_client.conversations_info = AsyncMock(return_value={"channel": {}})
        fake_client.conversations_replies = AsyncMock(
            return_value={"messages": [], "response_metadata": {}}
        )
        fake_client.chat_getPermalink = AsyncMock(
            return_value={"permalink": ""}
        )
        fake_client.reactions_add = AsyncMock()
        fake_client.reactions_remove = AsyncMock()
        posted_messages: list[str] = []

        async def fake_post_result(_ch: str, _ts: str | None, text: str) -> None:
            posted_messages.append(text)

        monkeypatch.setattr(reviewer, "_post_result", fake_post_result)
        monkeypatch.setattr(dev, "_post_result", fake_post_result)

        captured_prompts: list[str] = []

        async def fake_claude_rev(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del gen
            captured_prompts.append(prompt)
            reviewer.sessions[thread_key] = reviewer.sessions.get(thread_key) or "slack-rev-1"
            reviewer.thread_stats[thread_key] = {"input_tokens": 400, "num_turns": 1}
            return "Verdict: PASS\nEverything looks solid."

        monkeypatch.setattr(reviewer, "_run_claude", fake_claude_rev)

        say_calls: list[str] = []

        async def fake_say(*, text: str, thread_ts: str | None = None) -> None:
            say_calls.append(text)

        # 1. External bot cannot execute !reset ops commands
        await reviewer._on_message(
            {"event_id": "Ev1"},
            {
                "channel": "C01PROJ",
                "ts": "100.1",
                "thread_ts": "100.0",
                "bot_id": "B01EXTCALLER",
                "text": "!reset <@U01REV>",
            },
            fake_client,
            fake_say,
        )
        assert say_calls == []

        # 2. External bot targeting disallowed agent ('dev') is rejected immediately
        await dev._on_message(
            {"event_id": "Ev2"},
            {
                "channel": "C01PROJ",
                "ts": "100.2",
                "thread_ts": "100.0",
                "bot_id": "B01EXTCALLER",
                "text": "<@U01DEV> please deploy",
            },
            fake_client,
            fake_say,
        )
        assert len(say_calls) == 1
        assert "not permitted to invoke `dev`" in say_calls[-1]

        # 3. Missing required_inputs ('pr_url') on reviewer returns structured HANDOFF_RESULT preflight error with zero LLM calls!
        say_calls.clear()
        await reviewer._on_message(
            {"event_id": "Ev3"},
            {
                "channel": "C01PROJ",
                "ts": "100.3",
                "thread_ts": "100.0",
                "user": "U01OWNER",
                "text": "<@U01REV> review my code without a PR link",
            },
            fake_client,
            fake_say,
        )
        assert len(say_calls) == 1
        preflight_res = parse_handoff_result(say_calls[-1])
        assert preflight_res is not None
        assert preflight_res.status == "failed"
        assert preflight_res.error_code == "missing_required_inputs"
        assert captured_prompts == []

        # 4. Valid external_bot v2 HANDOFF activates reviewer with <external_agent_request> sandbox + appends HANDOFF_RESULT!
        say_calls.clear()
        await reviewer._on_message(
            {"event_id": "Ev4"},
            {
                "channel": "C01PROJ",
                "ts": "100.4",
                "thread_ts": "100.0",
                "bot_id": "B01EXTCALLER",
                "text": (
                    "<@U01REV> review please\n"
                    'HANDOFF {"target_agent_id": "reviewer", '
                    '"goal": "Review PR #88", "done_criteria": ["tests"], '
                    '"task_id": "ext-88", "idempotency_key": "idem-88", '
                    '"inputs": {"pr_url": "https://github.com/org/repo/pull/88"}}'
                ),
            },
            fake_client,
            fake_say,
        )
        if reviewer._tasks:
            await asyncio.gather(*list(reviewer._tasks))

        assert len(captured_prompts) == 1
        assert "<external_agent_request>" in captured_prompts[0]
        assert "B01EXTCALLER" in captured_prompts[0]
        assert len(posted_messages) == 1
        attached_receipt = parse_handoff_result(posted_messages[0])
        assert attached_receipt is not None
        assert attached_receipt.status == "completed"
        assert attached_receipt.task_id == "ext-88"
        assert attached_receipt.idempotency_key == "idem-88"

        # 5. Second call by external_bot in same thread exceeds max_rounds_per_thread=1 -> rejected!
        await reviewer._on_message(
            {"event_id": "Ev5"},
            {
                "channel": "C01PROJ",
                "ts": "100.5",
                "thread_ts": "100.0",
                "bot_id": "B01EXTCALLER",
                "text": (
                    "<@U01REV> another round\n"
                    'HANDOFF {"target_agent_id": "reviewer", '
                    '"goal": "Again", "done_criteria": ["x"], '
                    '"inputs": {"pr_url": "https://github.com/org/repo/pull/88"}}'
                ),
            },
            fake_client,
            fake_say,
        )
        assert len(say_calls) == 1
        assert "per-thread invocation limit (1)" in say_calls[-1]

    asyncio.run(_run())


def test_a2a_cancel_slack_mirror_and_live_reload_gateway_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        roster = _make_roster()
        dev = _make_agent(
            tmp_path, "dev", user_id="U01DEV", bot_id="B01DEV", roster=roster
        )
        reviewer = _make_agent(
            tmp_path,
            "reviewer",
            user_id="U01REV",
            bot_id="B01REV",
            roster=roster,
        )
        # Attach dummy .app marker so Slack mirror invokes _post_result
        dev.app = object()  # type: ignore[assignment]
        mirrored: list[tuple[str, str | None, str]] = []

        async def fake_post(ch: str, ts: str | None, body: str) -> None:
            mirrored.append((ch, ts, body))

        monkeypatch.setattr(dev, "_post_result", fake_post)

        async def slow_claude_dev(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del gen
            if "SLEEP_FOR_CANCEL" in prompt:
                await asyncio.sleep(5.0)
            dev.sessions[thread_key] = "dev-sess-mirror"
            dev.thread_stats[thread_key] = {"input_tokens": 200, "num_turns": 1}
            return "Shipped hotfix cleanly."

        monkeypatch.setattr(dev, "_run_claude", slow_claude_dev)

        cfg_file = tmp_path / "agents.yaml"
        cfg_file.write_text(
            f"""
security:
  owner_mode: single
  control_auth_mode: token
  admin_users: [U01OWNER]
trusted_caller_bots:
  B01BOTA:
    allowed_agents: [dev]
    max_rounds_per_thread: 3
external_callers:
  orch:
    allowed_agents: [dev, reviewer]
agents:
  - name: dev
    workspace: {dev.cfg.workspace}
    owner: U01OWNER
    persona: You are dev.
    required_inputs: [issue_url]
  - name: reviewer
    workspace: {reviewer.cfg.workspace}
    owner: U01OWNER
    persona: You are reviewer.
""",
            encoding="utf-8",
        )

        admin_secret = "admin_token_super_secret_1234567890"
        caller_secret = "caller_token_orchestrator_1234567890"
        env = {
            "SLACK_AGENT_CONTROL_TOKEN_U01OWNER": admin_secret,
            "SLACK_AGENT_CALLER_TOKEN_ORCH": caller_secret,
        }
        gcfg = GlobalConfig(
            max_agent_rounds=8,
            github_repo=None,
            patrol_channel=None,
            admin_user_ids=frozenset({"U01OWNER"}),
            control_auth_required=True,
            external_callers={
                "orch": ExternalCallerPolicy(
                    caller_id="orch",
                    allowed_agents=frozenset({"reviewer"}),
                )
            },
        )
        ctrl_auth = ControlAuthenticator.from_environment(
            owner_user_ids={"U01OWNER"},
            admin_user_ids={"U01OWNER"},
            required=True,
            environ=env,
        )
        gw_auth = GatewayAuthenticator.from_environment(
            ctrl_auth,
            caller_policies=gcfg.external_callers,
            environ=env,
        )
        app = build_admin_app(
            [dev, reviewer],
            gcfg,
            config_path=str(cfg_file),
            authenticator=ctrl_auth,
            gateway_authenticator=gw_auth,
        )

        async with TestClient(TestServer(app)) as client:
            # Initially 'orch' cannot invoke 'dev'
            pre_denied = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json={"target_agent": "dev", "goal": "Fix #5"},
            )
            assert pre_denied.status == 403

            # Admin triggers POST /reload -> live-applies external_callers, trusted_caller_bots & required_inputs!
            rel_resp = await client.post(
                "/reload",
                headers={"Authorization": f"Bearer {admin_secret}"},
            )
            assert rel_resp.status == 200
            rel_json = await rel_resp.json()
            assert rel_json["ok"] is True
            assert "external_callers" in rel_json["global_changed"]
            assert "trusted_caller_bots" in rel_json["global_changed"]
            assert dev.cfg.required_inputs == ("issue_url",)

            # Now 'orch' CAN invoke 'dev' (satisfying reloaded required_inputs) + mirrors to Slack!
            ok_resp = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json={
                    "target_agent": "dev",
                    "goal": "Fix #5",
                    "slack_mirror_channel": "C01MIRROR",
                    "slack_mirror_thread_ts": "200.1",
                },
            )
            assert ok_resp.status == 200
            assert len(mirrored) == 1
            assert mirrored[0][0] == "C01MIRROR"
            assert mirrored[0][1] == "200.1"
            assert parse_handoff_result(mirrored[0][2]) is not None

            # Async task cancellation via POST /v1/tasks/{task_id}/cancel
            slow_resp = await client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {caller_secret}"},
                json={
                    "target_agent": "dev",
                    "goal": "SLEEP_FOR_CANCEL #9",
                    "wait": False,
                },
            )
            assert slow_resp.status == 202
            slow_id = (await slow_resp.json())["task"]["task_id"]
            await asyncio.sleep(0.05)

            cancel_resp = await client.post(
                f"/v1/tasks/{slow_id}/cancel",
                headers={"Authorization": f"Bearer {caller_secret}"},
            )
            assert cancel_resp.status == 200
            cancel_json = await cancel_resp.json()
            assert cancel_json["task"]["state"] == "canceled"

    asyncio.run(_run())


def test_admin_state_aggregates_a2a_mcp_and_slack_bot_gateway_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        roster = _make_roster()
        caller_bots = {
            "B01EXTBOT": CallerBotPolicy(
                bot_id="B01EXTBOT",
                allowed_agents=frozenset({"reviewer"}),
                max_rounds_per_thread=2,
            )
        }
        reviewer = _make_agent(
            tmp_path,
            "reviewer",
            user_id="U01REV",
            bot_id="B01REV",
            roster=roster,
            required_inputs=("pr_url",),
            caller_bots=caller_bots,
        )

        async def fake_claude_rev(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del prompt, gen
            reviewer.sessions[thread_key] = "rev-telemetry-1"
            reviewer.thread_stats[thread_key] = {
                "input_tokens": 350,
                "num_turns": 1,
            }
            return "Verdict: PASS\nTelemetry verified."

        monkeypatch.setattr(reviewer, "_run_claude", fake_claude_rev)
        monkeypatch.setattr(
            reviewer, "_post_result", AsyncMock(return_value=None)
        )

        fake_client = AsyncMock()
        fake_client.conversations_members = AsyncMock(
            return_value={
                "members": ["U01REV", "U01OWNER"],
                "response_metadata": {},
            }
        )
        fake_client.conversations_info = AsyncMock(
            return_value={"channel": {}}
        )
        fake_client.conversations_replies = AsyncMock(
            return_value={"messages": [], "response_metadata": {}}
        )
        fake_client.chat_getPermalink = AsyncMock(
            return_value={"permalink": ""}
        )
        fake_client.reactions_add = AsyncMock()
        fake_client.reactions_remove = AsyncMock()

        async def fake_say(*, text: str, thread_ts: str | None = None) -> None:
            del text, thread_ts

        # 1. Trigger a Slack external_bot call on reviewer
        await reviewer._on_message(
            {"event_id": "EvTel1"},
            {
                "channel": "C01PROJ",
                "ts": "300.1",
                "thread_ts": "300.0",
                "bot_id": "B01EXTBOT",
                "text": (
                    "<@U01REV> review PR\n"
                    'HANDOFF {"target_agent_id": "reviewer", '
                    '"goal": "Review PR #77", "done_criteria": ["ok"], '
                    '"task_id": "bot-77", '
                    '"inputs": {"pr_url": "https://github.com/org/repo/pull/77"}}'
                ),
            },
            fake_client,
            fake_say,
        )
        if reviewer._tasks:
            await asyncio.gather(*list(reviewer._tasks))

        gcfg = GlobalConfig(
            max_agent_rounds=8,
            github_repo=None,
            patrol_channel=None,
            control_auth_required=False,
            trusted_caller_bots=caller_bots,
            external_callers={
                "orch": ExternalCallerPolicy(
                    caller_id="orch",
                    allowed_agents=frozenset({"reviewer"}),
                    description="Orchestrator",
                )
            },
        )
        app = build_admin_app([reviewer], gcfg)
        async with TestClient(TestServer(app)) as client:
            # 2. A2A missing required_inputs -> preflight rejection counter + audit row
            bad = await client.post(
                "/v1/tasks",
                json={"target_agent": "reviewer", "goal": "No link here"},
            )
            assert bad.status == 400

            # 3. A2A completed call + deduplicated hit
            a2a_payload = {
                "target_agent": "reviewer",
                "goal": "Review PR #78",
                "inputs": {"pr_url": "https://github.com/org/repo/pull/78"},
                "idempotency_key": "idem-78",
            }
            ok1 = await client.post("/v1/tasks", json=a2a_payload)
            assert ok1.status == 200
            ok2 = await client.post("/v1/tasks", json=a2a_payload)
            assert ok2.status == 200

            # 4. MCP delegate_task call
            mcp_ok = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "delegate_task",
                        "arguments": {
                            "target_agent": "reviewer",
                            "goal": "Review PR #79",
                            "inputs": {
                                "pr_url": "https://github.com/org/repo/pull/79"
                            },
                        },
                    },
                },
            )
            assert mcp_ok.status == 200

            # 5. Inspect GET /state gateway snapshot
            st = await (await client.get("/state")).json()
            gw = st["gateway"]
            assert gw["by_transport"] == {
                "a2a": 2,
                "mcp": 1,
                "external_bot": 1,
            }
            assert gw["completed_tasks"] == 3
            assert gw["failed_tasks"] == 1
            assert gw["deduplicated_hits"] == 1
            assert gw["preflight_rejections"] == 1
            assert gw["total_input_tokens"] == 1050
            assert len(gw["caller_bot_policies"]) == 1
            assert len(gw["external_caller_policies"]) == 1
            assert len(gw["tasks"]) == 4

    asyncio.run(_run())


def test_reload_hot_loads_rotates_and_revokes_dotenv_caller_tokens_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /reload reloads SLACK_AGENT_CALLER_TOKEN_* from .env atomically without restart."""
    import os
    from aiohttp.test_utils import TestClient, TestServer

    async def _run() -> None:
        roster = _make_roster()
        dev = _make_agent(
            tmp_path, "dev", user_id="U01DEV", bot_id="B01DEV", roster=roster
        )
        reviewer = _make_agent(
            tmp_path,
            "reviewer",
            user_id="U01REV",
            bot_id="B01REV",
            roster=roster,
        )

        async def fast_claude(
            prompt: str,
            thread_key: str,
            gen: tuple[int, int],
            **_kwargs: Any,
        ) -> str:
            del prompt, gen
            dev.sessions[thread_key] = "dev-hot-tok"
            dev.thread_stats[thread_key] = {"input_tokens": 90, "num_turns": 1}
            return "Executed via hot-reloaded token."

        monkeypatch.setattr(dev, "_run_claude", fast_claude)

        cfg_file = tmp_path / "agents.yaml"
        env_file = tmp_path / ".env"
        admin_val = "adm_" + ("z" * 34)
        orch_v1 = "orch1_" + ("a" * 26)
        orch_v2 = "orch2_" + ("b" * 26)
        docker_val = "dock_" + ("d" * 27)
        cursor_val = "curs_" + ("c" * 27)

        cfg_file.write_text(
            f"""
access:
  admins: [U01OWNER]
external_callers:
  orch:
    allowed_agents: [reviewer]
  docker_ci:
    allowed_agents: [dev, reviewer]
agents:
  - name: dev
    workspace: {dev.cfg.workspace}
    owner: U01OWNER
    persona: You are dev.
  - name: reviewer
    workspace: {reviewer.cfg.workspace}
    owner: U01OWNER
    persona: You are reviewer.
""".strip()
            + "\n",
            encoding="utf-8",
        )
        env_file.write_text(
            f"SLACK_AGENT_CALLER_TOKEN_ORCH={orch_v1}\n",
            encoding="utf-8",
        )

        startup_env = {
            "SLACK_AGENT_CONTROL_TOKEN_U01OWNER": admin_val,
            "SLACK_AGENT_CALLER_TOKEN_ORCH": orch_v1,
            "SLACK_AGENT_CALLER_TOKEN_DOCKER_CI": docker_val,
        }
        gcfg = GlobalConfig(
            max_agent_rounds=8,
            github_repo=None,
            patrol_channel=None,
            admin_user_ids=frozenset({"U01OWNER"}),
            control_auth_required=True,
            external_callers={
                "orch": ExternalCallerPolicy(
                    caller_id="orch",
                    allowed_agents=frozenset({"reviewer"}),
                ),
                "docker_ci": ExternalCallerPolicy(
                    caller_id="docker_ci",
                    allowed_agents=frozenset({"dev", "reviewer"}),
                ),
            },
        )
        ctrl_auth = ControlAuthenticator.from_environment(
            owner_user_ids={"U01OWNER"},
            admin_user_ids={"U01OWNER"},
            required=True,
            environ=startup_env,
        )
        gw_auth = GatewayAuthenticator.from_environment(
            ctrl_auth,
            caller_policies=gcfg.external_callers,
            environ=startup_env,
            env_path=env_file,
        )
        app = build_admin_app(
            [dev, reviewer],
            gcfg,
            config_path=str(cfg_file),
            env_path=str(env_file),
            authenticator=ctrl_auth,
            gateway_authenticator=gw_auth,
        )

        def auth_hdr(secret: str) -> dict[str, str]:
            scheme = "Bearer"
            return {"Authorization": f"{scheme} {secret}"}

        async with TestClient(TestServer(app)) as client:
            # 1. Before reload: cursor_val does not exist yet -> 401
            pre_cursor = await client.get("/v1/agents", headers=auth_hdr(cursor_val))
            assert pre_cursor.status == 401

            # 2. Add cursor_ide token, rotate orch token in .env & add cursor_ide ACL in agents.yaml
            cfg_file.write_text(
                f"""
access:
  admins: [U01OWNER]
external_callers:
  orch:
    allowed_agents: [reviewer]
  docker_ci:
    allowed_agents: [dev, reviewer]
  cursor_ide:
    allowed_agents: [dev]
agents:
  - name: dev
    workspace: {dev.cfg.workspace}
    owner: U01OWNER
    persona: You are dev.
  - name: reviewer
    workspace: {reviewer.cfg.workspace}
    owner: U01OWNER
    persona: You are reviewer.
""".strip()
                + "\n",
                encoding="utf-8",
            )
            env_file.write_text(
                f"SLACK_AGENT_CALLER_TOKEN_ORCH={orch_v2}\n"
                f'SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE="{cursor_val}"\n',
                encoding="utf-8",
            )

            rel1 = await (
                await client.post("/reload", headers=auth_hdr(admin_val))
            ).json()
            assert rel1["ok"] is True
            assert "caller_tokens" in rel1["global_changed"]
            assert rel1["caller_tokens"] == {
                "reloaded": True,
                "active_callers": ["cursor_ide", "docker_ci", "orch"],
                "added": ["cursor_ide"],
                "updated": ["orch"],
                "removed": [],
            }
            # No caller tokens leaked into process os.environ
            assert not any(
                k.startswith("SLACK_AGENT_CALLER_TOKEN_") for k in os.environ
            )

            # 3. Newly added cursor_ide token works immediately across A2A & MCP without restart!
            ag_resp = await client.get("/v1/agents", headers=auth_hdr(cursor_val))
            assert ag_resp.status == 200
            ag_json = await ag_resp.json()
            assert ag_json["caller_id"] == "cursor_ide"
            assert [a["name"] for a in ag_json["agents"]] == ["dev"]

            task_resp = await client.post(
                "/v1/tasks",
                headers=auth_hdr(cursor_val),
                json={"target_agent": "dev", "goal": "Verify hot-reloaded token"},
            )
            assert task_resp.status == 200

            mcp_resp = await client.post(
                "/mcp",
                headers=auth_hdr(cursor_val),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "list_team_agents", "arguments": {}},
                },
            )
            assert mcp_resp.status == 200

            # Old orch_v1 rejected; rotated orch_v2 & baseline docker_ci accepted
            assert (await client.get("/v1/agents", headers=auth_hdr(orch_v1))).status == 401
            assert (await client.get("/v1/agents", headers=auth_hdr(orch_v2))).status == 200
            assert (await client.get("/v1/agents", headers=auth_hdr(docker_val))).status == 200

            # 4. Malformed .env token rejected atomically without breaking live tokens
            env_file.write_text(
                f"SLACK_AGENT_CALLER_TOKEN_ORCH={orch_v2}\n"
                f"SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE={cursor_val}\n"
                "SLACK_AGENT_CALLER_TOKEN_BROKEN=too_short\n",
                encoding="utf-8",
            )
            bad_rel = await (
                await client.post("/reload", headers=auth_hdr(admin_val))
            ).json()
            assert bad_rel["ok"] is False
            assert "invalid .env caller token" in bad_rel["error"]
            assert (await client.get("/v1/agents", headers=auth_hdr(cursor_val))).status == 200

            # 5. Removing cursor_ide from .env revokes it immediately on reload
            env_file.write_text(
                f"SLACK_AGENT_CALLER_TOKEN_ORCH={orch_v2}\n",
                encoding="utf-8",
            )
            rel2 = await (
                await client.post("/reload", headers=auth_hdr(admin_val))
            ).json()
            assert rel2["ok"] is True
            assert rel2["caller_tokens"]["removed"] == ["cursor_ide"]
            assert (await client.get("/v1/agents", headers=auth_hdr(cursor_val))).status == 401
            assert (await client.get("/v1/agents", headers=auth_hdr(docker_val))).status == 200

    asyncio.run(_run())
