"""国内周度税收结算模块（各国独立税率 + 真实成交活动流转税，经 SettlementBus 写入国库）。

改进（解决“纯按潜在产出印钱、与贸易封锁脱钩”的问题）：
- 税收由两部分构成：
  1) 基础内需税（按潜在国内产出 Y 的基础比例征收，保障基本行政运转）；
  2) 真实商业流转税（按本周真实对外成交额 exports + imports 与税率挂钩，遭遇封锁或萧条时税收真实下滑）。
"""

from __future__ import annotations

from dataclasses import dataclass

from .bus import SettlementBus, SystemCashEffect
from .config import WorldConfig
from .metrics import compute_polis_metrics
from .schema import Gold, PolisId, to_gold
from .world_state import WorldState


@dataclass(frozen=True)
class WeeklyTaxReport:
    polis_id: PolisId
    tax_rate: float
    gross_output_y: float
    base_tax: Gold
    turnover_tax: Gold
    tax_collected: Gold
    laffer_factor: float = 1.0


def laffer_compliance_factor(tax_rate: float) -> float:
    """拉弗曲线（Laffer Curve）合规/效率阻尼因子。

    - 低中税率（<= 12%）几乎无逃税损耗（~1.00）；
    - 默认税率（14%~16%）保持 ~0.99 高度无损；
    - 税率超过 26% 后触发显著商业萎缩与逃税，实际税收总量见顶回落，
      体现过度征税反噬税基的真实经济规律。
    """
    t = max(0.0, float(tax_rate))
    if t <= 0.12:
        return 1.0
    return 1.0 / (1.0 + ((t - 0.12) / 0.22) ** 2.2)


def collect_weekly_domestic_tax(
    state: WorldState,
    bus: SettlementBus,
    polis_id: str | PolisId,
    *,
    config: WorldConfig | None = None,
    week_index: int | None = None,
    turnover_tax_share: float = 0.0,  # >0 时启用“基础内需税 + 真实贸易流转税”混合口径
) -> WeeklyTaxReport:
    cfg = config or WorldConfig()
    pid = PolisId(str(polis_id))
    prof = state.profiles[pid]
    m = compute_polis_metrics(state, pid, config=cfg)

    scale = max(0.0, cfg.rates.domestic_tax_cash_scale)
    if scale <= 0.0:
        return WeeklyTaxReport(pid, prof.params.tax_rate, m.macro.gross_output_y, Gold(0), Gold(0), Gold(0))

    laffer = laffer_compliance_factor(prof.params.tax_rate)

    if turnover_tax_share > 0.0:
        # 混合税制：小头为基础内需税，大头直接挂钩真实市场成交额（封锁/萧条时税收真实下滑）
        base_part = m.macro.tax_revenue_t * laffer * scale * (1.0 - min(0.85, turnover_tax_share))
        real_turnover = prof.facts.last_week_exports + prof.facts.last_week_imports
        turnover_part = real_turnover * prof.params.tax_rate * laffer * turnover_tax_share
        base_g = to_gold(base_part)
        turn_g = to_gold(turnover_part)
        tax_gold = to_gold(int(base_g) + int(turn_g))
    else:
        base_g = to_gold(m.macro.tax_revenue_t * laffer * scale)
        turn_g = Gold(0)
        tax_gold = base_g

    if int(tax_gold) > 0:
        tx_id = f"fiscal:w{week_index}:{pid}:tax" if week_index is not None else None
        bus.apply_effects(
            [
                SystemCashEffect(
                    tx_id=tx_id,
                    polis_id=pid,
                    delta=int(tax_gold),
                    reason=f"国内周度税收（税率 {prof.params.tax_rate*100:.0f}%，拉弗 {laffer:.2f}，基础 {int(base_g)} + 流转 {int(turn_g)}）",
                )
            ]
        )
    return WeeklyTaxReport(
        polis_id=pid,
        tax_rate=prof.params.tax_rate,
        gross_output_y=m.macro.gross_output_y,
        base_tax=base_g,
        turnover_tax=turn_g,
        tax_collected=tax_gold,
        laffer_factor=round(laffer, 4),
    )
