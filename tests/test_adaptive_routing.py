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
    assess_task_difficulty,
    extract_task_instruction,
    merge_auto_routing_tiers,
    normalize_auto_routing_tiers,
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
