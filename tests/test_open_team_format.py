"""Tests for Raft OpenTeamFormat (openteamformat.org/v1alpha1) bridge."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import team_init
from slack_agent_team.config.open_team_format import (
    OTF_API_VERSION,
    OpenTeamFormatError,
    export_agents_config_to_open_team,
    import_open_team_to_agents_config,
    validate_open_team_dir,
)


def _write_sample_otf_bundle(
    root: Path, *, git_ref: str = "9d2f1ae187231d8199c64b5b762e1bdf2244733d"
) -> Path:
    agent_dir = root / "agents" / "lead-dev"
    skill_dir = agent_dir / ".agents" / "skills" / "code-review"
    claude_dir = agent_dir / ".claude"
    skill_dir.mkdir(parents=True)
    claude_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Code Review Skill\n", encoding="utf-8")
    (claude_dir / "skills").symlink_to("../.agents/skills")
    (agent_dir / "AGENTS.md").write_text(
        "# Lead Dev\n\nImplement clean features and hand off to reviewer.\n",
        encoding="utf-8",
    )
    (agent_dir / "CLAUDE.md").write_text(
        "# Claude Adapter\n\nRead @AGENTS.md as canonical instruction.\n",
        encoding="utf-8",
    )
    (agent_dir / "agent.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": OTF_API_VERSION,
                "kind": "OpenAgent",
                "metadata": {
                    "name": "lead-dev",
                    "displayName": "Lead Dev",
                    "description": "Primary implementation engineer.",
                },
                "spec": {
                    "instruction": {"file": "AGENTS.md"},
                    "runtimeAdapters": {
                        "claude": {
                            "instructionFile": "CLAUDE.md",
                            "skillsDir": ".claude/skills",
                        }
                    },
                    "skills": {
                        "dirs": [".agents/skills"],
                        "refs": [
                            {
                                "name": "frontend-design",
                                "source": {
                                    "type": "github",
                                    "repo": "anthropics/skills",
                                    "ref": git_ref,
                                    "path": "skills/frontend-design",
                                },
                            }
                        ],
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "team.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": OTF_API_VERSION,
                "kind": "OpenTeam",
                "metadata": {
                    "name": "core-squad",
                    "displayName": "Core Squad",
                    "description": "Core engineering squad.",
                },
                "spec": {
                    "agents": [
                        {
                            "name": "lead-dev",
                            "path": "agents/lead-dev/agent.yaml",
                            "description": "Primary implementation engineer.",
                        }
                    ],
                    "channels": [
                        {
                            "name": "core-squad",
                            "displayName": "Core Squad",
                            "visibility": "private",
                            "members": [{"ref": "agent:lead-dev", "role": "member"}],
                            "initialMessages": [
                                {"author": "agent:lead-dev", "body": "Ready."}
                            ],
                        }
                    ],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return root


def test_validate_and_roundtrip_open_team_format(tmp_path: Path):
    bundle = _write_sample_otf_bundle(tmp_path / "sample-otf")
    res = validate_open_team_dir(bundle, strict=True)
    assert res.team_name == "core-squad"
    assert res.agent_names == ("lead-dev",)
    assert res.warnings == ()

    imported = import_open_team_to_agents_config(
        bundle, workspace_root=tmp_path / "ws"
    )
    assert len(imported["agents"]) == 1
    dev_entry = imported["agents"][0]
    assert dev_entry["name"] == "lead_dev"
    assert dev_entry["card"] == "Primary implementation engineer."
    assert "Implement clean features" in dev_entry["persona"]
    assert set(dev_entry["skills"]) == {"code-review", "frontend-design"}

    # Export via CLI and re-validate strictly!
    agents_yaml = tmp_path / "agents.imported.yaml"
    agents_yaml.write_text(yaml.safe_dump(imported, sort_keys=False), encoding="utf-8")
    exported_dir = tmp_path / "exported-otf"
    assert (
        team_init.main(
            [
                "export-otf",
                str(agents_yaml),
                "--out",
                str(exported_dir),
                "--team-name",
                "re-exported-squad",
            ]
        )
        == 0
    )
    revalidated = validate_open_team_dir(exported_dir, strict=True)
    assert revalidated.team_name == "re-exported-squad"
    assert revalidated.agent_names == ("lead-dev",)

    # Import via CLI
    cli_imported = tmp_path / "cli-agents.yaml"
    assert (
        team_init.main(
            ["import-otf", str(exported_dir), "--out", str(cli_imported)]
        )
        == 0
    )
    assert cli_imported.is_file()


def test_open_team_format_rejects_branch_ref_in_strict_and_notes_or_symlink_claude(
    tmp_path: Path,
):
    branch_bundle = _write_sample_otf_bundle(
        tmp_path / "branch-otf", git_ref="main"
    )
    warn_res = validate_open_team_dir(branch_bundle, strict=False)
    assert len(warn_res.warnings) == 1
    with pytest.raises(OpenTeamFormatError, match="non-pinned branch ref"):
        validate_open_team_dir(branch_bundle, strict=True)

    # Reject notes/ directory per OpenTeamFormat v1alpha1 spec
    (branch_bundle / "agents" / "lead-dev" / "notes").mkdir()
    with pytest.raises(OpenTeamFormatError, match="notes"):
        validate_open_team_dir(branch_bundle)

    # Reject symlinked CLAUDE.md
    sym_bundle = _write_sample_otf_bundle(tmp_path / "sym-otf")
    claude_md = sym_bundle / "agents" / "lead-dev" / "CLAUDE.md"
    claude_md.unlink()
    claude_md.symlink_to("AGENTS.md")
    with pytest.raises(OpenTeamFormatError, match="not a symlink"):
        validate_open_team_dir(sym_bundle)
