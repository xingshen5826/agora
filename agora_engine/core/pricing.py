"""Agora v1.3 制度化数学定价、精算保费与主权信用评级中枢（core/pricing.py）。

原则：
- 将所有可由客观风险、供需、流动性与宏观基本面推导的利率、费率、损耗率与增长率收口于此；
- 消除真人玩家与 AI 盲猜利率/保费的认知门槛，所有报价均有可解释的经济学/金融学/精算学依据。
"""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class SovereignRating:
    grade: str          # AAA, AA, A, BBB, BB, B, CCC, D
    implied_pd: float   # 隐含违约概率 (0.01 ~ 0.65)
    spread_add: float   # 相对无风险基准的信用利差加点


def compute_sovereign_credit_rating(
    *,
    debt_outstanding: float,
    net_equity: float,
    prior_defaults: int,
    stability: float,
) -> SovereignRating:
    """基于负债权益比、历史违约次数与国内稳定度评定主权信用评级（AAA ~ D）。"""
    leverage = debt_outstanding / max(500.0, net_equity)
    score = 100.0
    score -= min(45.0, leverage * 35.0)
    score -= min(40.0, prior_defaults * 14.0)
    score -= max(0.0, (0.85 - stability) * 35.0)

    if score >= 88:
        return SovereignRating("AAA", 0.015, 0.000)
    if score >= 78:
        return SovereignRating("AA", 0.030, 0.008)
    if score >= 68:
        return SovereignRating("A", 0.055, 0.015)
    if score >= 56:
        return SovereignRating("BBB", 0.090, 0.025)
    if score >= 44:
        return SovereignRating("BB", 0.160, 0.045)
    if score >= 32:
        return SovereignRating("B", 0.280, 0.075)
    if score >= 20:
        return SovereignRating("CCC", 0.450, 0.110)
    return SovereignRating("D", 0.650, 0.150)


@dataclass(frozen=True)
class BankLiquidityMetrics:
    ldr: float                 # 存贷比 Loan-to-Deposit/Capital Ratio
    lcr: float                 # 流动性覆盖率 Liquidity Coverage Ratio (可用现金 / 30%客户存款)
    weekly_deposit_rate: float # 制度化周存款利率
    annual_deposit_rate: float # 等效年化存款利率
    run_risk_warning: bool     # LCR < 1.0 时触发挤兑警报


def compute_bank_deposit_rate(
    *,
    bank_available_cash: float,
    bank_deposit_liabilities: float,
    bank_loans_outstanding: float,
    annual_inflation_rate: float,
    policy_rate_offset: float = 0.0,
    reserve_ratio: float = 0.20,
) -> BankLiquidityMetrics:
    """由银行存贷比（LDR）、宏观通胀率与主动货币政策（政策利率偏移 + 准备金率）计算存款利率及流动性覆盖率（LCR）。

    公式：r_ann = r0 + policy_rate_offset + kappa * max(0, LDR - 0.65) + phi_pi * max(0, pi_ann)
    """
    funding_base = max(1000.0, bank_available_cash + bank_deposit_liabilities)
    ldr = bank_loans_outstanding / funding_base
    req_ratio = max(0.05, min(0.60, float(reserve_ratio)))
    lcr_denom = max(1.0, max(0.30, req_ratio) * bank_deposit_liabilities)
    lcr = bank_available_cash / lcr_denom if bank_deposit_liabilities > 0 else 5.0

    r0 = 0.032 + float(policy_rate_offset)  # 无风险基准年化 3.2% + 主动政策利率偏移
    ldr_premium = 0.08 * max(0.0, ldr - 0.65)
    infl_premium = 0.25 * max(0.0, min(0.40, annual_inflation_rate))
    lcr_stress = 0.03 if lcr < 1.0 else 0.0

    r_ann = max(0.005, min(0.28, r0 + ldr_premium + infl_premium + lcr_stress))
    r_week = r_ann / 52.0
    return BankLiquidityMetrics(
        ldr=round(ldr, 3),
        lcr=round(min(9.99, lcr), 2),
        weekly_deposit_rate=round(r_week, 5),
        annual_deposit_rate=round(r_ann, 4),
        run_risk_warning=(lcr < 1.0),
    )


