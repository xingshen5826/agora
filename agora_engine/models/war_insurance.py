"""战争共同冲击与双向承保模型（第 4.2、5.3 节与 T06）。

核心原则：
- 财产险与债券信用险必须读取同一场战争的真实损失与兑付结果，严禁独立抽样两次。
- 组合赔付方差：Var(L1 + L2) = sigma1^2 + sigma2^2 + 2 * rho * sigma1 * sigma2，相关性由共同情境自然导出，不可写死为负。
"""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class WarScenarioOutcome:
    name: str
    probability: float        # 情境概率（所有情境之和为 1）
    asset_loss: float         # 防守方受保资产实际损失（如 1000）
    bond_actual_payout: float # 进攻方债券实际兑付额（如 1150 / 250 / 0）


@dataclass(frozen=True)
class PropertyWarPolicy:
    premium: float
    coverage_ratio: float = 0.70  # 赔付比例（如 70%）
    deductible: float = 0.0       # 免赔额
    cap: float = 700.0            # 最高赔付上限

    def payout(self, asset_loss: float) -> float:
        covered = max(0.0, asset_loss * self.coverage_ratio - self.deductible)
        return min(self.cap, covered)


@dataclass(frozen=True)
class BondCreditPolicy:
    premium: float
    guaranteed_floor: float = 1050.0  # 最低兑付保障线（扣保费前）
    cap: float = 1050.0               # 最高赔付上限

    def payout(self, bond_actual_payout: float) -> float:
        shortfall = max(0.0, self.guaranteed_floor - bond_actual_payout)
        return min(self.cap, shortfall)


@dataclass
class DualUnderwritingRow:
    scenario_name: str
    probability: float
    property_payout: float
    bond_payout: float
    total_payout: float
    insurer_net_pnl: float
    cash_shortfall: float


@dataclass
class DualUnderwritingReport:
    total_premium: float
    expected_payout: float
    expected_net_pnl: float
    worst_net_pnl: float
    max_cash_shortfall: float
    payout_std_property: float
    payout_std_bond: float
    payout_correlation: float
    combined_payout_std: float
    rows: list[DualUnderwritingRow]


def evaluate_dual_underwriting(
    outcomes: list[WarScenarioOutcome],
    prop_policy: PropertyWarPolicy,
    bond_policy: BondCreditPolicy,
    insurer_reserve_cash: float = 1000.0,
) -> DualUnderwritingReport:
    """在共同战争情境下联合评估财产险 + 债券信用险的赔付、相关性与现金缺口。"""
    prob_sum = sum(o.probability for o in outcomes)
    if abs(prob_sum - 1.0) > 1e-6:
        raise ValueError(f"情境概率之和必须为 1，当前为 {prob_sum:.6f}")

    total_premium = prop_policy.premium + bond_policy.premium
    available_for_claims = insurer_reserve_cash + total_premium

    rows: list[DualUnderwritingRow] = []
    l1_list: list[float] = []
    l2_list: list[float] = []
    probs: list[float] = []

    for o in outcomes:
        p1 = prop_policy.payout(o.asset_loss)
        p2 = bond_policy.payout(o.bond_actual_payout)
        tot = p1 + p2
        pnl = total_premium - tot
        shortfall = max(0.0, tot - available_for_claims)
        rows.append(
            DualUnderwritingRow(
                scenario_name=o.name,
                probability=o.probability,
                property_payout=p1,
                bond_payout=p2,
                total_payout=tot,
                insurer_net_pnl=pnl,
                cash_shortfall=shortfall,
            )
        )
        l1_list.append(p1)
        l2_list.append(p2)
        probs.append(o.probability)

    mean1 = sum(p * x for p, x in zip(probs, l1_list))
    mean2 = sum(p * x for p, x in zip(probs, l2_list))
    var1 = sum(p * (x - mean1) ** 2 for p, x in zip(probs, l1_list))
    var2 = sum(p * (x - mean2) ** 2 for p, x in zip(probs, l2_list))
    cov12 = sum(p * (x - mean1) * (y - mean2) for p, x, y in zip(probs, l1_list, l2_list))

    std1 = math.sqrt(max(0.0, var1))
    std2 = math.sqrt(max(0.0, var2))
    corr = cov12 / (std1 * std2) if (std1 > 0 and std2 > 0) else 0.0
    combined_std = math.sqrt(max(0.0, var1 + var2 + 2.0 * cov12))

    expected_payout = mean1 + mean2
    return DualUnderwritingReport(
        total_premium=total_premium,
        expected_payout=expected_payout,
        expected_net_pnl=total_premium - expected_payout,
        worst_net_pnl=min(r.insurer_net_pnl for r in rows),
        max_cash_shortfall=max(r.cash_shortfall for r in rows),
        payout_std_property=std1,
        payout_std_bond=std2,
        payout_correlation=corr,
        combined_payout_std=combined_std,
        rows=rows,
    )
