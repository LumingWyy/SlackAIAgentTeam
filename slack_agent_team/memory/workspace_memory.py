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
from pathlib import Path

AGENT_MEMORY_DIRNAME = ".agent-memory"
DEFAULT_MEMORY_STARTUP_MAX_CHARS = 3200
DEFAULT_MEMORY_STARTUP_MAX_LINES = 80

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


def read_startup_memory_block(
    workspace: str,
    agent_name: str,
    *,
    max_chars: int = DEFAULT_MEMORY_STARTUP_MAX_CHARS,
    max_lines: int = DEFAULT_MEMORY_STARTUP_MAX_LINES,
) -> str:
    """Read shared ``MEMORY.md`` + agent-scoped ``MEMORY.md`` within budget."""
    raw_ws = str(workspace or "").strip()
    if not raw_ws or max_chars <= 0 or max_lines <= 0:
        return ""
    try:
        ws_root = Path(os.path.expanduser(raw_ws)).resolve()
    except OSError:
        return ""
    if not ws_root.is_dir():
        return ""

    parts: list[str] = []
    remaining_chars = int(max_chars)
    remaining_lines = int(max_lines)

    shared = ws_root / "MEMORY.md"
    shared_text = _read_bounded_markdown(
        shared,
        root=ws_root,
        max_chars=min(remaining_chars, max(400, remaining_chars // 2)),
        max_lines=min(remaining_lines, max(15, remaining_lines // 2)),
    )
    if shared_text:
        parts.append(f"[shared MEMORY.md]\n{shared_text}")
        remaining_chars -= len(shared_text)
        remaining_lines -= len(shared_text.splitlines())

    scoped = agent_memory_file_path(raw_ws, agent_name)
    if scoped is not None and remaining_chars > 128 and remaining_lines > 4:
        scoped_text = _read_bounded_markdown(
            scoped,
            root=ws_root,
            max_chars=remaining_chars,
            max_lines=remaining_lines,
        )
        if scoped_text:
            parts.append(f"[{agent_name} MEMORY.md]\n{scoped_text}")

    return "\n\n".join(parts)