def compute_fair_war_bond_coupon(
    *,
    attacker_power: float,
    defender_power: float,
    defeat_recovery_ratio: float = 0.25,
    liquidity_spread: float = 0.03,
) -> float:
    """无套利风险中性战争债券公平票息：r = (1 - p_win)*(1 - q_rec)/p_win + spread。"""
    total = max(1.0, attacker_power + defender_power)
    p_win = max(0.18, min(0.88, attacker_power / total))
    fair = ((1.0 - p_win) * (1.0 - defeat_recovery_ratio)) / p_win + liquidity_spread
    return round(max(0.06, min(0.35, fair)), 4)


def compute_actuarial_war_insurance_premium(
    *,
    insured_base: float,
    coverage_ratio: float,
    cap: float,
    threat_probability: float,
    loading_factor: float = 0.25,
) -> int:
    """战争财产险精算保费：Premium = (1 + theta) * E[min(cap, coverage * Loss)]。"""
    p = max(0.05, min(0.85, threat_probability))
    expected_severity = insured_base * 0.28  # 平均单次战损比例
    expected_payout = p * min(cap, coverage_ratio * expected_severity)
    return max(35, int(round((1.0 + loading_factor) * expected_payout)))


def compute_transit_insurance_premium(
    *,
    cargo_value: float,
    effective_raid_risk: float,
    loading_factor: float = 0.22,
) -> int:
    """高值商队/黄金运输险精算保费：Premium = (1 + theta) * cargo_value * raid_risk。"""
    p = max(0.01, min(0.50, effective_raid_risk))
    return max(8, int(round((1.0 + loading_factor) * cargo_value * p)))


def compute_exchange_fee_rate(
    *,
    price_volatility: float,
    recent_hub_volume: float,
    base_fee: float = 0.028,
) -> float:
    """交易所动态佣金率：随价格波动率微升、随成交规模扩大给予规模折扣，范围 [1.5%, 6.0%]。"""
    vol_add = 0.12 * max(0.0, min(0.25, price_volatility))
    scale_disc = 0.0022 * math.log1p(max(0.0, recent_hub_volume) / 500.0)
    return round(max(0.015, min(0.060, base_fee + vol_add - scale_disc)), 4)


def compute_futures_fair_price(
    *,
    spot_price: float,
    weekly_deposit_rate: float,
    spoilage_rate: float,
    weather_code: str,
    asset_id: str,
    term_weeks: int = 6,
) -> float:
    """持有成本模型（Cost-of-Carry）理论期货远期价：F = S * (1 + r + u - y)^T。

    严格遵循标准金融学符号约定（便利收益 y >= 0，其他条件不变时 y 越高，期货价 F 越低）：
    - 灾年（drought/blizzard）：粮食/燃料现货紧缺，持有现货的便利收益 y 飙升，
      使 r + u - y < 0，形成现货溢价 / 期货贴水（Backwardation, F < S）；
    - 丰年（bountiful）：供给充裕、仓库宽裕，便利收益 y 趋近于 0，
      融资成本 r 与仓储损耗 u 主导，形成期货升水（Contango, F > S）；
    - 黄金（bullion）：属金融储备资产而非消耗品，u 与 y 均极低，主要由无风险利率 r 驱动温和升水。
    """
    u = spoilage_rate if asset_id in ("grain", "grain_t4") else (0.0005 if asset_id == "bullion" else 0.002)
    y = 0.002
    if asset_id in ("grain", "grain_t4"):
        if weather_code in ("drought", "blizzard"):
            y = 0.028  # 灾年现货极度紧缺 -> 高便利收益 -> Backwardation (F < S)
        elif weather_code == "bountiful":
            y = 0.000  # 丰年现货充裕 -> 零便利收益 -> Contango (F > S)
        else:
            y = 0.004
    elif asset_id == "fuel":
        if weather_code == "blizzard":
            y = 0.022  # 寒潮燃料紧缺 -> 高便利收益 -> Backwardation (F < S)
        else:
            y = 0.002
    elif asset_id == "bullion":
        y = 0.000      # 黄金无消耗性便利收益，遵循纯利率平价温和升水
    factor = max(0.5, 1.0 + weekly_deposit_rate + u - y) ** term_weeks
    return round(max(1.0, spot_price * factor), 2)


