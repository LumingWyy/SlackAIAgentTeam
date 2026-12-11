"""Constructed Wake Context & cross-runtime session recycling.

Modeled on Raft's ``wakeSessionRecycle.ts`` (Constructed Initial Context):
- When a session starts fresh (cold wake, runtime switch, or rollover),
  ``build_constructed_wake_briefing`` composes:
    1. Bounded durable workspace ``MEMORY.md`` index (when enabled/present),
    2. Prior session rollover / handoff summary,
    3. Held-draft hint if the agent's previous reply in this thread was
       withdrawn by a freshness interrupt.
- ``synthesize_deterministic_briefing`` enables zero-API rollover continuity
  for ``codex`` and ``openai`` runtimes (not just Claude!) by distilling recent
  authoritative messages, PR/issue links, and decisions within 800 chars.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

from slack_agent_team.contracts import ConstructedWakeBriefing, HeldDraft
from slack_agent_team.memory.workspace_memory import (
    DEFAULT_MEMORY_STARTUP_MAX_CHARS,
    DEFAULT_MEMORY_STARTUP_MAX_LINES,
    read_startup_memory_block,
    redact_memory_secrets,
)

_URL_RE = re.compile(r"https://github\.com/[^\s<>()]+")
_ISSUE_REF_RE = re.compile(r"(?<![A-Za-z0-9])#[0-9]{1,6}\b")


def resolve_locale(reply_language: str) -> str:
    """Normalize free-form ``reply_language`` into ``zh`` / ``en`` / ``ja``."""
    raw = str(reply_language or "").strip().lower()
    if any(
        token in raw
        for token in ("中", "zh", "chinese", "简体", "繁體", "繁体")
    ):
        return "zh"
    if any(token in raw for token in ("en", "english", "英")):
        return "en"
    return "ja"


def synthesize_deterministic_briefing(
    messages: Sequence[dict[str, Any]],
    *,
    agent_name: str,
    prior_summary: str = "",
    max_chars: int = 800,
) -> str:
    """Build a deterministic <=800-char continuation summary from thread facts.

    Used when recycling non-Claude runtimes (or when provider summarization is
    unavailable) so rollover never drops key URLs, issue numbers, or goals.
    """
    urls: list[str] = []
    refs: list[str] = []
    excerpts: list[str] = []

    for msg in messages[-12:]:
        text = redact_memory_secrets(str(msg.get("text") or "")).strip()
        if not text or text.startswith(("[guest]", "[feed]")):
            continue
        for url in _URL_RE.findall(text):
            if url not in urls:
                urls.append(url)
        for ref in _ISSUE_REF_RE.findall(text):
            if ref not in refs:
                refs.append(ref)
        first_line = next(
            (ln.strip() for ln in text.splitlines() if ln.strip()), ""
        )
        if first_line:
            excerpts.append(first_line[:140])

    sections: list[str] = []
    clean_prior = redact_memory_secrets(prior_summary).strip()
    if clean_prior:
        sections.append(clean_prior[:260])
    if urls:
        sections.append("Links: " + ", ".join(urls[-4:]))
    if refs:
        sections.append("Refs: " + ", ".join(refs[-6:]))
    if excerpts:
        sections.append(
            f"Recent ({agent_name}): " + " | ".join(excerpts[-4:])
        )
    combined = "\n".join(sections).strip()
    if len(combined) > max_chars:
        combined = combined[: max_chars - 1].rstrip() + "…"
    return combined


def format_held_draft_hint(
    draft: HeldDraft | None, *, locale: str = "ja"
) -> str:
    """Format a safe continuation hint from a previously held draft."""
    if draft is None:
        return ""
    preview = redact_memory_secrets(draft.content).strip()
    if len(preview) > 600:
        preview = preview[:600].rstrip() + "…"
    headers = {
        "zh": (
            "(提示: 上一轮草稿因线程并发新消息被新鲜度门控暂存；"
            "请结合最新上下文决定复用、修订或忽略该草稿):"
        ),
        "en": (
            "(Note: Your previous draft in this thread was held due to "
            "newer messages; reuse, revise, or discard as appropriate):"
        ),
    }
    header = headers.get(
        locale,
        "(参考: 前ターンの下書きは新着メッセージにより保留されました。"
        "最新文脈に合わせて再利用・修正・破棄を判断してください):",
    )
    return f"{header}\n{preview}"


def build_constructed_wake_briefing(
    *,
    agent_name: str,
    workspace: str = "",
    supports_local_tools: bool = True,
    summary: str = "",
    held_draft: HeldDraft | None = None,
    reply_language: str = "日本語",
    reason: str = "cold_wake",
    memory_max_chars: int | None = None,
    memory_max_lines: int | None = None,
    memory_scope: str = "own",
    extra_workspaces: Iterable[str] = (),
    ledger_block: str = "",
) -> ConstructedWakeBriefing:
    """Compose Raft-style Constructed Initial Context for a fresh wake."""
    locale = resolve_locale(reply_language)
    include_all = str(memory_scope or "own").strip().lower() == "all"
    memory_block = (
        read_startup_memory_block(
            workspace,
            agent_name,
            max_chars=memory_max_chars,
            max_lines=memory_max_lines,
            include_all_agents=include_all,
            extra_workspaces=extra_workspaces,
        )
        if supports_local_tools and workspace
        else ""
    )
    clean_ledger = redact_memory_secrets(ledger_block).strip()
    if clean_ledger:
        memory_block = (
            f"{memory_block}\n\n[team interaction ledger]\n{clean_ledger}"
            if memory_block
            else f"[team interaction ledger]\n{clean_ledger}"
        )
    summary_block = redact_memory_secrets(summary).strip()
    draft_hint = format_held_draft_hint(held_draft, locale=locale)
    total_chars = len(memory_block) + len(summary_block) + len(draft_hint)
    return ConstructedWakeBriefing(
        reason=reason,
        memory_block=memory_block,
        summary_block=summary_block,
        held_draft_hint=draft_hint,
        estimated_tokens=max(0, total_chars // 4),
    )
