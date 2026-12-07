"""Regression tests for webui INDEX_HTML.

Guards a real bug class: JS embedded in a Python triple-quoted string where
double escaping turned `\\n` inside a JS string literal into a real newline ->
the whole <script> became a syntax error -> setLang undefined -> language switch broken.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

import webui


def test_configured_github_repos_follow_agent_default_global_precedence():
    raw = {
        "github": {"repo": "acme/global"},
        "defaults": {"github_repo": "acme/default"},
        "agents": [
            {"name": "a", "github_repo": "acme/a"},
            {"name": "b"},
            {"name": "c", "github_repo": ""},
            {"name": "d", "github_repo": "acme/a"},
        ],
    }

    assert webui._configured_github_repos(raw) == [
        "acme/a",
        "acme/default",
    ]

    del raw["defaults"]["github_repo"]
    assert webui._configured_github_repos(raw) == [
        "acme/a",
        "acme/global",
    ]


def test_issues_cache_has_hard_limit(monkeypatch):
    current = {"repo": "acme/repo-0"}
    monkeypatch.setattr(
        webui,
        "read_yaml",
        lambda: {
            "agents": [
                {"name": "a", "github_repo": current["repo"]}
            ]
        },
    )
    monkeypatch.setattr(webui.shutil, "which", lambda _name: "/bin/gh")

    async def fake_issues(repo):
        return [{"number": 1, "title": repo, "url": "https://example.test"}], ""

    monkeypatch.setattr(webui, "_gh_issues", fake_issues)
    webui._issues_cache.clear()

    async def scenario():
        for index in range(webui.ISSUES_CACHE_MAX + 7):
            current["repo"] = f"acme/repo-{index}"
            await webui.h_issues(None)

    asyncio.run(scenario())
    assert len(webui._issues_cache) <= webui.ISSUES_CACHE_MAX
    assert "acme/repo-0" not in webui._issues_cache


class _IssuesRequest(dict):
    """Minimal aiohttp request stand-in: a principal plus query parameters."""

    def __init__(self, query=None):
        super().__init__()
        self[webui._CONTROL_PRINCIPAL_KEY] = webui.ControlPrincipal(
            user_id="", is_admin=True, legacy=True
        )
        self.query = query or {}


def _issues_fixture(monkeypatch, raw, env=None, outcomes=None):
    import json as _json

    calls = []

    async def fake_issues(repo):
        calls.append(repo)
        return (outcomes or {}).get(repo, ([{"number": 1, "title": repo, "url": ""}], ""))

    monkeypatch.setattr(webui, "read_yaml", lambda: raw)
    monkeypatch.setattr(webui, "read_env_file", lambda: dict(env or {}))
    monkeypatch.setattr(webui.shutil, "which", lambda _name: "/bin/gh")
    monkeypatch.setattr(webui, "_gh_issues", fake_issues)
    webui._issues_cache.clear()

    def fetch(query=None):
        response = asyncio.run(webui.h_issues(_IssuesRequest(query)))
        return _json.loads(response.text)

    return fetch, calls


def test_one_unreachable_repo_does_not_hide_the_other_issues(monkeypatch):
    fetch, _calls = _issues_fixture(
        monkeypatch,
        {"agents": [
            {"name": "a", "github_repo": "acme/live"},
            {"name": "b", "github_repo": "acme/gone"},
        ]},
        outcomes={"acme/gone": ([], "GraphQL: Could not resolve to a Repository")},
    )
    data = fetch()
    assert [issue["repo"] for issue in data["issues"]] == ["acme/live"]
    assert data["errors"] == [
        {"repo": "acme/gone", "error": "GraphQL: Could not resolve to a Repository"}
    ]
    assert data["error"].startswith("acme/gone: ")


def test_issues_skip_optional_agents_multi_app_does_not_start(monkeypatch):
    """pm/qa without tokens fall back to the global repo but never run."""
    raw = {
        "github": {"repo": "acme/stale-default"},
        "agents": [
            {"name": "dev", "github_repo": "acme/live"},
            {"name": "pm", "optional": True},
            {"name": "qa", "optional": True},
        ],
    }
    fetch, calls = _issues_fixture(
        monkeypatch, raw, env={"QA_SLACK_BOT_TOKEN": "x", "QA_SLACK_APP_TOKEN": "y"}
    )
    for name in ("PM_SLACK_BOT_TOKEN", "PM_SLACK_APP_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    data = fetch()
    # qa has both tokens, so its fallback repo is watched; pm has none.
    assert data["repos"] == ["acme/live", "acme/stale-default"]
    env_less, _ = _issues_fixture(monkeypatch, raw)
    assert env_less()["repos"] == ["acme/live"]


def test_refresh_now_bypasses_the_cache_but_not_within_five_seconds(monkeypatch):
    fetch, calls = _issues_fixture(
        monkeypatch, {"agents": [{"name": "a", "github_repo": "acme/live"}]}
    )
    clock = {"now": 1000.0}
    import time as _time

    monkeypatch.setattr(_time, "monotonic", lambda: clock["now"])
    fetch()
    clock["now"] += 3
    fetch({"refresh": "1"})
    assert calls == ["acme/live"]  # too soon: the cached answer stands
    clock["now"] += 3
    fetch()
    assert calls == ["acme/live"]  # plain polling keeps the 30s cache
    fetch({"refresh": "1"})
    assert calls == ["acme/live", "acme/live"]


def test_issue_panel_renders_errors_beside_issues_and_shows_refresh_feedback():
    script = _main_script(webui.INDEX_HTML)
    assert 'id="issues-refresh" onclick="loadIssues(true)"' in webui.INDEX_HTML
    assert "/api/issues'+(manual?'?refresh=1':'')" in script
    render = script[script.index("function renderIssues(d){") :]
    render = render[: render.index("async function copyRules")]
    assert "if(d.error){" not in render  # the old early return hid every issue
    assert "head+its.map(" in render
    for key in ("tasks.loading", "tasks.updated", "tasks.notfound"):
        assert script.count(f"'{key}':") == 3, key


def test_issues_mirror_startup_for_remote_and_openai_agents(monkeypatch):
    """Remote entries and an optional OpenAI agent without key/base URL never start here."""
    raw = {
        "node": {"id": "n1"},
        "agents": [
            {"name": "dev", "node_id": "n1", "github_repo": "acme/live"},
            {"name": "far", "node_id": "n2", "github_repo": "acme/remote"},
            {"name": "ask", "node_id": "n1", "optional": True, "runtime": "openai",
             "github_repo": "acme/openai"},
        ],
    }
    tokens = {"ASK_SLACK_BOT_TOKEN": "x", "ASK_SLACK_APP_TOKEN": "y"}
    raw["agents"][2]["runtime"] = " OpenAI "  # normalised like parse_agent_fields
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "AGENT_NODE_ID"):
        monkeypatch.delenv(name, raising=False)
    fetch, _calls = _issues_fixture(monkeypatch, raw, env=tokens)
    assert fetch()["repos"] == ["acme/live"]
    fetch, _calls = _issues_fixture(
        monkeypatch, raw, env={**tokens, "OPENAI_API_KEY": "sk-x"}
    )
    assert fetch()["repos"] == ["acme/live", "acme/openai"]


def test_node_id_from_dotenv_decides_which_agents_are_local(monkeypatch):
    """multi_app loads AGENT_NODE_ID from .env; the console must agree."""
    monkeypatch.delenv("AGENT_NODE_ID", raising=False)
    monkeypatch.setattr(webui, "read_env_file", lambda: {"AGENT_NODE_ID": "n2"})
    raw = {"agents": [{"name": "near", "node_id": "n2"}, {"name": "far", "node_id": "n1"}]}
    assert [e["name"] for e in webui._local_entries(raw)] == ["near"]
    monkeypatch.setenv("AGENT_NODE_ID", "n1")  # the process env still wins
    assert [e["name"] for e in webui._local_entries(raw)] == ["far"]


def test_every_bundled_manifest_can_read_the_bot_profile():
    """Slack-name sync calls users.info / bots.info, which need users:read."""
    import yaml as _yaml

    for name in ("slack-app-manifest.yaml", "slack-app-manifest-agent.yaml"):
        manifest = _yaml.safe_load((webui.BASE_DIR / name).read_text(encoding="utf-8"))
        assert "users:read" in manifest["oauth_config"]["scopes"]["bot"], name


def test_monitor_card_can_stop_and_resume_an_agent():
    html = webui.INDEX_HTML
    script = _main_script(html)
    assert 'data-action="stop" data-busy=' in script
    assert "a.stopped?" in script and "a.paused" not in script  # see status_snapshot
    assert 'data-action="resume"' in script
    assert "if(a.kind==='stop')return t('stop.confirm'" in script  # inline confirm first
    assert "else if(a.kind==='stop')await stopAgent(a.agent);" in script
    assert "'/stop'" in script and "'/resume'" in script
    assert script.count("r.persisted===false") == 4  # stop and resume both warn when not saved
    for key in ("btn.stop", "btn.resume", "st.paused", "stop.confirm", "toast.stop", "toast.resume", "toast.notsaved"):
        assert script.count(f"'{key}':") == 3, key


def test_monitor_card_shows_and_syncs_the_slack_name():
    script = _main_script(webui.INDEX_HTML)
    assert "${slackIdentity(a.slack)}" in script
    assert 'data-action="sync-slack"' in script
    assert "else if(action==='sync-slack')syncSlack(n);" in script
    assert "safeHttpUrl(sl.app_home_url" in script  # link only to a vetted URL
    for key in ("slack.lbl", "slack.sync", "slack.edit", "slack.hint", "slack.unknown", "toast.slack"):
        assert script.count(f"'{key}':") == 3, key
    routes = {(r.method, r.resource.canonical) for r in webui.make_app().router.routes() if r.resource}
    assert ("POST", "/api/live/{name}/slack-identity") in routes


def test_card_titles_show_the_slack_name_with_the_internal_name_beside(tmp_path):
    """Renames happen in Slack; the console title follows, agents.yaml's name stays."""
    script = _main_script(webui.INDEX_HTML)
    assert script.count("agentTitleHtml(a.name,") == 2  # monitor and setup cards
    assert "LIVE_SLACK=Object.fromEntries(" in script
    # Setup reads the Slack names itself; it may be opened before Monitor.
    assert "const [st]=await Promise.all([j('/api/state'),syncLiveSlack()]);" in script
    assert script.count("'nm.internal':") == 3
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    start = script.index("function agentTitleHtml(")
    body = script[start : script.index("let MODELS=", start)]
    harness = tmp_path / "title.js"
    harness.write_text(
        "const esc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;');"
        "const t=k=>k;" + body +
        "console.log(JSON.stringify(["
        "agentTitleHtml('dev',null),"
        "agentTitleHtml('dev',{display_name:'dev',app_name:'Agent (x)'}),"
        "agentTitleHtml('dev',{display_name:'developer',app_name:'Agent (x)'}),"
        "agentTitleHtml('dev',{display_name:'',app_name:'Agent <x>'})]));",
        encoding="utf-8",
    )
    out = json.loads(subprocess.run([node, str(harness)], capture_output=True, text=True, check=True).stdout)
    assert out[0] == '<span class="nm">dev</span>'
    assert out[1] == '<span class="nm">dev</span>'  # Slack still shows "dev"
    assert out[2].startswith('<span class="nm">developer</span><span class="nm-id"') and ">dev</span>" in out[2]
    assert '<span class="nm">Agent &lt;x></span>' in out[3]  # escaped


def test_stop_and_resume_proxy_to_the_admin_api(monkeypatch):
    sent, timeouts = [], []

    async def fake_admin_post(path, body, *, timeout=5):
        sent.append(path)
        timeouts.append(timeout)
        return {"ok": True, "paused": path.endswith("/stop")}, 200

    monkeypatch.setattr(webui, "_admin_post", fake_admin_post)
    monkeypatch.setattr(webui, "read_yaml", lambda: {"agents": [{"name": "dev"}]})
    for handler, path in ((webui.h_live_stop, "/agents/dev/stop"), (webui.h_live_resume, "/agents/dev/resume")):
        request = _IssuesRequest()
        request.match_info = {"name": "dev"}
        response = asyncio.run(handler(request))
        assert response.status == 200
        assert sent[-1] == path
    assert timeouts[0] > 20  # stop waits up to 20s for cancelled work
    routes = {(r.method, r.resource.canonical) for r in webui.make_app().router.routes() if r.resource}
    assert ("POST", "/api/live/{name}/stop") in routes
    assert ("POST", "/api/live/{name}/resume") in routes


def test_channel_rules_fill_the_repo_the_agents_actually_use(monkeypatch):
    def rules(raw):
        monkeypatch.setattr(webui, "read_yaml", lambda: raw)
        return json.loads(asyncio.run(webui.h_channel_rules(_IssuesRequest())).text)

    stale_default = {"github": {"repo": "acme/stale"}}
    one = rules({**stale_default, "agents": [
        {"name": "a", "github_repo": "acme/live"}, {"name": "b", "github_repo": "acme/live"}]})
    assert one["repo"] == "acme/live" and "acme/live の開発チャンネル" in one["template"]
    two = rules({**stale_default, "agents": [
        {"name": "a", "github_repo": "acme/live"}, {"name": "b", "github_repo": "acme/other"}]})
    assert two["repo"] == "" and "{{OWNER/REPO}}" in two["template"]


