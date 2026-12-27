"""Agora v1.4 一级可组合政治经济工具箱（domains/v14_tools.py）。

面向真人玩家与 AI Agent 提供程序内原生、开箱即用的标准组合工具（同时保留自由拆分组合能力）：
1. BilateralWarHedgeDesk：双向承保风险对冲组合（防守方战争财产险 + 进攻方战争债最低兑付信用险）与单边债券信用险（构想 §4.2 / T06）
2. ReconstructionTechDesk：战后重建低息贷款换技术有限次再许可权（构想 §4.5）
3. ExileRestorationOffice：流亡政府买地复国与流亡跨国筹资（构想 §4.3）

所有现金与资产流转严格经 SettlementBus 进入统一总账，100% 保证复式与物理守恒。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.bus import (
    CashTransferEffect,
    Effect,
    ProduceOrConsumeEffect,
    SettlementBus,
    SystemCashEffect,
)
from ..core.diplomacy import MultilateralDiplomacyLedger
from ..core.pricing import (
    compute_bond_credit_insurance_premium,
    compute_actuarial_war_insurance_premium,
    compute_land_restoration_price,
    compute_reconstruction_loan_terms,
)
from ..core.schema import AssetId, PolisId, SovereigntyStatus, to_gold
from ..core.world_state import WorldState
from ..models.war_insurance import (
    BondCreditPolicy,
    PropertyWarPolicy,
    WarScenarioOutcome,
    evaluate_dual_underwriting,
)


# ---------------------------------------------------------------------------
# 1. 双向承保风险对冲组合 & 单边债券信用险（构想 §4.2 / T06）
# ---------------------------------------------------------------------------


@dataclass
class BilateralWarHedgeContract:
    """绑定同一场战争事件的风险对冲保单（可单边信用险，也可双向对冲组合）。"""

    hedge_id: str
    insurer_id: str
    attacker_id: str
    defender_id: str
    bond_beneficiary_id: str
    bond_id: str | None
    is_bilateral: bool
    # 防守方战争财产险条款
    prop_premium: int
    prop_coverage_ratio: float
    prop_cap: int
    # 进攻方债券最低兑付信用险条款
    bond_premium: int
    bond_guaranteed_floor: int
    bond_cap: int
    # 事前精算风险摘要
    expected_net_pnl: float
    worst_net_pnl: float
    payout_correlation: float
    opened_week: int
    expires_week: int
    settled: bool = False
    prop_paid: int = 0
    bond_paid: int = 0
    unpaid_shortfall: int = 0


class BilateralWarHedgeDesk:
    """金融城邦风险对冲台：提供一键“双向战争承保组合”与“单边债券信用险”。"""

    def __init__(
        self,
        ws: WorldState,
        bus: SettlementBus,
        diplomacy: MultilateralDiplomacyLedger | None = None,
    ) -> None:
        self.ws = ws
        self.bus = bus
        self.diplomacy = diplomacy
        self.contracts: list[BilateralWarHedgeContract] = []
        self._seq = 0

    def quote_bilateral_hedge(
        self,
        *,
        insurer_id: str,
        attacker_id: str,
        defender_id: str,
        bond_principal: int,
        defender_insured_base: float = 1000.0,
        attacker_power: float = 500.0,
        defender_power: float = 500.0,
    ) -> dict[str, Any]:
        """事前联合精算：在同一场战争的四种共同情境下评估双险赔付、相关性与最坏资金缺口。"""
        total_p = max(1.0, attacker_power + defender_power)
        p_win = max(0.20, min(0.80, attacker_power / total_p))
        p_easy = round(p_win * 0.55, 4)
        p_pyrrhic = round(p_win * 0.45, 4)
        p_fail = round((1.0 - p_win) * 0.65, 4)
        p_stale = round(max(0.01, 1.0 - p_easy - p_pyrrhic - p_fail), 4)
        # 归一化概率和为 1
        s = p_easy + p_pyrrhic + p_fail + p_stale
        p_easy, p_pyrrhic, p_fail, p_stale = p_easy / s, p_pyrrhic / s, p_fail / s, p_stale / s

        prop_cap = int(round(defender_insured_base * 0.70))
        prop_prem = compute_actuarial_war_insurance_premium(
            insured_base=defender_insured_base,
            coverage_ratio=0.70,
            cap=prop_cap,
            threat_probability=p_win,
        )
        bond_floor = int(round(bond_principal * 1.05))
        bond_cap = bond_floor
        bond_prem = compute_bond_credit_insurance_premium(
            principal=float(bond_principal),
            guaranteed_floor=float(bond_floor),
            implied_pd=1.0 - p_easy,
        )

        outcomes = [
            WarScenarioOutcome("进攻方轻松胜", p_easy, defender_insured_base, bond_principal * 1.15),
            WarScenarioOutcome("进攻方惨胜耗尽现金", p_pyrrhic, defender_insured_base, bond_principal * 0.25),
            WarScenarioOutcome("进攻失败无力兑付", p_fail, 0.0, 0.0),
            WarScenarioOutcome("双方僵持", p_stale, defender_insured_base * 0.50, bond_principal * 0.55),
        ]
        rep = evaluate_dual_underwriting(
            outcomes=outcomes,
            prop_policy=PropertyWarPolicy(premium=float(prop_prem), coverage_ratio=0.70, cap=float(prop_cap)),
            bond_policy=BondCreditPolicy(premium=float(bond_prem), guaranteed_floor=float(bond_floor), cap=float(bond_cap)),
            insurer_reserve_cash=float(self.ws.available_cash_of(insurer_id)),
        )
        return {
            "prop_premium": prop_prem,
            "prop_cap": prop_cap,
            "bond_premium": bond_prem,
            "bond_floor": bond_floor,
            "bond_cap": bond_cap,
            "total_premium": prop_prem + bond_prem,
            "expected_net_pnl": round(rep.expected_net_pnl, 1),
            "worst_net_pnl": round(rep.worst_net_pnl, 1),
            "max_cash_shortfall": round(rep.max_cash_shortfall, 1),
            "payout_correlation": round(rep.payout_correlation, 3),
        }

    def issue_bilateral_war_hedge(
        self,
        *,
        insurer_id: str,
        attacker_id: str,
        defender_id: str,
        bond_beneficiary_id: str,
        bond_principal: int,
        week: int,
        bond_id: str | None = None,
        defender_insured_base: float = 1000.0,
        attacker_power: float = 500.0,
        defender_power: float = 500.0,
        term_weeks: int = 8,
        tx_prefix: str = "bhedge",
    ) -> BilateralWarHedgeContract | None:
        """一键签发双向战争风险对冲组合：同时收取防守方财产险保费与债权人信用险保费。"""
        if insurer_id in (attacker_id, defender_id) or bond_principal <= 0:
            return None
        # 避免对同一战事重复签发双险
        if any(
            (not c.settled)
            and c.insurer_id == insurer_id
            and c.attacker_id == attacker_id
            and c.defender_id == defender_id
            and c.expires_week >= week
            for c in self.contracts
        ):
            return None

        q = self.quote_bilateral_hedge(
            insurer_id=insurer_id,
            attacker_id=attacker_id,
            defender_id=defender_id,
            bond_principal=bond_principal,
            defender_insured_base=defender_insured_base,
            attacker_power=attacker_power,
            defender_power=defender_power,
        )
        # 审慎资本校验：保险人可用现金须至少覆盖最坏净赔付的 40%
        if int(self.ws.available_cash_of(insurer_id)) < int(max(300, (q["prop_cap"] + q["bond_cap"]) * 0.40)):
            return None
        if int(self.ws.available_cash_of(defender_id)) < q["prop_premium"]:
            return None
        if bond_beneficiary_id != insurer_id and int(self.ws.available_cash_of(bond_beneficiary_id)) < q["bond_premium"]:
            return None

        self._seq += 1
        hid = f"BHDG-{self._seq:04d}"
        effs: list[Effect] = [
            CashTransferEffect(
                tx_id=f"{tx_prefix}:prop:{hid}",
                payer_id=PolisId(defender_id),
                payee_id=PolisId(insurer_id),
                amount=to_gold(q["prop_premium"]),
                reason=f"双向对冲-防守方战争财产险保费 {hid}",
            )
        ]
        if bond_beneficiary_id != insurer_id:
            effs.append(
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:bond:{hid}",
                    payer_id=PolisId(bond_beneficiary_id),
                    payee_id=PolisId(insurer_id),
                    amount=to_gold(q["bond_premium"]),
                    reason=f"双向对冲-战争债信用险保费 {hid}",
                )
            )
        self.bus.apply_effects(effs)

        rec = BilateralWarHedgeContract(
            hedge_id=hid,
            insurer_id=insurer_id,
            attacker_id=attacker_id,
            defender_id=defender_id,
            bond_beneficiary_id=bond_beneficiary_id,
            bond_id=bond_id,
            is_bilateral=True,
            prop_premium=int(q["prop_premium"]),
            prop_coverage_ratio=0.70,
            prop_cap=int(q["prop_cap"]),
            bond_premium=int(q["bond_premium"]),
            bond_guaranteed_floor=int(q["bond_floor"]),
            bond_cap=int(q["bond_cap"]),
            expected_net_pnl=float(q["expected_net_pnl"]),
            worst_net_pnl=float(q["worst_net_pnl"]),
            payout_correlation=float(q["payout_correlation"]),
            opened_week=week,
            expires_week=week + term_weeks,
        )
        self.contracts.append(rec)
        return rec

    def issue_bond_credit_insurance(
        self,
        *,
        insurer_id: str,
        attacker_id: str,
        defender_id: str,
        bond_beneficiary_id: str,
        bond_principal: int,
        implied_pd: float,
        week: int,
        bond_id: str | None = None,
        term_weeks: int = 8,
        tx_prefix: str = "bcins",
    ) -> BilateralWarHedgeContract | None:
        """单边债券信用险：仅保障战争债投资人的最低兑付线（principal * 1.05）。"""
        if insurer_id == bond_beneficiary_id or bond_principal <= 0:
            return None
        floor = int(round(bond_principal * 1.05))
        prem = compute_bond_credit_insurance_premium(
            principal=float(bond_principal),
            guaranteed_floor=float(floor),
            implied_pd=implied_pd,
        )
        if int(self.ws.available_cash_of(bond_beneficiary_id)) < prem:
            return None
        if int(self.ws.available_cash_of(insurer_id)) < int(floor * 0.45):
            return None
        self._seq += 1
        hid = f"BCIN-{self._seq:04d}"
        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:{hid}",
                    payer_id=PolisId(bond_beneficiary_id),
                    payee_id=PolisId(insurer_id),
                    amount=to_gold(prem),
                    reason=f"单边战争债信用险保费 {hid}",
                )
            ]
        )
        rec = BilateralWarHedgeContract(
            hedge_id=hid,
            insurer_id=insurer_id,
            attacker_id=attacker_id,
            defender_id=defender_id,
            bond_beneficiary_id=bond_beneficiary_id,
            bond_id=bond_id,
            is_bilateral=False,
            prop_premium=0,
            prop_coverage_ratio=0.0,
            prop_cap=0,
            bond_premium=prem,
            bond_guaranteed_floor=floor,
            bond_cap=floor,
            expected_net_pnl=round(prem - implied_pd * floor * 0.6, 1),
            worst_net_pnl=float(prem - floor),
            payout_correlation=0.0,
            opened_week=week,
            expires_week=week + term_weeks,
        )
        self.contracts.append(rec)
        return rec

    def settle_for_war_outcome(
        self,
        *,
        attacker_id: str,
        defender_id: str,
        actual_defender_loss: float,
        actual_bond_payout: float,
        week: int,
        tx_prefix: str = "bhdgset",
    ) -> list[dict[str, Any]]:
        """同一场战争尘埃落定后，读取真实财产损失与真实债券兑付额联动理赔（现金不足按比例清算）。"""
        reports: list[dict[str, Any]] = []
        for c in self.contracts:
            if c.settled or c.expires_week < week:
                continue
            if c.attacker_id != attacker_id or c.defender_id != defender_id:
                continue

            prop_due = 0
            if c.is_bilateral and actual_defender_loss > 0:
                prop_due = min(c.prop_cap, int(round(actual_defender_loss * c.prop_coverage_ratio)))
            bond_due = min(c.bond_cap, max(0, int(round(c.bond_guaranteed_floor - actual_bond_payout))))

            total_due = prop_due + bond_due
            avail = int(self.ws.available_cash_of(c.insurer_id))
            if total_due > 0:
                scale = min(1.0, avail / float(total_due))
                pay_prop = int(round(prop_due * scale))
                pay_bond = min(avail - pay_prop, int(round(bond_due * scale)))
                effs: list[Effect] = []
                if pay_prop > 0 and c.defender_id != c.insurer_id:
                    effs.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:p:{c.hedge_id}",
                            payer_id=PolisId(c.insurer_id),
                            payee_id=PolisId(c.defender_id),
                            amount=to_gold(pay_prop),
                            reason=f"双向对冲战争财产险理赔 {c.hedge_id}",
                        )
                    )
                if pay_bond > 0 and c.bond_beneficiary_id != c.insurer_id:
                    effs.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:b:{c.hedge_id}",
                            payer_id=PolisId(c.insurer_id),
                            payee_id=PolisId(c.bond_beneficiary_id),
                            amount=to_gold(pay_bond),
                            reason=f"双向对冲战争债信用险补差 {c.hedge_id}",
                        )
                    )
                if effs:
                    self.bus.apply_effects(effs)
                c.prop_paid = pay_prop
                c.bond_paid = pay_bond
                c.unpaid_shortfall = max(0, total_due - pay_prop - pay_bond)
                if self.diplomacy is not None:
                    if c.unpaid_shortfall > 0:
                        self.diplomacy.record_event(
                            week=week,
                            observer_id=c.defender_id,
                            target_id=c.insurer_id,
                            domain="financial_credit",
                            delta=-0.12,
                            reason=f"保险理赔资金缺口 {c.unpaid_shortfall}",
                        )
                    else:
                        self.diplomacy.record_event(
                            week=week,
                            observer_id=c.defender_id,
                            target_id=c.insurer_id,
                            domain="financial_credit",
                            delta=0.05,
                            reason=f"足额履行战争对冲理赔 {c.hedge_id}",
                        )
            c.settled = True
            reports.append(
                {
                    "hedge_id": c.hedge_id,
                    "insurer": c.insurer_id,
                    "is_bilateral": c.is_bilateral,
                    "prop_paid": c.prop_paid,
                    "bond_paid": c.bond_paid,
                    "unpaid_shortfall": c.unpaid_shortfall,
                    "insurer_net_pnl": (c.prop_premium + c.bond_premium) - (c.prop_paid + c.bond_paid),
                }
            )
        return reports

    def expire_old(self, *, week: int) -> None:
        for c in self.contracts:
            if not c.settled and week > c.expires_week:
                c.settled = True

    def active_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "id": c.hedge_id,
                "insurer": c.insurer_id,
                "attacker": c.attacker_id,
                "defender": c.defender_id,
                "bilateral": c.is_bilateral,
                "exp_pnl": c.expected_net_pnl,
                "worst_pnl": c.worst_net_pnl,
                "expires": c.expires_week,
            }
            for c in self.contracts
            if not c.settled
        ][-6:]


# ---------------------------------------------------------------------------
# 2. 战后重建贷款换技术有限次再许可（构想 §4.5）
# ---------------------------------------------------------------------------


@dataclass
class SublicenseRightRecord:
    """有限次技术再许可权（不可转卖再许可权，原持有者保留所有权/使用权/改进权）。"""

    right_id: str
    owner_id: str                # 原始技术拥有者（战损借款国）
    holder_id: str               # 获授再许可权的出资国
    tech_id: str
    max_grants: int
    grants_used: int = 0
    expires_week: int = 30
    excluded_buyers: tuple[str, ...] = ()
    granted_to: list[str] = field(default_factory=list)
    # 配套重建贷款分期条款
    loan_principal: int = 0
    concessional_rate: float = 0.02
    weekly_repayment: int = 0
    remaining_weeks: int = 0
    defaulted_weeks: int = 0


class ReconstructionTechDesk:
    """战后重建贷款换技术再许可登记处（构想 §4.5）。"""

    def __init__(
        self,
        ws: WorldState,
        bus: SettlementBus,
        diplomacy: MultilateralDiplomacyLedger | None = None,
    ) -> None:
        self.ws = ws
        self.bus = bus
        self.diplomacy = diplomacy
        self.rights: list[SublicenseRightRecord] = []
        self._seq = 0

    def issue_reconstruction_tech_swap(
        self,
        *,
        lender_id: str,
        borrower_id: str,
        tech_id: str,
        principal: int,
        normal_rate: float,
        tech_market_value: float,
        week: int,
        max_grants: int = 3,
        sublicense_term_weeks: int = 24,
        loan_term_weeks: int = 16,
        excluded_buyers: list[str] | None = None,
        tx_prefix: str = "recon",
    ) -> SublicenseRightRecord | None:
        """一键签署：发放低息战后重建贷款，同时授予出资方有限次技术再许可权。"""
        if lender_id == borrower_id or principal < 200:
            return None
        b_prof = self.ws.profiles[PolisId(borrower_id)]
        if tech_id not in b_prof.params.owned_techs:
            return None
        if int(self.ws.available_cash_of(lender_id)) < principal:
            return None
        # 避免同一项技术在同一持有人手里重复签发冲突再许可
        if any(
            r.owner_id == borrower_id and r.holder_id == lender_id and r.tech_id == tech_id and r.expires_week >= week
            for r in self.rights
        ):
            return None

        terms = compute_reconstruction_loan_terms(
            principal=float(principal),
            normal_rate=normal_rate,
            tech_market_value=tech_market_value,
            max_sublicense_grants=max_grants,
        )
        total_repay = int(round(principal * (1.0 + terms["concessional_rate"])))
        weekly_repay = max(15, int(round(total_repay / max(1, loan_term_weeks))))

        self._seq += 1
        rid = f"RECON-{self._seq:04d}"
        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:loan:{rid}",
                    payer_id=PolisId(lender_id),
                    payee_id=PolisId(borrower_id),
                    amount=to_gold(principal),
                    reason=f"战后重建低息贷款换技术再许可 {rid} ({tech_id}, rate={terms['concessional_rate']:.2%})",
                )
            ]
        )
        rec = SublicenseRightRecord(
            right_id=rid,
            owner_id=borrower_id,
            holder_id=lender_id,
            tech_id=tech_id,
            max_grants=max(1, min(5, int(max_grants))),
            expires_week=week + sublicense_term_weeks,
            excluded_buyers=tuple(excluded_buyers or ()),
            loan_principal=principal,
            concessional_rate=float(terms["concessional_rate"]),
            weekly_repayment=weekly_repay,
            remaining_weeks=loan_term_weeks,
        )
        self.rights.append(rec)
        if self.diplomacy is not None:
            self.diplomacy.record_event(
                week=week,
                observer_id=borrower_id,
                target_id=lender_id,
                domain="financial_credit",
                delta=0.06,
                reason=f"获得战后重建融资 {rid}",
                symmetric=True,
            )
        return rec

    def sell_sublicense(
        self,
        *,
        right_id: str,
        buyer_id: str,
        price_gold: int,
        week: int,
        tech_dom: Any = None,
        tx_prefix: str = "sublic",
    ) -> dict[str, Any] | None:
        """再许可权持有人将一次技术使用许可出售给第三方（严格校验排除名单与剩余名额）。"""
        rec = next((r for r in self.rights if r.right_id == right_id), None)
        if rec is None:
            return None
        if week > rec.expires_week or rec.grants_used >= rec.max_grants:
            return None
        if buyer_id in (rec.owner_id, rec.holder_id) or buyer_id in rec.granted_to:
            return None
        if buyer_id in rec.excluded_buyers:
            # 触发技术保密违约拦截：不得出售给合同排除的受让人
            if self.diplomacy is not None:
                self.diplomacy.record_event(
                    week=week,
                    observer_id=rec.owner_id,
                    target_id=rec.holder_id,
                    domain="tech_confidentiality",
                    delta=-0.10,
                    reason=f"企图向排除对象 {buyer_id} 转授 {rec.tech_id} 被拦截",
                )
            return None
        buyer_prof = self.ws.profiles[PolisId(buyer_id)]
        if rec.tech_id in buyer_prof.params.owned_techs:
            return None
        if price_gold <= 0 or int(self.ws.available_cash_of(buyer_id)) < price_gold:
            return None

        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:{rec.right_id}:{buyer_id}:w{week}",
                    payer_id=PolisId(buyer_id),
                    payee_id=PolisId(rec.holder_id),
                    amount=to_gold(price_gold),
                    reason=f"技术再许可转让 {rec.tech_id} ({rec.holder_id}->{buyer_id}, via {rec.right_id})",
                )
            ]
        )
        # 解锁买方技术并应用加成
        buyer_prof.params.owned_techs.add(rec.tech_id)
        if tech_dom is not None and hasattr(tech_dom, "specs") and rec.tech_id in tech_dom.specs:
            spec = tech_dom.specs[rec.tech_id]
            buyer_prof.params.farm_tfp *= spec.bonus.farm_tfp_mult
            buyer_prof.params.research_efficiency *= spec.bonus.research_efficiency_mult
            buyer_prof.params.military_training_efficiency *= spec.bonus.military_training_mult
            buyer_prof.params.spoilage_rate *= spec.bonus.spoilage_rate_mult

        rec.grants_used += 1
        rec.granted_to.append(buyer_id)
        if self.diplomacy is not None:
            self.diplomacy.record_event(
                week=week,
                observer_id=buyer_id,
                target_id=rec.holder_id,
                domain="tech_confidentiality",
                delta=0.04,
                reason=f"合规购得技术再许可 {rec.tech_id}",
                symmetric=True,
            )
        return {
            "right_id": rec.right_id,
            "tech_id": rec.tech_id,
            "owner": rec.owner_id,
            "seller": rec.holder_id,
            "buyer": buyer_id,
            "price": price_gold,
            "remaining_grants": rec.max_grants - rec.grants_used,
        }

    def collect_weekly_repayments(self, *, week: int, tx_prefix: str = "reconrep") -> tuple[int, int]:
        paid_total, defaults = 0, 0
        for r in self.rights:
            if r.remaining_weeks <= 0:
                continue
            r.remaining_weeks -= 1
            avail = int(self.ws.available_cash_of(r.owner_id))
            if avail >= r.weekly_repayment:
                self.bus.apply_effects(
                    [
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:{r.right_id}:w{week}",
                            payer_id=PolisId(r.owner_id),
                            payee_id=PolisId(r.holder_id),
                            amount=to_gold(r.weekly_repayment),
                            reason=f"战后重建贷款分期还款 {r.right_id}",
                        )
                    ]
                )
                paid_total += r.weekly_repayment
            else:
                r.defaulted_weeks += 1
                defaults += 1
                if self.diplomacy is not None:
                    self.diplomacy.record_event(
                        week=week,
                        observer_id=r.holder_id,
                        target_id=r.owner_id,
                        domain="financial_credit",
                        delta=-0.08,
                        reason=f"重建贷款分期违约 {r.right_id}",
                    )
        return paid_total, defaults

    def available_sublicenses(self, week: int) -> list[dict[str, Any]]:
        return [
            {
                "right_id": r.right_id,
                "holder": r.holder_id,
                "owner": r.owner_id,
                "tech_id": r.tech_id,
                "remaining_grants": r.max_grants - r.grants_used,
                "excluded": list(r.excluded_buyers),
                "expires_week": r.expires_week,
            }
            for r in self.rights
            if r.expires_week >= week and r.grants_used < r.max_grants
        ]


# ---------------------------------------------------------------------------
# 3. 流亡政府买地复国与跨国筹资（构想 §4.3）
# ---------------------------------------------------------------------------


@dataclass
class RestorationRecord:
    week: int
    exile_id: str
    land_seller_id: str
    land_bought: float
    price_paid: int
    preserved_debt: float


class ExileRestorationOffice:
    """流亡政府复国与跨国经营中枢（严禁亡国洗债，原债务完整继承）。"""

    def __init__(
        self,
        ws: WorldState,
        bus: SettlementBus,
        diplomacy: MultilateralDiplomacyLedger | None = None,
    ) -> None:
        self.ws = ws
        self.bus = bus
        self.diplomacy = diplomacy
        self.restorations: list[RestorationRecord] = []

    def purchase_land_for_restoration(
        self,
        *,
        exile_id: str,
        seller_id: str | None,
        land_units: float,
        avg_grain_price: float,
        week: int,
        deposit_ledger: dict[str, dict[str, int]] | None = None,
        preserved_debt: float = 0.0,
        tx_prefix: str = "restore",
    ) -> RestorationRecord | None:
        """流亡政府用海外存款/可用现金买地复国，恢复主权并完整继承原有债务。"""
        ex_prof = self.ws.profiles[PolisId(exile_id)]
        if ex_prof.sovereignty != SovereigntyStatus.EXILE:
            return None
        land_units = max(40.0, min(140.0, float(land_units)))

        # 若流亡国现金不足，自动尝试先赎回海外银行存款
        seller_surplus = 0.30
        use_system_frontier = True
        if seller_id and seller_id != exile_id and seller_id in self.ws.profiles:
            s_prof = self.ws.profiles[PolisId(seller_id)]
            if s_prof.sovereignty == SovereigntyStatus.INDEPENDENT and s_prof.land.farmland >= land_units + 60.0:
                use_system_frontier = False
                seller_surplus = min(0.80, (s_prof.land.farmland - 60.0) / max(100.0, s_prof.land.total_land))

        price = compute_land_restoration_price(
            land_units=land_units,
            avg_grain_price=avg_grain_price,
            seller_land_surplus_ratio=seller_surplus,
        )

        # 自动从海外存款账户赎回所需缺口（真实银行现金划转）
        if deposit_ledger is not None and int(self.ws.available_cash_of(exile_id)) < price:
            need = price - int(self.ws.available_cash_of(exile_id))
            for bank_id, holders in deposit_ledger.items():
                bal = int(holders.get(exile_id, 0))
                if bal <= 0 or need <= 0:
                    continue
                bank_avail = int(self.ws.available_cash_of(bank_id))
                take = min(bal, need, bank_avail)
                if take > 0:
                    self.bus.apply_effects(
                        [
                            CashTransferEffect(
                                tx_id=f"{tx_prefix}:wd:{exile_id}:{bank_id}:w{week}",
                                payer_id=PolisId(bank_id),
                                payee_id=PolisId(exile_id),
                                amount=to_gold(take),
                                reason=f"流亡政府赎回海外存款用于买地复国 ({exile_id})",
                            )
                        ]
                    )
                    holders[exile_id] = bal - take
                    need -= take

        if int(self.ws.available_cash_of(exile_id)) < price:
            return None

        effs: list[Effect] = []
        actual_seller = "system_frontier" if use_system_frontier else str(seller_id)
        if use_system_frontier:
            effs.append(
                SystemCashEffect(
                    tx_id=f"{tx_prefix}:sys:{exile_id}:w{week}",
                    polis_id=PolisId(exile_id),
                    delta=to_gold(-price),
                    reason=f"流亡政府向世界托管边疆买地复国 ({land_units:.0f}土地)",
                )
            )
        else:
            effs.append(
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:land:{exile_id}:{actual_seller}:w{week}",
                    payer_id=PolisId(exile_id),
                    payee_id=PolisId(actual_seller),
                    amount=to_gold(price),
                    reason=f"流亡政府买地复国地价 ({exile_id}->{actual_seller}, {land_units:.0f}土地)",
                )
            )
            self.ws.profiles[PolisId(actual_seller)].land.farmland -= land_units
            self.ws.profiles[PolisId(actual_seller)].land.total_land -= land_units

        # 买地复国同时获得基础起步口粮（走 ProduceOrConsume 保证实物守恒）
        effs.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:seedgrain:{exile_id}:w{week}",
                polis_id=PolisId(exile_id),
                asset_id=AssetId("grain"),
                delta=45.0,
                reason=f"复国开荒基础起步口粮 ({exile_id})",
            )
        )
        self.bus.apply_effects(effs)

        ex_prof.land.farmland += land_units
        ex_prof.land.total_land += land_units
        ex_prof.sovereignty = SovereigntyStatus.INDEPENDENT
        ex_prof.population.population = max(ex_prof.population.population, 420)
        ex_prof.params.facility_integrity = max(ex_prof.params.facility_integrity, 0.70)
        ex_prof.params.troops = max(ex_prof.params.troops, 40)

        if self.diplomacy is not None and not use_system_frontier:
            self.diplomacy.record_event(
                week=week,
                observer_id=exile_id,
                target_id=actual_seller,
                domain="military_trust",
                delta=0.15,
                reason="出售土地助流亡政府复国",
                symmetric=True,
                ws=self.ws,
            )

        rec = RestorationRecord(
            week=week,
            exile_id=exile_id,
            land_seller_id=actual_seller,
            land_bought=land_units,
            price_paid=price,
            preserved_debt=float(preserved_debt),
        )
        self.restorations.append(rec)
        return rec
