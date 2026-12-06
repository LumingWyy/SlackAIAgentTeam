"""Adaptive task-difficulty analyzer and cache-aware model/effort router.

Evaluates incoming Slack instructions, structured handoffs, patrol issues, and
post-time freshness rechecks to classify task complexity into four tiers
(``easy``, ``medium``, ``hard``, ``extreme``), then resolves the optimal
provider model and reasoning effort per runtime (``claude``, ``codex``,
``openai``) when ``auto_routing`` is enabled.

Incorporates prompt-cache-aware hysteresis inspired by ``yetone/magpie``
(``internal/gateway/rules.go`` & ``affinity.go``):
- Tracks per-thread warm prompt-cache state (model, effort, context window
  tokens, vendor TTL ``5m`` / ``1h``, 1-hour ephemeral cache refresh,
  two-slot ``PriorModelCache`` memory, and turn step/growth statistics).
- **Upgrade-eager, downgrade-reluctant**: harder turns escalate model and
  reasoning effort immediately, while easier follow-up turns on a warm cache
  compare ``stay_cost_usd`` (reading cached history at ~0.1x) against
  ``move_cost_usd`` (cold-writing history on the smaller model plus potential
  round-trip rewrite penalty) and stay on the warm model when ``stay <= move``.
- **Effort cache preservation (``keepsEffort``)**: prevents reasoning-effort
  oscillation from busting vendor prompt caches while warm, while still
  allowing immediate upward escalation.
"""

from __future__ import annotations

import copy
import re
import time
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
CacheAffinityPolicy = Literal["auto", "session", "turn", "off"]

DIFFICULTY_LEVELS: tuple[DifficultyLevel, ...] = (
    "easy",
    "medium",
    "hard",
    "extreme",
)

CACHE_AFFINITY_POLICIES: tuple[CacheAffinityPolicy, ...] = (
    "auto",
    "session",
    "turn",
    "off",
)

# Minimum prompt context size where vendor prompt caching takes effect
# (Anthropic 1024–4096 tokens, OpenAI 1024 tokens; mirrors magpie cacheWorth).
CACHE_WORTH_TOKENS: int = 1024
DEFAULT_CACHE_TTL_SECONDS: float = 300.0  # 5 minutes (Anthropic / standard API)
EXTENDED_CACHE_TTL_SECONDS: float = 3600.0  # 1 hour (Codex / DeepSeek / 1h TTL)

_CACHE_POLICY_ALIASES: dict[str, CacheAffinityPolicy] = {
    "auto": "auto",
    "smart": "auto",
    "cost": "auto",
    "cache": "auto",
    "自动": "auto",
    "自動": "auto",
    "session": "session",
    "sticky": "session",
    "strict": "session",
    "会话": "session",
    "セッション": "session",
    "turn": "turn",
    "within_turn": "turn",
    "within-turn": "turn",
    "轮次": "turn",
    "ターン": "turn",
    "off": "off",
    "never": "off",
    "none": "off",
    "false": "off",
    "0": "off",
    "关": "off",
    "关闭": "off",
    "無効": "off",
    "オフ": "off",
}

_EFFORT_ORDER: dict[str, int] = {
    "none": 0,
    "minimal": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "xhigh": 5,
    "max": 6,
}

_TIER_ORDER: dict[DifficultyLevel, int] = {
    "easy": 0,
    "medium": 1,
    "hard": 2,
    "extreme": 3,
}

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
    r"|架构|重构|重新设计|模块化|解耦|迁移|分布式|状态机|多智能体|多节点|全链路|底层引擎|深度优化"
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
class ModelCachePricing:
    """Per-1M-token vendor prompt-cache pricing profile (USD)."""

    input_per_m: float
    output_per_m: float
    cache_read_per_m: float
    cache_write_per_m: float
    cache_write_1h_per_m: float


@dataclass(frozen=True)
class SwitchCostEstimate:
    """Estimated USD cost of staying on the warm model vs switching models."""

    from_model: str
    to_model: str
    stay_cost_usd: float
    move_cost_usd: float
    expected_steps: float
    context_tokens: int
    cached_on_target_tokens: int = 0
    return_rewrite_usd: float = 0.0

    @property
    def should_stay(self) -> bool:
        return self.stay_cost_usd <= self.move_cost_usd


