"""Adaptive task-difficulty analyzer and dynamic model/effort router.

Evaluates incoming Slack instructions, structured handoffs, patrol issues, and
post-time freshness rechecks to classify task complexity into four tiers
(``easy``, ``medium``, ``hard``, ``extreme``), then resolves the optimal
provider model and reasoning effort per runtime (``claude``, ``codex``,
``openai``) when ``auto_routing`` is enabled.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, replace
from typing import Any, Literal

from slack_agent_team.runtime.drivers import (
    ALL_EFFORTS,
    CLAUDE_EFFORTS,
    CODEX_EFFORTS,
    DEFAULT_OPENAI_MODEL,
    OPENAI_EFFORTS,
)

DifficultyLevel = Literal["easy", "medium", "hard", "extreme"]

DIFFICULTY_LEVELS: tuple[DifficultyLevel, ...] = (
    "easy",
    "medium",
    "hard",
    "extreme",
)

_TIER_ALIASES: dict[str, DifficultyLevel] = {
    "easy": "easy",
    "light": "easy",
    "low": "easy",
    "trivial": "easy",
    "simple": "easy",
    "简单": "easy",
    "低": "easy",
    "軽量": "easy",
    "medium": "medium",
    "standard": "medium",
    "normal": "medium",
    "中": "medium",
    "中等": "medium",
    "标准": "medium",
    "標準": "medium",
    "hard": "hard",
    "deep": "hard",
    "high": "hard",
    "complex": "hard",
    "高": "hard",
    "困难": "hard",
    "复杂": "hard",
    "難": "hard",
    "extreme": "extreme",
    "xhigh": "extreme",
    "max": "extreme",
    "critical": "extreme",
    "极高": "extreme",
    "攻坚": "extreme",
    "極高": "extreme",
}

_RUNTIME_NAMES: frozenset[str] = frozenset({"claude", "codex", "openai"})

DEFAULT_TIER_EFFORTS: dict[DifficultyLevel, str] = {
    "easy": "low",
    "medium": "medium",
    "hard": "high",
    "extreme": "xhigh",
}

DEFAULT_CLAUDE_TIER_MODELS: dict[DifficultyLevel, str] = {
    "easy": "haiku",
    "medium": "sonnet",
    "hard": "opus",
    "extreme": "opus",
}

# Explicit inline override tag: e.g. [difficulty:hard], [tier:easy], [难度:极高]
_EXPLICIT_TIER_TAG_RE = re.compile(
    r"[\[\(【]\s*(?:difficulty|tier|难度|難易度)\s*[:=：]\s*"
    r"([A-Za-z\u4e00-\u9fff\u3040-\u30ff]+)\s*[\]\)】]",
    re.IGNORECASE,
)

_PROMPT_INSTRUCTION_SPLIT_RE = re.compile(
    r"(?:次の依頼に対応してください:|[^\n]*からの新しい依頼:)\n",
)
_PROMPT_TRAILING_REMINDER_RE = re.compile(
    r"\n(?:\(リマインド:.*|共有ファイル\(一時保存。.*)\Z",
    re.DOTALL,
)

_FENCE_BLOCK_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_FILE_PATH_RE = re.compile(
    r"(?:^|[\s`'\"(])(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8}\b"
    r"|\b[\w.-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|kt|swift|cpp|c|h|sql|yaml|yml|toml|json|sh)\b"
)
_ISSUE_OR_PR_REF_RE = re.compile(
    r"(?:#\d+\b|/pull/\d+\b|/issues/\d+\b|\bPR\s*#?\d+\b)",
    re.IGNORECASE,
)
_LIST_STEP_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+\S")

_STACK_TRACE_RE = re.compile(
    r"Traceback \(most recent call last\)"
    r"|\b(?:[A-Za-z]+Error|[A-Za-z]+Exception|Segmentation fault|SEGFAULT|panic:)\b"
    r"|\bFAILED\s+\S+::\S+"
    r"|at\s+[\w.$]+\s*\([^()\n]+:\d+:\d+\)"
    r"|File\s+\"[^\"]+\",\s+line\s+\d+",
)

_TRIVIAL_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello|hey|ping|status|thanks|thank you|ok|okay|lgtm"
    r"|你好|在吗|在不在|谢谢|收到|测试一下|看看状态"
    r"|こんにちは|お疲れ様|ありがとう|テスト|状態確認)[!！?？。.\s]*$",
    re.IGNORECASE,
)

_LIGHT_TASK_RE = re.compile(
    r"\b(?:typo|typos|spelling|rename|comment|docstring|readme|changelog"
    r"|translate|translation|summarize|summary|tldr|tl;dr|format|formatting)\b"
    r"|错别字|拼写|润色|翻译|总结一下|简单总结|概括一下|改个名|重命名|加个注释|排个版"
    r"|誤字|タイポ|翻訳|要約|リネーム|コメント追加",
    re.IGNORECASE,
)

_MEDIUM_TASK_RE = re.compile(
    r"\b(?:implement|feature|bug|fix|bugfix|test|pytest|unittest|review|diff"
    r"|endpoint|api|handler|config|schema|dockerfile|cli|refactor\s+small)\b"
    r"|实现|新增|添加功能|修复|修一下|报错|单元测试|补测试|代码审查|评审|接口|配置"
    r"|実装|機能追加|バグ修正|修正して|テスト追加|コードレビュー",
    re.IGNORECASE,
)

_HARD_ARCH_RE = re.compile(
    r"\b(?:architect|architecture|redesign|refactor|refactoring|modularize"
    r"|decouple|migration|distributed|consensus|raft|kernel|protocol"
    r"|multi-agent|orchestration|state\s+machine|end-to-end)\b"
    r"|架构|重构|重新设计|模块化|解耦|迁移|分布式|状态机|多智能体|全链路|底层引擎|深度优化"
    r"|アーキテクチャ|リファクタリング|再設計|モジュール化|分散|状態機械|抜本的",
    re.IGNORECASE,
)

_HARD_CONCURRENCY_DEBUG_RE = re.compile(
    r"\b(?:concurrency|concurrent|race\s+condition|deadlock|livelock|starvation"
    r"|memory\s+leak|flaky|idempotent|idempotency|atomic|atomicity|transaction"
    r"|isolation|cas|compare-and-swap|root\s+cause|heisenbug|bisect)\b"
    r"|并发|竞态|死锁|内存泄漏|偶现|幂等|原子性|事务隔离|根因|疑难杂症|深度排查"
    r"|並行|競合状態|デッドロック|メモリリーク|冪等|アトミック|根本原因",
    re.IGNORECASE,
)

_HARD_SECURITY_RE = re.compile(
    r"\b(?:security|vulnerability|cve-\d+|injection|xss|csrf|ssrf|rce"
    r"|auth\s+bypass|privilege\s+escalation|sandbox\s+escape|symlink"
    r"|toctou|threat\s+model|security\s+audit|cryptograph\w*)\b"
    r"|安全审计|安全漏洞|注入|越权|鉴权绕过|沙箱逃逸|符号链接|权限提升|威胁建模"
    r"|セキュリティ監査|脆弱性|権限昇格|サンドボックス|シンボリックリンク",
    re.IGNORECASE,
)

_HARD_PERF_RE = re.compile(
    r"\b(?:performance|benchmark|latency|throughput|bottleneck|profiling"
    r"|flamegraph|complexity|lock-free|zero-copy|cache\s+invalidation)\b"
    r"|性能优化|性能瓶颈|压测|低延迟|高吞吐|火焰图|算法复杂度|缓存一致性"
    r"|パフォーマンス最適化|ボトルネック|レイテンシ|スループット|計算量",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DifficultyAssessment:
    """Result of analyzing one turn's task complexity."""

    level: DifficultyLevel
    score: float
    signals: tuple[str, ...] = ()

    @property
    def difficulty(self) -> DifficultyLevel:
        return self.level

    @property
    def reasons(self) -> tuple[str, ...]:
        return self.signals

    @property
    def explicit_override(self) -> bool:
        return "explicit_override" in self.signals


