"""Bounded, symlink-safe per-agent persistent workspace memory (MEMORY.md).

Inspired by Raft's agent workspace ``MEMORY.md`` startup index:
- Each local tool-capable agent has an isolated memory index at
  ``<workspace>/.agent-memory/<agent>/MEMORY.md`` (gitignored alongside
  ``.slack-files/``) and can optionally read a shared ``<workspace>/MEMORY.md``.
- Startup context injection is strictly bounded by line and character budgets
  and scrubs token-shaped secrets before entering model prompts.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

AGENT_MEMORY_DIRNAME = ".agent-memory"
DEFAULT_MEMORY_STARTUP_MAX_CHARS = 3200
DEFAULT_MEMORY_STARTUP_MAX_LINES = 80
ALL_MEMORY_STARTUP_MAX_CHARS = 12_000
ALL_MEMORY_STARTUP_MAX_LINES = 260

_SAFE_AGENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SECRET_PATTERNS = (
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"\bxapp-[A-Za-z0-9-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"SLACK_AGENT_CONTROL_TOKEN_[A-Z0-9_]*\s*=\s*\S+"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
)


def _safe_agent_slug(agent_name: str) -> str:
    slug = _SAFE_AGENT_RE.sub("_", str(agent_name or "").strip()).strip("._")
    return slug or "agent"


def redact_memory_secrets(text: str) -> str:
    """Scrub credential-like tokens before injecting memory into prompts."""
    cleaned = str(text or "")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def agent_memory_file_path(workspace: str, agent_name: str) -> Path | None:
    """Canonical path ``<workspace>/.agent-memory/<agent>/MEMORY.md`` if safe."""
    raw_ws = str(workspace or "").strip()
    if not raw_ws:
        return None
    try:
        ws_root = Path(os.path.expanduser(raw_ws)).resolve()
    except OSError:
        return None
    if not ws_root.is_dir():
        return None
    slug = _safe_agent_slug(agent_name)
    candidate = ws_root / AGENT_MEMORY_DIRNAME / slug / "MEMORY.md"
    parent_check = ws_root / AGENT_MEMORY_DIRNAME
    if parent_check.is_symlink():
        return None
    if candidate.exists() and (
        candidate.is_symlink() or not _is_within_root(candidate, ws_root)
    ):
        return None
    return candidate


def _read_bounded_markdown(
    path: Path,
    *,
    root: Path,
    max_chars: int,
    max_lines: int,
) -> str:
    if not path.is_file() or path.is_symlink():
        return ""
    if not _is_within_root(path, root):
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    redacted = redact_memory_secrets(raw).strip()
    if not redacted:
        return ""
    lines = redacted.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip()
        truncated = True
    if truncated:
        joined += "\n…[MEMORY.md truncated to startup budget]"
    return joined


def _latest_digest_path(agent_dir: Path, ws_root: Path) -> Path | None:
    digest_dir = agent_dir / "digests"
    if not digest_dir.is_dir() or digest_dir.is_symlink():
        return None
    if not _is_within_root(digest_dir, ws_root):
        return None
    try:
        candidates = sorted(
            (
                p
                for p in digest_dir.iterdir()
                if p.suffix == ".md" and p.is_file() and not p.is_symlink()
            ),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return None
    return candidates[0] if candidates else None


def read_startup_memory_block(
    workspace: str,
    agent_name: str,
    *,
    max_chars: int | None = None,
    max_lines: int | None = None,
    include_all_agents: bool = False,
    extra_workspaces: Iterable[str] = (),
) -> str:
    """Read shared ``MEMORY.md`` + agent memory within budget.

    When ``include_all_agents=True`` (``memory_scope: all``), also aggregates
    every sibling local agent's ``MEMORY.md``, ``AGREEMENTS.md``, and latest
    daily digest across the workspace and any distinct ``extra_workspaces``.
    """
    resolved_max_chars = (
        int(max_chars)
        if max_chars is not None
        else (
            ALL_MEMORY_STARTUP_MAX_CHARS
            if include_all_agents
            else DEFAULT_MEMORY_STARTUP_MAX_CHARS
        )
    )
    resolved_max_lines = (
        int(max_lines)
        if max_lines is not None
        else (
            ALL_MEMORY_STARTUP_MAX_LINES
            if include_all_agents
            else DEFAULT_MEMORY_STARTUP_MAX_LINES
        )
    )
    raw_ws = str(workspace or "").strip()
    if not raw_ws or resolved_max_chars <= 0 or resolved_max_lines <= 0:
        return ""
    try:
        ws_root = Path(os.path.expanduser(raw_ws)).resolve()
    except OSError:
        return ""
    if not ws_root.is_dir():
        return ""

    parts: list[str] = []
    seen_files: set[Path] = set()
    remaining_chars = resolved_max_chars
    remaining_lines = resolved_max_lines

    def _append_file(
        label: str,
        path: Path,
        root: Path,
        *,
        char_cap: int | None = None,
        line_cap: int | None = None,
    ) -> None:
        nonlocal remaining_chars, remaining_lines
        if remaining_chars <= 96 or remaining_lines <= 3:
            return
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved in seen_files:
            return
        text = _read_bounded_markdown(
            path,
            root=root,
            max_chars=min(remaining_chars, char_cap or remaining_chars),
            max_lines=min(remaining_lines, line_cap or remaining_lines),
        )
        if not text:
            return
        seen_files.add(resolved)
        parts.append(f"[{label}]\n{text}")
        remaining_chars -= len(text)
        remaining_lines -= len(text.splitlines())

    _append_file(
        "shared MEMORY.md",
        ws_root / "MEMORY.md",
        ws_root,
        char_cap=max(400, resolved_max_chars // 2),
        line_cap=max(15, resolved_max_lines // 2),
    )

    own_slug = _safe_agent_slug(agent_name)
    scoped = agent_memory_file_path(raw_ws, agent_name)
    if scoped is not None:
        _append_file(f"{agent_name} MEMORY.md", scoped, ws_root)
    agreements = agent_agreements_file_path(raw_ws, agent_name)
    if agreements is not None:
        _append_file(f"{agent_name} AGREEMENTS.md", agreements, ws_root)

    if include_all_agents:
        if scoped is not None:
            own_digest = _latest_digest_path(scoped.parent, ws_root)
            if own_digest is not None:
                _append_file(
                    f"{agent_name} digest/{own_digest.name}",
                    own_digest,
                    ws_root,
                    char_cap=1600,
                    line_cap=40,
                )
        roots_to_scan: list[Path] = [ws_root]
        for extra in extra_workspaces:
            raw_extra = str(extra or "").strip()
            if not raw_extra:
                continue
            try:
                extra_root = Path(os.path.expanduser(raw_extra)).resolve()
            except OSError:
                continue
            if extra_root.is_dir() and extra_root not in roots_to_scan:
                roots_to_scan.append(extra_root)

        for scan_root in roots_to_scan:
            if scan_root != ws_root:
                _append_file(
                    f"{scan_root.name}/MEMORY.md",
                    scan_root / "MEMORY.md",
                    scan_root,
                    char_cap=1800,
                    line_cap=45,
                )
            mem_root = scan_root / AGENT_MEMORY_DIRNAME
            if not mem_root.is_dir() or mem_root.is_symlink():
                continue
            if not _is_within_root(mem_root, scan_root):
                continue
            try:
                agent_dirs = sorted(
                    (
                        d
                        for d in mem_root.iterdir()
                        if d.is_dir() and not d.is_symlink()
                    ),
                    key=lambda d: d.name,
                )
            except OSError:
                continue
            for agent_dir in agent_dirs:
                if scan_root == ws_root and agent_dir.name == own_slug:
                    continue
                prefix = (
                    agent_dir.name
                    if scan_root == ws_root
                    else f"{scan_root.name}/{agent_dir.name}"
                )
                _append_file(
                    f"{prefix} MEMORY.md",
                    agent_dir / "MEMORY.md",
                    scan_root,
                    char_cap=1800,
                    line_cap=45,
                )
                _append_file(
                    f"{prefix} AGREEMENTS.md",
                    agent_dir / "AGREEMENTS.md",
                    scan_root,
                    char_cap=1400,
                    line_cap=35,
                )
                latest_digest = _latest_digest_path(agent_dir, scan_root)
                if latest_digest is not None:
                    _append_file(
                        f"{prefix} digest/{latest_digest.name}",
                        latest_digest,
                        scan_root,
                        char_cap=1200,
                        line_cap=30,
                    )

    return "\n\n".join(parts)


def agent_agreements_file_path(workspace: str, agent_name: str) -> Path | None:
    """Canonical path ``<workspace>/.agent-memory/<agent>/AGREEMENTS.md`` if safe."""
    mem_path = agent_memory_file_path(workspace, agent_name)
    if mem_path is None:
        return None
    candidate = mem_path.parent / "AGREEMENTS.md"
    ws_root = Path(os.path.expanduser(str(workspace).strip())).resolve()
    if candidate.exists() and (
        candidate.is_symlink() or not _is_within_root(candidate, ws_root)
    ):
        return None
    return candidate


def append_shared_agreement(
    workspace: str,
    agent_name: str,
    *,
    date_key: str,
    counterparty: str,
    summary: str,
    max_lines: int = 120,
) -> Path | None:
    """Append one secret-redacted consensus bullet into local ``AGREEMENTS.md``."""
    target = agent_agreements_file_path(workspace, agent_name)
    if target is None:
        return None
    cleaned = redact_memory_secrets(" ".join(str(summary or "").split())).strip()
    if not cleaned:
        return None
    cp = str(counterparty or "team").strip()
    line = f"- [{date_key}] ({cp}) {cleaned}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        existing_lines: list[str] = []
        if target.exists():
            existing_lines = [
                ln
                for ln in target.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
        if line in existing_lines:
            return target
        existing_lines.append(line)
        if len(existing_lines) > max_lines:
            existing_lines = existing_lines[-max_lines:]
        target.write_text("\n".join(existing_lines) + "\n", encoding="utf-8")
        return target
    except OSError:
        return None


def write_daily_digest_archive(
    workspace: str,
    agent_name: str,
    *,
    date_key: str,
    markdown_content: str,
) -> Path | None:
    """Persist daily digest markdown under ``.agent-memory/<agent>/digests/``."""
    mem_path = agent_memory_file_path(workspace, agent_name)
    if mem_path is None:
        return None
    safe_date = re.sub(r"[^0-9-]", "", str(date_key or "").strip())
    if not safe_date:
        return None
    ws_root = Path(os.path.expanduser(str(workspace).strip())).resolve()
    digest_dir = mem_path.parent / "digests"
    if digest_dir.is_symlink():
        return None
    target = digest_dir / f"{safe_date}.md"
    if target.exists() and (
        target.is_symlink() or not _is_within_root(target, ws_root)
    ):
        return None
    try:
        digest_dir.mkdir(parents=True, exist_ok=True)
        if not _is_within_root(digest_dir, ws_root):
            return None
        cleaned = redact_memory_secrets(markdown_content)
        target.write_text(cleaned, encoding="utf-8")
        return target
    except OSError:
        return None