@dataclass(frozen=True)
class PriorModelCache:
    """Secondary warm-cache slot (mirrors magpie ``answeredBy.before``)."""

    model: str
    effort: str
    context_tokens: int
    answered_at: float
    ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    hour_cache_tokens: int = 0
    hour_cache_at: float = 0.0

    def is_hour_warm(self, now: float) -> bool:
        return (
            self.hour_cache_tokens >= CACHE_WORTH_TOKENS
            and (now - self.hour_cache_at) <= EXTENDED_CACHE_TTL_SECONDS
        )

    def warm_tokens(
        self,
        target_model: str,
        target_effort: str,
        runtime: str,
        size: float,
        now: float,
    ) -> float:
        """Tokens ``target_model`` still holds warm from an earlier turn."""
        if (
            not self.model
            or self.context_tokens < CACHE_WORTH_TOKENS
            or self.model.lower() != (target_model or "").lower()
        ):
            return 0.0
        # On OpenAI/Codex, top-level reasoning effort is part of the cache key.
        if (
            runtime in {"openai", "codex"}
            and self.effort
            and target_effort
            and self.effort != target_effort
        ):
            return 0.0
        ttl = self.ttl_seconds if self.ttl_seconds > 0 else DEFAULT_CACHE_TTL_SECONDS
        if (now - self.answered_at) > ttl and not self.is_hour_warm(now):
            return 0.0
        return float(min(float(self.context_tokens), size))