def test_gh_issues_timeout_kills_and_reaps_process(monkeypatch):
    class Process:
        returncode = None
        killed = False
        reaped = False

        async def communicate(self):
            raise TimeoutError

        def kill(self):
            self.killed = True

        async def wait(self):
            self.reaped = True
            self.returncode = -9
            return self.returncode

    process = Process()

    async def create(*_args, **_kwargs):
        return process

    monkeypatch.setattr(webui.asyncio, "create_subprocess_exec", create)

    issues, error = asyncio.run(webui._gh_issues("acme/repo"))

    assert issues == []
    assert error == "gh issue list timeout"
    assert process.killed is True
    assert process.reaped is True


def test_run_cancellation_kills_and_reaps_process(monkeypatch):
    async def scenario():
        started = asyncio.Event()
        never = asyncio.Event()

        class Process:
            returncode = None
            killed = False
            reaped = False

            async def communicate(self):
                started.set()
                await never.wait()

            def kill(self):
                self.killed = True

            async def wait(self):
                self.reaped = True
                self.returncode = -9
                return self.returncode

        process = Process()

        async def create(*_args, **_kwargs):
            return process

        monkeypatch.setattr(webui.asyncio, "create_subprocess_exec", create)
        task = asyncio.create_task(webui._run(["gh", "status"]))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return process

    process = asyncio.run(scenario())
    assert process.killed is True
    assert process.reaped is True


def test_run_cleanup_falls_back_when_create_task_fails(monkeypatch):
    class Process:
        returncode = None
        killed = False
        reaped = False

        async def communicate(self):
            raise TimeoutError

        def kill(self):
            self.killed = True

        async def wait(self):
            self.reaped = True
            self.returncode = -9
            return self.returncode

    process = Process()

    async def create(*_args, **_kwargs):
        return process

    def reject_task(_coro):
        raise RuntimeError("event loop is closing")

    async def scenario():
        monkeypatch.setattr(
            webui.asyncio, "create_subprocess_exec", create
        )
        monkeypatch.setattr(webui.asyncio, "create_task", reject_task)
        return await webui._run(["gh", "status"])

    result = asyncio.run(scenario())
    assert result == (-1, "", "timeout")
    assert process.killed is True
    assert process.reaped is True


def test_token_env_names_match_runtime_normalization_and_defaults():
    assert webui.token_env_names({"name": "a-b"}, {}) == (
        "A_B_SLACK_BOT_TOKEN",
        "A_B_SLACK_APP_TOKEN",
    )
    assert webui.token_env_names(
        {"name": "a-b"},
        {
            "bot_token_env": "TEAM_BOT_TOKEN",
            "app_token_env": "TEAM_APP_TOKEN",
        },
    ) == ("TEAM_BOT_TOKEN", "TEAM_APP_TOKEN")
    assert webui.token_env_names(
        {
            "name": "a-b",
            "bot_token_env": "AGENT_BOT_TOKEN",
            "app_token_env": "AGENT_APP_TOKEN",
        },
        {
            "bot_token_env": "TEAM_BOT_TOKEN",
            "app_token_env": "TEAM_APP_TOKEN",
        },
    ) == ("AGENT_BOT_TOKEN", "AGENT_APP_TOKEN")