@dataclass(frozen=True)
class ResolvedTurnRoute:
    """Effective model & effort chosen for a single runtime turn."""

    auto_routing: bool
    runtime: str
    difficulty: str  # "easy" | "medium" | "hard" | "extreme" | "manual"
    score: float
    model: str
    effort: str
    signals: tuple[str, ...] = ()
    base_model: str = ""
    base_effort: str = ""

    @property
    def changed(self) -> bool:
        return self.auto_routing and (
            self.model != self.base_model or self.effort != self.base_effort
        )

    def to_dict(self, *, at: float | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "auto_routing": self.auto_routing,
            "runtime": self.runtime,
            "difficulty": self.difficulty,
            "score": round(self.score, 3),
            "model": self.model,
            "effort": self.effort,
            "base_model": self.base_model,
            "base_effort": self.base_effort,
            "changed": self.changed,
            "signals": list(self.signals),
        }
        if at is not None:
            payload["at"] = at
        return payload


def extract_task_instruction(prompt: str) -> str:
    """Extract the user/peer task instruction from an activation prompt."""
    if not prompt:
        return ""
    parts = _PROMPT_INSTRUCTION_SPLIT_RE.split(prompt, maxsplit=1)
    body = parts[1] if len(parts) == 2 else prompt
    body = _PROMPT_TRAILING_REMINDER_RE.sub("", body)
    return body.strip()