@dataclass
class ThreadCacheState:
    """Per-thread prompt-cache warmth, 2-slot model history, and turn shape."""

    runtime: str = "claude"
    model: str = ""
    effort: str = ""
    context_tokens: int = 0
    answered_at: float = 0.0
    ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    hour_cache_tokens: int = 0
    hour_cache_at: float = 0.0
    turns_observed: int = 0
    expected_steps: float = 1.5
    avg_step_growth_tokens: float = 1200.0
    avg_output_tokens: float = 350.0
    prior: PriorModelCache | None = None

    def is_hour_cache_warm(self, now: float) -> bool:
        return (
            self.hour_cache_tokens >= CACHE_WORTH_TOKENS
            and (now - self.hour_cache_at) <= EXTENDED_CACHE_TTL_SECONDS
        )

    def effective_ttl_seconds(self, now: float) -> float:
        base_ttl = (
            self.ttl_seconds
            if self.ttl_seconds > 0
            else DEFAULT_CACHE_TTL_SECONDS
        )
        if self.is_hour_cache_warm(now):
            return max(base_ttl, EXTENDED_CACHE_TTL_SECONDS)
        return base_ttl

    def is_compacted(self, current_tokens: int) -> bool:
        """True when context shrank below half its cached size (magpie ``cacheWarm``)."""
        return (
            current_tokens > 0
            and self.context_tokens > 0
            and current_tokens < (self.context_tokens // 2)
        )

    def is_warm(
        self,
        now: float,
        *,
        current_tokens: int = 0,
        min_tokens: int = CACHE_WORTH_TOKENS,
    ) -> bool:
        if not self.model or self.answered_at <= 0:
            return False
        if self.context_tokens < min_tokens:
            return False
        if self.is_compacted(current_tokens):
            return False
        ttl = (
            self.ttl_seconds
            if self.ttl_seconds > 0
            else DEFAULT_CACHE_TTL_SECONDS
        )
        if (now - self.answered_at) > ttl and not self.is_hour_cache_warm(now):
            return False
        return True

    def record_answer(
        self,
        *,
        runtime: str,
        model: str,
        effort: str,
        context_tokens: int,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_1h_tokens: int = 0,
        num_steps: int = 1,
        ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        now: float | None = None,
    ) -> None:
        """Update cache state from a completed provider turn (magpie ``ruleAnswered``)."""
        ts = time.time() if now is None else float(now)
        clean_model = str(model or "").strip()
        clean_effort = str(effort or "").strip().lower()
        tokens = max(0, int(context_tokens or 0))
        if tokens <= 0:
            return

        # 1. Maintain 2-slot prior model cache when switching model or effort
        same_slot = (
            self.model.lower() == clean_model.lower()
            and self.effort == clean_effort
        )
        if not same_slot and self.model and self.answered_at > 0:
            self.prior = PriorModelCache(
                model=self.model,
                effort=self.effort,
                context_tokens=self.context_tokens,
                answered_at=self.answered_at,
                ttl_seconds=self.ttl_seconds,
                hour_cache_tokens=self.hour_cache_tokens,
                hour_cache_at=self.hour_cache_at,
            )

        # 2. Update 1-hour ephemeral cache window (magpie hourCache.after)
        if cache_write_1h_tokens > 0:
            self.hour_cache_tokens = max(0, int(cache_read_tokens)) + int(
                cache_write_1h_tokens
            )
            self.hour_cache_at = ts
        elif (
            self.is_hour_cache_warm(ts)
            and cache_read_tokens >= self.hour_cache_tokens
        ):
            self.hour_cache_at = ts
        elif (
            self.hour_cache_tokens > 0
            and 0 < cache_read_tokens < self.hour_cache_tokens
        ):
            self.hour_cache_tokens = 0
            self.hour_cache_at = 0.0

        # 3. Update turn-shape EMA (expected steps, per-step growth, output)
        steps = max(1, int(num_steps or 1))
        prev_tokens = self.context_tokens if self.turns_observed > 0 else 0
        delta_growth = (
            max(256.0, float(tokens - prev_tokens) / steps)
            if tokens > prev_tokens and prev_tokens > 0
            else max(256.0, min(2500.0, float(tokens) / max(2, steps + 1)))
        )
        step_out = (
            max(64.0, float(output_tokens) / steps)
            if output_tokens > 0
            else self.avg_output_tokens
        )
        if self.turns_observed == 0:
            self.expected_steps = float(steps)
            self.avg_step_growth_tokens = delta_growth
            if output_tokens > 0:
                self.avg_output_tokens = step_out
        else:
            alpha = 0.4
            self.expected_steps = (
                (1.0 - alpha) * self.expected_steps + alpha * float(steps)
            )
            self.avg_step_growth_tokens = (
                (1.0 - alpha) * self.avg_step_growth_tokens
                + alpha * delta_growth
            )
            if output_tokens > 0:
                self.avg_output_tokens = (
                    (1.0 - alpha) * self.avg_output_tokens + alpha * step_out
                )

        self.runtime = str(runtime or "claude").lower()
        if clean_model:
            self.model = clean_model
        self.effort = clean_effort
        self.context_tokens = tokens
        self.answered_at = ts
        self.ttl_seconds = (
            float(ttl_seconds)
            if ttl_seconds > 0
            else DEFAULT_CACHE_TTL_SECONDS
        )
        self.turns_observed += 1

    def to_dict(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        ttl = self.effective_ttl_seconds(ts)
        age = max(0.0, ts - self.answered_at) if self.answered_at > 0 else None
        remaining = (
            max(0.0, ttl - age) if age is not None and self.model else 0.0
        )
        return {
            "runtime": self.runtime,
            "model": self.model,
            "effort": self.effort,
            "context_tokens": self.context_tokens,
            "warm": self.is_warm(ts),
            "ttl_seconds": round(ttl, 1),
            "remaining_ttl_seconds": round(remaining, 1),
            "expected_steps": round(self.expected_steps, 2),
            "turns_observed": self.turns_observed,
            "prior_model": self.prior.model if self.prior else "",
        }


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
    cache_policy: CacheAffinityPolicy = "auto"
    wanted_model: str = ""
    wanted_effort: str = ""
    kept_for_cache: bool = False
    kept_effort_for_cache: bool = False
    cache_warm: bool = False
    cache_reason: str = ""
    stay_cost_usd: float | None = None
    move_cost_usd: float | None = None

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
            "cache_policy": self.cache_policy,
            "cache_warm": self.cache_warm,
            "kept_for_cache": self.kept_for_cache,
            "kept_effort_for_cache": self.kept_effort_for_cache,
        }
        if self.wanted_model:
            payload["wanted_model"] = self.wanted_model
        if self.wanted_effort:
            payload["wanted_effort"] = self.wanted_effort
        if self.cache_reason:
            payload["cache_reason"] = self.cache_reason
        if self.stay_cost_usd is not None:
            payload["stay_cost_usd"] = round(self.stay_cost_usd, 6)
        if self.move_cost_usd is not None:
            payload["move_cost_usd"] = round(self.move_cost_usd, 6)
        if at is not None:
            payload["at"] = at
        return payload


def normalize_cache_affinity_policy(
    raw: Any,
    *,
    agent_name: str = "",
) -> CacheAffinityPolicy:
    """Validate & canonicalize ``auto_routing_cache_policy`` (default ``auto``)."""
    if raw is None or raw == "":
        return "auto"
    if isinstance(raw, bool):
        return "auto" if raw else "off"
    key = str(raw).strip().lower()
    mapped = _CACHE_POLICY_ALIASES.get(key)
    if mapped is not None:
        return mapped
    prefix = f"agent {agent_name}: " if agent_name else ""
    raise RuntimeError(
        f"{prefix}auto_routing_cache_policy must be one of "
        f"{list(CACHE_AFFINITY_POLICIES)} (got: {raw!r})"
    )


def lookup_model_cache_pricing(
    runtime: str,
    model: str,
) -> ModelCachePricing:
    """Resolve per-1M-token cache read/write/output pricing for ``model``."""
    rt = str(runtime or "claude").strip().lower()
    name = str(model or "").strip().lower()
    if rt == "claude" or "claude" in name or name in {"haiku", "sonnet", "opus"}:
        if "opus" in name:
            return ModelCachePricing(
                input_per_m=5.0,
                output_per_m=25.0,
                cache_read_per_m=0.50,
                cache_write_per_m=6.25,
                cache_write_1h_per_m=10.0,
            )
        if "haiku" in name:
            return ModelCachePricing(
                input_per_m=0.80,
                output_per_m=4.0,
                cache_read_per_m=0.08,
                cache_write_per_m=1.00,
                cache_write_1h_per_m=1.60,
            )
        # Sonnet / default Claude model
        return ModelCachePricing(
            input_per_m=3.0,
            output_per_m=15.0,
            cache_read_per_m=0.30,
            cache_write_per_m=3.75,
            cache_write_1h_per_m=6.0,
        )

    if any(tok in name for tok in ("-pro", "o3-pro", "opus", "ultra")):
        return ModelCachePricing(
            input_per_m=15.0,
            output_per_m=60.0,
            cache_read_per_m=3.75,
            cache_write_per_m=15.0,
            cache_write_1h_per_m=15.0,
        )
    if any(
        tok in name
        for tok in ("mini", "nano", "flash", "lite", "small", "haiku")
    ):
        return ModelCachePricing(
            input_per_m=0.25,
            output_per_m=2.0,
            cache_read_per_m=0.025,
            cache_write_per_m=0.25,
            cache_write_1h_per_m=0.25,
        )
    # Standard GPT-5.x / Codex flagship
    return ModelCachePricing(
        input_per_m=2.50,
        output_per_m=10.0,
        cache_read_per_m=0.25,
        cache_write_per_m=2.50,
        cache_write_1h_per_m=2.50,
    )


def estimate_switch_cost(
    state: ThreadCacheState,
    *,
    target_model: str,
    target_effort: str = "",
    runtime: str = "claude",
    current_tokens: int = 0,
    expected_steps: float | None = None,
    now: float | None = None,
    include_return_penalty: bool = True,
) -> SwitchCostEstimate:
    """Compute break-even USD cost of staying on ``state.model`` vs moving.

    Implements ``yetone/magpie``'s ``stayCost`` / ``moveCost`` equation:
    - ``Stay`` reads ``size`` cached tokens at ``h.cache_read_per_m`` (0.1x on
      Claude/OpenAI) plus incremental step growth and output across ``k`` steps.
    - ``Move`` credits any warm secondary cache in ``state.prior`` on
      ``target_model``, cold-writes the uncached prefix on ``target_model``,
      runs ``k - 1`` cached follow-up steps on ``target_model``, and adds
      ``back`` (the future cold-rewrite cost if a harder turn returns after a
      short 5m cache goes cold, or growth-only rewrite if 1h-warm).
    """
    ts = time.time() if now is None else float(now)
    size = float(max(int(current_tokens or 0), int(state.context_tokens or 0)))
    k = max(
        1.0,
        float(
            state.expected_steps if expected_steps is None else expected_steps
        ),
    )
    grow = max(256.0, float(state.avg_step_growth_tokens or 1200.0))
    out = max(64.0, float(state.avg_output_tokens or 350.0))

    h = lookup_model_cache_pricing(runtime, state.model)
    n = lookup_model_cache_pricing(runtime, target_model)

    hour_warm = state.is_hour_cache_warm(ts)
    h_tail = h.cache_write_1h_per_m if hour_warm else h.cache_write_per_m
    n_tail = n.cache_write_per_m

    stay_raw = k * (
        size * h.cache_read_per_m + grow * h_tail + out * h.output_per_m
    )

    cached_on_target = (
        state.prior.warm_tokens(target_model, target_effort, runtime, size, ts)
        if state.prior is not None
        else 0.0
    )
    first_move = (
        cached_on_target * n.cache_read_per_m
        + max(0.0, size - cached_on_target) * n_tail
    )

    if not include_return_penalty:
        back_raw = 0.0
    elif state.effective_ttl_seconds(ts) >= EXTENDED_CACHE_TTL_SECONDS:
        # 1h cache remains warm across a brief detour; only new growth is written on return
        back_raw = k * grow * max(0.0, h_tail - h.cache_read_per_m)
    else:
        # 5m cache will likely expire before a later hard turn escalates back
        back_raw = (size + k * grow) * max(0.0, h_tail - h.cache_read_per_m)

    move_raw = (
        first_move
        + max(0.0, k - 1.0) * size * n.cache_read_per_m
        + k * (grow * n_tail + out * n.output_per_m)
        + max(0.0, back_raw)
    )
    return SwitchCostEstimate(
        from_model=state.model,
        to_model=target_model,
        stay_cost_usd=stay_raw / 1_000_000.0,
        move_cost_usd=move_raw / 1_000_000.0,
        expected_steps=k,
        context_tokens=int(size),
        cached_on_target_tokens=int(cached_on_target),
        return_rewrite_usd=max(0.0, back_raw) / 1_000_000.0,
    )


def _intrinsic_model_rank(model: str) -> int:
    name = str(model or "").strip().lower()
    if not name:
        return 1
    if any(tok in name for tok in ("opus", "-pro", "o3-pro", "ultra", "max")):
        return 2
    if any(
        tok in name
        for tok in ("haiku", "mini", "nano", "flash", "lite", "small")
    ):
        return 0
    return 1


def _model_ladder_rank(
    model: str,
    *,
    runtime: str,
    tiers: dict[str, Any] | None,
) -> int:
    """Rank ``model`` along the configured/intrinsic capability ladder."""
    clean = str(model or "").strip().lower()
    if not clean:
        return 1
    tier_ranks: list[int] = []
    for tier_level, idx in _TIER_ORDER.items():
        spec = _lookup_tier_override(tiers, runtime, tier_level)
        configured = str(spec.get("model") or "").strip().lower()
        if configured and configured == clean:
            tier_ranks.append(idx)
    if tier_ranks:
        return max(tier_ranks)
    # Map intrinsic 0/1/2 onto 0/1/2 ladder comparable with easy/medium/hard
    return _intrinsic_model_rank(clean)


def _effort_rank(effort: str) -> int:
    return _EFFORT_ORDER.get(str(effort or "").strip().lower(), -1)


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
    cache_state: ThreadCacheState | None = None,
    current_tokens: int = 0,
    expected_steps: float | None = None,
    now: float | None = None,
) -> ResolvedTurnRoute:
    """Resolve effective ``(model, effort)`` for one turn with cache hysteresis."""
    if batch_size is not None:
        batched_count = batch_size
    if has_handoff is not None:
        has_structured_handoff = has_handoff
    runtime = str(getattr(config, "runtime", "claude") or "claude").lower()
    base_model = _configured_base_model(config, runtime)
    base_effort = _reconcile_runtime_effort(
        runtime, str(getattr(config, "effort", "") or "")
    )
    cache_policy = normalize_cache_affinity_policy(
        getattr(config, "auto_routing_cache_policy", "auto")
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
            cache_policy=cache_policy,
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

    # 1. Resolve wanted effort from difficulty tier
    raw_effort = (
        override["effort"]
        if "effort" in override
        else DEFAULT_TIER_EFFORTS[level]
    )
    wanted_effort = _reconcile_runtime_effort(runtime, raw_effort)

    # 2. Resolve wanted model from difficulty tier
    if "model" in override:
        override_model = str(override["model"] or "").strip()
        if override_model.lower() in {"inherit", "default"}:
            wanted_model = base_model
        else:
            wanted_model = override_model
    elif runtime == "claude":
        if level == "medium" and base_model and base_model.lower() not in {
            "haiku",
            "opus",
        }:
            wanted_model = base_model
        else:
            wanted_model = DEFAULT_CLAUDE_TIER_MODELS[level]
    else:
        # Codex and OpenAI/CLI-Proxy keep their configured/default model unless
        # auto_routing_tiers specifies per-tier model IDs, avoiding 404s on
        # custom endpoints while still scaling reasoning effort dynamically.
        wanted_model = base_model

    resolved_model = wanted_model
    resolved_effort = wanted_effort
    signals = list(assessment.signals)
    kept_for_cache = False
    kept_effort_for_cache = False
    cache_warm = False
    cache_reason = ""
    stay_cost_usd: float | None = None
    move_cost_usd: float | None = None

    # 3. Apply Magpie-inspired Prompt-Cache Hysteresis (keepsMember + keepsEffort)
    ts = time.time() if now is None else float(now)
    if (
        cache_state is not None
        and cache_state.runtime == runtime
        and cache_state.model
        and not is_patrol
    ):
        cache_warm = cache_state.is_warm(ts, current_tokens=current_tokens)
        if assessment.explicit_override:
            cache_reason = "explicit_override"
        elif cache_policy in {"off", "turn"}:
            cache_reason = f"policy_{cache_policy}"
        else:
            held_rank = _model_ladder_rank(
                cache_state.model, runtime=runtime, tiers=tiers
            )
            wanted_rank = _model_ladder_rank(
                wanted_model, runtime=runtime, tiers=tiers
            )
            # 3a. Model switching decision (keepsMember)
            if (
                wanted_model
                and wanted_model.lower() != cache_state.model.lower()
            ):
                if wanted_rank > held_rank:
                    # Upgrade-eager: immediately escalate to stronger model
                    cache_reason = "upgrade"
                    if cache_warm:
                        est = estimate_switch_cost(
                            cache_state,
                            target_model=wanted_model,
                            target_effort=wanted_effort,
                            runtime=runtime,
                            current_tokens=current_tokens,
                            expected_steps=(
                                1.0
                                if is_freshness_recheck
                                else expected_steps
                            ),
                            now=ts,
                            include_return_penalty=False,
                        )
                        stay_cost_usd = est.stay_cost_usd
                        move_cost_usd = est.move_cost_usd
                elif wanted_rank < held_rank:
                    if cache_policy == "session":
                        resolved_model = cache_state.model
                        kept_for_cache = True
                        cache_reason = "session"
                        signals.append("cache_kept_session")
                    elif cache_warm:
                        est = estimate_switch_cost(
                            cache_state,
                            target_model=wanted_model,
                            target_effort=wanted_effort,
                            runtime=runtime,
                            current_tokens=current_tokens,
                            expected_steps=(
                                1.0
                                if is_freshness_recheck
                                else expected_steps
                            ),
                            now=ts,
                            include_return_penalty=True,
                        )
                        stay_cost_usd = est.stay_cost_usd
                        move_cost_usd = est.move_cost_usd
                        if est.should_stay:
                            resolved_model = cache_state.model
                            kept_for_cache = True
                            cache_reason = "cache_cost"
                            signals.append("cache_kept_model")
                        else:
                            cache_reason = "amortized_move"
                            signals.append("cache_amortized_stepdown")
                    elif cache_state.is_compacted(current_tokens):
                        cache_reason = "compacted"
                    elif cache_state.context_tokens < CACHE_WORTH_TOKENS:
                        cache_reason = "short_context"
                    else:
                        cache_reason = "cold_ttl"
            else:
                cache_reason = "same_model" if cache_warm else "cold_ttl"

            # 3b. Effort switching decision (keepsEffort):
            # When staying on the same model while warm (or under session policy),
            # never lower effort if doing so risks invalidating reasoning-keyed
            # prompt caches; upward effort escalations always take effect at once.
            same_final_model = (
                bool(resolved_model)
                and resolved_model.lower() == cache_state.model.lower()
            )
            if (
                same_final_model
                and cache_state.effort
                and resolved_effort
                and _effort_rank(resolved_effort)
                < _effort_rank(cache_state.effort)
                and (cache_policy == "session" or cache_warm)
            ):
                reconciled_held_effort = _reconcile_runtime_effort(
                    runtime, cache_state.effort
                )
                if reconciled_held_effort:
                    resolved_effort = reconciled_held_effort
                    kept_effort_for_cache = True
                    if not cache_reason or cache_reason == "same_model":
                        cache_reason = (
                            "session"
                            if cache_policy == "session"
                            else "cache_effort"
                        )
                    signals.append("cache_kept_effort")

    return ResolvedTurnRoute(
        auto_routing=True,
        runtime=runtime,
        difficulty=level,
        score=assessment.score,
        model=resolved_model,
        effort=resolved_effort,
        signals=tuple(signals),
        base_model=base_model,
        base_effort=base_effort,
        cache_policy=cache_policy,
        wanted_model=(
            wanted_model if wanted_model != resolved_model else ""
        ),
        wanted_effort=(
            wanted_effort if wanted_effort != resolved_effort else ""
        ),
        kept_for_cache=kept_for_cache,
        kept_effort_for_cache=kept_effort_for_cache,
        cache_warm=cache_warm,
        cache_reason=cache_reason,
        stay_cost_usd=stay_cost_usd,
        move_cost_usd=move_cost_usd,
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


def parse_auto_command(text: str) -> tuple[str, str]:
    """Parse ``!auto`` Slack command into ``(mode, policy_arg)``.

    Returns:
    - ``("status" | "on" | "off" | "toggle", "")``
    - ``("policy", "<auto|session|turn|off>")``
    - ``("invalid", "")``
    """
    cleaned = re.sub(r"<@[UW][A-Z0-9]+>", " ", text or "").strip()
    if cleaned.lower().startswith("!auto"):
        cleaned = cleaned[len("!auto") :].strip()
    lowered = cleaned.lower()
    if not lowered or lowered in {"status", "state", "状态", "状態"}:
        return "status", ""
    if lowered in {"on", "true", "1", "enable", "enabled", "开", "开启", "有効"}:
        return "on", ""
    if lowered in {
        "off",
        "false",
        "0",
        "disable",
        "disabled",
        "关",
        "关闭",
        "無効",
    }:
        return "off", ""
    if lowered in {"toggle", "switch", "切换", "切替"}:
        return "toggle", ""
    tokens = lowered.split()
    if len(tokens) == 2 and tokens[0] in {
        "policy",
        "cache",
        "stays",
        "策略",
        "缓存",
    }:
        try:
            policy = normalize_cache_affinity_policy(tokens[1])
            return "policy", policy
        except RuntimeError:
            return "invalid", ""
    return "invalid", ""


def parse_auto_command_mode(text: str) -> str:
    """Parse ``!auto`` Slack command arguments into ``status|on|off|toggle|policy:<p>|invalid``."""
    mode, arg = parse_auto_command(text)
    if mode == "policy":
        return f"policy:{arg}"
    return mode