# 一篮子实体商品 CPI 权重（以居民日常与基础生产消费品为主，不含纯金融避险黄金）
CPI_BASKET_WEIGHTS: dict[str, float] = {
    "grain": 0.40,
    "grain_t4": 0.12,
    "infra_t4": 0.16,
    "fuel": 0.14,
    "culture_t4": 0.10,
    "arms_t4": 0.08,
}


def compute_cpi_index(
    *,
    current_prices: dict[str, float],
    base_prices: dict[str, float],
    weights: dict[str, float] | None = None,
) -> tuple[float, float]:
    """计算拉斯贝尔加权商品价格指数 CPI（基期=100）及累计商品通胀率。

    Returns:
        (cpi_index, cpi_inflation_rate) 例如 (108.50, 0.0850) 表示累计物价上涨 +8.50%。
    """
    w_map = weights or CPI_BASKET_WEIGHTS
    num, den = 0.0, 0.0
    for asset, w in w_map.items():
        p0 = float(base_prices.get(asset, 0.0))
        pt = float(current_prices.get(asset, p0))
        if p0 > 0 and w > 0:
            num += w * (pt / p0)
            den += w
    if den <= 0:
        return 100.0, 0.0
    ratio = num / den
    return round(100.0 * ratio, 2), round(ratio - 1.0, 4)


def compute_dynamic_escort_fee(
    *,
    troops_promised: int,
    route_raid_risk: float,
    cargo_value: float = 0.0,
) -> int:
    """按护航兵力成本、路线劫掠风险与货值精算护航服务费。"""
    base = troops_promised * 4.2
    risk_mult = 1.0 + max(0.0, route_raid_risk) * 3.5
    val_add = cargo_value * 0.025
    return max(120, int(round(base * risk_mult + val_add)))


def compute_dynamic_pop_growth_rate(
    *,
    base_rate: float,
    happiness: float,
    housing_ratio: float,
) -> float:
    """幸福度与住房宽裕度驱动的动态人口自然增长率（极低幸福度时增长停滞）。"""
    h_mult = max(0.0, 0.35 + 0.85 * happiness)
    house_mult = max(0.15, min(1.15, housing_ratio))
    return round(base_rate * h_mult * house_mult, 5)


def compute_dynamic_depreciation_rate(
    *,
    base_delta: float,
    facility_integrity: float,
    in_recent_war: bool = False,
) -> float:
    """设施完好度与战损驱动的动态资本折旧率。"""
    dmg_mult = 1.0 + 0.55 * max(0.0, 1.0 - facility_integrity) + (0.25 if in_recent_war else 0.0)
    return round(base_delta * dmg_mult, 5)


def compute_dynamic_spoilage_rate(
    *,
    base_spoilage: float,
    weather_code: str,
    warehouse_fill_ratio: float,
) -> float:
    """气候湿度与满仓率驱动的动态仓储损耗率。"""
    w_mult = 1.25 if weather_code == "blizzard" else (1.10 if weather_code == "drought" else 1.0)
    fill_add = 1.0 + 1.8 * max(0.0, warehouse_fill_ratio - 0.85)
    return round(min(0.20, base_spoilage * w_mult * fill_add), 5)


def compute_bond_credit_insurance_premium(
    *,
    principal: float,
    guaranteed_floor: float,
    implied_pd: float,
    defeat_recovery_ratio: float = 0.25,
    loading_factor: float = 0.28,
) -> int:
    """战争债券最低兑付信用险精算保费（构想 §4.2 / T06）。

    公式：Premium = (1 + theta) * PD * max(0, guaranteed_floor - principal * q_rec)
    """
    pd = max(0.04, min(0.80, implied_pd))
    expected_shortfall = max(0.0, guaranteed_floor - principal * defeat_recovery_ratio)
    return max(40, int(round((1.0 + loading_factor) * pd * expected_shortfall)))


