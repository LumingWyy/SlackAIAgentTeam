"""Tests for adaptive task-difficulty model & reasoning-effort routing and switches."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from aiohttp.test_utils import TestClient, TestServer
import pytest
import yaml

import multi_app
from multi_app import (
    AgentConfig,
    GlobalConfig,
    Roster,
    SlackAgent,
    build_admin_app,
    parse_agent_fields,
)
from multi_core import TurnBudget, parse_command
from slack_agent_team.runtime.adaptive_router import (
    DEFAULT_CACHE_TTL_SECONDS,
    EXTENDED_CACHE_TTL_SECONDS,
    ThreadCacheState,
    assess_task_difficulty,
    estimate_switch_cost,
    extract_task_instruction,
    merge_auto_routing_tiers,
    normalize_auto_routing_tiers,
    normalize_cache_affinity_policy,
    parse_auto_command,
    parse_auto_command_mode,
    resolve_turn_route,
)
import webui


def _make_agent(tmp_path, **overrides: Any) -> SlackAgent:
    ws = tmp_path / overrides.get("name", "dev")
    ws.mkdir(parents=True, exist_ok=True)
    params: dict[str, Any] = {
        "name": "dev",
        "persona": "developer",
        "bot_token": "xoxb-test-token",
        "app_token": "xapp-test-token",
        "workspace": str(ws),
        "allowed_tools": ["Read"],
        "max_turns": 10,
        "runtime": "claude",
        "owner": "UOWNER001",
        "owner_user_id": "UOWNER001",
    }
    params.update(overrides)
    cfg = AgentConfig(**params)
    agent = SlackAgent(
        cfg,
        budget=TurnBudget(8),
        roster=Roster(),
        allowed_humans=set(),
        admin_user_ids={"UADMIN001"},
        store=None,
    )
    agent.user_id = "UBOTDEV01"
    return agent


# ---------------------------------------------------------------------------
# 1. Difficulty analyzer & explicit overrides
# ---------------------------------------------------------------------------


def test_assess_difficulty_trivial_and_easy_prompts():
    trivial = assess_task_difficulty(instruction="收到")
    assert trivial.difficulty == "easy"
    assert "trivial_conversational" in trivial.reasons

    typo = assess_task_difficulty(instruction="帮我改一下 README 里的拼写 typo 和格式")
    assert typo.difficulty == "easy"

    ja_ack = assess_task_difficulty(instruction="ありがとう！")
    assert ja_ack.difficulty == "easy"


def test_assess_difficulty_medium_engineering_task():
    res = assess_task_difficulty(
        instruction="请帮我在 loader.py 里新增一个字段校验逻辑，并补一个 pytest 单元测试验证异常分支。"
    )
    assert res.difficulty in {"medium", "hard"}
    assert res.score >= 0.25


def test_assess_difficulty_hard_and_extreme_tasks():
    hard_res = assess_task_difficulty(
        instruction=(
            "请重构多节点分布式并发锁和死锁恢复机制，全面审计权限绕过 security 漏洞与 race condition：\n"
            "1. 检查 `multi_app.py` 和 `worktree_manager.py` 的锁顺序\n"
            "2. 修复 memory leak 与超时回滚\n"
            "3. 补充完整并发压力测试"
        )
    )
    assert hard_res.difficulty in {"hard", "extreme"}
    assert hard_res.score >= 0.52

    extreme_res = assess_task_difficulty(
        instruction=(
            "紧急线上 P0 事故根因排查：分布式架构死锁 + race condition + 内存泄漏 + 安全边界审计\n"
            "Traceback (most recent call last):\n"
            "```python\n"
            "async def acquire_all():\n"
            "    raise RuntimeError('deadlock detected')\n"
            "```\n"
            "- [ ] 审计 `multi_app.py`、`webui.py`、`control_auth.py`、`worktree_manager.py`\n"
            "- [ ] 设计迁移方案并压测验证\n"
            "- [ ] 输出完整根因分析"
        ),
        context_chars=12000,
        has_handoff=True,
        attachment_count=2,
        batch_size=2,
    )
    assert extreme_res.difficulty == "extreme"
    assert extreme_res.score >= 0.78


def test_assess_difficulty_explicit_override_tags_and_special_modes():
    forced_hard = assess_task_difficulty(instruction="[difficulty:hard] hi")
    assert forced_hard.difficulty == "hard"
    assert forced_hard.explicit_override is True

    forced_zh = assess_task_difficulty(instruction="[难度:极高] 简单看一下")
    assert forced_zh.difficulty == "extreme"
    assert forced_zh.explicit_override is True

    forced_ja = assess_task_difficulty(instruction="[難易度:低] アーキテクチャ全体を再設計して")
    assert forced_ja.difficulty == "easy"
    assert forced_ja.explicit_override is True

    recheck = assess_task_difficulty(
        instruction="complex architecture security deadlock refactor",
        is_freshness_recheck=True,
    )
    assert recheck.difficulty == "easy"
    assert recheck.reasons == ("freshness_recheck",)

    patrol = assess_task_difficulty(instruction="fix issue #12", is_patrol=True)
    assert patrol.difficulty in {"hard", "extreme"}


def test_extract_task_instruction_strips_activation_wrapper():
    wrapped = (
        "スレッドの直近のやり取り:\n"
        "Alice: 以前の長い議論...\n\n"
        "---\n"
        "Bob からの新しい依頼:\n"
        "了解！\n\n"
        "(リマインド: ローカルコードを見る前に毎回必ず `git pull` で最新化。)"
    )
    extracted = extract_task_instruction(wrapped)
    assert extracted == "了解！"
    res = assess_task_difficulty(prompt=wrapped)
    assert res.difficulty == "easy"


# ---------------------------------------------------------------------------
# 2. Tier normalization, merging & config loader
# ---------------------------------------------------------------------------


def test_normalize_and_merge_auto_routing_tiers():
    flat = normalize_auto_routing_tiers(
        {
            "easy": "haiku:low",
            "hard": {"model": "opus", "effort": "xhigh"},
        },
        agent_name="dev",
    )
    assert flat["*"]["easy"] == {"model": "haiku", "effort": "low"}
    assert flat["*"]["hard"] == {"model": "opus", "effort": "xhigh"}

    scoped = normalize_auto_routing_tiers(
        {
            "claude": {"easy": {"model": "claude-haiku-4-5", "effort": "low"}},
            "openai": {"extreme": {"model": "gpt-5.4-pro", "effort": "xhigh"}},
        },
        agent_name="dev",
    )
    merged = merge_auto_routing_tiers(flat, scoped)
    assert merged["claude"]["easy"]["model"] == "claude-haiku-4-5"
    assert merged["openai"]["extreme"]["model"] == "gpt-5.4-pro"
    assert merged["*"]["hard"]["effort"] == "xhigh"

    with pytest.raises(RuntimeError, match="effort"):
        normalize_auto_routing_tiers({"easy": {"effort": "ultra"}}, agent_name="dev")

    with pytest.raises(RuntimeError, match="unknown key"):
        normalize_auto_routing_tiers({"impossible": {"effort": "high"}}, agent_name="dev")


def test_parse_agent_fields_auto_routing_precedence_and_validation(tmp_path, monkeypatch):
    ws = str(tmp_path)
    monkeypatch.delenv("AUTO_ROUTING", raising=False)

    f_default = parse_agent_fields({"name": "dev", "workspace": ws}, {})
    assert f_default["auto_routing"] is False
    assert f_default["auto_routing_tiers"] == {}

    monkeypatch.setenv("AUTO_ROUTING", "true")
    f_env = parse_agent_fields({"name": "dev", "workspace": ws}, {})
    assert f_env["auto_routing"] is True

    f_yaml_defaults = parse_agent_fields(
        {"name": "dev", "workspace": ws},
        {
            "auto_routing": False,
            "auto_routing_tiers": {"claude": {"easy": "haiku:low"}},
        },
    )
    assert f_yaml_defaults["auto_routing"] is False
    assert f_yaml_defaults["auto_routing_tiers"]["claude"]["easy"] == {
        "model": "haiku",
        "effort": "low",
    }

    f_entry = parse_agent_fields(
        {
            "name": "dev",
            "workspace": ws,
            "auto_routing": True,
            "auto_routing_tiers": {"claude": {"hard": "opus:high"}},
        },
        {
            "auto_routing": False,
            "auto_routing_tiers": {"claude": {"easy": "haiku:low"}},
        },
    )
    assert f_entry["auto_routing"] is True
    assert f_entry["auto_routing_tiers"]["claude"]["easy"]["model"] == "haiku"
    assert f_entry["auto_routing_tiers"]["claude"]["hard"]["model"] == "opus"

    with pytest.raises(RuntimeError, match="auto_routing must be a boolean"):
        parse_agent_fields(
            {"name": "dev", "workspace": ws, "auto_routing": "maybe"}, {}
        )


# ---------------------------------------------------------------------------
# 3. Runtime per-turn switching across Claude, Codex, and OpenAI + session continuity
# ---------------------------------------------------------------------------


def test_claude_auto_routing_switches_model_and_effort_preserving_session(
    tmp_path, monkeypatch
):
    agent = _make_agent(tmp_path, runtime="claude", auto_routing=False)
    captured_options: list[Any] = []

    async def fake_query(*, prompt: str, options: Any):
        captured_options.append(options)
        yield multi_app.SystemMessage(
            subtype="init", data={"session_id": "sess-keep-1"}
        )
        yield multi_app.ResultMessage(
            subtype="success",
            duration_ms=10,
            duration_api_ms=10,
            is_error=False,
            num_turns=1,
            session_id="sess-keep-1",
            result="ok",
            usage={"input_tokens": 25, "output_tokens": 10},
        )

    monkeypatch.setattr(multi_app, "query", fake_query)
    thread_key = "C100:1700000.001"

    # 1) auto_routing=False -> keeps configured model=None, effort=None
    asyncio.run(agent._run_turn("你好", thread_key, agent._turn_generation(thread_key)))
    assert captured_options[-1].model is None
    assert captured_options[-1].effort is None
    assert agent.sessions[thread_key] == "sess-keep-1"

    # 2) Flip switch ON at runtime -> sessions are NOT dropped!
    agent.set_auto_routing(True)
    assert agent.sessions[thread_key] == "sess-keep-1"

    # 3) Easy prompt -> haiku + low, resuming sess-keep-1
    asyncio.run(agent._run_turn("谢谢！", thread_key, agent._turn_generation(thread_key)))
    assert captured_options[-1].model == "haiku"
    assert captured_options[-1].effort == "low"
    assert captured_options[-1].resume == "sess-keep-1"

    # 4) Hard prompt on same thread -> opus + high/xhigh, still resuming sess-keep-1!
    hard_prompt = (
        "请全面重构并发分布式锁与安全认证架构，排查 deadlock / race condition "
        "并修复内存泄漏：\n1. 审计 multi_app.py\n2. 审计 control_auth.py\n3. 补充回归测试"
    )
    asyncio.run(
        agent._run_turn(hard_prompt, thread_key, agent._turn_generation(thread_key))
    )
    assert captured_options[-1].model == "opus"
    assert captured_options[-1].effort in {"high", "xhigh"}
    assert captured_options[-1].resume == "sess-keep-1"
    assert agent._last_route is not None
    assert agent._last_route["difficulty"] in {"hard", "extreme"}

    # Verify OAR kernel recorded route_selected frames
    kernel = agent.oar_kernels[thread_key]
    route_frames = [f for f in kernel.records() if f.kind == "route_selected"]
    assert len(route_frames) == 3
    assert route_frames[-1].payload["model"] == "opus"


def test_codex_and_openai_auto_routing_switches_effort_and_custom_models(
    tmp_path, monkeypatch
):
    # Codex runtime
    codex_agent = _make_agent(
        tmp_path,
        name="codex_dev",
        runtime="codex",
        codex_model="gpt-5.3-codex",
        auto_routing=True,
        auto_routing_tiers={
            "codex": {
                "easy": {"model": "gpt-5.3-codex-mini", "effort": "low"},
                "hard": {"model": "gpt-5.3-codex", "effort": "high"},
                "extreme": {"model": "gpt-5.3-codex", "effort": "xhigh"},
            }
        },
    )
    observed_cmds: list[list[str]] = []

    async def fake_codex_exec(prompt: str, resume_session: str | None):
        observed_cmds.append(codex_agent._codex_base_cmd())
        return ("codex reply", "codex-tid-1", 40)

    codex_agent._run_codex_exec = fake_codex_exec  # type: ignore[method-assign]
    asyncio.run(codex_agent._run_turn("了解", "C1:2.0", codex_agent._turn_generation("C1:2.0")))
    assert "-m" in observed_cmds[-1]
    assert observed_cmds[-1][observed_cmds[-1].index("-m") + 1] == "gpt-5.3-codex-mini"
    assert "model_reasoning_effort=low" in observed_cmds[-1]

    asyncio.run(
        codex_agent._run_turn(
            "[difficulty:extreme] 排查分布式死锁架构瓶颈",
            "C1:2.0",
            codex_agent._turn_generation("C1:2.0"),
        )
    )
    assert observed_cmds[-1][observed_cmds[-1].index("-m") + 1] == "gpt-5.3-codex"
    assert "model_reasoning_effort=xhigh" in observed_cmds[-1]

    # OpenAI / CLI Proxy runtime
    openai_requests: list[dict[str, Any]] = []

    class FakeResponses:
        async def create(self, **kwargs: Any):
            openai_requests.append(kwargs)
            return SimpleNamespace(
                output_text="openai ok",
                id="resp-123",
                usage={"input_tokens": 15, "output_tokens": 5},
            )

    openai_agent = _make_agent(
        tmp_path,
        name="api_pm",
        runtime="openai",
        openai_model="gpt-5.4-mini",
        openai_api_key="sk-test",
        auto_routing=True,
        auto_routing_tiers={
            "openai": {
                "easy": {"model": "gpt-5.4-mini", "effort": "low"},
                "hard": {"model": "gpt-5.4", "effort": "high"},
            }
        },
    )
    openai_agent._openai_client = SimpleNamespace(responses=FakeResponses())

    asyncio.run(
        openai_agent._run_turn("hi", "C1:3.0", openai_agent._turn_generation("C1:3.0"))
    )
    assert openai_requests[-1]["model"] == "gpt-5.4-mini"
    assert openai_requests[-1]["reasoning"] == {"effort": "low"}

    asyncio.run(
        openai_agent._run_turn(
            "[difficulty:hard] 评估跨区域多活架构与一致性权衡",
            "C1:3.0",
            openai_agent._turn_generation("C1:3.0"),
        )
    )
    assert openai_requests[-1]["model"] == "gpt-5.4"
    assert openai_requests[-1]["reasoning"] == {"effort": "high"}


# ---------------------------------------------------------------------------
# 4. Slack !auto command, Admin HTTP API, and WebUI Console switches
# ---------------------------------------------------------------------------


def test_slack_auto_command_parsing_and_acl(tmp_path):
    assert parse_command("!auto <@UBOTDEV01>") == ("auto", ["UBOTDEV01"])
    assert parse_command("!auto <@UBOTDEV01> on") == ("auto", ["UBOTDEV01"])
    assert parse_command("!auto off") == ("auto", [])
    assert parse_auto_command_mode("!auto <@UBOTDEV01>") == "status"
    assert parse_auto_command_mode("!auto <@UBOTDEV01> on") == "on"
    assert parse_auto_command_mode("<@UBOTDEV01> !auto off") == "off"
    assert parse_auto_command_mode("!auto <@UBOTDEV01> toggle") == "toggle"
    assert parse_auto_command_mode("!auto <@UBOTDEV01> banana") == "invalid"

    agent = _make_agent(tmp_path, auto_routing=False)
    replies: list[str] = []

    async def fake_say(*, text: str, thread_ts: str | None = None):
        replies.append(text)

    # Read-only status allowed for any human in channel
    asyncio.run(
        agent._handle_command(
            "auto",
            {"channel": "C1", "ts": "1.1", "user": "UOTHER999", "text": "!auto"},
            fake_say,
        )
    )
    assert "自動難易度切替=OFF" in replies[-1]

    # Non-owner / non-admin cannot mutate
    asyncio.run(
        agent._handle_command(
            "auto",
            {"channel": "C1", "ts": "1.2", "user": "UOTHER999", "text": "!auto on"},
            fake_say,
        )
    )
    assert "⛔" in replies[-1]
    assert agent.cfg.auto_routing is False

    # Owner can turn ON and toggle OFF
    asyncio.run(
        agent._handle_command(
            "auto",
            {"channel": "C1", "ts": "1.3", "user": "UOWNER001", "text": "!auto on"},
            fake_say,
        )
    )
    assert agent.cfg.auto_routing is True
    assert "ON にしました" in replies[-1]

    asyncio.run(
        agent._handle_command(
            "status",
            {"channel": "C1", "ts": "1.4", "user": "UOWNER001", "text": "!status"},
            fake_say,
        )
    )
    assert "自動難易度切替=ON" in replies[-1]

    asyncio.run(
        agent._handle_command(
            "auto",
            {"channel": "C1", "ts": "1.5", "user": "UADMIN001", "text": "!auto toggle"},
            fake_say,
        )
    )
    assert agent.cfg.auto_routing is False
    assert "OFF にしました" in replies[-1]


def test_admin_api_and_webui_auto_routing_switches_persist_yaml(tmp_path, monkeypatch):
    cfg_file = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "defaults": {"runtime": "claude"},
                "agents": [
                    {"name": "dev", "workspace": str(ws1), "runtime": "claude"},
                    {"name": "rev", "workspace": str(ws2), "runtime": "codex"},
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    env_file.write_text("", encoding="utf-8")

    gcfg = GlobalConfig(
        max_agent_rounds=8,
        github_repo=None,
        patrol_channel=None,
        control_auth_required=False,
    )
    roster = Roster()
    a1 = SlackAgent(
        AgentConfig(
            name="dev",
            persona="dev",
            bot_token="xoxb-1",
            app_token="xapp-1",
            workspace=str(ws1),
            allowed_tools=["Read"],
            max_turns=10,
            runtime="claude",
        ),
        budget=TurnBudget(8),
        roster=roster,
        allowed_humans=set(),
        store=None,
    )
    a2 = SlackAgent(
        AgentConfig(
            name="rev",
            persona="rev",
            bot_token="xoxb-2",
            app_token="xapp-2",
            workspace=str(ws2),
            allowed_tools=["Read"],
            max_turns=10,
            runtime="codex",
        ),
        budget=TurnBudget(8),
        roster=roster,
        allowed_humans=set(),
        store=None,
    )

    async def scenario():
        admin_app = build_admin_app([a1, a2], gcfg, str(cfg_file))
        async with TestServer(admin_app) as admin_srv:
            monkeypatch.setattr(webui, "AGENTS_YAML", cfg_file)
            monkeypatch.setattr(webui, "ENV_FILE", env_file)
            monkeypatch.setattr(
                webui, "ADMIN_BASE", f"http://127.0.0.1:{admin_srv.port}"
            )
            ui_app = webui.make_app()
            async with TestClient(TestServer(ui_app)) as client:
                # 1) Single-agent live toggle via WebUI -> updates live agent & YAML
                resp = await client.post(
                    "/api/live/dev/auto_routing", json={"enabled": True}
                )
                assert resp.status == 200
                data = await resp.json()
                assert data["ok"] is True
                assert data["auto_routing"] is True
                assert data["persisted"] is True
                assert a1.cfg.auto_routing is True
                assert a2.cfg.auto_routing is False

                saved = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
                assert saved["agents"][0]["auto_routing"] is True

                # 2) Global batch toggle via WebUI -> updates ALL agents + defaults in YAML
                resp_all = await client.post(
                    "/api/live/auto_routing", json={"enabled": True}
                )
                assert resp_all.status == 200
                data_all = await resp_all.json()
                assert data_all["ok"] is True
                assert set(data_all["updated_agents"]) == {"dev", "rev"}
                assert a1.cfg.auto_routing is True
                assert a2.cfg.auto_routing is True

                saved2 = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
                assert saved2["defaults"]["auto_routing"] is True
                assert all(e["auto_routing"] is True for e in saved2["agents"])

                # 3) Live /state exposes auto_routing & Setup /api/state reflects YAML
                st_live = await (await client.get("/api/live/state")).json()
                assert all(ag["auto_routing"] is True for ag in st_live["agents"])
                st_cfg = await (await client.get("/api/state")).json()
                assert all(ag["auto_routing"] is True for ag in st_cfg["agents"])

                # 4) Setup-tab per-agent switch endpoint (/api/agents/{name}/auto_routing)
                resp_cfg = await client.post(
                    "/api/agents/rev/auto_routing", json={"enabled": False}
                )
                assert resp_cfg.status == 200
                saved3 = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
                rev_entry = next(e for e in saved3["agents"] if e["name"] == "rev")
                assert rev_entry["auto_routing"] is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. Magpie-inspired Prompt-Cache Hysteresis (keepsMember, keepsEffort, compactStays)
# ---------------------------------------------------------------------------


def test_warm_cache_holds_strong_model_on_short_easy_followup_and_moves_when_amortized():
    cfg = SimpleNamespace(
        runtime="claude",
        claude_model="sonnet",
        effort="",
        auto_routing=True,
        auto_routing_cache_policy="auto",
        auto_routing_tiers={},
    )
    t0 = 1_700_000_000.0
    state = ThreadCacheState(runtime="claude")
    state.record_answer(
        runtime="claude",
        model="opus",
        effort="high",
        context_tokens=42_000,
        output_tokens=400,
        cache_read_tokens=38_000,
        num_steps=2,
        ttl_seconds=DEFAULT_CACHE_TTL_SECONDS,
        now=t0,
    )

    # 1) Easy follow-up 45s later: reading 42K cached tokens on opus (0.1x)
    #    is cheaper than cold-writing 42K on haiku + return rewrite penalty!
    route_hold = resolve_turn_route(
        cfg,
        instruction="收到，顺便把 README 里的拼写 typo 改一下",
        cache_state=state,
        current_tokens=42_000,
        now=t0 + 45.0,
    )
    assert route_hold.difficulty == "easy"
    assert route_hold.model == "opus"
    assert route_hold.wanted_model == "haiku"
    assert route_hold.effort == "high"
    assert route_hold.wanted_effort == "low"
    assert route_hold.kept_for_cache is True
    assert route_hold.kept_effort_for_cache is True
    assert route_hold.cache_warm is True
    assert route_hold.cache_reason == "cache_cost"
    assert route_hold.stay_cost_usd is not None
    assert route_hold.move_cost_usd is not None
    assert route_hold.stay_cost_usd <= route_hold.move_cost_usd
    assert "cache_kept_model" in route_hold.signals
    assert "cache_kept_effort" in route_hold.signals

    # 2) Long multi-step turn (k=18 steps) amortizes cold-write -> steps down!
    route_amortized = resolve_turn_route(
        cfg,
        instruction="收到，顺便把 README 里的拼写 typo 改一下",
        cache_state=state,
        current_tokens=42_000,
        expected_steps=18.0,
        now=t0 + 45.0,
    )
    assert route_amortized.model == "haiku"
    assert route_amortized.effort == "low"
    assert route_amortized.kept_for_cache is False
    assert route_amortized.cache_reason == "amortized_move"
    assert route_amortized.move_cost_usd < route_amortized.stay_cost_usd  # type: ignore[operator]

    # 3) Short context (< 1024 tokens) is too small to cache -> immediate step-down
    short_state = ThreadCacheState(runtime="claude")
    short_state.record_answer(
        runtime="claude",
        model="opus",
        effort="high",
        context_tokens=600,
        output_tokens=100,
        num_steps=1,
        now=t0,
    )
    route_short = resolve_turn_route(
        cfg,
        instruction="谢谢",
        cache_state=short_state,
        current_tokens=600,
        now=t0 + 10.0,
    )
    assert route_short.model == "haiku"
    assert route_short.kept_for_cache is False
    assert route_short.cache_reason == "short_context"


def test_ttl_expiry_1h_ephemeral_cache_compaction_and_prior_model_slot():
    cfg = SimpleNamespace(
        runtime="claude",
        claude_model="sonnet",
        effort="",
        auto_routing=True,
        auto_routing_cache_policy="auto",
        auto_routing_tiers={},
    )
    t0 = 1_700_100_000.0

    # A) 2-slot PriorModelCache: haiku (36K) -> opus (40K) -> easy follow-up
    state = ThreadCacheState(runtime="claude")
    state.record_answer(
        runtime="claude",
        model="haiku",
        effort="low",
        context_tokens=36_000,
        output_tokens=200,
        num_steps=1,
        now=t0,
    )
    state.record_answer(
        runtime="claude",
        model="opus",
        effort="high",
        context_tokens=40_000,
        output_tokens=400,
        num_steps=2,
        now=t0 + 20.0,
    )
    assert state.prior is not None
    assert state.prior.model == "haiku"
    est_with_prior = estimate_switch_cost(
        state,
        target_model="haiku",
        target_effort="low",
        runtime="claude",
        current_tokens=40_000,
        now=t0 + 40.0,
    )
    assert est_with_prior.cached_on_target_tokens == 36_000

    # B) Standard 5m TTL expiry -> steps down cleanly after 310s idle
    route_cold = resolve_turn_route(
        cfg,
        instruction="好的",
        cache_state=state,
        current_tokens=40_000,
        now=t0 + 20.0 + 310.0,
    )
    assert route_cold.cache_warm is False
    assert route_cold.model == "haiku"
    assert route_cold.effort == "low"
    assert route_cold.cache_reason == "cold_ttl"

    # C) 1-hour ephemeral cache (ephemeral_1h_input_tokens) stays warm at 30m!
    hour_state = ThreadCacheState(runtime="claude")
    hour_state.record_answer(
        runtime="claude",
        model="opus",
        effort="high",
        context_tokens=45_000,
        output_tokens=300,
        cache_read_tokens=10_000,
        cache_write_1h_tokens=35_000,
        num_steps=1,
        ttl_seconds=DEFAULT_CACHE_TTL_SECONDS,
        now=t0,
    )
    assert hour_state.hour_cache_tokens == 45_000
    route_30m = resolve_turn_route(
        cfg,
        instruction="收到",
        cache_state=hour_state,
        current_tokens=45_000,
        now=t0 + 1800.0,
    )
    assert route_30m.cache_warm is True
    assert route_30m.model == "opus"
    assert route_30m.kept_for_cache is True

    # Refreshing 1h cache by reading >= hour_cache_tokens extends window
    hour_state.record_answer(
        runtime="claude",
        model="opus",
        effort="high",
        context_tokens=46_000,
        cache_read_tokens=45_000,
        num_steps=1,
        now=t0 + 2400.0,
    )
    assert hour_state.is_warm(t0 + 5000.0, current_tokens=46_000) is True

    # Compaction shrinks current_tokens below half -> cacheWarm=False -> step down!
    route_compacted = resolve_turn_route(
        cfg,
        instruction="收到",
        cache_state=hour_state,
        current_tokens=8_000,
        now=t0 + 2500.0,
    )
    assert route_compacted.cache_warm is False
    assert route_compacted.model == "haiku"
    assert route_compacted.cache_reason == "compacted"


def test_keeps_effort_monotonic_while_warm_and_immediate_upgrade_or_override():
    cfg = SimpleNamespace(
        runtime="openai",
        openai_model="gpt-5.6-sol",
        effort="medium",
        auto_routing=True,
        auto_routing_cache_policy="auto",
        auto_routing_tiers={},
    )
    t0 = 1_700_200_000.0
    state = ThreadCacheState(runtime="openai")
    state.record_answer(
        runtime="openai",
        model="gpt-5.6-sol",
        effort="high",
        context_tokens=32_000,
        output_tokens=300,
        ttl_seconds=EXTENDED_CACHE_TTL_SECONDS,
        now=t0,
    )

    # 1) Easy follow-up on same model holds effort="high" so reasoning-keyed cache stays warm
    easy_followup = resolve_turn_route(
        cfg,
        instruction="ok thanks",
        cache_state=state,
        current_tokens=32_000,
        now=t0 + 120.0,
    )
    assert easy_followup.model == "gpt-5.6-sol"
    assert easy_followup.effort == "high"
    assert easy_followup.wanted_effort == "low"
    assert easy_followup.kept_effort_for_cache is True
    assert easy_followup.cache_reason == "cache_effort"

    # 2) Harder (extreme) follow-up escalates effort immediately: high -> xhigh
    hard_escalation = resolve_turn_route(
        cfg,
        instruction=(
            "紧急排查分布式架构死锁 + race condition + 内存泄漏 + 安全绕过漏洞：\n"
            "Traceback (most recent call last):\n"
            "```python\nraise RuntimeError('deadlock')\n```\n"
            "1. multi_app.py\n2. worktree_manager.py\n3. control_auth.py\n4. state_store.py\n5. webui.py"
        ),
        context_chars=8000,
        has_handoff=True,
        cache_state=state,
        current_tokens=32_000,
        now=t0 + 130.0,
    )
    assert hard_escalation.difficulty == "extreme"
    assert hard_escalation.effort == "xhigh"
    assert hard_escalation.kept_effort_for_cache is False

    # 3) Explicit tag [difficulty:easy] bypasses cache hold
    explicit_down = resolve_turn_route(
        cfg,
        instruction="[difficulty:easy] quick check",
        cache_state=state,
        current_tokens=32_000,
        now=t0 + 140.0,
    )
    assert explicit_down.effort == "low"
    assert explicit_down.kept_effort_for_cache is False
    assert explicit_down.cache_reason == "explicit_override"

    # 4) Policy "turn" / "off" allows immediate step-down even when warm;
    #    policy "session" holds even after TTL expires!
    cfg_turn = SimpleNamespace(**{**cfg.__dict__, "auto_routing_cache_policy": "turn"})
    r_turn = resolve_turn_route(
        cfg_turn,
        instruction="ok",
        cache_state=state,
        current_tokens=32_000,
        now=t0 + 60.0,
    )
    assert r_turn.effort == "low"
    assert r_turn.cache_reason == "policy_turn"

    cfg_sess = SimpleNamespace(**{**cfg.__dict__, "auto_routing_cache_policy": "session"})
    r_sess = resolve_turn_route(
        cfg_sess,
        instruction="ok",
        cache_state=state,
        current_tokens=32_000,
        now=t0 + 99_999.0,  # well past TTL
    )
    assert r_sess.effort == "high"
    assert r_sess.kept_effort_for_cache is True


def test_slack_agent_end_to_end_cache_hold_freshness_recheck_and_rollover_compact_stays(
    tmp_path, monkeypatch
):
    agent = _make_agent(
        tmp_path,
        runtime="claude",
        auto_routing=True,
        context_rollover_tokens=60_000,
    )
    captured_turns: list[tuple[str, Any]] = []
    next_input_tokens = 44_000

    async def fake_query(*, prompt: str, options: Any):
        captured_turns.append((prompt, options))
        if options.allowed_tools == [] and options.max_turns == 1:
            # _maybe_rollover summarization call
            yield multi_app.ResultMessage(
                subtype="success",
                duration_ms=10,
                duration_api_ms=10,
                is_error=False,
                num_turns=1,
                session_id="sess-warm-1",
                result="引き継ぎ要約: 並行ロックの修正完了",
                usage={
                    "input_tokens": 500,
                    "cache_read_input_tokens": 64_000,
                    "output_tokens": 180,
                },
            )
            return
        yield multi_app.SystemMessage(
            subtype="init", data={"session_id": "sess-warm-1"}
        )
        direct_tok = min(2_000, next_input_tokens)
        cached_tok = max(0, next_input_tokens - direct_tok)
        yield multi_app.ResultMessage(
            subtype="success",
            duration_ms=20,
            duration_api_ms=20,
            is_error=False,
            num_turns=2,
            session_id="sess-warm-1",
            result="implemented fix",
            usage={
                "input_tokens": direct_tok,
                "cache_read_input_tokens": cached_tok,
                "output_tokens": 320,
            },
        )

    monkeypatch.setattr(multi_app, "query", fake_query)
    thread_key = "C200:1700500.001"

    # 1) Hard turn warms 44K tokens on opus
    hard_prompt = (
        "请深度重构分布式锁与死锁检测机制，排查 race condition 与安全边界漏洞：\n"
        "1. 审计 multi_app.py\n2. 审计 worktree_manager.py\n3. 补充压力测试"
    )
    asyncio.run(
        agent._run_turn(hard_prompt, thread_key, agent._turn_generation(thread_key))
    )
    assert captured_turns[-1][1].model == "opus"
    assert thread_key in agent._thread_cache_states
    assert agent._thread_cache_states[thread_key].model == "opus"
    assert agent._thread_cache_states[thread_key].context_tokens == 44_000

    # 2) Easy follow-up on warm 44K thread stays on opus instead of cold-writing haiku!
    next_input_tokens = 45_500
    asyncio.run(
        agent._run_turn("收到！", thread_key, agent._turn_generation(thread_key))
    )
    assert captured_turns[-1][1].model == "opus"
    assert agent._last_route is not None
    assert agent._last_route["difficulty"] == "easy"
    assert agent._last_route["kept_for_cache"] is True
    assert agent._last_route["wanted_model"] == "haiku"

    # 3) Freshness recheck (is_freshness_recheck=True, 1 step) ALSO preserves warm opus cache!
    recheck_token = multi_app._CURRENT_TURN_ROUTING_HINTS.set(
        {"instruction": "POST_ORIGINAL?", "is_freshness_recheck": True}
    )
    try:
        asyncio.run(
            agent._run_turn(
                "recheck draft", thread_key, agent._turn_generation(thread_key)
            )
        )
    finally:
        multi_app._CURRENT_TURN_ROUTING_HINTS.reset(recheck_token)
    assert captured_turns[-1][1].model == "opus"
    assert agent._last_route["kept_for_cache"] is True

    # 4) Context crosses rollover threshold (65K >= 60K) -> _maybe_rollover
    #    summarizes on the warm `opus` model (compactStays!), then clears cache state!
    next_input_tokens = 65_000
    asyncio.run(
        agent._run_turn(
            "[difficulty:hard] 再补充一轮并发压力测试审计",
            thread_key,
            agent._turn_generation(thread_key),
        )
    )
    assert agent.thread_stats[thread_key]["input_tokens"] == 65_000
    notices: list[str] = []

    async def fake_say(*, text: str, thread_ts: str | None = None):
        notices.append(text)

    asyncio.run(agent._maybe_rollover(thread_key, "1700500.001", fake_say))
    # Summarization turn ran with warm model="opus" even though agent.cfg.claude_model == ""!
    summary_opts = captured_turns[-1][1]
    assert summary_opts.max_turns == 1
    assert summary_opts.model == "opus"
    # After rollover, cache state is cleared so fresh session can step down freely!
    assert thread_key not in agent._thread_cache_states
    assert any("コンテキストが" in msg for msg in notices)

    next_input_tokens = 1_200
    asyncio.run(
        agent._run_turn("谢谢！", thread_key, agent._turn_generation(thread_key))
    )
    assert captured_turns[-1][1].model == "haiku"
    assert agent._last_route["kept_for_cache"] is False


def test_cache_policy_config_slack_command_and_admin_handler_without_tcp(
    tmp_path, monkeypatch
):
    from aiohttp.test_utils import make_mocked_request
    import json

    ws = str(tmp_path)
    monkeypatch.setenv("AUTO_ROUTING_CACHE_POLICY", "session")
    parsed_env = parse_agent_fields({"name": "dev", "workspace": ws}, {})
    assert parsed_env["auto_routing_cache_policy"] == "session"

    parsed_entry = parse_agent_fields(
        {"name": "dev", "workspace": ws, "auto_routing_cache_policy": "turn"},
        {"auto_routing_cache_policy": "session"},
    )
    assert parsed_entry["auto_routing_cache_policy"] == "turn"
    assert normalize_cache_affinity_policy("自动") == "auto"

    with pytest.raises(RuntimeError, match="auto_routing_cache_policy"):
        parse_agent_fields(
            {"name": "dev", "workspace": ws, "auto_routing_cache_policy": "bogus"},
            {},
        )

    # Slack !auto policy command
    assert parse_auto_command("!auto <@UBOTDEV01> policy session") == (
        "policy",
        "session",
    )
    assert parse_auto_command_mode("!auto policy off") == "policy:off"
    assert parse_auto_command("!auto policy unknown") == ("invalid", "")

    agent = _make_agent(tmp_path, auto_routing=True)
    assert agent._default_cache_ttl_seconds("codex") == EXTENDED_CACHE_TTL_SECONDS
    assert (
        agent._default_cache_ttl_seconds(
            "openai", base_url="https://api.deepseek.com/v1"
        )
        == EXTENDED_CACHE_TTL_SECONDS
    )
    assert agent._default_cache_ttl_seconds("claude") == DEFAULT_CACHE_TTL_SECONDS

    replies: list[str] = []

    async def fake_say(*, text: str, thread_ts: str | None = None):
        replies.append(text)

    asyncio.run(
        agent._handle_command(
            "auto",
            {
                "channel": "C1",
                "ts": "2.1",
                "user": "UOWNER001",
                "text": "!auto policy session",
            },
            fake_say,
        )
    )
    assert agent.cfg.auto_routing_cache_policy == "session"
    assert "`session`" in replies[-1]

    # Admin API in-memory dispatch (no TCP socket bind required)
    gcfg = GlobalConfig(
        max_agent_rounds=8,
        github_repo=None,
        patrol_channel=None,
        control_auth_required=False,
    )
    admin_app = build_admin_app([agent], gcfg)
    admin_app.freeze()

    async def invoke_admin():
        payload = json.dumps(
            {"enabled": True, "cache_policy": "turn"}
        ).encode("utf-8")
        req = make_mocked_request(
            "POST",
            "/agents/dev/auto_routing",
            headers={"Content-Type": "application/json"},
            app=admin_app,
        )
        req._read_bytes = payload
        resp = await admin_app._handle(req)
        assert resp.status == 200
        data = json.loads(resp.body.decode("utf-8"))
        assert data["ok"] is True
        assert data["auto_routing_cache_policy"] == "turn"
        assert agent.cfg.auto_routing_cache_policy == "turn"
        snap = agent.status_snapshot()
        assert snap["auto_routing_cache_policy"] == "turn"

    asyncio.run(invoke_admin())

