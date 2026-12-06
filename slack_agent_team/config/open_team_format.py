"""Raft OpenTeamFormat (openteamformat.org/v1alpha1) validator, importer & exporter.

Bridges SlackAIAgentTeam with Raft's portable OpenTeamFormat ecosystem:
- ``validate_open_team_dir``: verifies ``OpenTeam`` & ``OpenAgent`` manifests,
  instruction files, ``CLAUDE.md`` adapter (real file referencing ``@AGENTS.md``),
  skill roots/refs, and channel member references.
- ``import_open_team_to_agents_config``: imports a portable ``OpenTeam`` bundle
  into a credential-free ``agents.yaml`` mapping.
- ``export_agents_config_to_open_team``: exports ``agents.yaml`` into a clean,
  secret-free ``openteamformat.org/v1alpha1`` bundle ready to share across Raft
  and SlackAIAgentTeam workspaces.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

OTF_API_VERSION = "openteamformat.org/v1alpha1"
_OTF_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class OpenTeamFormatError(RuntimeError):
    """Raised when an OpenTeamFormat bundle fails schema or semantic validation."""


@dataclass(frozen=True)
class OpenTeamValidationResult:
    team_name: str
    agent_names: tuple[str, ...]
    warnings: tuple[str, ...] = ()


@dataclass
class _LoadedOpenAgent:
    name: str
    display_name: str
    description: str
    instruction_text: str
    package_dir: Path
    local_skills: list[str] = field(default_factory=list)


def _is_safe_relpath(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return False
    parts = Path(raw).parts
    return ".." not in parts


def _otf_slug(raw_name: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", raw_name.strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug or not slug[0].isalnum():
        slug = f"agent-{slug}" if slug else "agent"
    return slug


def _slack_agent_slug(otf_name: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", otf_name.strip().lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"a_{slug}" if slug else "agent"
    return slug[:16]


def _read_yaml(path: Path, *, label: str) -> dict[str, Any]:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise OpenTeamFormatError(f"cannot read {label} {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise OpenTeamFormatError(f"invalid YAML in {label} {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise OpenTeamFormatError(f"{label} {path} must be a YAML mapping")
    return loaded


def _validate_open_agent(
    manifest_path: Path, *, strict: bool = False
) -> tuple[_LoadedOpenAgent, list[str]]:
    warnings: list[str] = []
    pkg_dir = manifest_path.parent
    raw = _read_yaml(manifest_path, label="OpenAgent")

    if raw.get("apiVersion") != OTF_API_VERSION:
        raise OpenTeamFormatError(
            f"{manifest_path}: apiVersion must be {OTF_API_VERSION!r}"
        )
    if raw.get("kind") != "OpenAgent":
        raise OpenTeamFormatError(f"{manifest_path}: kind must be 'OpenAgent'")
    metadata = raw.get("metadata")
    if not isinstance(metadata, dict):
        raise OpenTeamFormatError(f"{manifest_path}: metadata is required")
    name = str(metadata.get("name") or "")
    display_name = str(metadata.get("displayName") or "").strip()
    description = str(metadata.get("description") or "").strip()
    if not _OTF_NAME_RE.fullmatch(name):
        raise OpenTeamFormatError(
            f"{manifest_path}: invalid metadata.name {name!r}"
        )
    if not display_name or not description:
        raise OpenTeamFormatError(
            f"{manifest_path}: metadata.displayName and description are required"
        )

    spec = raw.get("spec")
    if not isinstance(spec, dict):
        raise OpenTeamFormatError(f"{manifest_path}: spec is required")
    if "notes" in spec or (pkg_dir / "notes").exists():
        raise OpenTeamFormatError(
            f"{manifest_path}: OpenAgent packages must not include notes/ or spec.notes"
        )

    instruction_cfg = spec.get("instruction")
    if not isinstance(instruction_cfg, dict) or not _is_safe_relpath(
        instruction_cfg.get("file")
    ):
        raise OpenTeamFormatError(
            f"{manifest_path}: spec.instruction.file must be a relative path"
        )
    instruction_path = pkg_dir / str(instruction_cfg["file"])
    if not instruction_path.is_file():
        raise OpenTeamFormatError(
            f"{manifest_path}: instruction file {instruction_path} does not exist"
        )
    instruction_text = instruction_path.read_text(encoding="utf-8").strip()

    adapters = spec.get("runtimeAdapters") or {}
    if not isinstance(adapters, dict):
        raise OpenTeamFormatError(
            f"{manifest_path}: spec.runtimeAdapters must be a mapping"
        )
    if "claude" in adapters:
        claude_cfg = adapters["claude"]
        if not isinstance(claude_cfg, dict):
            raise OpenTeamFormatError(
                f"{manifest_path}: runtimeAdapters.claude must be a mapping"
            )
        inst_rel = claude_cfg.get("instructionFile")
        skills_rel = claude_cfg.get("skillsDir")
        if not _is_safe_relpath(inst_rel) or not _is_safe_relpath(skills_rel):
            raise OpenTeamFormatError(
                f"{manifest_path}: claude adapter paths must be relative"
            )
        claude_md = pkg_dir / str(inst_rel)
        if claude_md.is_symlink() or not claude_md.is_file():
            raise OpenTeamFormatError(
                f"{manifest_path}: {inst_rel} must be a real Markdown file, not a symlink"
            )
        claude_body = claude_md.read_text(encoding="utf-8")
        if f"@{instruction_cfg['file']}" not in claude_body:
            raise OpenTeamFormatError(
                f"{manifest_path}: {inst_rel} must reference @{instruction_cfg['file']}"
            )

    skills_cfg = spec.get("skills")
    if not isinstance(skills_cfg, dict) or not (
        skills_cfg.get("dirs") or skills_cfg.get("refs")
    ):
        raise OpenTeamFormatError(
            f"{manifest_path}: spec.skills must declare dirs and/or refs"
        )
    discovered_skills: list[str] = []
    for rel_dir in skills_cfg.get("dirs") or []:
        if not _is_safe_relpath(rel_dir):
            raise OpenTeamFormatError(
                f"{manifest_path}: invalid skills.dirs entry {rel_dir!r}"
            )
        skill_root = pkg_dir / str(rel_dir)
        if skill_root.is_dir():
            for child in sorted(skill_root.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    discovered_skills.append(child.name)

    for ref_entry in skills_cfg.get("refs") or []:
        if not isinstance(ref_entry, dict):
            raise OpenTeamFormatError(
                f"{manifest_path}: each skills.refs entry must be a mapping"
            )
        ref_name = str(ref_entry.get("name") or "")
        source = ref_entry.get("source")
        if not _OTF_NAME_RE.fullmatch(ref_name) or not isinstance(source, dict):
            raise OpenTeamFormatError(
                f"{manifest_path}: invalid skills.refs entry {ref_name!r}"
            )
        repo = str(source.get("repo") or "")
        git_ref = str(source.get("ref") or "").strip()
        sub_path = source.get("path")
        if (
            source.get("type") != "github"
            or not _GITHUB_REPO_RE.fullmatch(repo)
            or not git_ref
            or not _is_safe_relpath(sub_path)
        ):
            raise OpenTeamFormatError(
                f"{manifest_path}: invalid GitHub skill source on {ref_name!r}"
            )
        if not _COMMIT_SHA_RE.fullmatch(git_ref) and not git_ref.startswith("v"):
            msg = (
                f"{manifest_path}: skill ref {ref_name!r} uses non-pinned "
                f"branch ref {git_ref!r}"
            )
            if strict:
                raise OpenTeamFormatError(msg)
            warnings.append(msg)
        discovered_skills.append(ref_name)

    return (
        _LoadedOpenAgent(
            name=name,
            display_name=display_name,
            description=description,
            instruction_text=instruction_text,
            package_dir=pkg_dir,
            local_skills=sorted(set(discovered_skills)),
        ),
        warnings,
    )


def _load_open_team(
    team_dir: Path, *, strict: bool = False
) -> tuple[dict[str, Any], list[_LoadedOpenAgent], list[str]]:
    manifest = (
        team_dir if team_dir.is_file() else team_dir / "team.yaml"
    ).resolve()
    root_dir = manifest.parent
    raw = _read_yaml(manifest, label="OpenTeam")

    if raw.get("apiVersion") != OTF_API_VERSION:
        raise OpenTeamFormatError(
            f"{manifest}: apiVersion must be {OTF_API_VERSION!r}"
        )
    if raw.get("kind") != "OpenTeam":
        raise OpenTeamFormatError(f"{manifest}: kind must be 'OpenTeam'")
    metadata = raw.get("metadata")
    if not isinstance(metadata, dict):
        raise OpenTeamFormatError(f"{manifest}: metadata is required")
    team_name = str(metadata.get("name") or "")
    if not _OTF_NAME_RE.fullmatch(team_name):
        raise OpenTeamFormatError(
            f"{manifest}: invalid metadata.name {team_name!r}"
        )

    spec = raw.get("spec")
    if not isinstance(spec, dict):
        raise OpenTeamFormatError(f"{manifest}: spec is required")
    agents_list = spec.get("agents")
    if not isinstance(agents_list, list) or not agents_list:
        raise OpenTeamFormatError(f"{manifest}: spec.agents must be non-empty")

    loaded_agents: list[_LoadedOpenAgent] = []
    warnings: list[str] = []
    seen_names: set[str] = set()
    for item in agents_list:
        if not isinstance(item, dict):
            raise OpenTeamFormatError(f"{manifest}: agent ref must be a mapping")
        if "id" in item:
            raise OpenTeamFormatError(
                f"{manifest}: spec.agents[] must use 'name', not 'id'"
            )
        ref_name = str(item.get("name") or "")
        rel_path = item.get("path")
        desc = str(item.get("description") or "").strip()
        if (
            not _OTF_NAME_RE.fullmatch(ref_name)
            or not _is_safe_relpath(rel_path)
            or not desc
        ):
            raise OpenTeamFormatError(
                f"{manifest}: agent entry {ref_name!r} requires name, path, and description"
            )
        if ref_name in seen_names:
            raise OpenTeamFormatError(
                f"{manifest}: duplicate agent reference {ref_name!r}"
            )
        seen_names.add(ref_name)
        agent_manifest = (root_dir / str(rel_path)).resolve()
        try:
            agent_manifest.relative_to(root_dir)
        except ValueError as exc:
            raise OpenTeamFormatError(
                f"{manifest}: agent path escapes bundle root: {rel_path}"
            ) from exc
        loaded, agent_warnings = _validate_open_agent(
            agent_manifest, strict=strict
        )
        if loaded.name != ref_name:
            raise OpenTeamFormatError(
                f"{manifest}: ref name {ref_name!r} != OpenAgent metadata.name {loaded.name!r}"
            )
        loaded_agents.append(loaded)
        warnings.extend(agent_warnings)

    for channel in spec.get("channels") or []:
        if not isinstance(channel, dict):
            raise OpenTeamFormatError(f"{manifest}: channel must be a mapping")
        if "id" in channel:
            raise OpenTeamFormatError(
                f"{manifest}: spec.channels[] must use 'name', not 'id'"
            )
        ch_name = str(channel.get("name") or "")
        if not _OTF_NAME_RE.fullmatch(ch_name):
            raise OpenTeamFormatError(
                f"{manifest}: invalid channel name {ch_name!r}"
            )
        for member in channel.get("members") or []:
            ref = str((member or {}).get("ref") or "")
            if ref.startswith("agent:"):
                target = ref.removeprefix("agent:")
                if target not in seen_names:
                    raise OpenTeamFormatError(
                        f"{manifest}: channel {ch_name!r} references unknown agent {target!r}"
                    )
        for msg in channel.get("initialMessages") or []:
            author = str((msg or {}).get("author") or "")
            if author.startswith("agent:"):
                target = author.removeprefix("agent:")
                if target not in seen_names:
                    raise OpenTeamFormatError(
                        f"{manifest}: initialMessages references unknown agent {target!r}"
                    )

    return raw, loaded_agents, warnings


def validate_open_team_dir(
    team_dir: str | Path, *, strict: bool = False
) -> OpenTeamValidationResult:
    """Validate an OpenTeamFormat directory or ``team.yaml`` file."""
    raw, loaded_agents, warnings = _load_open_team(
        Path(team_dir), strict=strict
    )
    return OpenTeamValidationResult(
        team_name=str(raw["metadata"]["name"]),
        agent_names=tuple(a.name for a in loaded_agents),
        warnings=tuple(warnings),
    )


def import_open_team_to_agents_config(
    team_dir: str | Path,
    *,
    workspace_root: str | Path | None = None,
    default_runtime: str = "claude",
    reply_language: str = "中文",
    strict: bool = False,
) -> dict[str, Any]:
    """Import an OpenTeamFormat bundle into a credential-free ``agents.yaml`` dict."""
    _raw, loaded_agents, _warnings = _load_open_team(
        Path(team_dir), strict=strict
    )
    ws_base = (
        Path(workspace_root).expanduser()
        if workspace_root is not None
        else None
    )
    used_slugs: set[str] = set()
    agents_out: list[dict[str, Any]] = []
    for index, item in enumerate(loaded_agents):
        base_slug = _slack_agent_slug(item.name)
        slug = base_slug
        suffix = 2
        while slug in used_slugs:
            slug = f"{base_slug[:13]}_{suffix}"
            suffix += 1
        used_slugs.add(slug)

        workspace = (
            str(ws_base / slug)
            if ws_base is not None
            else str(item.package_dir)
        )
        entry: dict[str, Any] = {
            "name": slug,
            "optional": index >= 2,
            "card": item.description[:380],
            "persona": item.instruction_text,
            "workspace": workspace,
            "runtime": default_runtime,
        }
        if item.local_skills:
            entry["skills"] = item.local_skills
        agents_out.append(entry)

    return {
        "budget": {"max_agent_rounds": 12},
        "github": {"repo": ""},
        "defaults": {
            "allowed_tools": [
                "Read",
                "Glob",
                "Grep",
                "WebSearch",
                "Edit",
                "Write",
                "Bash",
            ],
            "max_turns": 25,
            "context_rollover_tokens": 60000,
            "reply_language": reply_language,
        },
        "agents": agents_out,
    }


def export_agents_config_to_open_team(
    agents_yaml_path: str | Path,
    out_dir: str | Path,
    *,
    team_name: str = "slack-agent-team",
    display_name: str = "Slack AI Agent Team",
    description: str = "Multi-agent collaboration team exported from SlackAIAgentTeam.",
) -> list[Path]:
    """Export ``agents.yaml`` into a portable, secret-free OpenTeamFormat bundle."""
    src_path = Path(agents_yaml_path).expanduser()
    raw = _read_yaml(src_path, label="agents config")
    entries = raw.get("agents") or []
    if not isinstance(entries, list) or not entries:
        raise OpenTeamFormatError("agents config contains no agents")

    bundle_root = Path(out_dir).expanduser().resolve()
    bundle_root.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    team_slug = _otf_slug(team_name)
    team_agents_refs: list[dict[str, Any]] = []
    channel_members: list[dict[str, str]] = []
    seen_otf_names: set[str] = set()

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("name") or "").strip()
        if not raw_name:
            continue
        otf_name = _otf_slug(raw_name)
        if otf_name in seen_otf_names:
            raise OpenTeamFormatError(f"duplicate exported agent name {otf_name}")
        seen_otf_names.add(otf_name)

        persona = str(entry.get("persona") or "").strip() or (
            f"You are the {raw_name} agent."
        )
        first_line = next(
            (ln.strip() for ln in persona.splitlines() if ln.strip()),
            f"{raw_name} agent",
        )
        card_desc = str(entry.get("card") or "").strip() or first_line[:200]
        agent_display = raw_name.replace("_", " ").replace("-", " ").title()

        pkg_dir = bundle_root / "agents" / otf_name
        skills_dir = pkg_dir / ".agents" / "skills"
        claude_dir = pkg_dir / ".claude"
        skills_dir.mkdir(parents=True, exist_ok=True)
        claude_dir.mkdir(parents=True, exist_ok=True)

        agents_md = pkg_dir / "AGENTS.md"
        agents_md.write_text(
            f"# {agent_display}\n\n{persona}\n", encoding="utf-8"
        )
        written.append(agents_md)

        claude_md = pkg_dir / "CLAUDE.md"
        claude_md.write_text(
            "# Claude Adapter\n\n"
            "Read @AGENTS.md as the canonical instruction for this agent.\n\n"
            "Skills are defined in @.agents/skills/. If `.claude/skills` exists, "
            "it is a runtime adapter pointing to the same skill source.\n",
            encoding="utf-8",
        )
        written.append(claude_md)

        claude_skills_link = claude_dir / "skills"
        if not claude_skills_link.exists() and not claude_skills_link.is_symlink():
            os.symlink("../.agents/skills", claude_skills_link)

        agent_manifest_data: dict[str, Any] = {
            "apiVersion": OTF_API_VERSION,
            "kind": "OpenAgent",
            "metadata": {
                "name": otf_name,
                "displayName": agent_display,
                "description": card_desc,
            },
            "spec": {
                "instruction": {"file": "AGENTS.md"},
                "runtimeAdapters": {
                    "claude": {
                        "instructionFile": "CLAUDE.md",
                        "skillsDir": ".claude/skills",
                    }
                },
                "skills": {"dirs": [".agents/skills"]},
            },
        }
        agent_yaml = pkg_dir / "agent.yaml"
        agent_yaml.write_text(
            yaml.safe_dump(
                agent_manifest_data, sort_keys=False, allow_unicode=True
            ),
            encoding="utf-8",
        )
        written.append(agent_yaml)

        team_agents_refs.append(
            {
                "name": otf_name,
                "path": f"agents/{otf_name}/agent.yaml",
                "description": card_desc,
            }
        )
        channel_members.append({"ref": f"agent:{otf_name}", "role": "member"})

    team_manifest_data: dict[str, Any] = {
        "apiVersion": OTF_API_VERSION,
        "kind": "OpenTeam",
        "metadata": {
            "name": team_slug,
            "displayName": display_name,
            "description": description,
        },
        "spec": {
            "agents": team_agents_refs,
            "channels": [
                {
                    "name": team_slug,
                    "displayName": display_name,
                    "visibility": "private",
                    "description": f"Main collaboration channel for {display_name}.",
                    "members": channel_members,
                }
            ],
        },
    }
    team_yaml = bundle_root / "team.yaml"
    team_yaml.write_text(
        yaml.safe_dump(
            team_manifest_data, sort_keys=False, allow_unicode=True
        ),
        encoding="utf-8",
    )
    written.append(team_yaml)
    return written