def _reconcile_runtime_effort(runtime: str, effort: str) -> str:
    """Map an effort level to the closest valid effort supported by ``runtime``."""
    candidate = str(effort or "").strip().lower()
    if not candidate:
        return ""
    rt = str(runtime or "claude").strip().lower()
    if rt == "codex":
        if candidate in CODEX_EFFORTS:
            return candidate
        if candidate == "none":
            return "minimal"
        if candidate == "max":
            return "xhigh"
        return ""
    if rt == "openai":
        if candidate in OPENAI_EFFORTS:
            return candidate
        if candidate == "minimal":
            return "low"
        return ""
    # claude (default)
    if candidate in CLAUDE_EFFORTS:
        return candidate
    if candidate in {"none", "minimal"}:
        return "low"
    return ""


def _parse_single_tier_spec(
    raw_spec: Any,
    *,
    where: str,
) -> dict[str, str]:
    """Parse one tier mapping (``{model, effort}`` or ``"model:effort"``)."""
    if raw_spec is None or raw_spec == "":
        return {}
    if isinstance(raw_spec, str):
        text = raw_spec.strip()
        if not text:
            return {}
        if ":" in text:
            model_part, effort_part = text.rsplit(":", 1)
            candidate_effort = effort_part.strip().lower()
            if candidate_effort in ALL_EFFORTS or candidate_effort in {
                "",
                "default",
                "inherit",
            }:
                raw_spec = {
                    "model": model_part.strip(),
                    "effort": candidate_effort,
                }
            else:
                raw_spec = {"model": text}
        elif text.lower() in ALL_EFFORTS:
            raw_spec = {"effort": text.lower()}
        else:
            raw_spec = {"model": text}
    if not isinstance(raw_spec, dict):
        raise RuntimeError(
            f"{where} must be a mapping with model/effort or string shorthand"
        )
    unknown = sorted(set(raw_spec) - {"model", "effort"})
    if unknown:
        raise RuntimeError(
            f"{where} contains unsupported fields: {', '.join(unknown)}"
        )
    out: dict[str, str] = {}
    if "model" in raw_spec and raw_spec["model"] is not None:
        out["model"] = str(raw_spec["model"]).strip()
    if "effort" in raw_spec and raw_spec["effort"] is not None:
        effort_val = str(raw_spec["effort"]).strip().lower()
        if effort_val in {"default", "inherit"}:
            effort_val = ""
        if effort_val and effort_val not in ALL_EFFORTS:
            raise RuntimeError(
                f"{where}.effort must be one of {sorted(ALL_EFFORTS)} "
                f"(got: {effort_val})"
            )
        out["effort"] = effort_val
    return out