def test_state_and_token_save_honor_default_token_envs(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    target.write_text(
        """
defaults:
  bot_token_env: TEAM_BOT_TOKEN
  app_token_env: TEAM_APP_TOKEN
agents:
  - name: a_b
    persona: x
""",
        encoding="utf-8",
    )
    env_file.write_text(
        "TEAM_BOT_TOKEN=xoxb-old\nTEAM_APP_TOKEN=xapp-old\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)

    async def valid(_bot, _app):
        return {
            "bot_ok": True,
            "app_ok": True,
            "bot_detail": "ok",
            "app_detail": "ok",
        }

    monkeypatch.setattr(webui, "validate_tokens", valid)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            state = await (await client.get("/api/state")).json()
            saved = await client.post(
                "/api/tokens",
                json={
                    "name": "a_b",
                    "bot_token": "xoxb-new",
                    "app_token": "xapp-new",
                },
            )
            return state, saved.status, await saved.json()

    state, status, saved = asyncio.run(scenario())
    assert state["agents"][0]["bot_env"] == "TEAM_BOT_TOKEN"
    assert state["agents"][0]["app_env"] == "TEAM_APP_TOKEN"
    assert state["agents"][0]["bot_set"] is True
    assert state["agents"][0]["app_set"] is True
    assert status == 200 and saved["ok"] is True
    contents = env_file.read_text(encoding="utf-8")
    assert "TEAM_BOT_TOKEN=xoxb-new" in contents
    assert "TEAM_APP_TOKEN=xapp-new" in contents
    assert "A_B_SLACK_BOT_TOKEN" not in contents


def _main_script(html: str) -> str:
    """Extract the main <script> JS body from INDEX_HTML."""
    i = html.index("const $=")
    start = html.rindex("<script>", 0, i) + len("<script>")
    end = html.index("</script>", i)
    return html[start:end]


def test_single_script_close():
    """Page has exactly one </script>; embedding </script> in a JS string would truncate parsing."""
    assert webui.INDEX_HTML.count("</script>") == 1


def test_escape_proof_constructs_present():
    """Newline-related constructs use the safe backslash-free form and did not regress to the fragile form."""
    script = _main_script(webui.INDEX_HTML)
    # Safe newline split (was .split('\\n'), broken by double escaping)
    assert "String.fromCharCode(10)" in script
    # Must not reintroduce single-quoted string containing a real newline
    assert ".split('\n')" not in script  # here \n is a real newline


def test_three_languages_present():
    """Sample strings for all three language dicts are present so switching has content."""
    script = _main_script(webui.INDEX_HTML)
    for sample in ("智能体运行状况", "エージェント運用状況", "Agent Operations"):
        assert sample in script


def test_guide_is_a_five_step_first_visit_runbook():
    """The static guide teaches the ordered path before protected control calls."""
    html = webui.INDEX_HTML
    script = _main_script(html)

    assert 'id="tab-guide"' in html
    assert 'id="panel-guide" class="panel on"' in html
    assert 'id="panel-mon" class="panel"' in html
    assert "TABS=['guide','mon','cfg','auth']" in script
    assert "GUIDE_STEPS=['roles','slack','local','prompts','first-task']" in script
    for step in ("roles", "slack", "local", "prompts", "first-task"):
        assert f'data-guide-step="{step}"' in html
        assert f'data-guide-check="{step}"' in html

    assert 'role="progressbar"' in html
    assert "showTab(seen?'mon':'guide')" in script
    guide_branch = script.index("if(tab==='guide'){renderGuide();return;}")
    control_prompt = script.index("ensureControlToken();", guide_branch)
    assert guide_branch < control_prompt
    assert "(async()=>{applyI18n();" in script


def test_guide_i18n_and_prompt_templates_cover_all_languages():
    """Every guide label and copyable prompt is localised in zh/ja/en."""
    import re

    html = webui.INDEX_HTML
    script = _main_script(html)
    keys = {
        key
        for key in re.findall(r'data-i18n="([^"]+)"', html)
        if key == "nav.guide" or key.startswith("guide.")
    }
    assert len(keys) >= 60
    for key in keys:
        assert script.count(f"'{key}':") >= 3, f"missing guide i18n key: {key}"

    assert "const GUIDE_PROMPTS={" in script
    for lang in ("zh:{", "ja:{", "en:{"):
        assert lang in script
    for prompt in ("channel", "dev", "reviewer", "planner", "task", "handoff"):
        assert script.count(f"{prompt}:") >= 3
        assert f'data-guide-prompt="{prompt}"' in html
    assert script.count('HANDOFF {"target_agent_id"') == 3


def test_guide_reviewer_template_writes_the_review_back_to_the_pr():
    """Findings land on the PR as inline threads plus a verdict comment, in every language."""
    script = _main_script(webui.INDEX_HTML)
    start = script.index("const GUIDE_PROMPTS={")
    prompts = script[start : script.index("};", start)]
    reviewers = prompts.split("reviewer:[")[1:]
    assert len(reviewers) == 3
    for block in reviewers:
        block = block.split("].join(GUIDE_NL)")[0]
        assert "gh api repos/{owner}/{repo}/pulls/<N>/reviews" in block
        assert "COMMENT" in block and "thread" in block
        assert "Slack" in block and "<sha>" in block


def test_guide_progress_and_copy_are_local_only_and_text_safe():
    """Checklist state stays in localStorage and prompt examples use textContent."""
    script = _main_script(webui.INDEX_HTML)

    assert "slackagent.guide.progress.v1" in script
    assert "localStorage.setItem(GUIDE_PROGRESS_KEY" in script
    assert "localStorage.setItem(GUIDE_SEEN_KEY" in script
    assert "navigator.clipboard.writeText(value)" in script
    assert "document.createElement('textarea')" in script
    assert "document.execCommand('copy')" in script
    assert "finally{area.remove();}" in script
    assert script.count("'guide.copyselect':") >= 3
    assert "function selectGuidePrompt(name)" in script
    assert "document.createRange()" in script
    assert "range.selectNodeContents(block)" in script
    assert "selection.removeAllRanges()" in script
    assert "selection.addRange(range)" in script
    assert "el.textContent=prompts[el.dataset.guidePrompt]||''" in script
    assert "innerHTML=prompts[" not in script
    prompts = script[
        script.index("const GUIDE_PROMPTS={") : script.index("let LANG=")
    ]
    assert "OPENAI_API_KEY=" not in prompts
    assert "xoxb-" not in prompts
    assert "ghp_" not in prompts


def test_monitor_renders_transcript_health_without_message_content():
    script = _main_script(webui.INDEX_HTML)
    for key in (
        "transcript.threads",
        "transcript.messages",
        "transcript.persisted",
        "transcript.memory",
        "transcript.database",
        "transcript.warm",
        "transcript.partial",
        "transcript.evictions",
        "transcript.calls",
        "transcript.failures",
    ):
        assert script.count(f"'{key}'") >= 3
    for field in (
        "warm_threads",
        "partial_threads",
        "persisted_messages",
        "memory_bytes",
        "persisted_bytes",
        "evicted_threads",
        "backfill_calls",
        "backfill_failures",
    ):
        assert field in script
    assert "transcript.messages.map" not in script
    assert "fmtBytes" in script


def test_monitor_renders_owner_quota_fields_and_three_language_labels():
    script = _main_script(webui.INDEX_HTML)
    for key in (
        "quota.title",
        "quota.used",
        "quota.limit",
        "quota.remaining",
        "quota.reserved",
        "quota.denied",
        "quota.errors",
        "quota.agent",
        "quota.runtime",
        "quota.turns",
        "quota.estimated",
    ):
        assert script.count(f"'{key}'") >= 3, f"missing i18n key {key}"
    renderer = script[
        script.index("function renderOwnerQuotas"):
        script.index("const REPLY_LANGS")
    ]
    for field in (
        "total_tokens",
        "daily_total_token_limit",
        "remaining_total_tokens",
        "active_reserved_tokens",
        "denied",
        "errors",
        "breakdown",
        "agent",
        "runtime",
        "estimated_turns",
    ):
        assert field in renderer
    assert "prompt" not in renderer
    assert ".text" not in renderer


def test_live_state_defense_in_depth_scopes_owner_usage_but_admin_sees_all(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    owner_token = "owner-" + ("x" * 40)
    admin_token = "admin-" + ("x" * 40)
    target.write_text(
        """
access:
  admins: [U00ADMIN]
agents:
  - name: alice
    owner: U01ALICE
    persona: alice
  - name: bob
    owner: U02BOB
    persona: bob
""".strip()
        + "\n",
        encoding="utf-8",
    )
    env_file.write_text(
        "\n".join(
            (
                f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={owner_token}",
                "SLACK_AGENT_CONTROL_TOKEN_U02BOB=bob-" + ("x" * 40),
                f"SLACK_AGENT_CONTROL_TOKEN_U00ADMIN={admin_token}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)
    seen_authorization = []
    upstream_payload = {
        "online": True,
        "owner_usage": {
            "U01ALICE": {
                "total_tokens": 10,
                "breakdown": [{"agent": "alice", "runtime": "codex"}],
            },
            "U02BOB": {
                "total_tokens": 20,
                "breakdown": [{"agent": "bob", "runtime": "claude"}],
            },
        },
        "agents": [
            {"name": "alice", "owner": "U01ALICE"},
            {"name": "bob", "owner": "U02BOB"},
        ],
        "worktrees": [
            {
                "identity_digest": "a" * 64,
                "owner": "U01ALICE",
                "status": "ready",
            },
            {
                "identity_digest": "b" * 64,
                "owner": "U02BOB",
                "status": "ready",
            },
        ],
    }

    async def upstream_state(request):
        seen_authorization.append(request.headers.get("Authorization", ""))
        return webui.web.json_response(upstream_payload)

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_get("/state", upstream_state)
        async with TestServer(upstream) as server:
            monkeypatch.setattr(
                webui, "ADMIN_BASE", str(server.make_url(""))
            )
            async with TestClient(TestServer(webui.make_app())) as client:
                owner_response = await client.get(
                    "/api/live/state",
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                admin_response = await client.get(
                    "/api/live/state",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                return (
                    owner_response.status,
                    await owner_response.json(),
                    admin_response.status,
                    await admin_response.json(),
                )

    owner_status, owner_state, admin_status, admin_state = asyncio.run(
        scenario()
    )
    assert owner_status == admin_status == 200
    assert set(owner_state["owner_usage"]) == {"U01ALICE"}
    assert [item["name"] for item in owner_state["agents"]] == ["alice"]
    assert [
        item["identity_digest"] for item in owner_state["worktrees"]
    ] == ["a" * 64]
    assert set(admin_state["owner_usage"]) == {"U01ALICE", "U02BOB"}
    assert {item["name"] for item in admin_state["agents"]} == {
        "alice",
        "bob",
    }
    assert {
        item["identity_digest"] for item in admin_state["worktrees"]
    } == {"a" * 64, "b" * 64}
    assert seen_authorization == [
        f"Bearer {owner_token}",
        f"Bearer {admin_token}",
    ]


def test_live_worktree_remove_validates_digest_and_forwards_bearer(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    owner_token = "owner-" + ("x" * 40)
    digest = "a" * 64
    target.write_text(
        """
agents:
  - name: alice
    owner: U01ALICE
    persona: alice
""".strip()
        + "\n",
        encoding="utf-8",
    )
    env_file.write_text(
        f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={owner_token}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)
    seen = []

    async def upstream_remove(request):
        seen.append(
            (
                request.match_info["identity_digest"],
                request.headers.get("Authorization", ""),
            )
        )
        return webui.web.json_response(
            {
                "ok": True,
                "identity_digest": digest,
                "status": "removed",
            }
        )

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_post(
            "/worktrees/{identity_digest}/remove", upstream_remove
        )
        async with TestServer(upstream) as server:
            monkeypatch.setattr(
                webui, "ADMIN_BASE", str(server.make_url(""))
            )
            async with TestClient(TestServer(webui.make_app())) as client:
                invalid = await client.post(
                    "/api/live/worktrees/not-a-digest/remove",
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                valid = await client.post(
                    f"/api/live/worktrees/{digest}/remove",
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                return (
                    invalid.status,
                    await invalid.text(),
                    valid.status,
                    await valid.json(),
                )

    invalid_status, invalid_body, valid_status, valid_body = asyncio.run(
        scenario()
    )
    assert invalid_status == 400
    assert "invalid" in invalid_body
    assert valid_status == 200
    assert valid_body["status"] == "removed"
    assert seen == [(digest, f"Bearer {owner_token}")]


def test_worktree_monitor_has_three_language_labels_and_safe_remove_action():
    script = webui.INDEX_HTML
    for key in (
        "worktree.title",
        "worktree.empty",
        "worktree.active",
        "worktree.remove",
        "worktree.confirm",
        "worktree.removed",
    ):
        assert script.count(f"'{key}'") >= 3, f"missing i18n key {key}"
    assert 'id="worktrees"' in script
    assert "function renderWorktrees" in script
    assert "function removeWorktree" in script
    assert "/api/live/worktrees/" in script
    assert "identity_digest" in script


def test_lang_buttons_match_dict_keys():
    """Top-bar language buttons have data-lang exactly zh/ja/en."""
    html = webui.INDEX_HTML
    for lang in ("zh", "ja", "en"):
        assert f'data-lang="{lang}"' in html


def test_script_compiles_as_js():
    """Compile the main script with node (no execute) to ensure no syntax errors. Skip if no node."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; skip JS syntax check")
    script = _main_script(webui.INDEX_HTML)
    # new Function(src) only compiles the function body; SyntaxError -> non-zero exit
    result = subprocess.run(
        [node, "-e", "new Function(require('fs').readFileSync(0,'utf8'))"],
        input=script,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"main script has JS syntax error:\n{result.stderr}"


def test_dynamic_agent_markup_has_no_inline_code_or_name_based_ids():
    """Stored YAML names stay data, never JavaScript source or selector syntax."""
    import re

    script = _main_script(webui.INDEX_HTML)
    dynamic_code_or_id = re.compile(
        r'(?:onclick|onchange|oninput|id)="[^"]*\$\{a\.name\}'
    )
    assert dynamic_code_or_id.search(script) is None
    assert 'data-agent="${esc(a.name)}"' in script
    assert "addEventListener('click'" in script
    assert "addEventListener('change'" in script
    assert "addEventListener('input'" in script
    assert "PENDING=Object.create(null)" in script
    assert ".innerHTML=t('confirm.q'" not in script


def test_dynamic_links_allow_only_http_and_https():
    script = _main_script(webui.INDEX_HTML)
    assert "function safeHttpUrl" in script
    assert "u.protocol==='http:'||u.protocol==='https:'" in script
    assert 'href="${esc(it.url)}"' not in script
    assert "window.open(r.url" not in script
    assert 'rel="noopener noreferrer"' in script


# ---------------------------------------------------------------------------
# storage layer: atomic writes / hot-swap write-back
# ---------------------------------------------------------------------------

import asyncio
import os

import yaml


def _no_tmp_litter(tmp_path):
    return [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_write_yaml_atomic_and_backup(tmp_path, monkeypatch):
    """write_yaml: valid yaml out, one .bak generation, no temp-file litter."""
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)

    webui.write_yaml({"agents": [{"name": "a"}]})
    assert yaml.safe_load(target.read_text(encoding="utf-8")) == {
        "agents": [{"name": "a"}]
    }
    assert not (tmp_path / "agents.yaml.bak").exists()  # nothing to back up yet

    webui.write_yaml({"agents": [{"name": "b"}]})
    bak = yaml.safe_load(
        (tmp_path / "agents.yaml.bak").read_text(encoding="utf-8")
    )
    assert bak == {"agents": [{"name": "a"}]}
    assert _no_tmp_litter(tmp_path)


def test_upsert_env_keeps_comments_and_0600(tmp_path, monkeypatch):
    """upsert_env: comments survive, atomic write, secrets stay 0600."""
    env = tmp_path / ".env"
    monkeypatch.setattr(webui, "ENV_FILE", env)
    env.write_text("# comment\nFOO=1\n", encoding="utf-8")

    webui.upsert_env({"FOO": "2", "BAR": "x"})

    text = env.read_text(encoding="utf-8")
    assert "# comment" in text
    assert "FOO=2" in text
    assert "BAR=x" in text
    assert (os.stat(env).st_mode & 0o777) == 0o600
    assert (tmp_path / ".env.bak").read_text(encoding="utf-8") == "# comment\nFOO=1\n"
    assert _no_tmp_litter(tmp_path)


def test_persist_agent_fields_roundtrip(tmp_path, monkeypatch):
    """Hot-swap write-back: model/effort empty stays explicit engine default."""
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    target.write_text("agents:\n- name: a\n  effort: high\n", encoding="utf-8")

    ok = asyncio.run(
        webui._persist_agent_fields(
            "a", {"claude_model": "claude-opus-4-8", "effort": ""}
        )
    )
    assert ok is True
    entry = yaml.safe_load(target.read_text(encoding="utf-8"))["agents"][0]
    assert entry["claude_model"] == "claude-opus-4-8"
    # empty effort is persisted so restart does not re-merge defaults.effort
    assert entry["effort"] == ""

    assert (
        asyncio.run(webui._persist_agent_fields("ghost", {"runtime": "codex"}))
        is False
    )


# ---------------------------------------------------------------------------
# Auth panel: Claude / Codex / GitHub (helpers + handlers)
# ---------------------------------------------------------------------------


def test_auth_panel_and_routes_present():
    """Auth tab, panel markup, and API routes cover Claude + Codex + GitHub."""
    html = webui.INDEX_HTML
    assert 'id="tab-auth"' in html
    assert 'id="panel-auth"' in html
    assert "claudeStart()" in html
    assert "codexStart()" in html
    assert "ghStart()" in html
    assert "showVerified" in html
    assert "TABS=['guide','mon','cfg','auth']" in html

    app = webui.make_app()
    paths = {r.resource.canonical for r in app.router.routes()}
    for path in (
        "/api/auth/state",
        "/api/auth/claude/start",
        "/api/auth/claude/code",
        "/api/auth/claude/cancel",
        "/api/auth/codex/start",
        "/api/auth/codex/wait",
        "/api/auth/codex/cancel",
        "/api/auth/gh/start",
        "/api/auth/gh/wait",
        "/api/auth/gh/cancel",
        "/api/auth/gh-token",
        "/api/auth/gh-token/import",
    ):
        assert path in paths


def test_auth_i18n_keys_in_all_languages():
    """Auth strings exist in zh/ja/en so the new tab is fully localised."""
    script = _main_script(webui.INDEX_HTML)
    required = (
        "nav.auth",
        "auth.title",
        "auth.claude",
        "auth.codex",
        "auth.gh",
        "auth.signin",
        "auth.verified",
        "auth.devicecode",
        "auth.ghimport",
        "auth.ok",
        "auth.ghsaved",
    )
    for key in required:
        assert script.count(f"'{key}':") >= 3, f"missing i18n key: {key}"


def test_strip_ansi_and_find_auth_url():
    """OAuth / device URLs recovered from plain text and OSC-8 CLI output."""
    plain = "visit: https://claude.ai/oauth/authorize?code_challenge=abc&state=1"
    assert "/oauth/authorize" in webui._find_auth_url(plain)

    osc = (
        "\x1b]8;;https://claude.ai/oauth/authorize?x=1\x07"
        "https://claude.ai/oauth/authorize?x=1"
        "\x1b]8;;\x07"
    )
    cleaned = webui._strip_ansi(osc)
    assert webui._find_auth_url(cleaned).startswith("https://")
    assert webui._find_auth_url("no link here") == ""
    assert webui._find_auth_url("see https://example.com/docs") == ""

    device = "Open https://auth.openai.com/codex/device and enter PU5V-DQ68E"
    assert "codex/device" in webui._find_url(device, "auth.openai.com/codex/device")
    assert webui._find_device_code(device) == "PU5V-DQ68E"


def test_normalize_oauth_code_from_url():
    """Bare codes and pasted redirect URLs both yield a usable code."""
    assert webui._normalize_oauth_code("  abcdefghij  ") == "abcdefghij"
    url = "https://console.anthropic.com/oauth/code/callback?code=skcode123456&state=xyz"
    assert webui._normalize_oauth_code(url) == "skcode123456"
    assert webui._normalize_oauth_code("code=onlycode99&state=1") == "onlycode99"


def test_secret_re_rejects_injection():
    """Pasted codes/tokens must be single-line printable ASCII (no stdin injection)."""
    assert webui._SECRET_RE.match("abcdefgh")
    assert webui._SECRET_RE.match("ghp_" + "x" * 36)
    assert not webui._SECRET_RE.match("short")
    assert not webui._SECRET_RE.match("has space")
    assert not webui._SECRET_RE.match("line1\nline2")
    assert not webui._SECRET_RE.match("tab\there")


def test_cli_cmd_docker_vs_host():
    """docker mode uses compose exec; host mode is a bare binary argv."""
    d = webui._cli_cmd("docker", "claude", ["auth", "status"], tty=False)
    assert d[:4] == ["docker", "compose", "exec", "-T"]
    assert d[-3:] == ["claude", "auth", "status"]
    d_tty = webui._cli_cmd("docker", "codex", ["login", "--device-auth"], tty=True)
    assert "-it" in d_tty
    assert d_tty[-1] == "--device-auth"
    h = webui._cli_cmd("host", "claude", ["auth", "status"], tty=False)
    assert h == ["claude", "auth", "status"]


def test_gh_token_handler_writes_env(tmp_path, monkeypatch):
    """POST /api/auth/gh-token writes GH_TOKEN to .env and never echoes it back."""
    env = tmp_path / ".env"
    monkeypatch.setattr(webui, "ENV_FILE", env)
    env.write_text("FOO=1\n", encoding="utf-8")

    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        app = webui.make_app()
        async with TestClient(TestServer(app)) as client:
            bad = await client.post(
                "/api/auth/gh-token",
                json={"token": "nope"},  # too short / invalid
                headers={"Host": "127.0.0.1"},
            )
            assert bad.status == 400

            ok = await client.post(
                "/api/auth/gh-token",
                json={"token": "ghp_abcdefghijklmnopqrstuvwxyz0123456789"},
                headers={"Host": "127.0.0.1"},
            )
            body = await ok.json()
            assert ok.status == 200
            assert body == {"ok": True}
            assert "ghp_" not in await ok.text()

    asyncio.run(_run())
    text = env.read_text(encoding="utf-8")
    assert "GH_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789" in text
    assert "FOO=1" in text
    assert (os.stat(env).st_mode & 0o777) == 0o600


def test_gh_token_import_from_host(tmp_path, monkeypatch):
    """Import path shells out to `gh auth token` and writes the result."""
    env = tmp_path / ".env"
    monkeypatch.setattr(webui, "ENV_FILE", env)

    async def fake_run(argv, timeout=15.0):
        if argv[:2] == ["gh", "auth"] and argv[2:3] == ["token"]:
            return 0, "gho_importedtokenvalue0000000000000001\n", ""
        return -1, "", "unexpected"

    monkeypatch.setattr(webui, "_run", fake_run)
    monkeypatch.setattr(
        webui.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None
    )

    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        app = webui.make_app()
        async with TestClient(TestServer(app)) as client:
            r = await client.post(
                "/api/auth/gh-token/import",
                headers={"Host": "127.0.0.1"},
            )
            assert r.status == 200
            assert (await r.json()) == {"ok": True}

    asyncio.run(_run())
    assert "GH_TOKEN=gho_importedtokenvalue0000000000000001" in env.read_text(
        encoding="utf-8"
    )


def test_auth_state_never_leaks_secrets(monkeypatch):
    """/api/auth/state reports booleans/modes only — no token values."""

    async def fake_mode(binary="claude"):
        return "host"

    async def fake_claude_status(mode):
        return {
            "available": True,
            "logged_in": True,
            "auth_method": "claudeai",
            "error": "",
        }

    async def fake_codex_status(mode):
        return {
            "available": True,
            "logged_in": True,
            "auth_method": "Logged in using ChatGPT",
            "error": "",
        }

    async def fake_gh_host():
        return {
            "available": True,
            "logged_in": True,
            "user": "alice",
            "error": "",
        }

    monkeypatch.setattr(webui, "_cli_mode", fake_mode)
    monkeypatch.setattr(webui, "_claude_status", fake_claude_status)
    monkeypatch.setattr(webui, "_codex_status", fake_codex_status)
    monkeypatch.setattr(webui, "_gh_host_status", fake_gh_host)
    monkeypatch.setattr(webui, "_gh_token_set", lambda: True)
    monkeypatch.setattr(
        webui.shutil, "which", lambda name: "/bin/gh" if name == "gh" else None
    )

    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        await webui._drop_all_sessions()
        app = webui.make_app()
        async with TestClient(TestServer(app)) as client:
            r = await client.get("/api/auth/state", headers={"Host": "127.0.0.1"})
            data = await r.json()
            assert r.status == 200
            assert data["claude"]["logged_in"] is True
            assert data["claude"]["mode"] == "host"
            assert data["codex"]["logged_in"] is True
            assert data["gh"]["token_set"] is True
            assert data["gh"]["host_user"] == "alice"
            raw = await r.text()
            assert "sk-" not in raw
            assert "ghp_" not in raw
            assert "gho_" not in raw

    asyncio.run(_run())


def test_claude_login_start_without_cli(monkeypatch):
    """Start fails cleanly when neither container nor host has claude."""

    async def fake_mode(binary="claude"):
        return "none"

    monkeypatch.setattr(webui, "_cli_mode", fake_mode)

    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        app = webui.make_app()
        async with TestClient(TestServer(app)) as client:
            r = await client.post(
                "/api/auth/claude/start",
                headers={"Host": "127.0.0.1"},
            )
            body = await r.json()
            assert r.status == 400
            assert body["ok"] is False
            assert "claude" in body["error"].lower()

            r2 = await client.post(
                "/api/auth/codex/start",
                headers={"Host": "127.0.0.1"},
            )
            assert r2.status == 400
            assert (await r2.json())["ok"] is False

    asyncio.run(_run())


def test_claude_login_code_requires_active_session():
    """Code redeem returns 409 when no login process is held open."""

    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        await webui._drop_all_sessions()
        app = webui.make_app()
        async with TestClient(TestServer(app)) as client:
            r = await client.post(
                "/api/auth/claude/code",
                json={"code": "validcode123"},
                headers={"Host": "127.0.0.1"},
            )
            assert r.status == 409
            body = await r.json()
            assert body["ok"] is False

            bad = await client.post(
                "/api/auth/claude/code",
                json={"code": "bad"},
                headers={"Host": "127.0.0.1"},
            )
            assert bad.status == 400

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# card (L1) via webui state / save / i18n
# ---------------------------------------------------------------------------


def test_i18n_card_keys_in_all_languages():
    """cfg.card / cardhint / cardlong present in zh, ja, en."""
    script = _main_script(webui.INDEX_HTML)
    for key in ("cfg.card", "cfg.cardhint", "cfg.cardlong"):
        # each language block should include the key three times total (zh/ja/en)
        assert script.count(f"'{key}'") >= 3, f"missing i18n key {key}"


def test_h_state_returns_card(tmp_path, monkeypatch):
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    target.write_text(
        "agents:\n- name: a\n  persona: p\n  card: my card\n",
        encoding="utf-8",
    )

    async def _run():
        app = webui.make_app()
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/state")
            data = await resp.json()
            assert resp.status == 200
            assert data["agents"][0]["card"] == "my card"
            assert data["agents"][0]["persona"] == "p"

    asyncio.run(_run())


def test_update_persona_saves_card(tmp_path, monkeypatch):
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    target.write_text(
        "agents:\n- name: a\n  persona: old\n",
        encoding="utf-8",
    )

    async def _fake_reload():
        return {"ok": False, "error": "offline"}

    monkeypatch.setattr(webui, "_admin_reload", _fake_reload)

    async def _run():
        app = webui.make_app()
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/agents/a/persona",
                json={"persona": "new persona", "card": "new card\nline2"},
            )
            data = await resp.json()
            assert data["ok"] is True
        entry = yaml.safe_load(target.read_text(encoding="utf-8"))["agents"][0]
        assert "new persona" in entry["persona"]
        assert entry["card"] == "new card\nline2"

    asyncio.run(_run())


def test_save_agent_with_card(tmp_path, monkeypatch):
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    target.write_text("agents: []\n", encoding="utf-8")

    async def _fake_reload():
        return {"ok": False}

    monkeypatch.setattr(webui, "_admin_reload", _fake_reload)

    async def _run():
        app = webui.make_app()
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/agents",
                json={
                    "name": "qa",
                    "optional": True,
                    "runtime": "claude",
                    "persona": "qa persona",
                    "card": "call for tests",
                    "workspace": "/ws/qa",
                },
            )
            data = await resp.json()
            assert data["ok"] is True
        agents = yaml.safe_load(target.read_text(encoding="utf-8"))["agents"]
        assert agents[0]["name"] == "qa"
        assert agents[0]["card"] == "call for tests"

    asyncio.run(_run())


def test_openai_runtime_is_available_in_webui(tmp_path, monkeypatch):
    """The console can create an OpenAI agent and advertises its API controls."""
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    target.write_text("agents: []\n", encoding="utf-8")

    async def _fake_reload():
        return {"ok": False}

    monkeypatch.setattr(webui, "_admin_reload", _fake_reload)

    async def _run():
        app = webui.make_app()
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/api/agents",
                json={
                    "name": "planner",
                    "optional": True,
                    "runtime": "openai",
                    "persona": "planning and review",
                    "workspace": "/ws/planner",
                },
            )
            assert (await response.json())["ok"] is True
        entry = yaml.safe_load(
            target.read_text(encoding="utf-8")
        )["agents"][0]
        assert entry["runtime"] == "openai"

    asyncio.run(_run())
    assert ">openai api</button>" in webui.INDEX_HTML
    assert "openai_api_key_set" in webui.INDEX_HTML


def test_models_endpoint_includes_openai_catalog(monkeypatch, tmp_path):
    """Model and effort pickers expose OpenAI / CLI Proxy catalog values."""
    import json

    async def _fake_claude_models():
        return [""], "test", ""

    async def _fake_proxy_models(base_url, api_key=""):
        assert base_url == "http://127.0.0.1:8317/v1"
        return ["grok-4.5", "gemini-3.1-pro-from-proxy"], "proxy test"

    target = tmp_path / "agents.yaml"
    target.write_text(
        "defaults:\n  openai_base_url: http://127.0.0.1:8317/v1\nagents: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(webui, "_fetch_claude_models", _fake_claude_models)
    monkeypatch.setattr(webui, "_codex_models", lambda: ([""], "test", ""))
    monkeypatch.setattr(webui, "_codex_default_effort", lambda: "")
    monkeypatch.setattr(
        webui, "_fetch_openai_compatible_models", _fake_proxy_models
    )
    webui._models_cache.clear()

    response = asyncio.run(webui.h_models(None))
    payload = json.loads(response.text)

    assert "" in payload["openai"]
    assert "gpt-5.6-sol" in payload["openai"]
    assert "grok-4.5" in payload["openai"]
    assert "gemini-3.1-pro-from-proxy" in payload["openai"]
    assert payload["current"]["openai"] == "gpt-5.6-sol"
    assert payload["openai_base_url"] == "http://127.0.0.1:8317/v1"
    assert payload["efforts"]["openai"] == [
        "",
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]


def test_state_exposes_openai_base_url(tmp_path, monkeypatch):
    """Config state advertises per-agent CLI Proxy base_url."""
    target = tmp_path / "agents.yaml"
    target.write_text(
        """
defaults:
  openai_base_url: http://127.0.0.1:8317/v1
agents:
  - name: planner
    runtime: openai
    openai_model: grok-4.5
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")

    async def _run():
        app = webui.make_app()
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as client:
            response = await client.get("/api/state")
            data = await response.json()
            assert data["openai_base_url"] == "http://127.0.0.1:8317/v1"
            assert data["agents"][0]["openai_base_url"] == (
                "http://127.0.0.1:8317/v1"
            )
            assert data["agents"][0]["runtime"] == "openai"

    asyncio.run(_run())


def test_live_openai_model_persists_to_openai_field(
    tmp_path, monkeypatch
):
    """A live model switch must not overwrite Claude/Codex model fields."""
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    target.write_text(
        "agents:\n- name: planner\n  runtime: openai\n",
        encoding="utf-8",
    )

    async def _fake_admin_post(path, body):
        assert path == "/agents/planner/model"
        assert body == {"model": "gpt-5.6-sol"}
        return (
            {
                "ok": True,
                "runtime": "openai",
                "model": "gpt-5.6-sol",
            },
            200,
        )

    monkeypatch.setattr(webui, "_admin_post", _fake_admin_post)

    async def _run():
        app = webui.make_app()
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/api/live/planner/model",
                json={"model": "gpt-5.6-sol"},
            )
            payload = await response.json()
            assert payload["ok"] is True
            assert payload["persisted"] is True

    asyncio.run(_run())
    entry = yaml.safe_load(
        target.read_text(encoding="utf-8")
    )["agents"][0]
    assert entry["openai_model"] == "gpt-5.6-sol"
    assert "claude_model" not in entry
    assert "codex_model" not in entry


def test_webui_owner_auth_filters_state_and_blocks_cross_owner_write(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    alice_token = "alice-" + ("a" * 40)
    bob_token = "bob-" + ("b" * 40)
    admin_token = "admin-" + ("z" * 40)
    target.write_text(
        """
access:
  admins: [U01ADMIN]
agents:
  - name: alice
    owner: U01ALICE
    persona: alice-private
    workspace: /alice/private
  - name: bob
    owner: U02BOB
    persona: bob-private
    workspace: /bob/private
""".strip()
        + "\n",
        encoding="utf-8",
    )
    env_file.write_text(
        "\n".join(
            (
                f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={alice_token}",
                f"SLACK_AGENT_CONTROL_TOKEN_U02BOB={bob_token}",
                f"SLACK_AGENT_CONTROL_TOKEN_U01ADMIN={admin_token}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            health = await client.get("/healthz")
            missing = await client.get("/api/state")
            spoofed = await client.get(
                "/api/state",
                headers={"X-Slack-User-ID": "U01ADMIN"},
            )
            owner_response = await client.get(
                "/api/state",
                headers={"Authorization": f"Bearer {alice_token}"},
            )
            owner_state = await owner_response.json()
            before = target.read_text(encoding="utf-8")
            forbidden = await client.post(
                "/api/agents/bob/persona",
                data="{not-json",
                headers={
                    "Authorization": f"Bearer {alice_token}",
                    "Content-Type": "application/json",
                },
            )
            after = target.read_text(encoding="utf-8")
            admin_response = await client.get(
                "/api/state",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            admin_state = await admin_response.json()
            return (
                health,
                missing,
                spoofed,
                owner_response,
                owner_state,
                forbidden,
                before,
                after,
                admin_response,
                admin_state,
            )

    (
        health,
        missing,
        spoofed,
        owner_response,
        owner_state,
        forbidden,
        before,
        after,
        admin_response,
        admin_state,
    ) = asyncio.run(scenario())
    assert health.status == 200
    assert missing.status == 401
    assert spoofed.status == 401
    assert owner_response.status == 200
    assert [item["name"] for item in owner_state["agents"]] == ["alice"]
    assert owner_state["agents"][0]["owner"] == "U01ALICE"
    assert "bob-private" not in repr(owner_state)
    assert "/bob/private" not in repr(owner_state)
    assert forbidden.status == 403
    assert after == before
    assert admin_response.status == 200
    assert {item["name"] for item in admin_state["agents"]} == {
        "alice",
        "bob",
    }


def test_machine_level_endpoints_need_control_of_the_whole_node(tmp_path, monkeypatch):
    """With two local owners, neither alone may browse the disk or use the node's gh."""
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    tokens = {"U01ALICE": "alice-" + "a" * 40, "U02BOB": "bob-" + "b" * 40, "U01ADMIN": "admin-" + "z" * 40}
    target.write_text(
        "access:\n  admins: [U01ADMIN]\nagents:\n"
        "  - name: alice\n    owner: U01ALICE\n    persona: a\n"
        "  - name: bob\n    owner: U02BOB\n    persona: b\n",
        encoding="utf-8",
    )
    env_file.write_text(
        "".join(f"SLACK_AGENT_CONTROL_TOKEN_{user}={token}\n" for user, token in tokens.items()),
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)

    async def fake_gh_status():
        return {"installed": True, "logged_in": True, "login": "someone"}

    monkeypatch.setattr(webui, "_gh_status", fake_gh_status)
    requests = (
        ("get", "/api/fs/dirs?path=~"),
        ("post", "/api/fs/pick-dir"),
        ("get", "/api/github/status"),
        ("get", "/api/github/repos"),
        ("post", "/api/github/repos"),
    )

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        statuses = {}
        async with TestClient(TestServer(webui.make_app())) as client:
            for who in ("U01ALICE", "U01ADMIN"):
                for method, path in requests:
                    response = await getattr(client, method)(
                        path, headers={"Authorization": f"Bearer {tokens[who]}"}, json={}
                    )
                    statuses[(who, path, method)] = response.status
        return statuses

    statuses = asyncio.run(scenario())
    for method, path in requests:
        assert statuses[("U01ALICE", path, method)] == 403, path
    assert statuses[("U01ADMIN", "/api/github/status", "get")] == 200
    assert statuses[("U01ADMIN", "/api/fs/dirs?path=~", "get")] != 403


def test_webui_resolves_local_owner_from_separate_roster(
    tmp_path, monkeypatch
):
    token = "alice-" + ("r" * 40)
    local = tmp_path / "agents.alice.yaml"
    roster = tmp_path / "roster.yaml"
    env_file = tmp_path / ".env.alice"
    local.write_text(
        """
roster: roster.yaml
node:
  id: alice-node
security:
  control_auth: required
agents:
  - name: alice
    persona: local only
""",
        encoding="utf-8",
    )
    roster.write_text(
        """
version: 1
access:
  admins: [U00ADMIN]
agents:
  - name: alice
    slack_user_id: UALICEBOT
    slack_bot_id: BALICEBOT
    owner: U01ALICE
    node_id: alice-node
  - name: bob
    slack_user_id: UBOBBOT
    slack_bot_id: BBOBBOT
    owner: U02BOB
    node_id: bob-node
""",
        encoding="utf-8",
    )
    env_file.write_text(
        f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={token}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", local)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)
    monkeypatch.delenv("ROSTER_CONFIG", raising=False)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            denied = await client.get("/api/state")
            allowed = await client.get(
                "/api/state",
                headers={"Authorization": f"Bearer {token}"},
            )
            return denied.status, allowed.status, await allowed.json()

    denied_status, allowed_status, state = asyncio.run(scenario())
    assert denied_status == 401
    assert allowed_status == 200
    assert [(item["name"], item["owner"]) for item in state["agents"]] == [
        ("alice", "U01ALICE")
    ]


def test_webui_forwards_authorization_and_owner_cannot_global_reload(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    owner_token = "owner-" + ("x" * 40)
    target.write_text(
        """
agents:
  - name: alice
    owner: U01ALICE
    persona: alice
""".strip()
        + "\n",
        encoding="utf-8",
    )
    env_file.write_text(
        f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={owner_token}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)
    captured: list[str] = []

    async def admin_restart(request):
        captured.append(request.headers.get("Authorization", ""))
        return webui.web.json_response({"ok": True, "cleared_sessions": 0})

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_post("/agents/alice/restart", admin_restart)
        async with TestServer(upstream) as server:
            monkeypatch.setattr(webui, "ADMIN_BASE", str(server.make_url("")))
            async with TestClient(TestServer(webui.make_app())) as client:
                restart = await client.post(
                    "/api/live/alice/restart",
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                reload_response = await client.post(
                    "/api/live/reload",
                    data="{not-json",
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                return restart, reload_response

    restart, reload_response = asyncio.run(scenario())
    assert restart.status == 200
    assert captured == [f"Bearer {owner_token}"]
    assert reload_response.status == 403


def test_webui_live_reload_preserves_restart_only_report_fields(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    target.write_text("agents: []\n", encoding="utf-8")
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")

    async def admin_reload(_request):
        return webui.web.json_response(
            {
                "ok": True,
                "global_changed": [],
                "global_restart_required": [
                    "roster_path",
                    "worktree_root",
                ],
            }
        )

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_post("/reload", admin_reload)
        async with TestServer(upstream) as server:
            monkeypatch.setattr(webui, "ADMIN_BASE", str(server.make_url("")))
            async with TestClient(TestServer(webui.make_app())) as client:
                response = await client.post("/api/live/reload")
                return response.status, await response.json()

    status, payload = asyncio.run(scenario())

    assert status == 200
    assert payload["global_changed"] == []
    assert payload["global_restart_required"] == [
        "roster_path",
        "worktree_root",
    ]
    assert "global_restart_required" in webui.INDEX_HTML
    assert "cfg.worktreerootrestart" in webui.INDEX_HTML


def test_webui_scrubs_control_token_before_launching_child_tools(
    tmp_path, monkeypatch
):
    target = tmp_path / "agents.yaml"
    token = "owner-" + ("x" * 40)
    target.write_text(
        "agents:\n- name: alice\n  owner: U01ALICE\n  persona: alice\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv(
        "SLACK_AGENT_CONTROL_TOKEN_U01ALICE", token
    )
    monkeypatch.setenv(
        "SLACK_AGENT_CONTROL_TOKEN_U99REMOTE", "remote-stale"
    )
    monkeypatch.setenv(
        "SLACK_AGENT_CONTROL_TOKEN_INVALID-SUFFIX", "invalid-stale"
    )
    monkeypatch.setenv(
        "SLACK_AGENT_CONTROL_TOKENS_KEEP", "unrelated"
    )

    app = webui.make_app()

    assert app is not None
    assert "SLACK_AGENT_CONTROL_TOKEN_U01ALICE" not in webui.os.environ
    assert "SLACK_AGENT_CONTROL_TOKEN_U99REMOTE" not in webui.os.environ
    assert (
        "SLACK_AGENT_CONTROL_TOKEN_INVALID-SUFFIX"
        not in webui.os.environ
    )
    assert webui.os.environ["SLACK_AGENT_CONTROL_TOKENS_KEEP"] == "unrelated"


def test_webui_security_headers_and_browser_token_storage():
    html = webui.INDEX_HTML
    assert "sessionStorage" in html
    assert "Authorization" in html
    assert "SLACK_AGENT_CONTROL_TOKEN" not in html
    assert "document.cookie" not in html
    assert "localStorage.setItem('slackagent.control_token'" not in html

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            return await client.get("/")

    response = asyncio.run(scenario())
    assert response.status == 200
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_webui_security_headers_cover_generic_500_and_http_exception(caplog):
    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        async def boom(_request):
            raise RuntimeError("private exception detail")

        async def forbidden(_request):
            raise web.HTTPForbidden(text="preserved forbidden body")

        app = web.Application(middlewares=[webui.security_headers])
        app.router.add_get("/boom", boom)
        app.router.add_get("/forbidden", forbidden)
        async with TestClient(TestServer(app)) as client:
            boom_response = await client.get("/boom")
            boom_body = await boom_response.text()
            forbidden_response = await client.get("/forbidden")
            forbidden_body = await forbidden_response.text()
            return (
                boom_response,
                boom_body,
                forbidden_response,
                forbidden_body,
            )

    with caplog.at_level("ERROR", logger="webui"):
        boom_response, boom_body, forbidden_response, forbidden_body = (
            asyncio.run(scenario())
        )

    for response in (boom_response, forbidden_response):
        assert "default-src 'self'" in response.headers[
            "Content-Security-Policy"
        ]
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
    assert boom_response.status == 500
    assert boom_body == "internal server error"
    assert "private exception detail" not in boom_body
    assert forbidden_response.status == 403
    assert forbidden_body == "preserved forbidden body"
    assert "unhandled webui request path=/boom" in caplog.text


# ---------------------------------------------------------------------------
# Local workspace settings and the on-demand control token
# ---------------------------------------------------------------------------


def _workspace_app(tmp_path, monkeypatch, yaml_text):
    target = tmp_path / "agents.yaml"
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", tmp_path / ".env")
    target.write_text(yaml_text, encoding="utf-8")

    async def _fake_reload():
        return {"ok": False, "error": "offline"}

    monkeypatch.setattr(webui, "_admin_reload", _fake_reload)
    reachable = {"acme/gone"}

    async def _fake_reachable(repo):
        # no network in tests: "acme/gone" stands for a deleted repository
        return None if not repo else repo not in reachable

    monkeypatch.setattr(webui, "_repo_reachable", _fake_reachable)

    async def _signed_in():
        return {"installed": True, "logged_in": True, "login": "alice"}

    monkeypatch.setattr(webui, "_gh_status", _signed_in)
    return target


_REAL_GH_STATUS = webui._gh_status


def _git_repo(path, origin):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def _post_workspace(body, name="a"):
    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            resp = await client.post(f"/api/agents/{name}/workspace", json=body)
            if resp.content_type != "application/json":
                return {"ok": False, "status": resp.status}
            return await resp.json()

    return asyncio.run(_run())


def test_workspace_check_reports_git_facts_and_mismatch(tmp_path, monkeypatch):
    _workspace_app(
        tmp_path, monkeypatch,
        "github:\n  repo: acme/old\nagents:\n- name: a\n  persona: p\n",
    )
    repo = _git_repo(tmp_path / "widgets", "https://github.com/acme/widgets.git")
    data = _post_workspace({"workspace": str(repo), "dry_run": True})
    assert data["ok"] is True and data["git"] is True
    assert data["branch"] == "main"
    assert data["origin_repo"] == "acme/widgets"
    # The inherited github.repo disagrees with origin: preflight would disable it.
    assert data["github_repo"] == "acme/old" and data["mismatch"] is True
    data = _post_workspace(
        {"workspace": str(repo), "github_repo": "acme/widgets", "dry_run": True}
    )
    assert data["mismatch"] is False


def test_workspace_save_writes_path_and_repo(tmp_path, monkeypatch):
    target = _workspace_app(
        tmp_path, monkeypatch,
        "github:\n  repo: acme/old\nagents:\n- name: a\n  persona: p\n  github_repo: acme/x\n",
    )
    repo = _git_repo(tmp_path / "widgets", "git@github.com:acme/widgets.git")
    data = _post_workspace({"workspace": str(repo), "github_repo": "acme/widgets"})
    assert data["ok"] is True
    entry = yaml.safe_load(target.read_text(encoding="utf-8"))["agents"][0]
    assert entry["workspace"] == str(repo)
    assert entry["github_repo"] == "acme/widgets"
    # Empty clears the agent's own repo so it inherits again; omitted keeps it.
    _post_workspace({"workspace": str(repo), "github_repo": ""})
    entry = yaml.safe_load(target.read_text(encoding="utf-8"))["agents"][0]
    assert "github_repo" not in entry
    _post_workspace({"workspace": str(repo), "github_repo": "acme/widgets"})
    _post_workspace({"workspace": str(repo)})
    entry = yaml.safe_load(target.read_text(encoding="utf-8"))["agents"][0]
    assert entry["github_repo"] == "acme/widgets"


def test_workspace_rejects_bad_input_without_writing(tmp_path, monkeypatch):
    target = _workspace_app(
        tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n  workspace: /keep\n"
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    for body, error in (
        ({"workspace": ""}, "required"),
        ({"workspace": "relative/dir"}, "absolute"),
        ({"workspace": str(tmp_path / "missing")}, "does not exist"),
        ({"workspace": str(plain), "github_repo": "not a repo"}, "OWNER/REPO"),
    ):
        data = _post_workspace(body)
        assert data["ok"] is False and error in data["error"], body
    # An agent this caller cannot see is refused before anything is read.
    assert _post_workspace({"workspace": str(plain)}, name="ghost")["ok"] is False
    assert yaml.safe_load(target.read_text(encoding="utf-8"))["agents"][0]["workspace"] == "/keep"
    # A directory that is not a git repo is allowed but flagged.
    data = _post_workspace({"workspace": str(plain), "dry_run": True})
    assert data["ok"] is True and data["git"] is False


def test_control_token_is_asked_in_place_only_after_a_401():
    script = _main_script(webui.INDEX_HTML)
    assert "window.prompt" not in script
    assert "if(r.status===401){CONTROL_REQUIRED=true;showUnlock(!!controlToken());}" in script
    assert "if(!CONTROL_REQUIRED||controlToken())return;" in script
    # A rejected token is dropped so it is not resent on every poll.
    assert "if(rejected)saveControlToken('');" in script
    for key in ("unlock.title", "unlock.hint", "unlock.save", "unlock.bad"):
        assert script.count(f"'{key}':") >= 3, key


def test_workspace_editor_is_localised():
    script = _main_script(webui.INDEX_HTML)
    for key in ("ws.title", "ws.edit", "ws.path", "ws.repo", "ws.check", "ws.unset",
                "ws.nogit", "ws.branch", "ws.mismatch", "ws.useorigin"):
        assert script.count(f"'{key}':") >= 3, key
    assert "/workspace'" in script and "dry_run" in script


def test_manifest_json_feeds_slacks_prefilled_create_link(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: Builds things\n")

    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            text = await (await client.get("/api/manifest/a")).text()
            data = await (await client.get("/api/manifest/a?format=json")).json()
            return text, data

    text, data = asyncio.run(_run())
    assert data["manifest"] == yaml.safe_load(text)
    assert data["manifest"]["settings"]["socket_mode_enabled"] is True
    script = _main_script(webui.INDEX_HTML)
    assert "https://api.slack.com/apps?new_app=1&manifest_json='" in script
    assert "encodeURIComponent(JSON.stringify(m.manifest))" in script


def test_guide_links_straight_to_slack_apps_and_the_setup_skill():
    html = webui.INDEX_HTML
    assert (
        '<a class="btn line" href="https://api.slack.com/apps" target="_blank" '
        'rel="noopener noreferrer">'
    ) in html
    script = _main_script(html)
    for key in ("guide.open.slack", "guide.slack.do5", "wz.create"):
        assert script.count(f"'{key}':") >= 3, key
    assert "/slack-app-setup" in script


def test_guide_walks_a_new_agent_into_slack_in_every_language():
    """Creating, restarting, inviting and @mentioning a new agent are spelled out."""
    html = webui.INDEX_HTML
    steps = [f"guide.join.s{n}" for n in range(1, 8)]
    for key in ("guide.join.title", "guide.join.sub", *steps, "guide.join.tip"):
        assert f'data-i18n="{key}"' in html, key
    script = _main_script(html)
    for key in steps:
        assert script.count(f"'{key}':") == 3, key
    for needle in ("/invite @", "connections:write", "multi_app"):
        assert script.count(needle) >= 3, needle


def test_workspace_check_flags_a_repo_github_cannot_find(tmp_path, monkeypatch):
    _workspace_app(
        tmp_path, monkeypatch,
        "github:\n  repo: acme/gone\nagents:\n- name: a\n  persona: p\n",
    )
    repo = _git_repo(tmp_path / "gone", "https://github.com/acme/gone.git")
    data = _post_workspace({"workspace": str(repo), "dry_run": True})
    assert data["ok"] is True and data["mismatch"] is False
    assert data["repo_reachable"] is False
    data = _post_workspace(
        {"workspace": str(repo), "github_repo": "acme/widgets", "dry_run": True}
    )
    assert data["repo_reachable"] is True


def test_monitor_cards_can_set_the_workspace_without_losing_input():
    script = _main_script(webui.INDEX_HTML)
    roster = script[script.index("$('#roster').innerHTML=ags.map"):script.index("function stageModel")]
    assert 'data-action="edit-workspace"' in roster
    assert "workspaceEditor(a.workspace" in roster
    assert "configured_github_repo" in roster
    # an open editor pauses the 5s re-render
    assert "!WS_EDITING.size)loadLive();" in script
    for key in ("ws.setup", "ws.ok", "ws.badrepo", "ws.ghoff", "guide.local.ws", "guide.goto.ws"):
        assert script.count(f"'{key}':") >= 3, key
    assert "function openWorkspaceSettings()" in script


# ---------------------------------------------------------------------------
# Folder picking for the workspace editor
# ---------------------------------------------------------------------------


def _fs_get(path_query):
    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            return await (await client.get("/api/fs/dirs", params={"path": path_query})).json()

    return asyncio.run(_run())


def _fs_pick(body=None):
    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            return await (await client.post("/api/fs/pick-dir", json=body or {})).json()

    return asyncio.run(_run())


def test_dir_browser_lists_folders_under_home_only(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n")
    home = tmp_path / "home"
    (home / "workspace" / "widgets" / ".git").mkdir(parents=True)
    (home / "workspace" / "notes").mkdir()
    (home / "workspace" / ".cache").mkdir()
    (home / "workspace" / "README.txt").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    data = _fs_get("~/workspace")
    assert data["ok"] is True
    assert data["path"] == "~/workspace" and data["parent"] == "~"
    assert [(d["name"], d["git"]) for d in data["dirs"]] == [("notes", False), ("widgets", True)]
    assert data["dirs"][1]["path"] == "~/workspace/widgets"
    assert _fs_get("~")["parent"] == ""
    assert _fs_get("/")["ok"] is False
    assert _fs_get(str(tmp_path))["ok"] is False  # the parent of home
    assert _fs_get("~/missing")["ok"] is False


def test_folder_dialog_returns_the_picked_path(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n")
    home = tmp_path / "home"
    (home / "workspace" / "widgets").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(webui, "_folder_dialog_argv", lambda start, prompt: ["dialog", start])
    outcomes = iter([(0, f"{home}/workspace/widgets/\n", ""), (1, "", "User canceled. (-128)")])
    seen = []

    async def fake_run(argv, timeout=15.0):
        seen.append(argv)
        return next(outcomes)

    monkeypatch.setattr(webui, "_run", fake_run)
    assert _fs_pick({"start": "~/workspace/nope"}) == {"ok": True, "path": "~/workspace/widgets"}
    # the dialog opens at the nearest existing folder
    assert seen[0] == ["dialog", str(home / "workspace")]
    assert _fs_pick() == {"ok": False, "error": "cancelled"}
    monkeypatch.setattr(webui, "_folder_dialog_argv", lambda start, prompt: None)
    assert _fs_pick() == {"ok": False, "error": "unavailable"}


def test_macos_folder_dialog_passes_paths_as_arguments(monkeypatch):
    monkeypatch.setattr(webui.sys, "platform", "darwin")
    monkeypatch.setattr(webui.shutil, "which", lambda name: "/usr/bin/" + name)
    argv = webui._folder_dialog_argv('/tmp/a "b"', "Choose")
    assert argv[0] == "osascript"
    # paths reach AppleScript through argv, never spliced into the script text
    assert argv[-2:] == ['/tmp/a "b"', "Choose"]
    assert not any('a "b"' in arg for arg in argv[:-2])
    monkeypatch.setattr(webui.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    assert webui._folder_dialog_argv("/tmp", "x") is None


def test_workspace_editor_offers_pick_and_browse():
    script = _main_script(webui.INDEX_HTML)
    assert 'data-action="pick-dir"' in script and 'data-action="browse-dir"' in script
    assert "/api/fs/pick-dir" in script and "/api/fs/dirs?path=" in script
    for key in ("ws.pick", "ws.browse", "ws.pickfail", "ws.up", "ws.choose", "ws.close", "ws.nodirs"):
        assert script.count(f"'{key}':") >= 3, key


# ---------------------------------------------------------------------------
# GitHub repo picker / create
# ---------------------------------------------------------------------------


def _fake_gh(monkeypatch, *, repos=None, fail=None, create_rc=0):
    import json

    calls = []

    async def fake_run(argv, timeout=15.0):
        calls.append(argv)
        if fail and fail in argv:
            return 1, "", "HTTP 401: Bad credentials"
        if argv[:3] == ["gh", "api", "user"]:
            return 0, "alice\n", ""
        if argv[:3] == ["gh", "api", "user/orgs"]:
            return 0, "acme\n", ""
        if argv[:3] == ["gh", "repo", "list"]:
            return 0, json.dumps((repos or {}).get(argv[3], [])), ""
        if argv[:3] == ["gh", "repo", "create"]:
            if create_rc:
                return create_rc, "", "GraphQL: Name already exists on this account"
            return 0, f"https://github.com/{argv[3]}\n", ""
        raise AssertionError(argv)

    monkeypatch.setattr(webui, "_run", fake_run)
    # the real status check, driven by the fake gh above
    monkeypatch.setattr(webui, "_gh_status", _REAL_GH_STATUS)
    return calls


def _gh_call(method, path, **kwargs):
    async def _run():
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(webui.make_app())) as client:
            return await (await client.request(method, path, **kwargs)).json()

    return asyncio.run(_run())


def test_repo_picker_lists_repos_per_owner(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n")
    _fake_gh(monkeypatch, repos={
        "alice": [
            {"nameWithOwner": "alice/old", "isPrivate": False, "isArchived": True, "updatedAt": "2026-01-01T00:00:00Z"},
            {"nameWithOwner": "alice/new", "isPrivate": True, "isArchived": False, "updatedAt": "2026-09-01T00:00:00Z", "description": "d"},
        ],
        "acme": [{"nameWithOwner": "acme/widgets", "updatedAt": "2026-05-01T00:00:00Z"}],
    })
    data = _gh_call("GET", "/api/github/repos")
    assert data["ok"] is True and data["owner"] == "alice"
    assert data["owners"] == ["alice", "acme"]
    assert [r["name"] for r in data["repos"]] == ["alice/new", "alice/old"]
    assert data["repos"][0]["private"] is True and data["repos"][1]["archived"] is True
    data = _gh_call("GET", "/api/github/repos?owner=acme")
    assert [r["name"] for r in data["repos"]] == ["acme/widgets"]
    assert _gh_call("GET", "/api/github/repos?owner=evil")["ok"] is False


def test_repo_picker_reports_gh_failures(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n")
    _fake_gh(monkeypatch, fail="user")
    data = _gh_call("GET", "/api/github/repos")
    assert data["ok"] is False and data["error"] == "gh is not signed in"
    assert data["gh"] == {"installed": True, "logged_in": False, "login": ""}


def test_gh_status_distinguishes_missing_and_signed_out(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n")
    monkeypatch.setattr(webui, "_gh_status", _REAL_GH_STATUS)
    answers = iter([(-1, "", "gh not found"), (1, "", "not logged in"), (0, "alice\n", "")])

    async def fake_run(argv, timeout=15.0):
        return next(answers)

    monkeypatch.setattr(webui, "_run", fake_run)
    assert _gh_call("GET", "/api/github/status") == {
        "ok": True, "installed": False, "logged_in": False, "login": ""}
    assert _gh_call("GET", "/api/github/status")["logged_in"] is False
    assert _gh_call("GET", "/api/github/status")["login"] == "alice"


def test_workspace_check_reports_gh_state_instead_of_a_bad_repo(tmp_path, monkeypatch):
    _workspace_app(
        tmp_path, monkeypatch,
        "github:\n  repo: acme/gone\nagents:\n- name: a\n  persona: p\n",
    )

    async def signed_out():
        return {"installed": True, "logged_in": False, "login": ""}

    monkeypatch.setattr(webui, "_gh_status", signed_out)
    repo = _git_repo(tmp_path / "gone", "https://github.com/acme/gone.git")
    data = _post_workspace({"workspace": str(repo), "dry_run": True})
    # gh cannot see anything while signed out: no false "repo unreachable"
    assert data["gh"]["logged_in"] is False
    assert data["repo_reachable"] is None
    script = _main_script(webui.INDEX_HTML)
    assert "function ghStatusHint(gh)" in script
    for key in ("ws.ghmissing", "ws.ghlogin", "ws.gotoauth", "ws.ghmissingshort", "ws.ghloginshort"):
        assert script.count(f"'{key}':") >= 3, key


def test_create_repo_is_private_by_default_and_validated(tmp_path, monkeypatch):
    _workspace_app(tmp_path, monkeypatch, "agents:\n- name: a\n  persona: p\n")
    calls = _fake_gh(monkeypatch)
    data = _gh_call("POST", "/api/github/repos", json={"repo": "alice/agent-sandbox"})
    assert data == {"ok": True, "repo": "alice/agent-sandbox", "url": "https://github.com/alice/agent-sandbox"}
    assert calls[-1] == ["gh", "repo", "create", "alice/agent-sandbox", "--private"]
    assert _gh_call("POST", "/api/github/repos", json={"repo": "bad name; rm"})["ok"] is False
    assert calls[-1][3] == "alice/agent-sandbox"  # nothing ran for the bad name
    _fake_gh(monkeypatch, create_rc=1)
    data = _gh_call("POST", "/api/github/repos", json={"repo": "alice/agent-sandbox"})
    assert data["ok"] is False and "already exists" in data["error"]


def test_repo_field_offers_picker_and_create():
    script = _main_script(webui.INDEX_HTML)
    for action in ("pick-repo", "repo-choose", "repo-inherit", "create-repo-ask", "create-repo-yes"):
        assert f"'{action}'" in script or f'"{action}"' in script, action
    for key in ("ws.search", "ws.inherit", "ws.private", "ws.norepos", "ws.ghfail",
                "ws.create", "ws.createq", "ws.createbtn", "ws.created", "ws.loading"):
        assert script.count(f"'{key}':") >= 3, key


def test_concurrent_cache_misses_share_one_gh_fetch(monkeypatch):
    """Two pages (or auto refresh + refresh now) missing together run gh once."""
    monkeypatch.setattr(webui, "read_yaml", lambda: {"agents": [{"name": "a", "github_repo": "acme/live"}]})
    monkeypatch.setattr(webui, "read_env_file", lambda: {})
    monkeypatch.setattr(webui.shutil, "which", lambda _name: "/bin/gh")
    webui._issues_cache.clear()
    calls = []

    async def slow_issues(repo):
        calls.append(repo)
        await asyncio.sleep(0.05)
        return [{"number": 1, "title": "t", "url": ""}], ""

    monkeypatch.setattr(webui, "_gh_issues", slow_issues)

    async def scenario():
        first, second = await asyncio.gather(
            webui.h_issues(_IssuesRequest()),
            webui.h_issues(_IssuesRequest({"refresh": "1"})),
        )
        return json.loads(first.text), json.loads(second.text)

    first, second = asyncio.run(scenario())
    assert calls == ["acme/live"]
    assert first["issues"] == second["issues"] and first["issues"][0]["repo"] == "acme/live"
    assert webui._issues_inflight == {}  # nothing left behind


def test_gateway_monitor_has_three_language_labels_and_safe_cancel_action():
    html = webui.INDEX_HTML
    for key in (
        "gw.title",
        "gw.sub",
        "gw.empty",
        "gw.f.all",
        "gw.f.bot",
        "gw.f.active",
        "gw.k.a2a",
        "gw.k.mcp",
        "gw.k.bot",
        "gw.k.active",
        "gw.k.failed",
        "gw.k.guards",
        "gw.k.avg",
        "gw.k.dedup",
        "gw.k.preflight",
        "gw.k.denied",
        "gw.pol.none",
        "gw.pol.caller",
        "gw.pol.bot",
        "gw.pol.all",
        "gw.pol.rounds",
        "gw.st.submitted",
        "gw.st.working",
        "gw.st.completed",
        "gw.st.failed",
        "gw.st.canceled",
        "gw.cancel",
        "gw.confirm",
        "gw.canceled",
        "gw.dedup",
    ):
        assert html.count(f"'{key}':") >= 3, f"missing i18n key {key}"
    assert 'id="gateway-section"' in html
    assert 'id="gateway-stats"' in html
    assert 'id="gateway-policies"' in html
    assert 'id="gateway-tasks"' in html
    assert "function renderGateway" in html
    assert "function cancelGatewayTask" in html
    assert "function doCancelGatewayTask" in html
    assert "/api/live/gateway/tasks/" in html


def test_live_gateway_state_scoping_and_cancel_proxy(tmp_path, monkeypatch):
    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    alice_token = "alice-" + ("a" * 36)
    admin_token = "admin-" + ("z" * 36)
    target.write_text(
        """
access:
  admins: [U01ADMIN]
agents:
  - name: alice_dev
    owner: U01ALICE
    persona: alice dev
  - name: bob_rev
    owner: U01BOB
    local: false
    persona: bob reviewer
""".strip()
        + "\n",
        encoding="utf-8",
    )
    env_file.write_text(
        f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={alice_token}\n"
        f"SLACK_AGENT_CONTROL_TOKEN_U01ADMIN={admin_token}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)
    canceled_calls = []

    upstream_state = {
        "online": True,
        "agents": [
            {"name": "alice_dev", "owner": "U01ALICE"},
            {"name": "bob_rev", "owner": "U01BOB"},
        ],
        "owner_usage": {},
        "worktrees": [],
        "gateway": {
            "retained_tasks": 2,
            "total_calls": 3,
            "active_tasks": 1,
            "completed_tasks": 2,
            "failed_tasks": 0,
            "canceled_tasks": 0,
            "deduplicated_hits": 1,
            "preflight_rejections": 1,
            "authz_denials": 0,
            "total_input_tokens": 900,
            "avg_duration_ms": 400,
            "by_transport": {"a2a": 1, "mcp": 1, "external_bot": 1},
            "by_state": {
                "submitted": 0,
                "working": 1,
                "completed": 2,
                "failed": 0,
                "canceled": 0,
            },
            "caller_bot_policies": [
                {
                    "bot_id": "B01ALICEBOT",
                    "allowed_agents": ["alice_dev"],
                    "max_rounds_per_thread": 3,
                },
                {
                    "bot_id": "B01BOBBOT",
                    "allowed_agents": ["bob_rev"],
                    "max_rounds_per_thread": 2,
                },
            ],
            "external_caller_policies": [
                {
                    "caller_id": "cursor",
                    "allowed_agents": ["alice_dev"],
                    "description": "IDE",
                },
                {
                    "caller_id": "bob_ci",
                    "allowed_agents": ["bob_rev"],
                    "description": "CI",
                },
            ],
            "tasks": [
                {
                    "task_id": "task-alice-1",
                    "target_agent": "alice_dev",
                    "agent_owner": "U01ALICE",
                    "caller_id": "cursor",
                    "transport": "mcp",
                    "state": "working",
                    "cancellable": True,
                    "duration_ms": 0,
                    "input_tokens": 300,
                    "goal": "Implement panel",
                },
                {
                    "task_id": "task-bob-2",
                    "target_agent": "bob_rev",
                    "agent_owner": "U01BOB",
                    "caller_id": "bob_ci",
                    "transport": "a2a",
                    "state": "completed",
                    "cancellable": False,
                    "duration_ms": 400,
                    "input_tokens": 600,
                    "goal": "Secret review",
                },
            ],
        },
    }

    async def h_up_state(_req):
        return webui.web.json_response(upstream_state)

    async def h_up_tasks(_req):
        return webui.web.json_response(
            {"ok": True, "tasks": list(upstream_state["gateway"]["tasks"])}
        )

    async def h_up_cancel(req):
        tid = req.match_info["task_id"]
        canceled_calls.append((tid, req.headers.get("Authorization", "")))
        return webui.web.json_response(
            {"ok": True, "task": {"task_id": tid, "state": "canceled"}}
        )

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_get("/state", h_up_state)
        upstream.router.add_get("/v1/tasks", h_up_tasks)
        upstream.router.add_post("/v1/tasks/{task_id}/cancel", h_up_cancel)
        async with TestServer(upstream) as srv:
            monkeypatch.setattr(webui, "ADMIN_BASE", str(srv.make_url("")))
            async with TestClient(TestServer(webui.make_app())) as client:
                alice_st = await (
                    await client.get(
                        "/api/live/state",
                        headers={"Authorization": f"Bearer {alice_token}"},
                    )
                ).json()
                admin_st = await (
                    await client.get(
                        "/api/live/state",
                        headers={"Authorization": f"Bearer {admin_token}"},
                    )
                ).json()
                alice_tasks = await (
                    await client.get(
                        "/api/live/gateway/tasks?limit=20",
                        headers={"Authorization": f"Bearer {alice_token}"},
                    )
                ).json()
                bad_cancel = await client.post(
                    "/api/live/gateway/tasks/bad%20id!!/cancel",
                    headers={"Authorization": f"Bearer {alice_token}"},
                )
                good_cancel = await client.post(
                    "/api/live/gateway/tasks/task-alice-1/cancel",
                    headers={"Authorization": f"Bearer {alice_token}"},
                )
                return (
                    alice_st,
                    admin_st,
                    alice_tasks,
                    bad_cancel.status,
                    good_cancel.status,
                    await good_cancel.json(),
                )

    (
        alice_st,
        admin_st,
        alice_tasks,
        bad_status,
        good_status,
        good_json,
    ) = asyncio.run(scenario())

    # Alice only sees her own gateway task, stats & policies (defense in depth)
    assert [t["task_id"] for t in alice_st["gateway"]["tasks"]] == ["task-alice-1"]
    assert alice_st["gateway"]["by_transport"] == {
        "a2a": 0,
        "mcp": 1,
        "external_bot": 0,
    }
    assert alice_st["gateway"]["trusted_caller_bots"] == ["B01ALICEBOT"]
    assert alice_st["gateway"]["external_callers"] == ["cursor"]
    assert [t["task_id"] for t in alice_tasks["tasks"]] == ["task-alice-1"]

    # Admin sees all tasks across owners
    assert len(admin_st["gateway"]["tasks"]) == 2

    # Cancel validates task_id and forwards control Bearer
    assert bad_status == 400
    assert good_status == 200
    assert good_json["task"]["state"] == "canceled"
    assert canceled_calls == [("task-alice-1", f"Bearer {alice_token}")]


def test_setup_gateway_acl_and_required_inputs_forms_and_i18n():
    """Setup tab renders external_callers, trusted_caller_bots & required_inputs forms in zh/ja/en."""
    html = webui.INDEX_HTML
    for key in (
        "req.title",
        "req.none",
        "req.edit",
        "req.hint",
        "req.presets",
        "acl.title",
        "acl.sub",
        "acl.readonly",
        "acl.ext.title",
        "acl.ext.sub",
        "acl.ext.add",
        "acl.ext.empty",
        "acl.ext.id",
        "acl.ext.desc",
        "acl.ext.tok",
        "acl.ext.tokset",
        "acl.ext.tokunset",
        "acl.ext.tokph",
        "acl.ext.gen",
        "acl.ext.gendone",
        "acl.bot.title",
        "acl.bot.sub",
        "acl.bot.add",
        "acl.bot.empty",
        "acl.bot.id",
        "acl.bot.rounds",
        "acl.agents.lbl",
        "acl.agents.all",
        "acl.del",
        "acl.save",
        "acl.saved",
        "acl.tokrestart",
        "acl.gentitle",
        "acl.copied",
    ):
        assert html.count(f"'{key}':") >= 3, f"missing i18n key {key}"
    assert 'id="card-gateway-acl"' in html
    assert 'id="cfg-ext-callers"' in html
    assert 'id="cfg-caller-bots"' in html
    assert 'id="gw-gen-tokens"' in html
    assert 'id="btn-save-gw-acl"' in html
    assert 'id="new-req-inputs"' in html
    assert 'id="new-req-presets"' in html
    assert "function reqInputsEditorHtml" in html
    assert "function saveReqInputs" in html
    assert "function renderGatewayAclEditor" in html
    assert "function saveGatewayAcl" in html
    assert "/api/gateway-config" in html
    assert "/required_inputs" in html


def test_save_required_inputs_and_gateway_acl_with_token_generation_and_authz(
    tmp_path, monkeypatch
):
    import json as _json
    import stat

    from control_auth import ControlAuthenticator
    from slack_agent_team.config.loader import load_agents_config
    from slack_agent_team.gateway.auth import GatewayAuthenticator

    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    alice_token = "alice-" + ("a" * 36)
    bob_token = "bob---" + ("b" * 36)
    admin_token = "admin-" + ("z" * 36)
    explicit_ci_tok = "ghci_" + ("x" * 28)

    target.write_text(
        """
access:
  admins: [U01ADMIN]
defaults:
  required_inputs: [repo_url]
agents:
  - name: alice_dev
    owner: U01ALICE
    persona: alice developer
  - name: bob_rev
    owner: U01BOB
    persona: bob reviewer
""".strip()
        + "\n",
        encoding="utf-8",
    )
    env_file.write_text(
        f"SLACK_AGENT_CONTROL_TOKEN_U01ALICE={alice_token}\n"
        f"SLACK_AGENT_CONTROL_TOKEN_U01BOB={bob_token}\n"
        f"SLACK_AGENT_CONTROL_TOKEN_U01ADMIN={admin_token}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)
    reloads: list[str] = []

    async def h_up_reload(req):
        reloads.append(req.headers.get("Authorization", ""))
        return webui.web.json_response({"ok": True, "added": [], "updated": ["alice_dev"]})

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_post("/reload", h_up_reload)
        async with TestServer(upstream) as srv:
            monkeypatch.setattr(webui, "ADMIN_BASE", str(srv.make_url("")))
            async with TestClient(TestServer(webui.make_app())) as client:
                alice_hdr = {"Authorization": f"Bearer {alice_token}"}
                admin_hdr = {"Authorization": f"Bearer {admin_token}"}

                # 1. Alice sees defaults-inherited required_inputs and read-only ACL flag
                alice_state0 = await (await client.get("/api/state", headers=alice_hdr)).json()
                assert alice_state0["can_edit_gateway_acl"] is False
                assert alice_state0["agents"][0]["required_inputs"] == ["repo_url"]
                assert alice_state0["agents"][0]["required_inputs_explicit"] == []

                # 2. Alice updates required_inputs on her own agent and creates a new agent with required_inputs
                upd_ok = await (
                    await client.post(
                        "/api/agents/alice_dev/required_inputs",
                        headers=alice_hdr,
                        json={"required_inputs": "pr_url, head_sha, pr_url"},
                    )
                ).json()
                assert upd_ok["ok"] is True
                assert upd_ok["required_inputs"] == ["pr_url", "head_sha"]

                bad_req = await client.post(
                    "/api/agents/alice_dev/required_inputs",
                    headers=alice_hdr,
                    json={"required_inputs": ["123-bad!"]},
                )
                assert bad_req.status == 400

                forbid_bob = await client.post(
                    "/api/agents/bob_rev/required_inputs",
                    headers=alice_hdr,
                    json={"required_inputs": ["pr_url"]},
                )
                assert forbid_bob.status == 403

                new_ag = await (
                    await client.post(
                        "/api/agents",
                        headers=admin_hdr,
                        json={
                            "name": "alice_qa",
                            "owner": "U01ALICE",
                            "persona": "QA verifier",
                            "required_inputs": ["issue_url", "artifact"],
                        },
                    )
                ).json()
                assert new_ag["ok"] is True

                # 3. Non-node-controlling owner cannot modify node-global gateway ACLs
                alice_acl_resp = await client.post(
                    "/api/gateway-config",
                    headers=alice_hdr,
                    json={"external_callers": [], "trusted_caller_bots": []},
                )
                assert alice_acl_resp.status == 403

                # 4. Admin validates errors then persists external_callers + generated/explicit tokens + caller bots
                for bad_payload in (
                    {"external_callers": [{"caller_id": "bad id!", "allowed_agents": []}]},
                    {"external_callers": [{"caller_id": "dash-id", "generate_token": True}]},
                    {"external_callers": [{"caller_id": "short_tok", "token": "too_short"}]},
                    {"trusted_caller_bots": [{"bot_id": "U01NOTABOT", "max_rounds_per_thread": 4}]},
                    {"trusted_caller_bots": [{"bot_id": "B01OKBOT", "max_rounds_per_thread": 99}]},
                ):
                    r_bad = await client.post(
                        "/api/gateway-config", headers=admin_hdr, json=bad_payload
                    )
                    assert r_bad.status == 400, f"expected 400 for {bad_payload}"

                save_acl = await (
                    await client.post(
                        "/api/gateway-config",
                        headers=admin_hdr,
                        json={
                            "external_callers": [
                                {
                                    "caller_id": "Cursor_IDE",
                                    "description": "Cursor MCP",
                                    "allowed_agents": ["alice_dev", "alice_qa"],
                                    "generate_token": True,
                                },
                                {
                                    "caller_id": "github_ci",
                                    "description": "GitHub Actions A2A",
                                    "allowed_agents": [],
                                    "token": explicit_ci_tok,
                                },
                            ],
                            "trusted_caller_bots": [
                                {
                                    "bot_id": "B01EXTPM",
                                    "allowed_agents": ["alice_dev"],
                                    "max_rounds_per_thread": 6,
                                }
                            ],
                        },
                    )
                ).json()
                assert save_acl["ok"] is True
                assert save_acl["token_restart_hint"] is True
                gen_tok = save_acl["generated_tokens"]["cursor_ide"]
                assert gen_tok.startswith("sat_") and len(gen_tok) >= 28

                # 5. GET /api/state reports token_set=True without leaking secret values
                admin_state = await (await client.get("/api/state", headers=admin_hdr)).json()
                raw_state_dump = _json.dumps(admin_state)
                assert gen_tok not in raw_state_dump
                assert explicit_ci_tok not in raw_state_dump
                assert admin_state["can_edit_gateway_acl"] is True
                ext_by_id = {c["caller_id"]: c for c in admin_state["external_callers"]}
                assert ext_by_id["cursor_ide"]["token_set"] is True
                assert ext_by_id["cursor_ide"]["allowed_agents"] == ["alice_dev", "alice_qa"]
                assert ext_by_id["github_ci"]["token_set"] is True
                assert admin_state["trusted_caller_bots"] == [
                    {
                        "bot_id": "B01EXTPM",
                        "allowed_agents": ["alice_dev"],
                        "max_rounds_per_thread": 6,
                    }
                ]
                return gen_tok

    gen_tok = asyncio.run(scenario())
    assert len(reloads) >= 3

    # .env written with 0o600 and compatible with GatewayAuthenticator
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    parsed_env = webui.read_env_file()
    assert parsed_env["SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE"] == gen_tok
    assert parsed_env["SLACK_AGENT_CALLER_TOKEN_GITHUB_CI"] == explicit_ci_tok

    # Reloaded agents.yaml parses cleanly via config_loader & GatewayAuthenticator
    raw_yaml = webui.read_yaml()
    for idx, ag in enumerate(raw_yaml["agents"]):
        b_env = f"DUMMY_BOT_{idx}"
        a_env = f"DUMMY_APP_{idx}"
        ag["bot_token_env"] = b_env
        ag["app_token_env"] = a_env
        monkeypatch.setenv(b_env, f"xoxb-dummy-token-value-{idx}")
        monkeypatch.setenv(a_env, f"xapp-dummy-token-value-{idx}")
    target.write_text(webui.yaml.safe_dump(raw_yaml, sort_keys=False), encoding="utf-8")
    agents_cfg, gcfg = load_agents_config(str(target))
    by_name = {a.name: a for a in agents_cfg}
    assert by_name["alice_dev"].required_inputs == ("pr_url", "head_sha")
    assert by_name["alice_qa"].required_inputs == ("issue_url", "artifact")
    assert set(gcfg.external_callers.keys()) == {"cursor_ide", "github_ci"}
    assert gcfg.trusted_caller_bots["B01EXTPM"].max_rounds_per_thread == 6

    ctrl = ControlAuthenticator.from_environment(
        owner_user_ids={"U01ALICE", "U01BOB"},
        admin_user_ids={"U01ADMIN"},
        required=True,
        environ=parsed_env,
    )
    gw_auth = GatewayAuthenticator.from_environment(
        ctrl,
        caller_policies=gcfg.external_callers,
        environ=parsed_env,
    )
    p_cursor = gw_auth.authenticate(f"Bearer {gen_tok}")
    assert p_cursor is not None and p_cursor.caller_id == "cursor_ide"
    assert p_cursor.can_invoke("alice_dev") is True
    assert p_cursor.can_invoke("bob_rev") is False
    p_ci = gw_auth.authenticate(f"Bearer {explicit_ci_tok}")
    assert p_ci is not None and p_ci.caller_id == "github_ci"
    assert p_ci.can_invoke("bob_rev") is True


def test_gateway_client_snippet_export_buttons_i18n_and_state_hints(
    tmp_path, monkeypatch
):
    html = webui.INDEX_HTML
    script = _main_script(html)
    for key in (
        "acl.snip.title",
        "acl.snip.cursor",
        "acl.snip.claude",
        "acl.snip.a2a",
        "acl.snip.copied.cursor",
        "acl.snip.copied.claude",
        "acl.snip.copied.a2a",
        "acl.snip.hint.cursor",
        "acl.snip.hint.claude",
        "acl.snip.hint.a2a",
    ):
        assert html.count(f"'{key}':") >= 3, f"missing i18n key {key}"
    assert 'id="gw-acl-quick-snippets"' in html
    assert 'id="btn-copy-mcp-cursor"' in html
    assert 'id="btn-copy-mcp-claude"' in html
    assert 'id="btn-copy-a2a-curl"' in html
    assert 'id="gw-snippet-box"' in html
    assert "function buildCursorMcpJson" in script
    assert "function buildClaudeDesktopMcpJson" in script
    assert "function buildA2aCurlSnippet" in script

    node = shutil.which("node")
    if node:
        start = script.index("let CFG_AGENTS_META=")
        end = script.index("async function copyAndPreviewGatewaySnippet")
        harness = tmp_path / "snip.js"
        harness.write_text(
            "const location={origin:'http://127.0.0.1:8765'};\n"
            "const document={querySelectorAll:()=>[]};\n"
            "const $=()=>null;const esc=s=>String(s??'');const t=k=>k;\n"
            "function safeHttpUrl(v){try{const u=new URL(String(v||''),location.origin);"
            "return (u.protocol==='http:'||u.protocol==='https:')?u.href:'';}catch(e){return '';}}\n"
            "function syncAclDomToState(){}\n"
            + script[start:end]
            + "\nCFG_GW_BASE='http://127.0.0.1:8766/';\n"
            + "CFG_MCP_STDIO={command:'python3',args:['multi_app.py','--mcp-stdio'],cwd:'.'};\n"
            + "CFG_AGENTS_META=[{name:'alice_dev',required_inputs:['pr_url','head_sha']}];\n"
            + "CFG_AGENT_NAMES=['alice_dev'];\n"
            + "CFG_EXT_CALLERS=[{caller_id:'cursor_ide',allowed_agents:['alice_dev'],token:''}];\n"
            + "const c0=JSON.parse(buildCursorMcpJson(0));\n"
            + "LAST_GENERATED_TOKENS['cursor_ide']='demo_generated_secret_value_123456';\n"
            + "const c1=JSON.parse(buildCursorMcpJson(0));\n"
            + "const claudeCfg=JSON.parse(buildClaudeDesktopMcpJson());\n"
            + "const curlTxt=buildA2aCurlSnippet(0);\n"
            + "console.log(JSON.stringify({c0,c1,claudeCfg,curlTxt}));\n",
            encoding="utf-8",
        )
        out = json.loads(
            subprocess.run(
                [node, str(harness)], capture_output=True, text=True, check=True
            ).stdout
        )
        assert (
            out["c0"]["mcpServers"]["slack-agent-team"]["url"]
            == "http://127.0.0.1:8766/mcp"
        )
        assert (
            "SLACK_AGENT_CALLER_TOKEN_CURSOR_IDE"
            in out["c0"]["mcpServers"]["slack-agent-team"]["headers"]["Authorization"]
        )
        assert (
            "demo_generated_secret_value_123456"
            in out["c1"]["mcpServers"]["slack-agent-team"]["headers"]["Authorization"]
        )
        assert out["claudeCfg"]["mcpServers"]["slack-agent-team"] == {
            "command": "python3",
            "args": ["multi_app.py", "--mcp-stdio"],
            "cwd": ".",
        }
        assert "http://127.0.0.1:8766/.well-known/agent.json" in out["curlTxt"]
        assert "http://127.0.0.1:8766/v1/tasks" in out["curlTxt"]
        assert "demo_generated_secret_value_123456" in out["curlTxt"]
        assert '"target_agent": "alice_dev"' in out["curlTxt"]
        assert '"pr_url": "<pr_url>"' in out["curlTxt"]
        assert '"head_sha": "<head_sha>"' in out["curlTxt"]

    monkeypatch.setattr(webui, "ADMIN_BASE", "http://127.0.0.1:9876/")
    hints_scoped = webui._gateway_client_hints(include_host_paths=False)
    hints_admin = webui._gateway_client_hints(include_host_paths=True)
    assert hints_scoped == {
        "gateway_base_url": "http://127.0.0.1:9876",
        "mcp_stdio": {
            "command": "python3",
            "args": ["multi_app.py", "--mcp-stdio"],
        },
    }
    assert hints_admin["gateway_base_url"] == "http://127.0.0.1:9876"
    assert hints_admin["mcp_stdio"]["cwd"] == str(webui.BASE_DIR)
    assert "--mcp-stdio" in hints_admin["mcp_stdio"]["args"]
    assert webui.INDEX_HTML.count("'acl.tokreloaded':") >= 3


def test_webui_gateway_config_reports_live_caller_token_hot_reload(
    tmp_path, monkeypatch
):
    """When upstream /reload reports caller_tokens.reloaded=True, WebUI marks caller_tokens_reloaded=True and token_restart_hint=False."""
    import asyncio as _asyncio

    target = tmp_path / "agents.yaml"
    env_file = tmp_path / ".env"
    target.write_text(
        "agents:\n  - name: dev\n    persona: dev\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "AGENTS_YAML", target)
    monkeypatch.setattr(webui, "ENV_FILE", env_file)

    async def h_up_reload(_req):
        return webui.web.json_response(
            {
                "ok": True,
                "caller_tokens": {
                    "reloaded": True,
                    "active_callers": ["cursor_ide"],
                    "added": ["cursor_ide"],
                    "updated": [],
                    "removed": [],
                },
            }
        )

    async def scenario():
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        upstream = web.Application()
        upstream.router.add_post("/reload", h_up_reload)
        async with TestServer(upstream) as srv:
            monkeypatch.setattr(webui, "ADMIN_BASE", str(srv.make_url("")))
            async with TestClient(TestServer(webui.make_app())) as client:
                resp = await (
                    await client.post(
                        "/api/gateway-config",
                        json={
                            "external_callers": [
                                {
                                    "caller_id": "cursor_ide",
                                    "allowed_agents": ["dev"],
                                    "generate_token": True,
                                }
                            ]
                        },
                    )
                ).json()
                return resp

    out = _asyncio.run(scenario())
    assert out["ok"] is True
    assert out["caller_tokens_reloaded"] is True
    assert out["token_restart_hint"] is False
    assert out["generated_tokens"]["cursor_ide"].startswith("sat_")