def compute_reconstruction_loan_terms(
    *,
    principal: float,
    normal_rate: float,
    tech_market_value: float,
    max_sublicense_grants: int = 3,
) -> dict[str, float]:
    """战后重建贷款换技术再许可的透明拆账定价（构想 §3.3 & §4.5）。

    将正常商业利率与技术再许可权折让分开列示，避免隐藏贴息。
    """
    sublicense_value_est = tech_market_value * min(0.75, 0.22 * max(1, max_sublicense_grants))
    rate_discount = min(normal_rate - 0.02, sublicense_value_est / max(500.0, principal * 3.0))
    concessional_rate = round(max(0.02, normal_rate - max(0.0, rate_discount)), 4)
    return {
        "normal_rate": round(normal_rate, 4),
        "concessional_rate": concessional_rate,
        "implied_tech_subsidy_gold": round(principal * max(0.0, normal_rate - concessional_rate), 2),
        "estimated_sublicense_value": round(sublicense_value_est, 2),
    }


def compute_land_restoration_price(
    *,
    land_units: float,
    avg_grain_price: float,
    seller_land_surplus_ratio: float = 0.30,
) -> int:
    """流亡政府买地复国公允地价（基于当前粮价与卖家土地宽裕度）。"""
    unit_price = max(6.0, avg_grain_price * 0.65) * (1.25 - 0.50 * max(0.0, min(0.8, seller_land_surplus_ratio)))
    return max(300, int(round(land_units * unit_price)))


def compute_cds_spread(
    *,
    implied_pd: float,
    recovery_rate: float = 0.30,
    loading_factor: float = 0.25,
) -> dict[str, float]:
    """信用违约互换（CDS）精算利差公式：Spread_ann = PD * (1 - R) * (1 + theta)。

    返回年化利差与周度保费率（供裸买 CDS 与对冲 CDS 统一报价）。
    """
    pd = max(0.01, min(0.85, float(implied_pd)))
    rec = max(0.0, min(0.85, float(recovery_rate)))
    ann_spread = pd * (1.0 - rec) * (1.0 + max(0.0, loading_factor))
    ann_spread = max(0.012, min(0.65, ann_spread))
    return {
        "annual_spread": round(ann_spread, 4),
        "weekly_spread": round(ann_spread / 52.0, 6),
    }


def compute_cds_mtm_value(
    *,
    notional: float,
    locked_weekly_spread: float,
    current_weekly_spread: float,
    remaining_weeks: int,
    weekly_discount_rate: float = 0.001,
) -> float:
    """CDS 二级市场公允估值（Mark-to-Market）：剩余期利差现值差 + 违约风险溢价。

    当参考城邦信用恶化（current_weekly_spread > locked_weekly_spread），
    早期低价锁定保费的 CDS 合约市价暴涨，持有人可在二级市场高价转手获利。
    """
    rem = max(0, int(remaining_weeks))
    if rem == 0 or notional <= 0:
        return 0.0
    diff = current_weekly_spread - locked_weekly_spread
    annuity = sum(1.0 / ((1.0 + max(0.0, weekly_discount_rate)) ** t) for t in range(1, rem + 1))
    # 计入剩余期风险加速因子（反映信用利差跳升的即时资本利得）
    mtm = notional * diff * annuity * 2.2
    return round(mtm, 2)


def _norm_cdf(x: float) -> float:
    """标准正态累积分布函数（纯 Python math.erf 实现，零第三方依赖）。"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def compute_european_option_premium(
    *,
    option_type: str,
    spot_price: float,
    strike_price: float,
    term_weeks: int = 8,
    annual_risk_free_rate: float = 0.04,
    annual_volatility: float = 0.30,
    loading_factor: float = 0.08,
) -> float:
    """Black-Scholes 欧式大宗商品期权单份权利金精算（Call 涨价封顶权 / Put 跌价托底险）。"""
    opt = option_type.lower().strip()
    if opt not in ("call", "put"):
        raise ValueError(f"option_type 必须为 'call' 或 'put'，收到: {option_type}")
    s = max(0.01, float(spot_price))
    k = max(0.01, float(strike_price))
    t = max(1.0 / 52.0, float(term_weeks) / 52.0)
    r = max(0.0, float(annual_risk_free_rate))
    sigma = max(0.05, min(2.0, float(annual_volatility)))

    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-r * t)

    if opt == "call":
        fair = s * _norm_cdf(d1) - k * disc * _norm_cdf(d2)
    else:
        fair = k * disc * _norm_cdf(-d2) - s * _norm_cdf(-d1)

    return round(max(0.10, fair * (1.0 + max(0.0, loading_factor))), 4)
