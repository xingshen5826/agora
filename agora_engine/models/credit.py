"""信贷、战争债券定价与违约清算模型（第 3.3、4.2、5.3 节与 T04/T08）。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LoanDistribution:
    """分情境偿付概率分布（整期一次还本付息，T04）。"""

    p_full: float = 0.85            # 正常还本付息
    p_principal_only: float = 0.05  # 只还本金
    p_half_principal: float = 0.06  # 只还一半本金
    p_zero: float = 0.04            # 零回收

    def validate(self) -> None:
        total = self.p_full + self.p_principal_only + self.p_half_principal + self.p_zero
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"概率和必须为 1，当前为 {total:.6f}")


def loan_expected_return(principal: float, rate: float, dist: LoanDistribution) -> float:
    """计算给定整期利率与回收分布下的贷款期望净收益。"""
    dist.validate()
    # 正常还本付息赚 +P*r；只还本赚 0；还一半本亏 0.5*P；零回收亏 1.0*P
    return principal * (
        dist.p_full * rate
        - dist.p_half_principal * 0.5
        - dist.p_zero * 1.0
    )


def loan_breakeven_rate(dist: LoanDistribution) -> float:
    """期望净收益为 0 时的平衡整期利率。"""
    dist.validate()
    if dist.p_full <= 0:
        return float("inf")
    return (dist.p_half_principal * 0.5 + dist.p_zero) / dist.p_full


def war_bond_expected_return(
    principal: float,
    win_prob: float,
    coupon_rate: float,
    defeat_recovery_ratio: float,
) -> float:
    """战争债券简化单元测试期望净收益：P * [p*r - (1-p)*(1-q)]（第 5.3 节）。"""
    return principal * (win_prob * coupon_rate - (1.0 - win_prob) * (1.0 - defeat_recovery_ratio))


def war_bond_breakeven_win_prob(coupon_rate: float, defeat_recovery_ratio: float) -> float:
    """战争债券期望净收益为 0 时的平衡胜率。"""
    loss_on_defeat = 1.0 - defeat_recovery_ratio
    denom = coupon_rate + loss_on_defeat
    if denom <= 0:
        return 0.0
    return loss_on_defeat / denom


@dataclass
class QuoteBand:
    can_lend: bool
    min_rate: float
    max_rate: float
    max_principal: int
    reasons: list[str] = field(default_factory=list)


def quote_loan_band(
    requested_principal: int,
    lender_available_cash: int,
    borrower_net_weekly_cashflow: float,
    borrower_existing_debt: float,
    collateral_value: float,
    is_war_purpose: bool,
    prior_defaults: int = 0,
    bilateral_credit_trust: float = 0.5,  # 0~1，0.5 中性
    rate_config: object | None = None,    # 可传入 core.config.InterestRateConfig
) -> QuoteBand:
    """按第 3.3 节建议计算顺序生成有上下限的贷款报价区间与可读解释（支持从 WorldConfig 读取利率参数）。"""
    from ..core.config import InterestRateConfig

    rc = rate_config if isinstance(rate_config, InterestRateConfig) else InterestRateConfig()
    reasons: list[str] = []

    # 1) 基础档位
    if is_war_purpose:
        base_min, base_max = rc.war_min_rate, rc.war_max_rate
        reasons.append(f"战争/扩军融资基础档位：{base_min*100:.0f}%–{base_max*100:.0f}%")
    else:
        base_min, base_max = rc.normal_min_rate, rc.normal_max_rate
        reasons.append(f"普通建设/贸易融资基础档位：{base_min*100:.0f}%–{base_max*100:.0f}%")

    # 2) 客户风险修正
    risk_add = 0.0
    if borrower_net_weekly_cashflow < 0:
        risk_add += rc.negative_cashflow_add
        reasons.append(f"借款方周净现金流为负（+{rc.negative_cashflow_add*100:.1f}%）")
    if borrower_existing_debt > 0 and requested_principal > 0:
        debt_ratio = borrower_existing_debt / max(1.0, collateral_value + requested_principal)
        if debt_ratio > rc.high_debt_ratio_threshold:
            risk_add += rc.high_debt_add
            reasons.append(f"存量债务相对抵押/规模偏高（+{rc.high_debt_add*100:.1f}%）")
    if prior_defaults > 0:
        penalty = min(rc.prior_default_cap, rc.prior_default_add_per_time * prior_defaults)
        risk_add += penalty
        reasons.append(f"历史违约 {prior_defaults} 次（+{penalty*100:.1f}%）")

    # 3) 抵押与双边信用修正
    if collateral_value >= requested_principal:
        risk_add -= rc.full_collateral_discount
        reasons.append(f"抵押物足额覆盖本金（-{rc.full_collateral_discount*100:.1f}%）")
    if bilateral_credit_trust >= rc.high_trust_threshold:
        risk_add -= rc.high_trust_discount
        reasons.append(f"双边金融履约记录良好（-{rc.high_trust_discount*100:.1f}%）")
    elif bilateral_credit_trust <= rc.low_trust_threshold:
        risk_add += rc.low_trust_add
        reasons.append(f"双边金融互信较低（+{rc.low_trust_add*100:.1f}%）")

    min_rate = max(rc.min_floor_rate, round(base_min + risk_add, 4))
    max_rate = max(min_rate + rc.min_band_width, round(base_max + risk_add, 4))

    # 4) 额度限制（受出借方可用现金和风险上限约束）
    risk_cap_factor = 1.0
    if prior_defaults >= 2 or (is_war_purpose and borrower_net_weekly_cashflow < -200):
        risk_cap_factor = 0.5
        reasons.append("高风险触发额度收缩（最高按申请额 50% 评估，或建议改发债券）")

    max_principal = int(min(lender_available_cash, requested_principal * risk_cap_factor))
    can_lend = max_principal > 0 and prior_defaults < 3
    if not can_lend:
        reasons.append("风险过高或可用资金不足，建议拒绝或要求第三方担保")

    return QuoteBand(
        can_lend=can_lend,
        min_rate=min_rate,
        max_rate=max_rate,
        max_principal=max_principal,
        reasons=reasons,
    )


@dataclass(frozen=True)
class Claim:
    claim_id: str
    creditor_id: str
    amount: int
    priority: int = 1  # 数字越小优先级越高（1 优先于 2）


def liquidate_cash(available_cash: int, claims: list[Claim]) -> dict[str, dict[str, int]]:
    """按合同顺位 + 同级按比例清算有限现金（第 5.2 节、4.2 节）。

    保证对称性：同级债权人按债权比例分配，不因城邦编号顺序产生偏袒。
    返回 {claim_id: {"paid": ..., "unpaid": ...}}。
    """
    remaining = max(0, int(available_cash))
    result: dict[str, dict[str, int]] = {}
    tiers = sorted({c.priority for c in claims})

    for tier in tiers:
        tier_claims = [c for c in claims if c.priority == tier]
        tier_total = sum(c.amount for c in tier_claims)
        if tier_total <= 0:
            for c in tier_claims:
                result[c.claim_id] = {"paid": 0, "unpaid": 0}
            continue

        if remaining >= tier_total:
            for c in tier_claims:
                result[c.claim_id] = {"paid": c.amount, "unpaid": 0}
            remaining -= tier_total
        elif remaining == 0:
            for c in tier_claims:
                result[c.claim_id] = {"paid": 0, "unpaid": c.amount}
        else:
            # 同级按比例向下取整，保证对称与不超付
            exact_shares = [(c, remaining * c.amount / tier_total) for c in tier_claims]
            paid_map = {c.claim_id: int(share) for c, share in exact_shares}
            used = sum(paid_map.values())
            remaining -= used
            for c in tier_claims:
                p = paid_map[c.claim_id]
                result[c.claim_id] = {"paid": p, "unpaid": c.amount - p}

    return result