def normalize_auto_routing_tiers(
    raw: Any,
    *,
    agent_name: str = "",
) -> dict[str, dict[str, dict[str, str]]]:
    """Validate & canonicalize ``auto_routing_tiers`` config.

    Supports both:
    - Flat tier keys: ``{easy: {model: ..., effort: ...}, hard: ...}`` (stored under ``"*"``)
    - Runtime-scoped keys: ``{claude: {easy: ...}, openai: {easy: ...}, codex: {...}}``
    """
    if raw is None or raw == "":
        return {}
    prefix = f"agent {agent_name}: " if agent_name else ""
    if not isinstance(raw, dict):
        raise RuntimeError(
            f"{prefix}auto_routing_tiers must be a mapping"
        )
    normalized: dict[str, dict[str, dict[str, str]]] = {}
    for raw_key, raw_val in raw.items():
        key = str(raw_key or "").strip().lower()
        if key in _RUNTIME_NAMES or key == "*":
            if raw_val is None:
                continue
            if not isinstance(raw_val, dict):
                raise RuntimeError(
                    f"{prefix}auto_routing_tiers.{key} must be a tier mapping"
                )
            rt_bucket = normalized.setdefault(key, {})
            for sub_tier, sub_spec in raw_val.items():
                canonical_tier = _TIER_ALIASES.get(
                    str(sub_tier or "").strip().lower()
                )
                if canonical_tier is None:
                    raise RuntimeError(
                        f"{prefix}auto_routing_tiers.{key} has unknown "
                        f"difficulty tier {sub_tier!r} "
                        f"(expected easy/medium/hard/extreme)"
                    )
                parsed_spec = _parse_single_tier_spec(
                    sub_spec,
                    where=(
                        f"{prefix}auto_routing_tiers.{key}.{canonical_tier}"
                    ),
                )
                if parsed_spec:
                    rt_bucket[canonical_tier] = {
                        **rt_bucket.get(canonical_tier, {}),
                        **parsed_spec,
                    }
            if not rt_bucket:
                normalized.pop(key, None)
        else:
            canonical_tier = _TIER_ALIASES.get(key)
            if canonical_tier is None:
                raise RuntimeError(
                    f"{prefix}auto_routing_tiers has unknown key {raw_key!r} "
                    f"(expected easy/medium/hard/extreme or claude/codex/openai)"
                )
            parsed_spec = _parse_single_tier_spec(
                raw_val,
                where=f"{prefix}auto_routing_tiers.{canonical_tier}",
            )
            if parsed_spec:
                star_bucket = normalized.setdefault("*", {})
                star_bucket[canonical_tier] = {
                    **star_bucket.get(canonical_tier, {}),
                    **parsed_spec,
                }
    return normalized


def merge_auto_routing_tiers(
    defaults_tiers: dict[str, dict[str, dict[str, str]]],
    agent_tiers: dict[str, dict[str, dict[str, str]]],
) -> dict[str, dict[str, dict[str, str]]]:
    """Deep-merge normalized default tiers with per-agent tier overrides."""
    merged: dict[str, dict[str, dict[str, str]]] = copy.deepcopy(
        defaults_tiers or {}
    )
    for scope_key, tier_map in (agent_tiers or {}).items():
        target_scope = merged.setdefault(scope_key, {})
        for tier_name, spec in tier_map.items():
            target_scope[tier_name] = {
                **target_scope.get(tier_name, {}),
                **spec,
            }
    return merged


