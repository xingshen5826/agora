"""按真实计费权重核算 Token、人民币费用、缓存省钱战报与预算熔断护栏（零第三方依赖）。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class ModelPricing:
    """单模型参考价格（单位：元人民币 / 百万 tokens）。"""
    name: str
    input_cny_per_m: float
    cached_input_cny_per_m: float
    output_cny_per_m: float

    @property
    def cache_discount_ratio(self) -> float:
        return round(self.cached_input_cny_per_m / max(1e-9, self.input_cny_per_m), 4)


# 常见国内/海外主流高性价比模型参考单价（元/百万 tokens，用户亦可随时自定义覆盖）
PROVIDER_PRICING: Dict[str, ModelPricing] = {
    "qwen3.8-flash": ModelPricing("qwen3.8-flash", input_cny_per_m=0.60, cached_input_cny_per_m=0.12, output_cny_per_m=1.80),
    "qwen-plus": ModelPricing("qwen-plus", input_cny_per_m=0.80, cached_input_cny_per_m=0.16, output_cny_per_m=2.00),
    "deepseek-chat": ModelPricing("deepseek-chat", input_cny_per_m=2.00, cached_input_cny_per_m=0.20, output_cny_per_m=3.00),
    "deepseek-reasoner": ModelPricing("deepseek-reasoner", input_cny_per_m=2.00, cached_input_cny_per_m=0.20, output_cny_per_m=3.00),
    "glm-4-flash": ModelPricing("glm-4-flash", input_cny_per_m=0.10, cached_input_cny_per_m=0.02, output_cny_per_m=0.10),
    "gpt-4o-mini": ModelPricing("gpt-4o-mini", input_cny_per_m=1.10, cached_input_cny_per_m=0.55, output_cny_per_m=4.40),
    "default": ModelPricing("default", input_cny_per_m=1.00, cached_input_cny_per_m=0.20, output_cny_per_m=3.00),
}


def resolve_pricing(model_name: str, custom_pricing: Optional[ModelPricing] = None) -> ModelPricing:
    if custom_pricing is not None:
        return custom_pricing
    key = (model_name or "").strip().lower()
    if key in PROVIDER_PRICING:
        return PROVIDER_PRICING[key]
    for k, v in PROVIDER_PRICING.items():
        if k != "default" and k in key:
            return v
    return PROVIDER_PRICING["default"]


def extract_usage_counts(response: Any) -> Dict[str, int]:
    """兼容 OpenAI / DashScope / DeepSeek / dict 响应格式，提取输入、缓存命中、输出与思考 token 数。"""
    usage = getattr(response, "usage", None)
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")
    if usage is None:
        return {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0}

    def _get(obj: Any, attr: str, default: int = 0) -> int:
        if obj is None:
            return default
        if isinstance(obj, dict):
            return int(obj.get(attr) or default)
        return int(getattr(obj, attr, default) or default)

    prompt_t = _get(usage, "prompt_tokens")
    comp_t = _get(usage, "completion_tokens")

    # 兼容 OpenAI / DashScope (prompt_tokens_details.cached_tokens) 与 DeepSeek (prompt_cache_hit_tokens)
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else getattr(usage, "prompt_tokens_details", None)
    cached_t = _get(details, "cached_tokens") or _get(usage, "prompt_cache_hit_tokens")

    comp_details = usage.get("completion_tokens_details") if isinstance(usage, dict) else getattr(usage, "completion_tokens_details", None)
    reason_t = _get(comp_details, "reasoning_tokens")

    cached_t = min(cached_t, prompt_t)
    return {
        "prompt_tokens": prompt_t,
        "cached_tokens": cached_t,
        "completion_tokens": comp_t,
        "reasoning_tokens": reason_t,
    }


class CostBudgetTracker:
    """线程安全的实时成本追踪器、预算熔断护栏与省钱战报生成器。"""

    def __init__(
        self,
        *,
        budget_cny: Optional[float] = None,
        max_billable_credits: Optional[int] = None,
        default_pricing: Optional[ModelPricing] = None,
    ) -> None:
        self.budget_cny = float(budget_cny) if budget_cny is not None else None
        self.max_billable_credits = int(max_billable_credits) if max_billable_credits is not None else None
        self.default_pricing = default_pricing or PROVIDER_PRICING["default"]

        self._lock = threading.Lock()
        self.calls: int = 0
        self.skipped_idle_calls: int = 0
        self.prompt_tokens: int = 0
        self.cached_tokens: int = 0
        self.completion_tokens: int = 0
        self.reasoning_tokens: int = 0
        self.compacted_saved_input_tokens: int = 0
        self.actual_cost_cny: float = 0.0
        self.naive_cost_cny: float = 0.0  # 假设无缓存、无压缩时的原价基准

    @property
    def uncached_input_tokens(self) -> int:
        return max(0, self.prompt_tokens - self.cached_tokens)

    @property
    def billable_credits(self) -> int:
        """按真实计费权重折算的信用点：非缓存输入 1.0x + 缓存命中 0.2x + 输出 3.0x。"""
        return int(round(self.uncached_input_tokens * 1.0 + self.cached_tokens * 0.2 + self.completion_tokens * 3.0))

    @property
    def cache_hit_rate_pct(self) -> float:
        return round(self.cached_tokens / max(1, self.prompt_tokens) * 100.0, 2)

    @property
    def saved_cny(self) -> float:
        return round(max(0.0, self.naive_cost_cny - self.actual_cost_cny), 4)

    @property
    def saved_pct(self) -> float:
        if self.naive_cost_cny <= 1e-9:
            return 0.0
        return round(max(0.0, (self.naive_cost_cny - self.actual_cost_cny) / self.naive_cost_cny * 100.0), 2)

    def record_call(
        self,
        *,
        model_name: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        reasoning_tokens: int = 0,
        compacted_saved_tokens: int = 0,
        pricing: Optional[ModelPricing] = None,
    ) -> None:
        p = resolve_pricing(model_name, pricing or (None if model_name else self.default_pricing))
        uncached = max(0, prompt_tokens - cached_tokens)
        actual = (
            uncached * p.input_cny_per_m
            + cached_tokens * p.cached_input_cny_per_m
            + completion_tokens * p.output_cny_per_m
        ) / 1_000_000.0
        naive = (
            (prompt_tokens + max(0, compacted_saved_tokens)) * p.input_cny_per_m
            + completion_tokens * p.output_cny_per_m
        ) / 1_000_000.0

        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(prompt_tokens)
            self.cached_tokens += int(cached_tokens)
            self.completion_tokens += int(completion_tokens)
            self.reasoning_tokens += int(reasoning_tokens)
            self.compacted_saved_input_tokens += max(0, int(compacted_saved_tokens))
            self.actual_cost_cny += actual
            self.naive_cost_cny += naive

    def record_idle_skip(self, *, model_name: str, est_prompt_tokens: int, est_output_tokens: int = 120) -> None:
        """记录一次空闲回合跳帧节省的调用成本。"""
        p = resolve_pricing(model_name)
        avoided = (est_prompt_tokens * p.input_cny_per_m + est_output_tokens * p.output_cny_per_m) / 1_000_000.0
        with self._lock:
            self.skipped_idle_calls += 1
            self.naive_cost_cny += avoided

    def budget_exceeded(self) -> bool:
        with self._lock:
            if self.budget_cny is not None and self.actual_cost_cny >= self.budget_cny:
                return True
            if self.max_billable_credits is not None and self.billable_credits >= self.max_billable_credits:
                return True
            return False

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "calls": self.calls,
                "skipped_idle_calls": self.skipped_idle_calls,
                "prompt_tokens": self.prompt_tokens,
                "cached_tokens": self.cached_tokens,
                "uncached_input_tokens": self.uncached_input_tokens,
                "completion_tokens": self.completion_tokens,
                "reasoning_tokens": self.reasoning_tokens,
                "compacted_saved_input_tokens": self.compacted_saved_input_tokens,
                "cache_hit_rate_pct": self.cache_hit_rate_pct,
                "billable_credits": self.billable_credits,
                "actual_cost_cny": round(self.actual_cost_cny, 4),
                "naive_cost_cny": round(self.naive_cost_cny, 4),
                "saved_cny": self.saved_cny,
                "saved_pct": self.saved_pct,
                "budget_cny": self.budget_cny,
                "budget_exceeded": (
                    (self.budget_cny is not None and self.actual_cost_cny >= self.budget_cny)
                    or (self.max_billable_credits is not None and self.billable_credits >= self.max_billable_credits)
                ),
            }

    def format_report(self) -> str:
        s = self.summary()
        return (
            f"=== LLM Cost Saver 省钱战报 ===\n"
            f"API 实调次数: {s['calls']} 次 | 空闲跳帧省去: {s['skipped_idle_calls']} 次\n"
            f"输入 Tokens : {s['prompt_tokens']:,}（缓存命中 {s['cached_tokens']:,}，命中率 {s['cache_hit_rate_pct']}%）\n"
            f"无损瘦身砍掉: {s['compacted_saved_input_tokens']:,} tokens | 输出 Tokens: {s['completion_tokens']:,}\n"
            f"计费信用点  : {s['billable_credits']:,} credits\n"
            f"实际花费    : ¥{s['actual_cost_cny']:.4f}（未优化基准 ¥{s['naive_cost_cny']:.4f}）\n"
            f"累计节省    : ¥{s['saved_cny']:.4f}（节省 {s['saved_pct']}%）\n"
        )
