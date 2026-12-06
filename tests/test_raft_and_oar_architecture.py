"""Tests for Raft-inspired collaboration & OAR-inspired runtime architecture."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from multi_app import GlobalConfig, Roster, SlackAgent, build_admin_app, load_agents_config
from multi_core import TurnBudget, parse_command
from slack_agent_team.contracts import AgentLifecycleEvent, AgentLifecycleSnapshot
from slack_agent_team.coordination import (
    AgentLifecycleTracker,
    HeldDraftStore,
    ReminderScheduler,
    SeenFrontierRegistry,
    parse_reminder_envelopes,
    reduce_agent_lifecycle,
    strip_reminder_envelopes,
)
from slack_agent_team.memory import (
    build_constructed_wake_briefing,
    read_startup_memory_block,
    redact_memory_secrets,
    synthesize_deterministic_briefing,
)
from slack_agent_team.oar import (
    RUNTIME_CAPABILITIES,
    ScriptedRuntime,
    ScriptedToolCall,
    ScriptedTurnResult,
    SessionKernel,
    UnsupportedOptionError,
    classify_failure_class,
    failure_advice,
    fold_session_view,
    probe_all_runtimes_orientation,
    validate_session_options,
)
from state_store import StateStore


def _make_agent(tmp_path: Path, monkeypatch, *, runtime: str = "claude") -> SlackAgent:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    cfg_file = tmp_path / "agents.yaml"
    cfg_file.write_text(
        f"agents:\n"
        f"  - name: dev\n"
        f"    persona: Write clean code.\n"
        f"    workspace: {ws}\n"
        f"    runtime: {runtime}\n"
        f"    openai_base_url: http://127.0.0.1:8317/v1\n"
        f"    context_rollover_tokens: 1000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEV_SLACK_BOT_TOKEN", "xoxb-test-dev-token")
    monkeypatch.setenv("DEV_SLACK_APP_TOKEN", "xapp-test-dev-token")
    store = StateStore(str(tmp_path / "state.db"))
    configs, _ = load_agents_config(str(cfg_file))
    agent = SlackAgent(
        configs[0],
        budget=TurnBudget(12),
        roster=Roster(),
        allowed_humans={"U01HUMAN"},
        store=store,
    )
    agent.user_id = "U01DEV"
    agent.bot_id = "B01DEV"
    agent.team_id = "T01TEAM"
    return agent


def test_seen_frontier_and_held_draft_lifecycle():
    frontiers = SeenFrontierRegistry()
    f1 = frontiers.record_seen(
        agent="dev",
        team_id="T1",
        channel_id="C1",
        thread_ts="100.1",
        message_timestamps=["100.1", "100.5", "100.3"],
        now=10.0,
    )
    assert f1.high_water_ts == "100.5"
    assert f1.seen_count == 3

    # Interrupt NOT yet shown to model does not advance high_water_ts
    f2 = frontiers.record_held_interrupt(
        agent="dev",
        team_id="T1",
        channel_id="C1",
        thread_ts="100.1",
        interrupted_by_ts="101.0",
        shown_to_model=False,
        now=11.0,
    )
    assert f2.high_water_ts == "100.5"
    assert f2.held_boundary_ts == "101.0"

    # Once shown to model, high_water_ts advances
    f3 = frontiers.record_held_interrupt(
        agent="dev",
        team_id="T1",
        channel_id="C1",
        thread_ts="100.1",
        interrupted_by_ts="101.0",
        shown_to_model=True,
        now=12.0,
    )
    assert f3.high_water_ts == "101.0"

    drafts = HeldDraftStore(ttl_seconds=120.0)
    saved = drafts.save(
        agent="dev",
        team_id="T1",
        channel_id="C1",
        thread_ts="100.1",
        thread_key="C1:100.1",
        content="Draft implementation details",
        baseline_ts="100.5",
        interrupted_by_ts="101.0",
        now=20.0,
    )
    assert saved is not None
    snap = drafts.snapshot(agent="dev", now=21.0)
    assert snap == {"active_count": 1, "total_held": 1, "total_resumed": 0}
    assert "Draft implementation" not in str(snap)

    consumed = drafts.consume("dev", "C1:100.1", now=25.0)
    assert consumed is not None
    assert consumed.content == "Draft implementation details"
    assert drafts.peek("dev", "C1:100.1", now=25.0) is None
    assert drafts.snapshot(agent="dev", now=25.0)["total_resumed"] == 1


def test_workspace_memory_redacts_secrets_and_rejects_symlinks(tmp_path: Path):
    ws = tmp_path / "workspace"
    mem_dir = ws / ".agent-memory" / "dev"
    mem_dir.mkdir(parents=True)
    (ws / "MEMORY.md").write_text(
        "Shared architecture: event-driven.\nLeak: xoxb-1234567890-abcdef\n",
        encoding="utf-8",
    )
    (mem_dir / "MEMORY.md").write_text(
        "Dev note: always run pytest.\nKey: sk-proj-1234567890abcdefghij\n",
        encoding="utf-8",
    )
    block = read_startup_memory_block(str(ws), "dev")
    assert "Shared architecture: event-driven." in block
    assert "Dev note: always run pytest." in block
    assert "xoxb-" not in block
    assert "sk-proj-" not in block
    assert "[REDACTED]" in block

    # Symlink escape on .agent-memory is refused
    outside = tmp_path / "outside"
    outside.mkdir()
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    (ws2 / ".agent-memory").symlink_to(outside)
    assert read_startup_memory_block(str(ws2), "dev") == ""


def test_constructed_wake_briefing_and_non_claude_rollover(
    tmp_path: Path, monkeypatch
):
    agent = _make_agent(tmp_path, monkeypatch, runtime="codex")
    ws = Path(agent.cfg.workspace)
    mem_dir = ws / ".agent-memory" / "dev"
    mem_dir.mkdir(parents=True)
    (mem_dir / "MEMORY.md").write_text("Remember: keep PRs small.\n", encoding="utf-8")

    draft = agent.held_drafts.save(
        agent="dev",
        team_id="T01TEAM",
        channel_id="C1",
        thread_ts="10.0",
        thread_key="C1:10.0",
        content="Pending review reply",
    )
    briefing = build_constructed_wake_briefing(
        agent_name="dev",
        workspace=str(ws),
        supports_local_tools=True,
        summary="Implemented feature X in PR #12",
        held_draft=draft,
        reply_language="中文",
    )
    rendered = briefing.render(locale="zh")
    assert "Remember: keep PRs small." in rendered
    assert "Implemented feature X in PR #12" in rendered
    assert "Pending review reply" in rendered

    # Verify non-Claude (codex) rollover works deterministically!
    agent.transcript_store.ingest_event(
        "T01TEAM",
        {
            "channel": "C1",
            "ts": "10.0",
            "thread_ts": "10.0",
            "user": "U01HUMAN",
            "text": "Please check https://github.com/acme/repo/pull/99 for #42",
        },
    )
    agent.sessions["C1:10.0"] = "codex-thread-1"
    agent.thread_stats["C1:10.0"] = {"input_tokens": 1500, "num_turns": 4}
    notices: list[dict[str, Any]] = []

    async def fake_say(**kwargs: Any) -> None:
        notices.append(kwargs)

    asyncio.run(agent._maybe_rollover("C1:10.0", "10.0", fake_say))
    assert "C1:10.0" not in agent.sessions
    assert "https://github.com/acme/repo/pull/99" in agent.thread_summaries["C1:10.0"]
    assert "#42" in agent.thread_summaries["C1:10.0"]
    assert len(notices) == 1
    assert "1,500 tokens" in notices[0]["text"]
    agent._store.close()


def test_reminders_parse_persist_and_ops_commands(tmp_path: Path, monkeypatch):
    raw_reply = (
        "PR #15 opened; waiting on CI.\n"
        "```text\n"
        'REMINDER {"delay_seconds": 30, "note": "inside code fence ignored"}\n'
        "```\n"
        '> REMINDER {"delay_seconds": 30, "note": "inside quote ignored"}\n'
        'REMINDER {"delay_seconds": 120, "note": "Check CI status for PR #15"}\n'
    )
    parsed = parse_reminder_envelopes(raw_reply)
    assert len(parsed) == 1
    assert parsed[0].delay_seconds == 120
    assert parsed[0].note == "Check CI status for PR #15"
    cleaned = strip_reminder_envelopes(raw_reply)
    assert "Check CI status for PR #15" not in cleaned
    assert "inside code fence ignored" in cleaned

    assert parse_command("!reminders <@U01DEV>") == ("reminders", ["U01DEV"])

    db_path = str(tmp_path / "rem.db")
    store1 = StateStore(db_path)
    sched1 = ReminderScheduler(store1)
    r = sched1.schedule(
        agent="dev",
        team_id="T1",
        channel_id="C1",
        thread_ts="50.0",
        delay_seconds=60,
        note="Verify deploy",
        now=1000.0,
    )
    assert r is not None
    store1.close()

    # Reopen store: armed reminder survives process restart!
    store2 = StateStore(db_path)
    sched2 = ReminderScheduler(store2)
    assert sched2.snapshot(agent="dev")["armed"] == 1
    assert sched2.claim_due(agent="dev", now=1030.0) == []
    due = sched2.claim_due(agent="dev", now=1061.0)
    assert len(due) == 1
    assert due[0].note == "Verify deploy"
    assert sched2.complete(due[0].reminder_id) is True
    assert sched2.snapshot(agent="dev")["armed"] == 0
    store2.close()


def test_lifecycle_reducer_determinism():
    tracker = AgentLifecycleTracker("dev")
    snap = AgentLifecycleSnapshot(agent="dev", connected=True, active_turns=1)
    plan = tracker.record(
        snap, kind="turn_started", at=100.0, thread_key="C1:1.0", detail="claude"
    )
    assert plan.state == "working"
    assert plan.wake_eligible is True
    # Duplicate consecutive event is deduplicated
    tracker.record(
        snap, kind="turn_started", at=101.0, thread_key="C1:1.0", detail="claude"
    )
    assert len(tracker.snapshot()["recent_activity"]) == 1

    paused_plan = reduce_agent_lifecycle(
        AgentLifecycleSnapshot(agent="dev", connected=True, paused=True),
        AgentLifecycleEvent(kind="paused", at=102.0),
    )
    assert paused_plan.state == "paused"
    assert paused_plan.wake_eligible is False


def test_oar_session_kernel_honest_controls_redaction_and_folds():
    # 1. Unsupported options are refused before session creation (never silently dropped)
    with pytest.raises(UnsupportedOptionError) as exc_info:
        validate_session_options("openai", {"allowed_tools": ["Bash"]})
    assert exc_info.value.option == "allowed_tools"
    assert exc_info.value.runtime == "openai"

    # 2. ScriptedRuntime + SessionKernel + subagent attribution + secret redaction + observe folds
    def scripted_turn(prompt: str, _opts: dict[str, Any]) -> ScriptedTurnResult:
        return ScriptedTurnResult(
            text=f"Fixed: {prompt}",
            tool_calls=[
                ScriptedToolCall(
                    tool="Read",
                    agent_path=(),
                    input_summary={"api_key": "sk-secret-value-12345678901234"},
                ),
                ScriptedToolCall(
                    tool="Grep",
                    agent_path=("subagent", "task-1"),
                ),
                ScriptedToolCall(
                    tool="Edit",
                    agent_path=(),
                ),
            ],
            input_tokens=400,
            output_tokens=100,
            cache_tokens=50,
        )

    rt = ScriptedRuntime(scripted_turn, runtime_id="claude")
    session = rt.session({"model": "opus"})
    seen_seqs: list[int] = []
    session.events(lambda ev: seen_seqs.append(ev.seq))

    # Paused control is honestly rejected with RejectionCode='paused'
    rejected_outcome, _ = session.prompt("hello", paused=True)
    assert not rejected_outcome.accepted
    assert rejected_outcome.code == "paused"

    accepted_outcome, reply = session.prompt("bug #7")
    assert accepted_outcome.accepted
    assert reply == "Fixed: bug #7"

    # Dense monotonic seq: 1..N with no gaps
    assert seen_seqs == list(range(1, len(seen_seqs) + 1))

    # Redaction happened BEFORE retention
    raw_dump = str([r.to_dict() for r in session.records()])
    assert "sk-secret-value" not in raw_dump
    assert "[REDACTED]" in raw_dump

    # Pure observation fold derives accurate view
    view = session.view()
    assert view.status == "idle"
    assert view.completed_turns == 1
    assert view.accepted_controls == 1
    assert view.rejected_controls == 1
    assert view.tool_activity.total_calls == 3
    assert view.tool_activity.root_calls == 2
    assert view.tool_activity.subagent_calls == 1
    assert view.tool_activity.side_effect_calls == 1
    assert view.tool_activity.replay_safe is False
    assert view.usage.total_tokens == 500

    # Failure classification & advice
    fc = classify_failure_class("auth")
    assert fc == "auth_failed"
    assert failure_advice(fc).requires_human_action is True
    assert failure_advice("rate_limited").retryable is True


def test_admin_api_exposes_oar_runtimes_and_raft_agent_telemetry(
    tmp_path: Path, monkeypatch
):
    agent = _make_agent(tmp_path, monkeypatch)
    gcfg = GlobalConfig(
        max_agent_rounds=12,
        github_repo=None,
        patrol_channel=None,
    )

    async def scenario() -> None:
        app = build_admin_app([agent], gcfg, str(tmp_path / "agents.yaml"))
        async with TestClient(TestServer(app)) as client:
            rt_resp = await client.get("/runtimes")
            assert rt_resp.status == 200
            rt_data = await rt_resp.json()
            assert rt_data["ok"] is True
            assert set(rt_data["runtimes"]) == {"claude", "codex", "openai"}
            assert (
                rt_data["runtimes"]["openai"]["capabilities"]["supports_local_tools"]
                is False
            )

            st_resp = await client.get("/state")
            assert st_resp.status == 200
            st_data = await st_resp.json()
            agent_snap = st_data["agents"][0]
            assert "lifecycle" in agent_snap
            assert "seen_frontier" in agent_snap
            assert "held_drafts" in agent_snap
            assert "reminders" in agent_snap
            assert "oar" in agent_snap

    asyncio.run(scenario())
    agent._store.close()