def assess_task_difficulty(
    instruction: str = "",
    *,
    prompt: str = "",
    context_chars: int = 0,
    attachment_count: int = 0,
    batched_count: int = 1,
    batch_size: int | None = None,
    is_patrol: bool = False,
    is_freshness_recheck: bool = False,
    has_structured_handoff: bool = False,
    has_handoff: bool | None = None,
) -> DifficultyAssessment:
    """Deterministically score task difficulty from instruction and turn signals."""
    if batch_size is not None:
        batched_count = batch_size
    if has_handoff is not None:
        has_structured_handoff = has_handoff
    if is_freshness_recheck:
        return DifficultyAssessment(
            level="easy",
            score=0.12,
            signals=("freshness_recheck",),
        )

    raw_instruction = (
        instruction if instruction.strip() else extract_task_instruction(prompt)
    )
    text = (raw_instruction or "").strip()
    override_match = _EXPLICIT_TIER_TAG_RE.search(text)
    if override_match is not None:
        token = override_match.group(1).strip().lower()
        mapped = _TIER_ALIASES.get(token)
        if mapped is not None:
            fixed_scores: dict[DifficultyLevel, float] = {
                "easy": 0.10,
                "medium": 0.38,
                "hard": 0.65,
                "extreme": 0.90,
            }
            return DifficultyAssessment(
                level=mapped,
                score=fixed_scores[mapped],
                signals=("explicit_override",),
            )

    if (
        not is_patrol
        and not has_structured_handoff
        and attachment_count == 0
        and len(text) <= 48
        and _TRIVIAL_GREETING_RE.match(text)
    ):
        return DifficultyAssessment(
            level="easy",
            score=0.05,
            signals=("trivial_conversational",),
        )

    score = 0.0
    signals: list[str] = []

    if is_patrol:
        score += 0.56
        signals.append("patrol_issue")

    if has_structured_handoff:
        score += 0.18
        signals.append("structured_handoff")

    char_len = len(text)
    if char_len > 900:
        score += 0.28
        signals.append("long_spec")
    elif char_len > 360:
        score += 0.18
        signals.append("detailed_spec")
    elif char_len > 120:
        score += 0.10
        signals.append("moderate_length")

    fences = _FENCE_BLOCK_RE.findall(text)
    if len(fences) >= 2:
        score += 0.22
        signals.append("multiple_code_blocks")
    elif len(fences) == 1:
        score += 0.14
        signals.append("code_block")

    if _STACK_TRACE_RE.search(text):
        score += 0.22
        signals.append("stack_trace_or_error")

    file_refs = set(_FILE_PATH_RE.findall(text))
    issue_refs = set(_ISSUE_OR_PR_REF_RE.findall(text))
    artifact_count = len(file_refs) + len(issue_refs)
    if artifact_count >= 4:
        score += 0.18
        signals.append("multi_file_scope")
    elif artifact_count >= 1:
        score += 0.08
        signals.append("file_or_pr_ref")

    steps_count = len(_LIST_STEP_RE.findall(text))
    if steps_count >= 5:
        score += 0.16
        signals.append("multi_step_checklist")
    elif steps_count >= 3:
        score += 0.10
        signals.append("structured_steps")

    hard_domain_hits = 0
    if _HARD_ARCH_RE.search(text):
        score += 0.28
        hard_domain_hits += 1
        signals.append("architecture_or_refactor")
    if _HARD_CONCURRENCY_DEBUG_RE.search(text):
        score += 0.28
        hard_domain_hits += 1
        signals.append("concurrency_or_root_cause")
    if _HARD_SECURITY_RE.search(text):
        score += 0.26
        hard_domain_hits += 1
        signals.append("security_or_isolation")
    if _HARD_PERF_RE.search(text):
        score += 0.22
        hard_domain_hits += 1
        signals.append("performance_or_complexity")

    if hard_domain_hits >= 2:
        # Cross-cutting hard engineering problems warrant extreme reasoning depth
        score += 0.12
        signals.append("multi_domain_complexity")

    if _MEDIUM_TASK_RE.search(text):
        score += 0.18
        signals.append("engineering_task")

    if attachment_count > 0:
        score += min(0.14, 0.08 * attachment_count)
        signals.append("attachments")

    if batched_count > 1:
        score += min(0.14, 0.06 * batched_count)
        signals.append("batched_requests")

    if context_chars >= 3500:
        score += 0.08
        signals.append("deep_thread_context")

    if (
        _LIGHT_TASK_RE.search(text)
        and hard_domain_hits == 0
        and not _STACK_TRACE_RE.search(text)
    ):
        score -= 0.18
        signals.append("lightweight_intent")

    clamped = max(0.0, min(1.0, round(score, 3)))
    if clamped < 0.25:
        level: DifficultyLevel = "easy"
    elif clamped < 0.52:
        level = "medium"
    elif clamped < 0.78:
        level = "hard"
    else:
        level = "extreme"

    if not signals:
        signals.append("concise_query" if level == "easy" else "general_task")

    return DifficultyAssessment(
        level=level,
        score=clamped,
        signals=tuple(signals),
    )


def _configured_base_model(config: Any, runtime: str) -> str:
    if runtime == "codex":
        return str(getattr(config, "codex_model", "") or "")
    if runtime == "openai":
        return str(
            getattr(config, "openai_model", "") or DEFAULT_OPENAI_MODEL
        )
    return str(getattr(config, "claude_model", "") or "")


def _lookup_tier_override(
    tiers: dict[str, Any] | None,
    runtime: str,
    level: DifficultyLevel,
) -> dict[str, str]:
    if not tiers or not isinstance(tiers, dict):
        return {}
    merged: dict[str, str] = {}
    star_scope = tiers.get("*")
    if isinstance(star_scope, dict) and isinstance(star_scope.get(level), dict):
        merged.update(star_scope[level])
    elif isinstance(tiers.get(level), dict):
        # Tolerate unnormalized flat dict passed directly in programmatic tests
        merged.update(tiers[level])
    rt_scope = tiers.get(runtime)
    if isinstance(rt_scope, dict) and isinstance(rt_scope.get(level), dict):
        merged.update(rt_scope[level])
    return merged


