"""Agora 开发者实用小工具：LLM Cost Saver（零第三方依赖的多 Agent LLM 模拟降本插件）。"""

from .client import BudgetExceededError, CostSavingClient, ModelTierRouter
from .compactor import (
    CacheAuditResult,
    CompactStats,
    LosslessPromptCompactor,
    PrefixCacheOptimizer,
    estimate_tokens,
)
from .diagnose import diagnose_prompt_waste, format_diagnosis_report
from .tracker import (
    PROVIDER_PRICING,
    CostBudgetTracker,
    ModelPricing,
    extract_usage_counts,
    resolve_pricing,
)

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "BudgetExceededError",
    "CostSavingClient",
    "ModelTierRouter",
    "CacheAuditResult",
    "CompactStats",
    "LosslessPromptCompactor",
    "PrefixCacheOptimizer",
    "estimate_tokens",
    "diagnose_prompt_waste",
    "format_diagnosis_report",
    "PROVIDER_PRICING",
    "CostBudgetTracker",
    "ModelPricing",
    "extract_usage_counts",
    "resolve_pricing",
]
