"""隐含评价层（第 3.1、5.1 节：从世界事实推导出分领域指标，不压成单一好感度）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PolisFacts:
    polis_id: str
    cash: float
    weekly_revenue: float
    weekly_expense: float
    short_term_debt_due: float
    grain_stock: float
    weekly_grain_consumption: float
    weekly_grain_production: float
    army_size: int
    weekly_army_upkeep: float


@dataclass(frozen=True)
class CountryEvaluation:
    polis_id: str
    weekly_net_cashflow: float
    short_term_liquidity_gap: float    # >0 表示短期现金缺口
    food_security_weeks: float         # 断供后现有库存可撑几周
    war_sustainability_weeks: float    # 综合财政与粮食可维持当前军力的周数
    summary_warnings: list[str]


def evaluate_country(facts: PolisFacts) -> CountryEvaluation:
    """实现第 5.1 节核心例子：扩军提高即时兵力，但财政转负和粮食下降会拉低持续力。"""
    net_cf = facts.weekly_revenue - facts.weekly_expense
    liquidity_gap = max(0.0, facts.short_term_debt_due - facts.cash)

    net_grain_drain = facts.weekly_grain_consumption - facts.weekly_grain_production
    if net_grain_drain <= 0:
        food_weeks = float("inf")
    else:
        food_weeks = facts.grain_stock / net_grain_drain

    if net_cf >= 0:
        fiscal_weeks = float("inf")
    else:
        fiscal_weeks = facts.cash / abs(net_cf)

    war_sustain = min(food_weeks, fiscal_weeks)

    warnings: list[str] = []
    if liquidity_gap > 0:
        warnings.append(f"短期偿债缺口 {liquidity_gap:,.0f} 金币")
    if net_cf < 0:
        warnings.append(f"财政每周净流出 {abs(net_cf):,.0f} 金币，现金仅够支撑 {fiscal_weeks:.1f} 周")
    if food_weeks < 12:
        warnings.append(f"粮食净消耗下库存仅够 {food_weeks:.1f} 周")

    return CountryEvaluation(
        polis_id=facts.polis_id,
        weekly_net_cashflow=net_cf,
        short_term_liquidity_gap=liquidity_gap,
        food_security_weeks=food_weeks,
        war_sustainability_weeks=war_sustain,
        summary_warnings=warnings,
    )


@dataclass(frozen=True)
class BilateralFacts:
    exporter_id: str
    importer_id: str
    exporter_share_to_importer: float  # A 出口中卖给 B 的占比（如 0.60）
    importer_share_from_exporter: float  # B 进口中来自 A 的占比（如 0.80）
    exporter_switch_weeks: float       # A 换买家所需周数（如 5）
    exporter_buffer_weeks: float       # A 储备可撑周数（如 20）
    importer_switch_weeks: float       # B 换供应商所需周数（如 30）
    importer_buffer_weeks: float       # B 储备可撑周数（如 8）


def evaluate_bilateral_dependency(facts: BilateralFacts) -> dict[str, float | str]:
    """方向性贸易依赖与断供脆弱度（第 3.1 节 A/B 粮食例）。"""
    # 脆弱度 = 依赖占比 * max(0, 切换周数 - 缓冲周数) / 切换周数
    exp_gap = max(0.0, facts.exporter_switch_weeks - facts.exporter_buffer_weeks)
    imp_gap = max(0.0, facts.importer_switch_weeks - facts.importer_buffer_weeks)

    exp_vuln = facts.exporter_share_to_importer * (exp_gap / max(1.0, facts.exporter_switch_weeks))
    imp_vuln = facts.importer_share_from_exporter * (imp_gap / max(1.0, facts.importer_switch_weeks))

    if imp_vuln > exp_vuln + 0.1:
        leverage = f"{facts.exporter_id} 对 {facts.importer_id} 具备明显断供筹码"
    elif exp_vuln > imp_vuln + 0.1:
        leverage = f"{facts.importer_id} 对 {facts.exporter_id} 具备明显买方筹码"
    else:
        leverage = "双方断供承受能力大致对等"

    return {
        "exporter_vulnerability": round(exp_vuln, 4),
        "importer_vulnerability": round(imp_vuln, 4),
        "exporter_uncovered_weeks": exp_gap,
        "importer_uncovered_weeks": imp_gap,
        "leverage_assessment": leverage,
    }