def resolve_turn_route(
    config: Any,
    *,
    instruction: str = "",
    prompt: str = "",
    context_chars: int = 0,
    attachment_count: int = 0,
    batched_count: int = 1,
    batch_size: int | None = None,
    is_patrol: bool = False,
    is_freshness_recheck: bool = False,
    has_structured_handoff: bool = False,
    has_handoff: bool | None = None,
) -> ResolvedTurnRoute:
    """Resolve effective ``(model, effort)`` for one turn of ``config``."""
    if batch_size is not None:
        batched_count = batch_size
    if has_handoff is not None:
        has_structured_handoff = has_handoff
    runtime = str(getattr(config, "runtime", "claude") or "claude").lower()
    base_model = _configured_base_model(config, runtime)
    base_effort = _reconcile_runtime_effort(
        runtime, str(getattr(config, "effort", "") or "")
    )
    auto_enabled = bool(getattr(config, "auto_routing", False))

    if not auto_enabled:
        return ResolvedTurnRoute(
            auto_routing=False,
            runtime=runtime,
            difficulty="manual",
            score=0.0,
            model=base_model,
            effort=base_effort,
            signals=(),
            base_model=base_model,
            base_effort=base_effort,
        )

    effective_instruction = (
        instruction if instruction.strip() else extract_task_instruction(prompt)
    )
    assessment = assess_task_difficulty(
        effective_instruction,
        context_chars=context_chars,
        attachment_count=attachment_count,
        batched_count=batched_count,
        is_patrol=is_patrol,
        is_freshness_recheck=is_freshness_recheck,
        has_structured_handoff=has_structured_handoff,
    )
    level = assessment.level
    tiers = getattr(config, "auto_routing_tiers", None)
    override = _lookup_tier_override(tiers, runtime, level)

    # 1. Resolve effort
    raw_effort = (
        override["effort"]
        if "effort" in override
        else DEFAULT_TIER_EFFORTS[level]
    )
    resolved_effort = _reconcile_runtime_effort(runtime, raw_effort)

    # 2. Resolve model
    if "model" in override:
        override_model = str(override["model"] or "").strip()
        if override_model.lower() in {"inherit", "default"}:
            resolved_model = base_model
        else:
            resolved_model = override_model
    elif runtime == "claude":
        if level == "medium" and base_model and base_model.lower() not in {
            "haiku",
            "opus",
        }:
            resolved_model = base_model
        else:
            resolved_model = DEFAULT_CLAUDE_TIER_MODELS[level]
    else:
        # Codex and OpenAI/CLI-Proxy keep their configured/default model unless
        # auto_routing_tiers specifies per-tier model IDs, avoiding 404s on
        # custom endpoints while still scaling reasoning effort dynamically.
        resolved_model = base_model

    return ResolvedTurnRoute(
        auto_routing=True,
        runtime=runtime,
        difficulty=level,
        score=assessment.score,
        model=resolved_model,
        effort=resolved_effort,
        signals=assessment.signals,
        base_model=base_model,
        base_effort=base_effort,
    )


def apply_route_to_config(config: Any, route: ResolvedTurnRoute) -> Any:
    """Return a copy of ``AgentConfig`` or ``ExecutionConfig`` with ``route`` applied."""
    if not route.auto_routing:
        return config
    runtime = str(getattr(config, "runtime", "claude") or "claude").lower()
    if runtime == "codex":
        return replace(
            config,
            codex_model=route.model,
            effort=route.effort,
        )
    if runtime == "openai":
        return replace(
            config,
            openai_model=route.model or DEFAULT_OPENAI_MODEL,
            effort=route.effort,
        )
    return replace(
        config,
        claude_model=route.model,
        effort=route.effort,
    )


def parse_auto_command_mode(text: str) -> str:
    """Parse ``!auto`` Slack command arguments into ``status|on|off|toggle|invalid``."""
    # Remove all Slack <@U...> mentions first so both `!auto <@U1> on` and `<@U1> !auto on` work
    cleaned = re.sub(r"<@[UW][A-Z0-9]+>", " ", text or "").strip()
    if cleaned.lower().startswith("!auto"):
        cleaned = cleaned[len("!auto") :].strip()
    cleaned = cleaned.lower()
    if not cleaned or cleaned in {"status", "state", "状态", "状態"}:
        return "status"
    if cleaned in {"on", "true", "1", "enable", "enabled", "开", "开启", "有効"}:
        return "on"
    if cleaned in {"off", "false", "0", "disable", "disabled", "关", "关闭", "無効"}:
        return "off"
    if cleaned in {"toggle", "switch", "切换", "切替"}:
        return "toggle"
    return "invalid"
