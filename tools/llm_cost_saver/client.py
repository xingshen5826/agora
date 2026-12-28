"""OpenAI 兼容多 Agent 客户端透明省钱包装器（同步/异步双支持，零第三方依赖）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from .compactor import LosslessPromptCompactor, PrefixCacheOptimizer, estimate_tokens
from .tracker import CostBudgetTracker, ModelPricing, extract_usage_counts


class BudgetExceededError(RuntimeError):
    """达到预设人民币预算或 billable_credits 上限时触发的优雅熔断异常。"""


@dataclass
class ModelTierRouter:
    """强弱模型分层路由器：普通回合用廉价轻量模型，危机/关键回合自动升级旗舰模型。"""
    cheap_model: str
    strong_model: Optional[str] = None
    cheap_max_tokens: int = 380
    strong_max_tokens: int = 800

    def route(self, *, is_critical: bool = False) -> Tuple[str, int]:
        if is_critical and self.strong_model:
            return self.strong_model, self.strong_max_tokens
        return self.cheap_model, self.cheap_max_tokens


class CostSavingClient:
    """透明包装 OpenAI / AsyncOpenAI 客户端，一站式实现多 Agent 模拟降本 35%~55%。

    用法（仅需在原客户端外包一层）：
        from tools.llm_cost_saver import CostSavingClient
        saver = CostSavingClient(raw_openai_client, cheap_model="qwen3.8-flash", budget_cny=6.0)
        text = saver.chat_json(agent_id="nation_a", system_static=RULES, state_dict=state)
        print(saver.tracker.format_report())
    """

    def __init__(
        self,
        raw_client: Any,
        *,
        cheap_model: str = "qwen3.8-flash",
        strong_model: Optional[str] = None,
        budget_cny: Optional[float] = None,
        max_billable_credits: Optional[int] = None,
        disable_thinking_on_routine: bool = True,
        enable_idle_skip: bool = False,
        min_cache_tokens: int = 1024,
        compactor: Optional[LosslessPromptCompactor] = None,
        pricing: Optional[ModelPricing] = None,
    ) -> None:
        self.raw_client = raw_client
        self.router = ModelTierRouter(cheap_model=cheap_model, strong_model=strong_model)
        self.tracker = CostBudgetTracker(
            budget_cny=budget_cny,
            max_billable_credits=max_billable_credits,
            default_pricing=pricing,
        )
        self.compactor = compactor or LosslessPromptCompactor()
        self.prefix_opt = PrefixCacheOptimizer(min_cache_tokens=min_cache_tokens)
        self.disable_thinking_on_routine = bool(disable_thinking_on_routine)
        self.enable_idle_skip = bool(enable_idle_skip)
        self._last_fp_and_reply: Dict[str, Tuple[str, str]] = {}

    def _prepare_request(
        self,
        *,
        agent_id: str,
        system_static: str,
        state_dict: Any,
        instruction: str,
        is_critical: bool,
        extra_static_context: str,
        extra_kwargs: Dict[str, Any],
    ) -> Tuple[Optional[str], Dict[str, Any], int, str]:
        if self.tracker.budget_exceeded():
            raise BudgetExceededError(
                f"已触发成本护栏：当前累计花费 ¥{self.tracker.actual_cost_cny:.4f} / "
                f"信用点 {self.tracker.billable_credits:,}"
            )

        model, default_max_tok = self.router.route(is_critical=is_critical)
        compact_state, c_stats = self.compactor.compact_json(state_dict)
        saved_in_tokens = max(0, c_stats.raw_est_tokens - c_stats.compact_est_tokens)

        fp = self.compactor.state_fingerprint(state_dict)
        if self.enable_idle_skip and not is_critical and agent_id in self._last_fp_and_reply:
            prev_fp, prev_reply = self._last_fp_and_reply[agent_id]
            if prev_fp == fp:
                est_p = estimate_tokens(system_static) + c_stats.compact_est_tokens
                self.tracker.record_idle_skip(model_name=model, est_prompt_tokens=est_p)
                return prev_reply, {}, saved_in_tokens, fp

        user_msg = f"{instruction.strip()}\n{compact_state}" if instruction.strip() else compact_state
        messages = self.prefix_opt.build_messages(
            system_static=system_static,
            user_dynamic=user_msg,
            extra_static_context=extra_static_context,
        )

        req_kwargs: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": extra_kwargs.pop("max_tokens", default_max_tok),
            "temperature": extra_kwargs.pop("temperature", 0.3),
        }
        # 非关键回合关闭隐形思考链（兼容 DashScope/Qwen 等 extra_body.enable_thinking）
        if self.disable_thinking_on_routine and not is_critical:
            eb = dict(extra_kwargs.pop("extra_body", None) or {})
            eb.setdefault("enable_thinking", False)
            req_kwargs["extra_body"] = eb
        req_kwargs.update(extra_kwargs)
        return None, req_kwargs, saved_in_tokens, fp

    def _finalize_response(
        self,
        *,
        agent_id: str,
        model_name: str,
        response: Any,
        saved_in_tokens: int,
        fp: str,
    ) -> str:
        counts = extract_usage_counts(response)
        self.tracker.record_call(
            model_name=model_name,
            prompt_tokens=counts["prompt_tokens"],
            cached_tokens=counts["cached_tokens"],
            completion_tokens=counts["completion_tokens"],
            reasoning_tokens=counts["reasoning_tokens"],
            compacted_saved_tokens=saved_in_tokens,
        )
        content = ""
        if isinstance(response, dict):
            choices = response.get("choices") or []
            if choices:
                content = str((choices[0].get("message") or {}).get("content") or "")
        else:
            choices = getattr(response, "choices", None) or []
            if choices:
                msg = getattr(choices[0], "message", None)
                content = str(getattr(msg, "content", "") or "")
        self._last_fp_and_reply[agent_id] = (fp, content)
        return content

    def chat_json(
        self,
        *,
        agent_id: str = "default",
        system_static: str,
        state_dict: Any,
        instruction: str = "请仅输出紧凑 JSON 决策：",
        is_critical: bool = False,
        extra_static_context: str = "",
        **extra_kwargs: Any,
    ) -> str:
        """同步调用入口：自动完成前缀缓存重排、无损瘦身、路由、思考控流与记账。"""
        cached_reply, req_kwargs, saved_in, fp = self._prepare_request(
            agent_id=agent_id,
            system_static=system_static,
            state_dict=state_dict,
            instruction=instruction,
            is_critical=is_critical,
            extra_static_context=extra_static_context,
            extra_kwargs=dict(extra_kwargs),
        )
        if cached_reply is not None:
            return cached_reply
        resp = self.raw_client.chat.completions.create(**req_kwargs)
        return self._finalize_response(
            agent_id=agent_id,
            model_name=req_kwargs["model"],
            response=resp,
            saved_in_tokens=saved_in,
            fp=fp,
        )

    async def achat_json(
        self,
        *,
        agent_id: str = "default",
        system_static: str,
        state_dict: Any,
        instruction: str = "请仅输出紧凑 JSON 决策：",
        is_critical: bool = False,
        extra_static_context: str = "",
        **extra_kwargs: Any,
    ) -> str:
        """异步调用入口（适配 AsyncOpenAI 并发多 Agent 模拟）。"""
        cached_reply, req_kwargs, saved_in, fp = self._prepare_request(
            agent_id=agent_id,
            system_static=system_static,
            state_dict=state_dict,
            instruction=instruction,
            is_critical=is_critical,
            extra_static_context=extra_static_context,
            extra_kwargs=dict(extra_kwargs),
        )
        if cached_reply is not None:
            return cached_reply
        resp = await self.raw_client.chat.completions.create(**req_kwargs)
        return self._finalize_response(
            agent_id=agent_id,
            model_name=req_kwargs["model"],
            response=resp,
            saved_in_tokens=saved_in,
            fp=fp,
        )
