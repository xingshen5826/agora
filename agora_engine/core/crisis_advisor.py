"""Agora Engine 旁路危机诊断顾问、一揽子组合方案生成器与工具效果速查卡（零第三方依赖）。

核心定位（严格无侵入原则）：
- 本模块【不修改】引擎任何核心经济公式，【不凭空】注入或扣除任何资金；
- 它只做三件事，帮助人类玩家或 AI 更好地理解和使用底层硬核工具：
  1) 工具效果速查卡（TOOL_TOOLTIPS）：极简说明每个工具/旋钮“拉高/拉低或启用后会产生什么效果与代价”，
     供前端做工具面板的 `?` 悬浮提示；
  2) 危机诊断与组合方案（CrisisAdvisor）：检测到真实危机时，按当前账面数据实时算出 2~3 套
     100% 合法、零印钞的组合动作包，明码标价写清收益与代价；
  3) 玩家/AI 拥有完全自主权：可一键采纳某套方案（按序提交标准动作），也可自行微调单个旋钮，
     更可以直接驳回所有方案一意孤行（后果由真实复式账本与市场规则承担）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .fiscal import laffer_compliance_factor
from .monetary_policy import MonetaryPolicyBoard
from .pricing import compute_bank_deposit_rate
from .schema import PolisId
from .world_state import WorldState


# =====================================================================
# 1. 工具面板极简效果速查卡（不写长篇教学，只讲直接效果与代价）
# =====================================================================

TOOL_TOOLTIPS: Dict[str, Dict[str, Any]] = {
    "set_tax_rate": {
        "name": "国内税率调节",
        "category": "财政政策",
        "summary": "调整本国周度税收比例（存在真实拉弗曲线拐点）。",
        "increase_effect": "税率 <= 26% 时提高国库周收入；超过 26% 后逃税与商业萎缩剧增，实际入库税收反而见顶回落。",
        "decrease_effect": "短期减少国库现金流入，但若原税率高于 26%，适度降税反而能恢复商业合规度、保住税基。",
        "cost_or_risk": "税率过低会导致财政入不敷出；税率过高会反噬税基并诱发社会动荡。",
    },
    "set_policy_rate": {
        "name": "基准利率调节（加息 / 降息）",
        "category": "货币政策（零印钞）",
        "summary": "金融城邦/货币当局主动调整基准利率偏移（-300 ~ +800 bps）。",
        "increase_effect": "抬高存款利率吸收市场热钱（给通胀降温），支撑本币汇率升值（IRP），同时抬高对外放贷利率。",
        "decrease_effect": "降低存款吸引力与借贷成本，促使存量资金流向实体与贸易（缓解钱荒），本币汇率承压贬值。",
        "cost_or_risk": "加息可能刺破高负债城邦的债务泡沫引发违约；通胀期强行降息会加剧物价失控与贬值。",
    },
    "set_reserve_ratio": {
        "name": "法定存款准备金率（升准 / 降准）",
        "category": "货币政策（零印钞）",
        "summary": "规定银行必须留在账上、不得贷出的存款现金比例（5% ~ 60%）。",
        "increase_effect": "收缩银行可贷现金上限，给过热信贷降温，同时增厚银行抗挤兑安全垫（提高 LCR）。",
        "decrease_effect": "在不印一分钱的前提下释放银行存量可贷额度，提高信用乘数与货币周转速度。",
        "cost_or_risk": "降准过低会让银行流动性缓冲变薄，一旦大储户集中取现将触发挤兑预警。",
    },
    "pledge_bullion": {
        "name": "黄金抵押融资",
        "category": "信用与流动性工具",
        "summary": "把库存黄金抵押给金融城邦，立刻换取真实可用现金（到期还本付息赎回）。",
        "use_effect": "无需抛售黄金即可快速渡过短期现金流危机，避免违约或断粮。",
        "cost_or_risk": "抵押期间丧失该批黄金的处置权，并需支付利息；逾期不赎将永久丧失抵押品。",
    },
    "warehouse_receipt_pledge": {
        "name": "三方仓单质押",
        "category": "信用与流动性工具",
        "summary": "将存放在贸易城邦仓库的大宗商品（粮食/建材/燃料）生成仓单向银行质押贷款。",
        "use_effect": "把积压库存盘活为周转现金，适合丰年滞销或急需现金周转时使用。",
        "cost_or_risk": "需承担仓储费与贷款利息；若商品市价暴跌或违约，仓单将被银行强平处置。",
    },
    "sign_long_forward": {
        "name": "长期远期协议（Forward）",
        "category": "四大衍生品",
        "summary": "与对手方约定未来 12–24 周按锁定价格交割大宗商品。",
        "use_effect": "提前锁死未来采购成本或销售收入，彻底隔绝中途物价暴涨暴跌风险。",
        "cost_or_risk": "若到期时市价朝相反方向变动，你必须按约定价履约，放弃额外超额利润。",
    },
    "buy_option": {
        "name": "欧式大宗商品期权（Call / Put）",
        "category": "四大衍生品",
        "summary": "支付一笔权利金，买入涨价封顶权（Call）或跌价托底险（Put）。",
        "use_effect": "行情不利时由卖方现金赔付差价（如大旱粮价暴涨时 Call 赚钱补差），行情有利时放弃行权。",
        "cost_or_risk": "开仓即需支付不可退还的期权权利金（波动率越大越贵）。",
    },
    "open_cds": {
        "name": "主权信用违约互换（CDS）",
        "category": "四大衍生品",
        "summary": "按周支付保费，对冲某国债务违约风险，或裸买做空某国主权信用。",
        "use_effect": "一旦标的国家宣布主权违约，卖方按名义本金赔付给你；违约风险上升时还可二级市场高价转手。",
        "cost_or_risk": "若标的国家始终按期还债未违约，每周支付的保费将全部成为沉没成本。",
    },
    "declare_sovereign_default": {
        "name": "宣布主权违约",
        "category": "债务重组与止损",
        "summary": "正式宣布无力偿还到期主权债务，立即停止对外偿付本息。",
        "use_effect": "瞬间止住国库失血，保留残余现金维持国内基本运转。",
        "cost_or_risk": "主权信用评级立即跌至 D 级、未来借贷成本飙升、全图信任大跌，并立刻引爆市场上的 CDS 赔付。",
    },
    "reconstruction_tech_swap": {
        "name": "重建低息贷换技术有限再许可",
        "category": "跨领域组合工具",
        "summary": "以授予金融/合作方有限次技术再许可为代价，换取低于市价的重建融资。",
        "use_effect": "信用破损或战后缺钱时，绕开高利贷拿到低息救命钱。",
        "cost_or_risk": "让渡部分核心科技独占优势（可限定禁止转售给敌对国）。",
    },
    "bilateral_war_hedge": {
        "name": "双向战争风险对冲组合",
        "category": "跨领域组合工具",
        "summary": "将战时财产险与战争债券信用险打包，同步对冲同一场战争的胜负风险。",
        "use_effect": "无论战局胜败，都能保住核心资产或债权底线，避免一战归零。",
        "cost_or_risk": "需支付双重保费，会压缩战胜时的净收益。",
    },
    "exile_restoration": {
        "name": "流亡政府海外存款买地复国",
        "category": "主权恢复工具",
        "summary": "城邦沦陷流亡后，动用此前存放在中立金融城邦的海外存款向他国购地复国。",
        "use_effect": "恢复主权身份、重新获得领土与生产能力。",
        "cost_or_risk": "必须完整继承流亡前的所有未偿债务（严禁借流亡洗债）。",
    },
}


def get_tool_help_catalog() -> Dict[str, Dict[str, Any]]:
    """返回全部工具/政策旋钮的极简效果速查卡（深拷贝纯字典，可直接序列化为 JSON）。"""
    return {k: dict(v) for k, v in TOOL_TOOLTIPS.items()}


# =====================================================================
# 2. 旁路危机诊断与一揽子组合方案生成器
# =====================================================================

@dataclass
class AdvisoryPackage:
    package_id: str
    crisis_type: str
    title: str
    risk_profile: str  # "conservative" | "balanced" | "aggressive"
    summary: str
    expected_benefits: List[str]
    real_costs: List[str]
    actions: List[Dict[str, Any]]
    can_reject: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "package_id": self.package_id,
            "crisis_type": self.crisis_type,
            "title": self.title,
            "risk_profile": self.risk_profile,
            "summary": self.summary,
            "expected_benefits": list(self.expected_benefits),
            "real_costs": list(self.real_costs),
            "actions": [dict(a) for a in self.actions],
            "can_reject": self.can_reject,
        }


@dataclass
class CrisisAlert:
    crisis_type: str
    severity: str  # "warning" | "critical"
    headline: str
    diagnosis: str
    metrics: Dict[str, Any]
    packages: List[AdvisoryPackage] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "crisis_type": self.crisis_type,
            "severity": self.severity,
            "headline": self.headline,
            "diagnosis": self.diagnosis,
            "metrics": dict(self.metrics),
            "packages": [p.to_dict() for p in self.packages],
        }


class CrisisAdvisor:
    """只读诊断城邦危机并按当前账面数据生成零印钞一揽子组合方案。"""

    def diagnose(
        self,
        ws: WorldState,
        polis_id: str,
        *,
        policy_board: Optional[MonetaryPolicyBoard] = None,
        annual_cpi_inflation: float = 0.0,
        grain_spot_price: float = 15.0,
        bank_deposit_liabilities: float = 0.0,
        bank_loans_outstanding: float = 0.0,
        outstanding_debt: float = 0.0,
        sovereign_rating: str = "AA",
    ) -> Dict[str, Any]:
        pid_str = str(polis_id)
        pid = PolisId(pid_str)
        if pid not in ws.profiles:
            raise KeyError(f"未找到城邦: {pid_str}")

        prof = ws.profiles[pid]
        avail_cash = float(ws.available_cash_of(pid))
        bullion = float(ws.available_asset_of(pid, "bullion")) if "bullion" in [str(a) for a in ws.assets.all_assets()] else 0.0
        grain = float(ws.available_asset_of(pid, "grain"))
        tax_rate = float(prof.params.tax_rate)
        is_finance = (prof.role == "finance") or bool(getattr(prof.params, "can_provide_financial_services", False))
        stance = policy_board.stance_of(pid_str) if policy_board is not None else None

        # 估算每周刚性支出（军费维护 + 基本运营）
        weekly_upkeep_est = max(120.0, float(prof.params.troops) * 2.5 + float(prof.population.population) * 0.12)
        runway_weeks = round(avail_cash / weekly_upkeep_est, 2)

        alerts: List[CrisisAlert] = []

        # --- 危机 1：过度征税跌入拉弗曲线右侧 ---
        if tax_rate > 0.26:
            cur_laffer = laffer_compliance_factor(tax_rate)
            opt_rate = 0.22
            opt_laffer = laffer_compliance_factor(opt_rate)
            alerts.append(
                CrisisAlert(
                    crisis_type="laffer_overtax",
                    severity="critical" if tax_rate >= 0.34 else "warning",
                    headline=f"过度征税反噬税基（当前税率 {tax_rate*100:.1f}%，合规效率仅 {cur_laffer*100:.0f}%）",
                    diagnosis="税率已越过拉弗曲线拐点，继续重税只会导致逃税与商业萎缩，国库实际税收反降。",
                    metrics={"tax_rate": tax_rate, "laffer_factor": round(cur_laffer, 3)},
                    packages=[
                        AdvisoryPackage(
                            package_id=f"{pid_str}:laffer_cut_to_optimal",
                            crisis_type="laffer_overtax",
                            title="减税休养方案（回调至拉弗高效区 22%）",
                            risk_profile="conservative",
                            summary="将税率从过高区间下调至 22%，恢复商业合规度与长期税基。",
                            expected_benefits=[
                                f"税收合规效率由 {cur_laffer*100:.0f}% 回升至 {opt_laffer*100:.0f}%",
                                "抑制人口外流与国内动荡风险",
                            ],
                            real_costs=["需放弃高名义税率，短期内无法靠横征暴敛强行筹军费"],
                            actions=[
                                {
                                    "polis_id": pid_str,
                                    "action": "set_tax_rate",
                                    "params": {"target_rate": opt_rate, "reason": "回调至拉弗曲线高效区"},
                                }
                            ],
                        )
                    ],
                )
            )

        # --- 危机 2：现金流枯竭 / 流动性钱荒 ---
        if runway_weeks < 3.0 or avail_cash < 500.0:
            pkgs: List[AdvisoryPackage] = []
            if bullion >= 5.0:
                pledge_qty = int(min(bullion, max(5.0, bullion * 0.5)))
                est_cash = pledge_qty * 45  # 约按 45 金/单位黄金抵押估值
                pkgs.append(
                    AdvisoryPackage(
                        package_id=f"{pid_str}:liquidity_pledge_bullion",
                        crisis_type="liquidity_crunch",
                        title=f"黄金抵押应急方案（抵押 {pledge_qty} 单位黄金）",
                        risk_profile="conservative",
                        summary="不动用主权信用违约，把库存黄金抵押给金融城邦换取真实流动现金。",
                        expected_benefits=[f"立即获得约 +{est_cash} 金真实可用现金（零印钞）", "完整保住主权信用评级"],
                        real_costs=[f"抵押期间冻结 {pledge_qty} 单位黄金，需按期支付利息并赎回"],
                        actions=[
                            {
                                "polis_id": pid_str,
                                "action": "pledge_bullion",
                                "params": {"qty": pledge_qty, "reason": "应急流动性周转"},
                            }
                        ],
                    )
                )
            if is_finance and stance is not None and stance.reserve_ratio > 0.12:
                new_rr = round(max(0.10, stance.reserve_ratio - 0.08), 2)
                pkgs.append(
                    AdvisoryPackage(
                        package_id=f"{pid_str}:liquidity_cut_reserve_and_rate",
                        crisis_type="liquidity_crunch",
                        title=f"宽信用降准降息组合（准备金率→{new_rr*100:.0f}%，降息 100bp）",
                        risk_profile="balanced",
                        summary="不凭空印钱，通过下调法定准备金率与基准利率释放存量可贷额度、加速货币流速。",
                        expected_benefits=[
                            f"法定准备金率由 {stance.reserve_ratio*100:.0f}% 降至 {new_rr*100:.0f}%，立即释放存量可贷现金",
                            "压低全市场借贷成本，缓解实体钱荒",
                        ],
                        real_costs=["银行抗挤兑缓冲变薄，若大储户集中取现将面临 LCR 压力", "本币面临 IRP 贬值压力"],
                        actions=[
                            {
                                "polis_id": pid_str,
                                "action": "set_reserve_ratio",
                                "params": {"target_ratio": new_rr, "reason": "缓解流动性紧缩降准"},
                            },
                            {
                                "polis_id": pid_str,
                                "action": "set_policy_rate",
                                "params": {"delta_bps": -100, "reason": "缓解钱荒降息100bp"},
                            },
                        ],
                    )
                )
            if tax_rate < 0.20:
                new_t = round(min(0.22, tax_rate + 0.04), 3)
                pkgs.append(
                    AdvisoryPackage(
                        package_id=f"{pid_str}:liquidity_fiscal_tighten",
                        crisis_type="liquidity_crunch",
                        title=f"温和财政增收方案（税率上调至 {new_t*100:.1f}%）",
                        risk_profile="conservative",
                        summary="在拉弗安全区间内温和上调税率，依靠常规财政逐步修复现金储备。",
                        expected_benefits=[f"周度常规税收提升，仍在拉弗高效区（合规度 {laffer_compliance_factor(new_t)*100:.0f}%）"],
                        real_costs=["见效较慢（需数周累积），略微增加国内税负"],
                        actions=[
                            {
                                "polis_id": pid_str,
                                "action": "set_tax_rate",
                                "params": {"target_rate": new_t, "reason": "温和增收修复国库现金"},
                            }
                        ],
                    )
                )
            alerts.append(
                CrisisAlert(
                    crisis_type="liquidity_crunch",
                    severity="critical" if runway_weeks < 1.5 else "warning",
                    headline=f"现金流告急（可用现金 {avail_cash:.0f} 金，仅够支撑约 {runway_weeks:.1f} 周）",
                    diagnosis="国库流动现金偏低，若遭遇突发战事或大旱涨价，极易陷入支付违约或断粮。",
                    metrics={"available_cash": avail_cash, "runway_weeks": runway_weeks, "bullion": bullion},
                    packages=pkgs,
                )
            )

        # --- 危机 3：主权债务濒危 ---
        debt_to_cash = round(outstanding_debt / max(1.0, avail_cash), 2)
        if outstanding_debt > 0 and (debt_to_cash >= 2.5 or sovereign_rating in ("BB", "B", "CCC", "D")):
            debt_pkgs: List[AdvisoryPackage] = [
                AdvisoryPackage(
                    package_id=f"{pid_str}:debt_recon_tech_swap",
                    crisis_type="sovereign_debt_distress",
                    title="低息重建贷换技术有限再许可（保信用方案）",
                    risk_profile="balanced",
                    summary="向合作金融/科技城邦让渡有限次技术再许可，换取低于市价的债务置换融资。",
                    expected_benefits=["避免主权信用跌至 D 级与外交孤立", "拉长还款期限、显著降低当期利息压力"],
                    real_costs=["需让渡部分科技独占权（可指定排除敌对国）"],
                    actions=[
                        {
                            "polis_id": pid_str,
                            "action": "reconstruction_tech_swap",
                            "params": {"reason": "债务置换保信用"},
                        }
                    ],
                ),
                AdvisoryPackage(
                    package_id=f"{pid_str}:debt_sovereign_default",
                    crisis_type="sovereign_debt_distress",
                    title="宣布主权违约强行止损（破产重组方案）",
                    risk_profile="aggressive",
                    summary="正式宣布无力偿还到期主权债，立即停止向外失血以保住国内基本盘。",
                    expected_benefits=["立刻停止还本付息，保住国库剩余现金"],
                    real_costs=[
                        "主权信用评级立即跌至 D 级，未来借贷票息暴涨",
                        "全图信任大跌，立即触发做空本国的 CDS 赔付潮",
                    ],
                    actions=[
                        {
                            "polis_id": pid_str,
                            "action": "declare_sovereign_default",
                            "params": {"reason": "债务不可持续，主动违约止损"},
                        }
                    ],
                ),
            ]
            alerts.append(
                CrisisAlert(
                    crisis_type="sovereign_debt_distress",
                    severity="critical" if (debt_to_cash >= 4.0 or sovereign_rating in ("CCC", "D")) else "warning",
                    headline=f"主权债务警报（存量债务 {outstanding_debt:.0f} 金，债现比 {debt_to_cash}x，评级 {sovereign_rating}）",
                    diagnosis="偿债负担已严重挤压国库现金，继续硬撑可能拖垮财政并引发战败流亡。",
                    metrics={"outstanding_debt": outstanding_debt, "debt_to_cash": debt_to_cash, "rating": sovereign_rating},
                    packages=debt_pkgs,
                )
            )

        # --- 危机 4：物价飙升 / 恶性通胀 ---
        if annual_cpi_inflation >= 0.15 or grain_spot_price >= 21.0:
            inf_pkgs: List[AdvisoryPackage] = []
            if is_finance and stance is not None:
                new_rr = round(min(0.50, stance.reserve_ratio + 0.08), 2)
                inf_pkgs.append(
                    AdvisoryPackage(
                        package_id=f"{pid_str}:inflation_hike_and_tighten",
                        crisis_type="inflation_spike",
                        title=f"鹰派紧缩组合（加息 +150bp + 升准至 {new_rr*100:.0f}%）",
                        risk_profile="balanced",
                        summary="通过加息吸收市场热钱并提高准备金率收缩信贷，同时依托 IRP 支撑本币汇率。",
                        expected_benefits=[
                            "存款利率上浮 +1.5%，吸引游资回流银行给物价降温",
                            "提升本币汇率吸引力（IRP），降低进口通胀",
                        ],
                        real_costs=["推高全图借贷融资成本，可能刺破高负债盟友的债务泡沫"],
                        actions=[
                            {
                                "polis_id": pid_str,
                                "action": "set_policy_rate",
                                "params": {"delta_bps": 150, "reason": "抗恶性通胀加息150bp"},
                            },
                            {
                                "polis_id": pid_str,
                                "action": "set_reserve_ratio",
                                "params": {"target_ratio": new_rr, "reason": "抗通胀升准收紧银根"},
                            },
                        ],
                    )
                )
            # 非金融国或通用商品对冲方案：买粮食 Call 期权锁死涨价上限
            strike = round(grain_spot_price * 1.05, 2)
            inf_pkgs.append(
                AdvisoryPackage(
                    package_id=f"{pid_str}:inflation_hedge_call",
                    crisis_type="inflation_spike",
                    title=f"欧式看涨期权锁价方案（买入粮食 Call，行权价 {strike}）",
                    risk_profile="conservative",
                    summary="向金融城邦买入 8 周粮食看涨期权，为未来粮价继续暴涨封顶。",
                    expected_benefits=[f"若粮价突破 {strike} 金，由期权卖方全额现金赔付超额涨价差额"],
                    real_costs=["开仓需立即支付一笔期权权利金（通胀越高、波动越大，权利金越贵）"],
                    actions=[
                        {
                            "polis_id": pid_str,
                            "action": "buy_option",
                            "params": {
                                "asset": "grain",
                                "option_type": "call",
                                "strike_price": strike,
                                "qty": 60,
                                "term_weeks": 8,
                            },
                        }
                    ],
                )
            )
            alerts.append(
                CrisisAlert(
                    crisis_type="inflation_spike",
                    severity="critical" if annual_cpi_inflation >= 0.30 else "warning",
                    headline=f"通胀警报（年化 CPI {annual_cpi_inflation*100:+.1f}%，粮食现价 {grain_spot_price:.1f} 金）",
                    diagnosis="物价快速上涨正在侵蚀现金购买力，若不锁价或收紧流动性，实际生产成本将持续攀升。",
                    metrics={"annual_cpi_inflation": round(annual_cpi_inflation, 4), "grain_spot_price": grain_spot_price, "grain_stock": grain},
                    packages=inf_pkgs,
                )
            )

        # --- 危机 5：金融城邦挤兑风险（LCR < 1.0） ---
        if is_finance and bank_deposit_liabilities > 0:
            bm = compute_bank_deposit_rate(
                bank_available_cash=avail_cash,
                bank_deposit_liabilities=bank_deposit_liabilities,
                bank_loans_outstanding=bank_loans_outstanding,
                annual_inflation_rate=annual_cpi_inflation,
                policy_rate_offset=stance.policy_rate_offset if stance else 0.0,
                reserve_ratio=stance.reserve_ratio if stance else 0.20,
            )
            if bm.run_risk_warning:
                new_rr = round(min(0.50, (stance.reserve_ratio if stance else 0.20) + 0.10), 2)
                alerts.append(
                    CrisisAlert(
                        crisis_type="bank_run_risk",
                        severity="critical",
                        headline=f"银行流动性挤兑预警（LCR = {bm.lcr:.2f} < 1.0，存贷比 {bm.ldr:.2f}）",
                        diagnosis="可用现金已低于存款负债流动性安全线，一旦外部储户集中提现将爆发兑付危机。",
                        metrics={"lcr": bm.lcr, "ldr": bm.ldr, "deposit_liabilities": bank_deposit_liabilities},
                        packages=[
                            AdvisoryPackage(
                                package_id=f"{pid_str}:bank_defend_lcr",
                                crisis_type="bank_run_risk",
                                title=f"高息揽储 + 升准锁流动性组合（加息 +200bp，准备金率→{new_rr*100:.0f}%）",
                                risk_profile="conservative",
                                summary="立刻提高存款利率留住并吸引新存款，同时大幅升准暂停对外新增放贷。",
                                expected_benefits=["留住存量储户并吸引避险资金回流", "冻结新放贷，迅速修复 LCR 至安全线以上"],
                                real_costs=["每周存款利息支出显著增加，利差利润被压缩"],
                                actions=[
                                    {
                                        "polis_id": pid_str,
                                        "action": "set_policy_rate",
                                        "params": {"delta_bps": 200, "reason": "防御挤兑紧急加息揽储"},
                                    },
                                    {
                                        "polis_id": pid_str,
                                        "action": "set_reserve_ratio",
                                        "params": {"target_ratio": new_rr, "reason": "暂停放贷修复LCR"},
                                    },
                                ],
                            )
                        ],
                    )
                )

        return {
            "polis_id": pid_str,
            "has_crisis": len(alerts) > 0,
            "alerts_count": len(alerts),
            "note": "所有方案均为零印钞合法动作组合，仅作参考建议；玩家/AI 可采纳、可自行微调单项旋钮，亦可直接驳回一意孤行。",
            "alerts": [a.to_dict() for a in alerts],
        }
