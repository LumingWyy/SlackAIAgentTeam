"""Deployment template must isolate one human's local agent node from another."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]

# These check repository files (compose, Dockerfile, READMEs, env examples),
# which the runtime image does not ship. Skip only inside the image (it sets
# SLACK_AGENT_IMAGE): in a checkout a missing file must fail, not skip.
pytestmark = pytest.mark.skipif(
    os.environ.get("SLACK_AGENT_IMAGE") == "1",
    reason="repository files are not in the image",
)


def _mounts(service: dict) -> set[str]:
    return {str(item) for item in service.get("volumes", [])}


def test_compose_defines_isolated_alice_and_bob_nodes():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    assert {"alice", "bob"} <= set(services)
    alice = services["alice"]
    bob = services["bob"]

    assert "alice" in alice["profiles"]
    assert "bob" in bob["profiles"]
    assert alice["env_file"] != bob["env_file"]
    assert alice["environment"]["AGENT_NODE_ID"] != bob["environment"][
        "AGENT_NODE_ID"
    ]
    assert alice["environment"]["AGENTS_CONFIG"] != bob["environment"][
        "AGENTS_CONFIG"
    ]
    assert alice["ports"] != bob["ports"]
    assert alice["user"] != "root" and bob["user"] != "root"

    alice_mounts = _mounts(alice)
    bob_mounts = _mounts(bob)
    shared_roster = "./roster.yaml:/app/config/roster.yaml:ro"
    assert shared_roster in alice_mounts
    assert shared_roster in bob_mounts
    assert any("alice-state:/app/data" in item for item in alice_mounts)
    assert any("bob-state:/app/data" in item for item in bob_mounts)
    assert not any("bob-" in item for item in alice_mounts)
    assert not any("alice-" in item for item in bob_mounts)
    for owner, mounts in (("alice", alice_mounts), ("bob", bob_mounts)):
        assert any(f"{owner}-codex:" in item for item in mounts)
        assert any(f"{owner}-claude:" in item for item in mounts)
        assert any(f"{owner}-gh:" in item for item in mounts)
        assert any(f"{owner}-workspace:" in item for item in mounts)
        assert any(
            f"{owner}-worktrees:/app/worktrees" in item for item in mounts
        )
        assert (
            services[owner]["environment"]["WORKTREE_ROOT"]
            == "/app/worktrees"
        )
        assert not any(
            f"{owner}-state:/app/worktrees" in item for item in mounts
        )

    assert "alice-worktrees" in compose["volumes"]
    assert "bob-worktrees" in compose["volumes"]


def test_compose_examples_contain_no_shared_or_real_credentials():
    alice = (ROOT / ".env.alice.example").read_text()
    bob = (ROOT / ".env.bob.example").read_text()
    assert alice != bob
    assert "SLACK_AGENT_CONTROL_TOKEN_U01ALICE=" in alice
    assert "SLACK_AGENT_CONTROL_TOKEN_U02BOB=" in bob
    for text in (alice, bob):
        assert "xoxb-" not in text
        assert "xapp-" not in text
        assert "sk-" not in text


def test_runtime_image_contains_auth_modules_and_finishes_non_root():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "control_auth.py" in dockerfile
    assert "transcript_store.py" in dockerfile
    assert "worktree_manager.py" in dockerfile
    assert "/app/worktrees" in dockerfile
    assert "chmod 700 /app/data /app/worktrees" in dockerfile
    assert dockerfile.rfind("USER agent") > dockerfile.rfind("COPY ")


def test_all_readmes_document_thread_worktree_safety_and_lifecycle():
    for name in ("README.md", "README.zh.md", "README.ja.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "thread_worktree" in text
        assert "WORKTREE_ROOT" in text
        assert "git worktree" in text
        assert "unpushed" in text
        assert "branch" in text


def test_all_readmes_document_external_gateway_a2a_mcp_and_webui_export():
    for name in ("README.md", "README.zh.md", "README.ja.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for token in (
            "/.well-known/agent.json",
            "/v1/tasks",
            "X-SAT-Signature-256",
            "--mcp-stdio",
            ".cursor/mcp.json",
            "claude_desktop_config.json",
            "trusted_caller_bots",
            "external_callers",
            "required_inputs",
            "HANDOFF_RESULT",
        ):
            assert token in text, f"{name} missing {token!r}"
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "SLACK_AGENT_CALLER_TOKEN_" in env_example


def test_only_public_ca_certificates_reach_the_image():
    """certs/ may hold a network's root CA; nothing else there enters the build."""
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "certs/*" in ignore and "!certs/*.crt" in ignore
    assert ignore.index("certs/*") < ignore.index("!certs/*.crt")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY certs/ /usr/local/share/ca-certificates/extra/" in dockerfile
    assert "SLACK_AGENT_IMAGE=1" in dockerfile  # what the repo-file tests key their skip on


def test_make_stop_stops_only_this_checkouts_processes(tmp_path):
    """Another clone's multi_app (here: a fake one elsewhere) must keep running."""
    import shutil
    import subprocess
    import sys
    import time

    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "@sh scripts/stop-local.sh run" in makefile
    assert "@sh scripts/stop-local.sh webui" in makefile
    assert "pkill" not in makefile

    checkout, other = tmp_path / "checkout", tmp_path / "other-clone"
    (checkout / "scripts").mkdir(parents=True)
    other.mkdir()
    shutil.copy(ROOT / "scripts" / "stop-local.sh", checkout / "scripts" / "stop-local.sh")
    for folder in (checkout, other):
        (folder / "multi_app.py").write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    mine = subprocess.Popen([sys.executable, "multi_app.py"], cwd=checkout)
    theirs = subprocess.Popen([sys.executable, "multi_app.py"], cwd=other)
    try:
        time.sleep(0.5)
        out = subprocess.run(
            ["sh", str(checkout / "scripts" / "stop-local.sh"), "run"],
            capture_output=True, text=True, timeout=30,
        ).stdout
        assert "stopped multi_app" in out
        assert mine.wait(timeout=10) is not None
        assert theirs.poll() is None  # the other clone's process is untouched
        again = subprocess.run(
            ["sh", str(checkout / "scripts" / "stop-local.sh"), "run"],
            capture_output=True, text=True, timeout=30,
        ).stdout
        assert "multi_app was not running" in again
    finally:
        for proc in (mine, theirs):
            if proc.poll() is None:
                proc.kill()
                proc.wait()
