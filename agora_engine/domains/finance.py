"""金融城邦领域模块（Finance Polis Domain）。

实现创始人设计中的四大核心金融业务：
1. 直接定期贷款（Direct Term Loans）：
   - 通过 `quote_loan_band`（读取 `WorldConfig.interest_rates`）生成利率报价区间
   - 校验 `min_reserve_ratio` 与 `available_cash_of`
   - 通过 `LoanIssueEffect` 放款、`LoanRepayEffect` / 比例清算还款
   - 支持展期（rollover）、债权人单方计提减值（unilateral impairment）与双方正式债务豁免（formal forgiveness，T01）
2. 战争债券承销与分销（War Bond Underwriting & Distribution，第 4.1 节）：
   - 区分代销（agency）、自营认购（own subscription）与余额包销（backstop）
   - 强制公开披露战争目标国（`Visibility.PUBLIC`）
   - 处理认购不足规则（refund / scale_down / partial_accept）
   - 结算承销费与到期兑付（不足额时按顺位/同级比例清算）
3. 保险承保与联合清算（Insurance Underwriting，第 4.2 节、T05/T06）：
   - 运输险离散层定价（`price_discrete_layer`）与多航线复合组合定价（`price_compound_with_aggregate`）
   - 战争双向承保（`PropertyWarPolicy` + `BondCreditPolicy`）订阅同一个 `WarResolved` 世界事件，
     并在保险方现金不足时通过同级比例清算统一赔付
4. 海外存款与资产托管（Overseas Deposits & Custody，第 4.3 节）：
   - 接收其他城邦存款记入 `overseas_deposits`
   - 支持提取（含失地流亡状态）、冻结/解冻、以及金融城邦破产时的同级比例清算

所有现金与借贷账务变更严格经由 `SettlementBus` / `MultiPolisAccounting` 执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any

from ..adapters.actuarial import (
    DiscreteLossDistribution,
    LayerPricingResult,
    price_compound_with_aggregate,
    price_discrete_layer,
)
from ..clock import SECONDS_PER_WEEK
from ..core.bus import (
    CashTransferEffect,
    Effect,
    LoanIssueEffect,
    LoanRepayEffect,
    SettlementBus,
    SettlementResult,
    WorldEvent,
)
from ..core.config import WorldConfig
from ..core.metrics import compute_polis_metrics
from ..core.schema import ContractId, Gold, PolisId, SimTime, Visibility, to_gold
from ..core.world_state import WorldState
from ..models.credit import Claim, QuoteBand, liquidate_cash, quote_loan_band
from ..models.war_insurance import (
    BondCreditPolicy,
    DualUnderwritingReport,
    PropertyWarPolicy,
    WarScenarioOutcome,
    evaluate_dual_underwriting,
)


# ---------------------------------------------------------------------------
# 1. 直接定期贷款数据结构
# ---------------------------------------------------------------------------

@dataclass
class LoanContract:
    loan_id: ContractId
    lender_id: PolisId
    borrower_id: PolisId
    principal: Gold
    outstanding_principal: Gold
    interest_rate: float
    outstanding_interest: Gold
    issued_at: SimTime
    due_at: SimTime
    is_war_purpose: bool = False
    collateral_value: float = 0.0
    priority: int = 1
    status: str = "active"  # active | repaid | defaulted | forgiven
    impaired_amount: Gold = Gold(0)
    forgiven_amount: Gold = Gold(0)
    rollover_count: int = 0


# ---------------------------------------------------------------------------
# 2. 战争债券承销数据结构（第 4.1 节）
# ---------------------------------------------------------------------------

class UnderwritingMode(str, Enum):
    AGENCY = "agency"                      # 代销：仅收承销费，不兜底
    OWN_SUBSCRIPTION = "own_subscription"  # 自营认购：承销商主动出资认购部分份额
    BACKSTOP = "backstop"                  # 包销/余额包销：认购不足由承销商补足


class UnderSubscriptionRule(str, Enum):
    REFUND = "refund"                  # 认购不足则发行失败并全额退款
    SCALE_DOWN = "scale_down"          # 按实际募资额缩减发行规模
    PARTIAL_ACCEPT = "partial_accept"  # 保持原目标口径，接受已募集部分继续生效


@dataclass
class WarBondIssue:
    bond_id: ContractId
    issuer_id: PolisId
    underwriter_id: PolisId
    war_target_id: PolisId
    target_amount: Gold
    coupon_rate: float
    defeat_recovery_ratio: float
    underwriting_mode: UnderwritingMode
    underwriting_fee_rate: float
    under_subscription_rule: UnderSubscriptionRule
    issued_at: SimTime
    maturity_at: SimTime
    visibility: Visibility = Visibility.PUBLIC
    min_subscription_ratio: float = 1.0
    subscriptions: dict[PolisId, Gold] = field(default_factory=dict)
    external_subscriptions: dict[PolisId, Gold] = field(default_factory=dict)
    underwriter_own_subscription: Gold = Gold(0)
    underwriter_backstop_subscription: Gold = Gold(0)
    raised_amount: Gold = Gold(0)
    underwriting_fee_paid: Gold = Gold(0)
    scaled_down: bool = False
    status: str = "open"  # open | active | cancelled_refunded | matured | defaulted


# ---------------------------------------------------------------------------
# 3. 保险承保数据结构（第 4.2 节、T05/T06）
# ---------------------------------------------------------------------------

@dataclass
class TransportPolicyRecord:
    policy_id: ContractId
    insurer_id: PolisId
    policyholder_id: PolisId
    insured_value: Gold
    premium: Gold
    deductible: float = 0.0
    cap: float | None = None
    status: str = "active"  # active | settled | partially_settled
    paid_amount: Gold = Gold(0)
    unpaid_amount: Gold = Gold(0)


@dataclass
class WarPolicyRecord:
    policy_id: ContractId
    war_id: str
    insurer_id: PolisId
    policyholder_id: PolisId
    kind: str  # "property" | "bond_credit"
    policy: PropertyWarPolicy | BondCreditPolicy
    priority: int = 1
    status: str = "active"  # active | settled | partially_settled
    claimed_amount: Gold = Gold(0)
    paid_amount: Gold = Gold(0)
    unpaid_amount: Gold = Gold(0)


# ---------------------------------------------------------------------------
# 5. 金融城邦专属工具数据结构（银团分层贷款 & 未来收益权保理/证券化）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SyndicateTrancheSpec:
    participant_id: PolisId | str
    principal: int | Gold
    interest_rate: float
    priority: int = 1  # 1 = 优先档（Senior），2 = 夹层/劣后档（Junior）
    label: str = "senior"


@dataclass
class SyndicateTrancheRecord:
    tranche_id: str
    participant_id: PolisId
    label: str
    priority: int
    principal: Gold
    outstanding_principal: Gold
    interest_rate: float
    outstanding_interest: Gold
    status: str = "active"  # active | repaid | defaulted


@dataclass
class SyndicatedLoan:
    syndicate_id: ContractId
    arranger_id: PolisId
    borrower_id: PolisId
    total_principal: Gold
    arrangement_fee: Gold
    issued_at: SimTime
    due_at: SimTime
    tranches: list[SyndicateTrancheRecord] = field(default_factory=list)
    status: str = "active"  # active | repaid | defaulted


@dataclass
class RevenueBackedSecurity:
    rbs_id: ContractId
    financier_id: PolisId
    client_id: PolisId
    upfront_advance: Gold
    revenue_share_rate: float
    repayment_cap: Gold
    total_remitted: Gold = Gold(0)
    issued_at: SimTime = SimTime(0.0)
    status: str = "active"  # active | settled


# ---------------------------------------------------------------------------
# 金融城邦领域服务
# ---------------------------------------------------------------------------

class FinanceDomain:
    """金融城邦核心服务：贷款、战争债券承销、保险承保、海外存款托管与专属结构化金融工具。"""

    def __init__(
        self,
        state: WorldState,
        bus: SettlementBus,
        config: WorldConfig | None = None,
    ) -> None:
        self.state = state
        self.bus = bus
        self.config = config or WorldConfig()

        self.loans: dict[ContractId, LoanContract] = {}
        self.war_bonds: dict[ContractId, WarBondIssue] = {}
        self.transport_policies: dict[ContractId, TransportPolicyRecord] = {}
        self.war_policies: dict[ContractId, WarPolicyRecord] = {}
        self.syndicated_loans: dict[ContractId, SyndicatedLoan] = {}
        self.revenue_securities: dict[ContractId, RevenueBackedSecurity] = {}
        self.war_settlement_reports: dict[str, dict[PolisId, dict[str, dict[str, int]]]] = {}
        self.frozen_deposits: set[tuple[PolisId, PolisId]] = set()
        self._seq: int = 0

        # 订阅统一战争结算事件：财产险与债券信用险共同读取同一 WarResolved 事件
        self.bus.subscribe("WarResolved", self._on_war_resolved)

    def _next_id(self, prefix: str) -> ContractId:
        self._seq += 1
        return ContractId(f"{prefix}_{self._seq}")

    def _require_financial_provider(self, provider_id: str | PolisId, service_name: str) -> PolisId:
        """校验城邦是否具备商业金融服务资质（DomainParams.can_provide_financial_services）。"""
        pid = PolisId(str(provider_id))
        if not self.state.profiles[pid].params.can_provide_financial_services:
            raise PermissionError(
                f"{pid} 不具备商业金融服务许可（can_provide_financial_services=False），无法提供{service_name}"
            )
        return pid

    # =======================================================================
    # 1. 直接定期贷款（Direct Term Loans）
    # =======================================================================

    def lendable_cash_of(self, lender_id: str | PolisId) -> Gold:
        """计算在满足 min_reserve_ratio 与锁定现金约束下的最大可放款额度。"""
        pid = PolisId(str(lender_id))
        prof = self.state.profiles[pid]
        book = self.state.accounting.books[str(pid)]
        total_cash = int(self.state.cash_of(pid))
        avail_cash = int(self.state.available_cash_of(pid))
        total_credit_assets = max(0.0, total_cash + book.loans_receivable())
        min_reserve = math.ceil(total_credit_assets * prof.params.min_reserve_ratio)
        return to_gold(max(0, avail_cash - min_reserve))

    def quote_loan(
        self,
        lender_id: str | PolisId,
        borrower_id: str | PolisId,
        requested_principal: int,
        collateral_value: float = 0.0,
        is_war_purpose: bool = False,
        borrower_net_weekly_cashflow: float | None = None,
    ) -> QuoteBand:
        """读取 WorldConfig.interest_rates 与储备金约束，调用 quote_loan_band 生成报价区间。"""
        lid = PolisId(str(lender_id))
        if not self.state.profiles[lid].params.can_provide_financial_services:
            return QuoteBand(
                can_lend=False,
                min_rate=0.0,
                max_rate=0.0,
                max_principal=0,
                reasons=[f"{lid} 不具备商业金融服务许可（can_provide_financial_services=False）"],
            )
        bid = PolisId(str(borrower_id))
        borrower_prof = self.state.profiles[bid]
        borrower_book = self.state.accounting.books[str(bid)]
        rel = self.state.get_relation(lid, bid)

        if borrower_net_weekly_cashflow is None:
            metrics = compute_polis_metrics(self.state, bid, config=self.config)
            borrower_net_weekly_cashflow = metrics.macro.tax_revenue_t - metrics.macro.gov_spending_g

        lendable = int(self.lendable_cash_of(lid))
        return quote_loan_band(
            requested_principal=int(requested_principal),
            lender_available_cash=lendable,
            borrower_net_weekly_cashflow=borrower_net_weekly_cashflow,
            borrower_existing_debt=borrower_book.loans_payable(),
            collateral_value=collateral_value,
            is_war_purpose=is_war_purpose,
            prior_defaults=borrower_prof.params.prior_defaults,
            bilateral_credit_trust=rel.financial_credit,
            rate_config=self.config.interest_rates,
        )

    def issue_term_loan(
        self,
        lender_id: str | PolisId,
        borrower_id: str | PolisId,
        principal: int | Gold,
        interest_rate: float,
        term_weeks: float = 4.0,
        is_war_purpose: bool = False,
        collateral_value: float = 0.0,
        priority: int = 1,
        loan_id: str | ContractId | None = None,
        tx_id: str | None = None,
    ) -> LoanContract:
        """校验商业金融服务许可、准备金率与可用现金后，经 SettlementBus 发出 LoanIssueEffect 放款。"""
        lid = self._require_financial_provider(lender_id, "商业贷款放款")
        bid = PolisId(str(borrower_id))
        principal_gold = to_gold(principal)
        if int(principal_gold) <= 0:
            raise ValueError("贷款本金必须为正整数")
        if interest_rate < 0:
            raise ValueError("贷款利率不能为负")
        if term_weeks <= 0:
            raise ValueError("贷款期限必须大于 0")

        lendable = int(self.lendable_cash_of(lid))
        if int(principal_gold) > lendable:
            raise ValueError(
                f"{lid} 可放款额度不足（考虑 min_reserve_ratio 与锁定现金）：申请 {int(principal_gold)}，可贷上限 {lendable}"
            )

        cid = ContractId(str(loan_id)) if loan_id is not None else self._next_id("loan")
        if cid in self.loans:
            raise ValueError(f"贷款合同 {cid} 已存在")

        now = SimTime(self.state.clock.now)
        due = SimTime(self.state.clock.now + term_weeks * SECONDS_PER_WEEK)
        interest_gold = to_gold(int(principal_gold) * interest_rate)

        self.bus.apply_effects(
            [
                LoanIssueEffect(
                    tx_id=tx_id or f"loan_issue:{cid}",
                    lender_id=lid,
                    borrower_id=bid,
                    principal=principal_gold,
                    reason=f"发放定期贷款 {cid}",
                )
            ]
        )

        contract = LoanContract(
            loan_id=cid,
            lender_id=lid,
            borrower_id=bid,
            principal=principal_gold,
            outstanding_principal=principal_gold,
            interest_rate=interest_rate,
            outstanding_interest=interest_gold,
            issued_at=now,
            due_at=due,
            is_war_purpose=is_war_purpose,
            collateral_value=collateral_value,
            priority=priority,
        )
        self.loans[cid] = contract
        self.state.contracts[cid] = {
            "type": "term_loan",
            "lender_id": lid,
            "borrower_id": bid,
            "principal": int(principal_gold),
            "interest_rate": interest_rate,
            "due_at": float(due),
        }
        self.state.contract_visibility[cid] = Visibility.BILATERAL
        return contract

    def repay_loan(
        self,
        loan_id: str | ContractId,
        max_payment: int | None = None,
        tx_id: str | None = None,
    ) -> dict[str, Any]:
        """偿还单笔贷款：足额则全额结清，不足额则先息后本部分偿付并标记违约。"""
        cid = ContractId(str(loan_id))
        loan = self.loans[cid]
        if loan.status in ("repaid", "forgiven"):
            return {"loan_id": cid, "principal_paid": 0, "interest_paid": 0, "status": loan.status}

        total_due = int(loan.outstanding_principal) + int(loan.outstanding_interest)
        avail = int(self.state.available_cash_of(loan.borrower_id))
        budget = avail if max_payment is None else min(avail, max(0, int(max_payment)))
        pay_total = min(total_due, budget)

        interest_paid = min(int(loan.outstanding_interest), pay_total)
        principal_paid = min(int(loan.outstanding_principal), pay_total - interest_paid)

        if principal_paid > 0 or interest_paid > 0:
            self.bus.apply_effects(
                [
                    LoanRepayEffect(
                        tx_id=tx_id or f"loan_repay:{cid}:{loan.rollover_count}:{pay_total}",
                        borrower_id=loan.borrower_id,
                        lender_id=loan.lender_id,
                        principal_paid=to_gold(principal_paid),
                        interest_paid=to_gold(interest_paid),
                        reason=f"定期贷款 {cid} 还款",
                    )
                ]
            )
            loan.outstanding_interest = to_gold(int(loan.outstanding_interest) - interest_paid)
            loan.outstanding_principal = to_gold(int(loan.outstanding_principal) - principal_paid)

        if int(loan.outstanding_principal) == 0 and int(loan.outstanding_interest) == 0:
            loan.status = "repaid"
        else:
            loan.status = "defaulted"
            self.state.profiles[loan.borrower_id].params.prior_defaults += 1

        return {
            "loan_id": cid,
            "principal_paid": principal_paid,
            "interest_paid": interest_paid,
            "remaining_principal": int(loan.outstanding_principal),
            "remaining_interest": int(loan.outstanding_interest),
            "status": loan.status,
        }

    def settle_matured_loans_for_borrower(
        self,
        borrower_id: str | PolisId,
        loan_ids: list[str | ContractId] | None = None,
        tx_prefix: str = "loan_liq",
    ) -> dict[str, dict[str, int]]:
        """借款方多笔贷款同时到期且现金不足时，按顺位 + 同级比例清算并以 LoanRepayEffect 入账。"""
        bid = PolisId(str(borrower_id))
        if loan_ids is None:
            targets = [
                loan
                for loan in self.loans.values()
                if loan.borrower_id == bid and loan.status in ("active", "defaulted")
            ]
        else:
            targets = [self.loans[ContractId(str(lid))] for lid in loan_ids]

        claims = [
            Claim(
                claim_id=str(loan.loan_id),
                creditor_id=str(loan.lender_id),
                amount=int(loan.outstanding_principal) + int(loan.outstanding_interest),
                priority=loan.priority,
            )
            for loan in targets
            if int(loan.outstanding_principal) + int(loan.outstanding_interest) > 0
        ]
        avail = int(self.state.available_cash_of(bid))
        alloc = liquidate_cash(avail, claims)

        effects: list[Effect] = []
        any_default = False
        for loan in targets:
            cid_str = str(loan.loan_id)
            if cid_str not in alloc:
                continue
            paid = alloc[cid_str]["paid"]
            interest_paid = min(int(loan.outstanding_interest), paid)
            principal_paid = min(int(loan.outstanding_principal), paid - interest_paid)
            if principal_paid > 0 or interest_paid > 0:
                effects.append(
                    LoanRepayEffect(
                        tx_id=f"{tx_prefix}:{cid_str}",
                        borrower_id=loan.borrower_id,
                        lender_id=loan.lender_id,
                        principal_paid=to_gold(principal_paid),
                        interest_paid=to_gold(interest_paid),
                        reason=f"到期贷款比例清算 {cid_str}",
                    )
                )
            loan.outstanding_interest = to_gold(int(loan.outstanding_interest) - interest_paid)
            loan.outstanding_principal = to_gold(int(loan.outstanding_principal) - principal_paid)
            if int(loan.outstanding_principal) == 0 and int(loan.outstanding_interest) == 0:
                loan.status = "repaid"
            else:
                loan.status = "defaulted"
                any_default = True

        if effects:
            self.bus.apply_effects(effects)
        if any_default:
            self.state.profiles[bid].params.prior_defaults += 1
        return alloc

    def rollover_loan(
        self,
        loan_id: str | ContractId,
        extra_term_weeks: float,
        new_interest_rate: float | None = None,
        pay_accrued_interest: bool = True,
        tx_id: str | None = None,
    ) -> LoanContract:
        """贷款展期：可先结清当期利息（经 LoanRepayEffect），延长到期日并重新计息。"""
        cid = ContractId(str(loan_id))
        loan = self.loans[cid]
        if loan.status in ("repaid", "forgiven"):
            raise ValueError(f"贷款 {cid} 已结清或豁免，无法展期")
        if extra_term_weeks <= 0:
            raise ValueError("展期周数必须大于 0")

        if pay_accrued_interest and int(loan.outstanding_interest) > 0:
            if int(self.state.available_cash_of(loan.borrower_id)) < int(loan.outstanding_interest):
                raise ValueError(
                    f"{loan.borrower_id} 可用现金不足以支付展期利息 {int(loan.outstanding_interest)}"
                )
            self.bus.apply_effects(
                [
                    LoanRepayEffect(
                        tx_id=tx_id or f"loan_rollover_int:{cid}:{loan.rollover_count + 1}",
                        borrower_id=loan.borrower_id,
                        lender_id=loan.lender_id,
                        principal_paid=Gold(0),
                        interest_paid=loan.outstanding_interest,
                        reason=f"贷款 {cid} 展期结息",
                    )
                ]
            )
            loan.outstanding_interest = Gold(0)

        rate = loan.interest_rate if new_interest_rate is None else new_interest_rate
        if rate < 0:
            raise ValueError("展期利率不能为负")
        loan.interest_rate = rate
        loan.rollover_count += 1
        loan.due_at = SimTime(max(float(loan.due_at), self.state.clock.now) + extra_term_weeks * SECONDS_PER_WEEK)
        new_interest = to_gold(int(loan.outstanding_principal) * rate)
        loan.outstanding_interest = to_gold(int(loan.outstanding_interest) + int(new_interest))
        loan.status = "active"
        return loan

    def record_unilateral_impairment(
        self,
        loan_id: str | ContractId,
        amount: int | Gold,
        tx_id: str | None = None,
    ) -> bool:
        """债权人单方计提减值（T01）：只扣减债权人净资产，绝不减少债务人应付本金。"""
        cid = ContractId(str(loan_id))
        loan = self.loans[cid]
        amt = to_gold(amount)
        if int(amt) <= 0:
            raise ValueError("减值金额必须为正")
        if int(loan.impaired_amount) + int(amt) > int(loan.outstanding_principal):
            raise ValueError("累计计提减值不能超过未偿本金")

        applied = self.state.accounting.record_unilateral_impairment(
            str(loan.lender_id),
            float(amt),
            tx_id=tx_id or f"loan_impair:{cid}:{int(loan.impaired_amount) + int(amt)}",
        )
        if applied:
            loan.impaired_amount = to_gold(int(loan.impaired_amount) + int(amt))
        return applied

    def forgive_loan_debt(
        self,
        loan_id: str | ContractId,
        amount: int | Gold,
        waive_interest: bool = False,
        tx_id: str | None = None,
    ) -> bool:
        """双方正式债务豁免（T01）：同步核销债权人应收与债务人应付，世界现金守恒。"""
        cid = ContractId(str(loan_id))
        loan = self.loans[cid]
        amt = to_gold(amount)
        if int(amt) <= 0:
            raise ValueError("豁免本金金额必须为正")
        if int(amt) > int(loan.outstanding_principal):
            raise ValueError("豁免本金不能超过当前未偿本金")

        applied = self.state.accounting.forgive_debt(
            str(loan.lender_id),
            str(loan.borrower_id),
            float(amt),
            tx_id=tx_id or f"loan_forgive:{cid}:{int(loan.forgiven_amount) + int(amt)}",
        )
        if applied:
            loan.outstanding_principal = to_gold(int(loan.outstanding_principal) - int(amt))
            loan.forgiven_amount = to_gold(int(loan.forgiven_amount) + int(amt))
            if waive_interest:
                loan.outstanding_interest = Gold(0)
            if int(loan.outstanding_principal) == 0 and int(loan.outstanding_interest) == 0:
                loan.status = "forgiven"
        return applied

    # =======================================================================
    # 2. 战争债券承销与分销（War Bond Underwriting & Distribution，第 4.1 节）
    # =======================================================================

    def create_war_bond_issue(
        self,
        issuer_id: str | PolisId,
        underwriter_id: str | PolisId,
        war_target_id: str | PolisId,
        target_amount: int | Gold,
        coupon_rate: float,
        defeat_recovery_ratio: float = 0.25,
        underwriting_mode: UnderwritingMode = UnderwritingMode.AGENCY,
        underwriting_fee_rate: float = 0.03,
        under_subscription_rule: UnderSubscriptionRule = UnderSubscriptionRule.REFUND,
        term_weeks: float = 8.0,
        min_subscription_ratio: float = 1.0,
        bond_id: str | ContractId | None = None,
    ) -> WarBondIssue:
        """发起公开发行的战争债券，强制标注 Visibility.PUBLIC 与战争目标国披露。"""
        iid = PolisId(str(issuer_id))
        uid = self._require_financial_provider(underwriter_id, "战争债券承销")
        tid = PolisId(str(war_target_id))
        target_gold = to_gold(target_amount)
        if int(target_gold) <= 0:
            raise ValueError("债券目标募资额必须为正")
        if underwriting_mode == UnderwritingMode.BACKSTOP:
            limit = self.state.profiles[uid].params.underwriting_limit
            if int(target_gold) > limit:
                raise ValueError(f"包销额度 {int(target_gold)} 超过 {uid} 的承销上限 {limit}")

        bid = ContractId(str(bond_id)) if bond_id is not None else self._next_id("war_bond")
        if bid in self.war_bonds:
            raise ValueError(f"战争债券 {bid} 已存在")

        now = SimTime(self.state.clock.now)
        mat = SimTime(self.state.clock.now + term_weeks * SECONDS_PER_WEEK)
        issue = WarBondIssue(
            bond_id=bid,
            issuer_id=iid,
            underwriter_id=uid,
            war_target_id=tid,
            target_amount=target_gold,
            coupon_rate=coupon_rate,
            defeat_recovery_ratio=defeat_recovery_ratio,
            underwriting_mode=underwriting_mode,
            underwriting_fee_rate=underwriting_fee_rate,
            under_subscription_rule=under_subscription_rule,
            issued_at=now,
            maturity_at=mat,
            visibility=Visibility.PUBLIC,
            min_subscription_ratio=min_subscription_ratio,
        )
        self.war_bonds[bid] = issue
        # 公开发行战争债券必须向全图公开披露目标国（第 4.1 节）
        self.state.contracts[bid] = {
            "type": "war_bond",
            "issuer_id": iid,
            "underwriter_id": uid,
            "war_target_id": tid,
            "target_amount": int(target_gold),
            "coupon_rate": coupon_rate,
            "underwriting_mode": underwriting_mode.value,
            "under_subscription_rule": under_subscription_rule.value,
        }
        self.state.contract_visibility[bid] = Visibility.PUBLIC
        return issue

    def subscribe_war_bond(
        self,
        bond_id: str | ContractId,
        subscriber_id: str | PolisId,
        amount: int | Gold,
        tx_id: str | None = None,
    ) -> WarBondIssue:
        """投资人或承销商自营认购战争债券，认购款托管锁定在承销商账户直至结募。"""
        bid = ContractId(str(bond_id))
        sid = PolisId(str(subscriber_id))
        issue = self.war_bonds[bid]
        if issue.status != "open":
            raise ValueError(f"战争债券 {bid} 当前状态为 {issue.status}，不可认购")

        amt = to_gold(amount)
        if int(amt) <= 0:
            raise ValueError("认购金额必须为正")
        already = sum(int(v) for v in issue.subscriptions.values())
        if already + int(amt) > int(issue.target_amount):
            raise ValueError(f"认购超额：剩余可认购 {int(issue.target_amount) - already}，试图认购 {int(amt)}")
        if int(self.state.available_cash_of(sid)) < int(amt):
            raise ValueError(f"{sid} 可用现金不足以认购 {int(amt)}")

        underwriter_prof = self.state.profiles[issue.underwriter_id]
        if sid == issue.underwriter_id:
            # 承销商自营认购：锁定自有现金
            underwriter_prof.locked_cash = to_gold(int(underwriter_prof.locked_cash) + int(amt))
            issue.underwriter_own_subscription = to_gold(int(issue.underwriter_own_subscription) + int(amt))
        else:
            # 外部代销认购：划入承销商托管并锁定
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=tx_id or f"bond_sub:{bid}:{sid}:{already + int(amt)}",
                        payer_id=sid,
                        payee_id=issue.underwriter_id,
                        amount=amt,
                        reason=f"认购战争债券 {bid}（目标国 {issue.war_target_id}）",
                    )
                ]
            )
            underwriter_prof.locked_cash = to_gold(int(underwriter_prof.locked_cash) + int(amt))
            prev_ext = int(issue.external_subscriptions.get(sid, Gold(0)))
            issue.external_subscriptions[sid] = to_gold(prev_ext + int(amt))

        prev_total = int(issue.subscriptions.get(sid, Gold(0)))
        issue.subscriptions[sid] = to_gold(prev_total + int(amt))
        return issue

    def close_war_bond_issue(
        self,
        bond_id: str | ContractId,
        tx_prefix: str = "bond_close",
    ) -> dict[str, Any]:
        """结束募集：执行包销补足或认购不足规则（refund / scale_down / partial_accept），并结算承销费。"""
        bid = ContractId(str(bond_id))
        issue = self.war_bonds[bid]
        if issue.status != "open":
            raise ValueError(f"战争债券 {bid} 已结募或取消（{issue.status}）")

        underwriter_prof = self.state.profiles[issue.underwriter_id]
        locked_so_far = sum(int(v) for v in issue.subscriptions.values())
        shortfall = max(0, int(issue.target_amount) - locked_so_far)

        # 包销模式：承销商以自有可用现金补足差额
        if shortfall > 0 and issue.underwriting_mode == UnderwritingMode.BACKSTOP:
            avail_u = int(self.state.available_cash_of(issue.underwriter_id))
            if avail_u >= shortfall:
                underwriter_prof.locked_cash = to_gold(int(underwriter_prof.locked_cash) + shortfall)
                locked_so_far += shortfall
                issue.underwriter_backstop_subscription = to_gold(
                    int(issue.underwriter_backstop_subscription) + shortfall
                )
                prev_u = int(issue.subscriptions.get(issue.underwriter_id, Gold(0)))
                issue.subscriptions[issue.underwriter_id] = to_gold(prev_u + shortfall)
                shortfall = 0

        min_required = math.ceil(int(issue.target_amount) * issue.min_subscription_ratio)
        under_subscribed = locked_so_far < min_required

        # 释放托管锁定
        underwriter_prof.locked_cash = to_gold(max(0, int(underwriter_prof.locked_cash) - locked_so_far))

        if under_subscribed and issue.under_subscription_rule == UnderSubscriptionRule.REFUND:
            refund_effects: list[Effect] = []
            for sid, amt in issue.external_subscriptions.items():
                if int(amt) > 0:
                    refund_effects.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:{bid}:refund:{sid}",
                            payer_id=issue.underwriter_id,
                            payee_id=sid,
                            amount=amt,
                            reason=f"战争债券 {bid} 认购不足全额退款",
                        )
                    )
            if refund_effects:
                self.bus.apply_effects(refund_effects)
            issue.status = "cancelled_refunded"
            issue.raised_amount = Gold(0)
            return {
                "bond_id": bid,
                "status": issue.status,
                "raised_amount": 0,
                "underwriting_fee": 0,
                "net_proceeds": 0,
                "backstop_used": int(issue.underwriter_backstop_subscription),
            }

        if locked_so_far == 0:
            issue.status = "cancelled_refunded"
            issue.raised_amount = Gold(0)
            return {
                "bond_id": bid,
                "status": issue.status,
                "raised_amount": 0,
                "underwriting_fee": 0,
                "net_proceeds": 0,
                "backstop_used": 0,
            }

        if under_subscribed and issue.under_subscription_rule == UnderSubscriptionRule.SCALE_DOWN:
            issue.target_amount = to_gold(locked_so_far)
            issue.scaled_down = True

        # 正常成行 / 缩减成行 / 部分接受
        fee = to_gold(locked_so_far * issue.underwriting_fee_rate)
        net_proceeds = to_gold(max(0, locked_so_far - int(fee)))
        if int(net_proceeds) > 0 and issue.underwriter_id != issue.issuer_id:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:{bid}:disburse",
                        payer_id=issue.underwriter_id,
                        payee_id=issue.issuer_id,
                        amount=net_proceeds,
                        reason=f"战争债券 {bid} 募资划转（已扣承销费 {int(fee)}）",
                    )
                ]
            )

        issue.raised_amount = to_gold(locked_so_far)
        issue.underwriting_fee_paid = fee
        issue.status = "active"
        return {
            "bond_id": bid,
            "status": issue.status,
            "raised_amount": int(issue.raised_amount),
            "target_amount": int(issue.target_amount),
            "scaled_down": issue.scaled_down,
            "underwriting_fee": int(fee),
            "net_proceeds": int(net_proceeds),
            "backstop_used": int(issue.underwriter_backstop_subscription),
            "own_subscription": int(issue.underwriter_own_subscription),
        }

    def settle_war_bond_maturity(
        self,
        bond_id: str | ContractId,
        victory: bool = True,
        recovery_ratio: float | None = None,
        tx_prefix: str = "bond_mat",
    ) -> dict[str, Any]:
        """战争债券到期兑付：按胜负/约定回收率生成各持有人索赔并经 SettlementBus 比例清算。"""
        bid = ContractId(str(bond_id))
        issue = self.war_bonds[bid]
        if issue.status != "active":
            raise ValueError(f"战争债券 {bid} 当前状态为 {issue.status}，无法到期兑付")

        payout_factor = (
            (1.0 + issue.coupon_rate)
            if victory
            else (issue.defeat_recovery_ratio if recovery_ratio is None else recovery_ratio)
        )
        claims: list[Claim] = []
        for holder_id, holding in issue.subscriptions.items():
            due = int(to_gold(int(holding) * payout_factor))
            if due > 0:
                claims.append(
                    Claim(
                        claim_id=f"{bid}:{holder_id}",
                        creditor_id=str(holder_id),
                        amount=due,
                        priority=1,
                    )
                )

        alloc, settlement = self.bus.settle_claims_with_liquidation(
            payer_id=issue.issuer_id,
            claims=claims,
            tx_prefix=f"{tx_prefix}:{bid}",
            reason=f"战争债券 {bid} 到期兑付",
        )
        total_paid = sum(v["paid"] for v in alloc.values())
        total_unpaid = sum(v["unpaid"] for v in alloc.values())
        issue.status = "matured" if total_unpaid == 0 else "defaulted"
        if total_unpaid > 0:
            self.state.profiles[issue.issuer_id].params.prior_defaults += 1

        return {
            "bond_id": bid,
            "status": issue.status,
            "total_paid": total_paid,
            "total_unpaid": total_unpaid,
            "allocations": alloc,
            "settlement": settlement,
        }

    # =======================================================================
    # 3. 保险承保（运输险定价 + 战争双向承保，第 4.2 节、T05/T06）
    # =======================================================================

    def price_transport_insurance(
        self,
        dist: DiscreteLossDistribution,
        insured_value: float,
        deductible: float = 0.0,
        cap: float | None = None,
        loading_factor: float = 0.20,
    ) -> dict[str, Any]:
        """调用 price_discrete_layer 对单次运输险做精确免赔额/上限层定价（T05）。"""
        layer: LayerPricingResult = price_discrete_layer(
            dist=dist,
            insured_value=insured_value,
            deductible=deductible,
            cap=cap,
        )
        commercial_premium = to_gold(layer.expected_payout * (1.0 + loading_factor))
        return {
            "layer": layer,
            "loading_factor": loading_factor,
            "commercial_premium": commercial_premium,
        }

    def price_transport_portfolio(
        self,
        expected_claims: float,
        losses: list[float],
        probabilities: list[float],
        freq_type: str = "poisson",
    ) -> dict[str, float]:
        """调用 aggregate 复合分布引擎评估多航线承保组合的均值、VaR95、TVaR95。"""
        return price_compound_with_aggregate(
            expected_claims=expected_claims,
            losses=losses,
            probabilities=probabilities,
            freq_type=freq_type,
        )

    def issue_transport_policy(
        self,
        insurer_id: str | PolisId,
        policyholder_id: str | PolisId,
        insured_value: int | Gold,
        premium: int | Gold,
        deductible: float = 0.0,
        cap: float | None = None,
        policy_id: str | ContractId | None = None,
        tx_id: str | None = None,
    ) -> TransportPolicyRecord:
        """签发运输险保单并收取保费。"""
        iid = self._require_financial_provider(insurer_id, "商业运输险承保")
        hid = PolisId(str(policyholder_id))
        prem = to_gold(premium)
        pid = ContractId(str(policy_id)) if policy_id is not None else self._next_id("trans_pol")

        if int(prem) > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=tx_id or f"trans_prem:{pid}",
                        payer_id=hid,
                        payee_id=iid,
                        amount=prem,
                        reason=f"运输险保单 {pid} 保费",
                    )
                ]
            )

        rec = TransportPolicyRecord(
            policy_id=pid,
            insurer_id=iid,
            policyholder_id=hid,
            insured_value=to_gold(insured_value),
            premium=prem,
            deductible=deductible,
            cap=cap,
        )
        self.transport_policies[pid] = rec
        self.state.contracts[pid] = {
            "type": "transport_insurance",
            "insurer_id": iid,
            "policyholder_id": hid,
            "insured_value": int(rec.insured_value),
            "premium": int(prem),
            "deductible": deductible,
            "cap": cap,
        }
        self.state.contract_visibility[pid] = Visibility.BILATERAL
        return rec

    def settle_transport_claim(
        self,
        policy_id: str | ContractId,
        actual_loss: float,
        tx_prefix: str = "trans_claim",
    ) -> dict[str, Any]:
        """理赔运输险：按免赔额与上限核算赔付额，现金不足时自动比例清算。"""
        pid = ContractId(str(policy_id))
        rec = self.transport_policies[pid]
        if rec.status != "active":
            raise ValueError(f"运输险保单 {pid} 已理赔（{rec.status}）")

        raw_payout = max(0.0, actual_loss - rec.deductible)
        if rec.cap is not None:
            raw_payout = min(rec.cap, raw_payout)
        claim_amt = int(to_gold(raw_payout))

        if claim_amt == 0:
            rec.status = "settled"
            return {"policy_id": pid, "claimed": 0, "paid": 0, "unpaid": 0}

        claim = Claim(claim_id=str(pid), creditor_id=str(rec.policyholder_id), amount=claim_amt, priority=1)
        alloc, _ = self.bus.settle_claims_with_liquidation(
            payer_id=rec.insurer_id,
            claims=[claim],
            tx_prefix=f"{tx_prefix}:{pid}",
            reason=f"运输险保单 {pid} 理赔",
        )
        paid = alloc[str(pid)]["paid"]
        unpaid = alloc[str(pid)]["unpaid"]
        rec.paid_amount = to_gold(paid)
        rec.unpaid_amount = to_gold(unpaid)
        rec.status = "settled" if unpaid == 0 else "partially_settled"
        return {"policy_id": pid, "claimed": claim_amt, "paid": paid, "unpaid": unpaid}

    def evaluate_war_dual_risk(
        self,
        outcomes: list[WarScenarioOutcome],
        prop_policy: PropertyWarPolicy,
        bond_policy: BondCreditPolicy,
        insurer_id: str | PolisId,
    ) -> DualUnderwritingReport:
        """在共同战争情境下联合评估财产险 + 债券信用险的组合风险与相关性（T06）。"""
        reserve = float(self.state.available_cash_of(insurer_id))
        return evaluate_dual_underwriting(
            outcomes=outcomes,
            prop_policy=prop_policy,
            bond_policy=bond_policy,
            insurer_reserve_cash=reserve,
        )

    def active_war_underwriting_exposure(self, insurer_id: str | PolisId) -> float:
        """计算某城邦当前有效战争险保单的累计赔付上限敞口。"""
        iid = PolisId(str(insurer_id))
        return sum(
            float(rec.policy.cap)
            for rec in self.war_policies.values()
            if rec.insurer_id == iid and rec.status == "active"
        )

    def underwrite_property_war_policy(
        self,
        war_id: str,
        insurer_id: str | PolisId,
        policyholder_id: str | PolisId,
        policy: PropertyWarPolicy,
        priority: int = 1,
        policy_id: str | ContractId | None = None,
        tx_id: str | None = None,
    ) -> WarPolicyRecord:
        """承保战争财产险并收取保费，自动挂钩同一 war_id 的 WarResolved 事件。"""
        iid = self._require_financial_provider(insurer_id, "商业战争财产险承保")
        hid = PolisId(str(policyholder_id))
        limit = self.state.profiles[iid].params.underwriting_limit
        current_exp = self.active_war_underwriting_exposure(iid)
        if current_exp + policy.cap > limit + 1e-6:
            raise ValueError(
                f"{iid} 战争险承保敞口超限：当前 {current_exp:.1f} + 新增 {policy.cap:.1f} > 上限 {limit:.1f}"
            )
        pid = ContractId(str(policy_id)) if policy_id is not None else self._next_id("war_prop")
        prem = to_gold(policy.premium)

        if int(prem) > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=tx_id or f"war_prop_prem:{pid}",
                        payer_id=hid,
                        payee_id=iid,
                        amount=prem,
                        reason=f"战争财产险 {pid}（战役 {war_id}）保费",
                    )
                ]
            )

        rec = WarPolicyRecord(
            policy_id=pid,
            war_id=war_id,
            insurer_id=iid,
            policyholder_id=hid,
            kind="property",
            policy=policy,
            priority=priority,
        )
        self.war_policies[pid] = rec
        self.state.contracts[pid] = {
            "type": "war_property_insurance",
            "war_id": war_id,
            "insurer_id": iid,
            "policyholder_id": hid,
            "premium": int(prem),
        }
        self.state.contract_visibility[pid] = Visibility.BILATERAL
        return rec

    def underwrite_bond_credit_policy(
        self,
        war_id: str,
        insurer_id: str | PolisId,
        policyholder_id: str | PolisId,
        policy: BondCreditPolicy,
        priority: int = 1,
        policy_id: str | ContractId | None = None,
        tx_id: str | None = None,
    ) -> WarPolicyRecord:
        """承保战争债券信用险并收取保费，自动挂钩同一 war_id 的 WarResolved 事件。"""
        iid = self._require_financial_provider(insurer_id, "商业战争债券信用险承保")
        hid = PolisId(str(policyholder_id))
        limit = self.state.profiles[iid].params.underwriting_limit
        current_exp = self.active_war_underwriting_exposure(iid)
        if current_exp + policy.cap > limit + 1e-6:
            raise ValueError(
                f"{iid} 战争险承保敞口超限：当前 {current_exp:.1f} + 新增 {policy.cap:.1f} > 上限 {limit:.1f}"
            )
        pid = ContractId(str(policy_id)) if policy_id is not None else self._next_id("war_bond_ins")
        prem = to_gold(policy.premium)

        if int(prem) > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=tx_id or f"war_bond_ins_prem:{pid}",
                        payer_id=hid,
                        payee_id=iid,
                        amount=prem,
                        reason=f"战争债券信用险 {pid}（战役 {war_id}）保费",
                    )
                ]
            )

        rec = WarPolicyRecord(
            policy_id=pid,
            war_id=war_id,
            insurer_id=iid,
            policyholder_id=hid,
            kind="bond_credit",
            policy=policy,
            priority=priority,
        )
        self.war_policies[pid] = rec
        self.state.contracts[pid] = {
            "type": "war_bond_credit_insurance",
            "war_id": war_id,
            "insurer_id": iid,
            "policyholder_id": hid,
            "premium": int(prem),
        }
        self.state.contract_visibility[pid] = Visibility.BILATERAL
        return rec

    def _on_war_resolved(self, state: WorldState, event: WorldEvent) -> list[Effect]:
        """订阅 WarResolved 事件：在同一共同冲击下联合清算财产险与债券信用险（不足额按比例清算）。

        兼容 military.py 发布的规范字段 `defender_asset_loss` 以及简化测试字段 `asset_loss`。
        """
        war_id = str(event.payload.get("war_id", ""))
        if not war_id:
            return []
        asset_loss = float(
            event.payload.get("defender_asset_loss", event.payload.get("asset_loss", 0.0))
        )
        bond_actual_payout = float(event.payload.get("bond_actual_payout", 0.0))

        matching = [
            rec for rec in self.war_policies.values() if rec.war_id == war_id and rec.status == "active"
        ]
        if not matching:
            return []

        by_insurer: dict[PolisId, list[WarPolicyRecord]] = {}
        for rec in matching:
            by_insurer.setdefault(rec.insurer_id, []).append(rec)

        effects: list[Effect] = []
        war_report: dict[PolisId, dict[str, dict[str, int]]] = {}

        for insurer_id, recs in by_insurer.items():
            claims: list[Claim] = []
            rec_map: dict[str, WarPolicyRecord] = {}
            for rec in recs:
                if rec.kind == "property" and isinstance(rec.policy, PropertyWarPolicy):
                    amt = int(to_gold(rec.policy.payout(asset_loss)))
                elif rec.kind == "bond_credit" and isinstance(rec.policy, BondCreditPolicy):
                    amt = int(to_gold(rec.policy.payout(bond_actual_payout)))
                else:
                    amt = 0
                rec.claimed_amount = to_gold(amt)
                cid_str = str(rec.policy_id)
                rec_map[cid_str] = rec
                claims.append(
                    Claim(
                        claim_id=cid_str,
                        creditor_id=str(rec.policyholder_id),
                        amount=amt,
                        priority=rec.priority,
                    )
                )

            avail = int(state.cash_of(insurer_id))
            alloc = liquidate_cash(avail, claims)
            war_report[insurer_id] = alloc

            for cid_str, res in alloc.items():
                rec = rec_map[cid_str]
                paid = res["paid"]
                unpaid = res["unpaid"]
                rec.paid_amount = to_gold(paid)
                rec.unpaid_amount = to_gold(unpaid)
                rec.status = "settled" if unpaid == 0 else "partially_settled"
                if paid > 0:
                    effects.append(
                        CashTransferEffect(
                            tx_id=f"war_ins_settle:{war_id}:{cid_str}",
                            payer_id=insurer_id,
                            payee_id=rec.policyholder_id,
                            amount=to_gold(paid),
                            reason=f"战役 {war_id} 战争险联合清算 ({rec.kind}, 未付 {unpaid})",
                        )
                    )

        self.war_settlement_reports[war_id] = war_report
        return effects

    # =======================================================================
    # 4. 海外存款与资产托管（Overseas Deposits & Custody，第 4.3 节）
    # =======================================================================

    def deposit_overseas(
        self,
        depositor_id: str | PolisId,
        bank_id: str | PolisId,
        amount: int | Gold,
        tx_id: str | None = None,
    ) -> Gold:
        """接收其他城邦海外存款并记入 depositor.overseas_deposits[bank_id]。"""
        did = PolisId(str(depositor_id))
        bid = self._require_financial_provider(bank_id, "商业海外存款托管")
        if did == bid:
            raise ValueError("不能向自身城邦存入海外存款")
        amt = to_gold(amount)
        if int(amt) <= 0:
            raise ValueError("存款金额必须为正")
        if int(self.state.available_cash_of(did)) < int(amt):
            raise ValueError(f"{did} 可用现金不足：试图存入 {int(amt)}")

        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=tx_id or f"overseas_dep:{did}:{bid}:{self._next_id('dep')}",
                    payer_id=did,
                    payee_id=bid,
                    amount=amt,
                    reason=f"海外存款 {did} -> {bid}",
                )
            ]
        )
        prof = self.state.profiles[did]
        new_bal = to_gold(int(prof.overseas_deposits.get(bid, Gold(0))) + int(amt))
        prof.overseas_deposits[bid] = new_bal
        return new_bal

    def withdraw_overseas(
        self,
        depositor_id: str | PolisId,
        bank_id: str | PolisId,
        amount: int | Gold,
        tx_id: str | None = None,
    ) -> Gold:
        """提取海外存款（支持失地流亡城邦提款存续；若已被冻结则拒绝）。"""
        did = PolisId(str(depositor_id))
        bid = PolisId(str(bank_id))
        if (did, bid) in self.frozen_deposits:
            raise PermissionError(f"{did} 在 {bid} 的海外存款已被冻结，无法提取")

        amt = to_gold(amount)
        if int(amt) <= 0:
            raise ValueError("提款金额必须为正")

        prof = self.state.profiles[did]
        cur = int(prof.overseas_deposits.get(bid, Gold(0)))
        if int(amt) > cur:
            raise ValueError(f"{did} 在 {bid} 的海外存款余额不足：余额 {cur}，试图提取 {int(amt)}")
        if int(self.state.cash_of(bid)) < int(amt):
            raise ValueError(f"托管银行 {bid} 流动性不足（请触发破产清算）：现有 {int(self.state.cash_of(bid))}")

        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=tx_id or f"overseas_wd:{did}:{bid}:{self._next_id('wd')}",
                    payer_id=bid,
                    payee_id=did,
                    amount=amt,
                    reason=f"海外存款提取 {bid} -> {did}",
                )
            ]
        )
        remaining = to_gold(cur - int(amt))
        if int(remaining) == 0:
            prof.overseas_deposits.pop(bid, None)
        else:
            prof.overseas_deposits[bid] = remaining
        return remaining

    def freeze_overseas_deposit(
        self,
        bank_id: str | PolisId,
        depositor_id: str | PolisId,
    ) -> None:
        """冻结指定城邦在托管银行的海外存款。"""
        self.frozen_deposits.add((PolisId(str(depositor_id)), PolisId(str(bank_id))))

    def unfreeze_overseas_deposit(
        self,
        bank_id: str | PolisId,
        depositor_id: str | PolisId,
    ) -> None:
        """解冻指定城邦在托管银行的海外存款。"""
        self.frozen_deposits.discard((PolisId(str(depositor_id)), PolisId(str(bank_id))))

    def liquidate_insolvent_bank(
        self,
        bank_id: str | PolisId,
        include_frozen: bool = True,
        tx_prefix: str = "bank_insolvency",
    ) -> dict[str, Any]:
        """托管银行破产清算：对所有海外存款人按同级比例兑付（保障流亡城邦按比例回收）。"""
        bid = PolisId(str(bank_id))
        claims: list[Claim] = []
        depositors: list[PolisId] = []

        for did, prof in self.state.profiles.items():
            bal = int(prof.overseas_deposits.get(bid, Gold(0)))
            if bal <= 0:
                continue
            if (not include_frozen) and ((did, bid) in self.frozen_deposits):
                continue
            depositors.append(did)
            claims.append(
                Claim(
                    claim_id=f"dep:{did}",
                    creditor_id=str(did),
                    amount=bal,
                    priority=1,
                )
            )

        alloc, settlement = self.bus.settle_claims_with_liquidation(
            payer_id=bid,
            claims=claims,
            tx_prefix=f"{tx_prefix}:{bid}",
            reason=f"金融城邦 {bid} 破产海外存款比例清算",
        )

        # 清算完成后结清存款登记
        for did in depositors:
            self.state.profiles[did].overseas_deposits.pop(bid, None)
            self.frozen_deposits.discard((did, bid))

        return {
            "bank_id": bid,
            "allocations": alloc,
            "total_paid": sum(v["paid"] for v in alloc.values()),
            "total_unpaid": sum(v["unpaid"] for v in alloc.values()),
            "settlement": settlement,
        }

    # =======================================================================
    # 5. 金融城邦专属工具：银团分层贷款 & 未来收益权保理（Revenue-Backed Security）
    # =======================================================================

    def issue_syndicated_loan(
        self,
        arranger_id: str | PolisId,
        borrower_id: str | PolisId,
        tranches: list[SyndicateTrancheSpec],
        term_weeks: float = 8.0,
        arrangement_fee_rate: float = 0.01,
        syndicate_id: str | ContractId | None = None,
        tx_prefix: str = "synd_issue",
    ) -> SyndicatedLoan:
        """金融城邦牵头发行银团分层贷款（优先档 Senior / 劣后档 Junior）。

        - 牵头行必须具备 `can_provide_financial_services == True`；
        - 允许其他城邦作为银团参贷人参与特定层级；
        - 各层级按 `LoanIssueEffect` 原子放款，牵头安排费经 `CashTransferEffect` 结算。
        """
        aid = self._require_financial_provider(arranger_id, "银团分层贷款牵头")
        bid = PolisId(str(borrower_id))
        if not tranches:
            raise ValueError("银团贷款至少需要一个分级份额")
        if term_weeks <= 0:
            raise ValueError("银团贷款期限必须大于 0")
        if arrangement_fee_rate < 0:
            raise ValueError("安排费率不能为负")

        sid = ContractId(str(syndicate_id)) if syndicate_id is not None else self._next_id("synd")
        if sid in self.syndicated_loans:
            raise ValueError(f"银团贷款 {sid} 已存在")

        # 汇总各参贷方出资并做前置资金校验
        by_participant: dict[PolisId, int] = {}
        total_principal = 0
        for spec in tranches:
            p_gold = int(to_gold(spec.principal))
            if p_gold <= 0:
                raise ValueError("分级份额本金必须为正")
            if spec.interest_rate < 0:
                raise ValueError("分级份额利率不能为负")
            pid = PolisId(str(spec.participant_id))
            by_participant[pid] = by_participant.get(pid, 0) + p_gold
            total_principal += p_gold

        for pid, amt in by_participant.items():
            if pid == aid:
                cap = int(self.lendable_cash_of(pid))
                if amt > cap:
                    raise ValueError(f"牵头行 {pid} 可贷额度不足：需 {amt}，上限 {cap}")
            else:
                cap = int(self.state.available_cash_of(pid))
                if amt > cap:
                    raise ValueError(f"参贷方 {pid} 可用现金不足：需 {amt}，现有 {cap}")

        fee_gold = to_gold(total_principal * arrangement_fee_rate)
        effects: list[Effect] = []
        records: list[SyndicateTrancheRecord] = []

        for idx, spec in enumerate(tranches, start=1):
            pid = PolisId(str(spec.participant_id))
            p_gold = to_gold(spec.principal)
            i_gold = to_gold(int(p_gold) * spec.interest_rate)
            tid = f"{sid}:T{idx}:{spec.label}"
            effects.append(
                LoanIssueEffect(
                    tx_id=f"{tx_prefix}:{tid}",
                    lender_id=pid,
                    borrower_id=bid,
                    principal=p_gold,
                    reason=f"银团贷款 {sid} ({spec.label}, priority={spec.priority})",
                )
            )
            records.append(
                SyndicateTrancheRecord(
                    tranche_id=tid,
                    participant_id=pid,
                    label=spec.label,
                    priority=spec.priority,
                    principal=p_gold,
                    outstanding_principal=p_gold,
                    interest_rate=spec.interest_rate,
                    outstanding_interest=i_gold,
                )
            )

        if int(fee_gold) > 0 and bid != aid:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:{sid}:arr_fee",
                    payer_id=bid,
                    payee_id=aid,
                    amount=fee_gold,
                    reason=f"银团贷款 {sid} 牵头安排费",
                )
            )

        self.bus.apply_effects(effects)

        now = SimTime(self.state.clock.now)
        due = SimTime(self.state.clock.now + term_weeks * SECONDS_PER_WEEK)
        synd = SyndicatedLoan(
            syndicate_id=sid,
            arranger_id=aid,
            borrower_id=bid,
            total_principal=to_gold(total_principal),
            arrangement_fee=fee_gold,
            issued_at=now,
            due_at=due,
            tranches=records,
        )
        self.syndicated_loans[sid] = synd
        self.state.contracts[sid] = {
            "type": "syndicated_loan",
            "arranger_id": aid,
            "borrower_id": bid,
            "total_principal": total_principal,
            "arrangement_fee": int(fee_gold),
            "tranche_count": len(records),
        }
        self.state.contract_visibility[sid] = Visibility.BILATERAL
        return synd

    def settle_syndicated_loan(
        self,
        syndicate_id: str | ContractId,
        tx_prefix: str = "synd_settle",
    ) -> dict[str, Any]:
        """银团分层贷款到期瀑布清算：严格按 priority 顺位（Senior 先于 Junior），同级按比例分配。"""
        sid = ContractId(str(syndicate_id))
        synd = self.syndicated_loans[sid]
        if synd.status == "repaid":
            return {"syndicate_id": sid, "status": "repaid", "allocations": {}, "total_paid": 0, "total_unpaid": 0}

        claims = [
            Claim(
                claim_id=t.tranche_id,
                creditor_id=str(t.participant_id),
                amount=int(t.outstanding_principal) + int(t.outstanding_interest),
                priority=t.priority,
            )
            for t in synd.tranches
            if int(t.outstanding_principal) + int(t.outstanding_interest) > 0
        ]
        avail = int(self.state.available_cash_of(synd.borrower_id))
        alloc = liquidate_cash(avail, claims)

        effects: list[Effect] = []
        any_default = False
        for t in synd.tranches:
            if t.tranche_id not in alloc:
                continue
            paid = alloc[t.tranche_id]["paid"]
            interest_paid = min(int(t.outstanding_interest), paid)
            principal_paid = min(int(t.outstanding_principal), paid - interest_paid)
            if principal_paid > 0 or interest_paid > 0:
                effects.append(
                    LoanRepayEffect(
                        tx_id=f"{tx_prefix}:{t.tranche_id}",
                        borrower_id=synd.borrower_id,
                        lender_id=t.participant_id,
                        principal_paid=to_gold(principal_paid),
                        interest_paid=to_gold(interest_paid),
                        reason=f"银团贷款 {sid} 瀑布清算 ({t.label}, priority={t.priority})",
                    )
                )
            t.outstanding_interest = to_gold(int(t.outstanding_interest) - interest_paid)
            t.outstanding_principal = to_gold(int(t.outstanding_principal) - principal_paid)
            if int(t.outstanding_principal) == 0 and int(t.outstanding_interest) == 0:
                t.status = "repaid"
            else:
                t.status = "defaulted"
                any_default = True

        if effects:
            self.bus.apply_effects(effects)
        if any_default:
            synd.status = "defaulted"
            self.state.profiles[synd.borrower_id].params.prior_defaults += 1
        else:
            synd.status = "repaid"

        return {
            "syndicate_id": sid,
            "status": synd.status,
            "allocations": alloc,
            "total_paid": sum(v["paid"] for v in alloc.values()),
            "total_unpaid": sum(v["unpaid"] for v in alloc.values()),
        }

    def issue_revenue_backed_security(
        self,
        financier_id: str | PolisId,
        client_id: str | PolisId,
        upfront_advance: int | Gold,
        revenue_share_rate: float,
        repayment_cap: int | Gold,
        rbs_id: str | ContractId | None = None,
        tx_id: str | None = None,
    ) -> RevenueBackedSecurity:
        """金融城邦专属：未来现金流保理 / 收益权支持证券（RBS）。

        - 金融方预先垫付现金，换取客户未来贸易/税收现金流的约定分成比例，直至达到回款封顶上限。
        """
        fid = self._require_financial_provider(financier_id, "未来收益权保理/证券化")
        cid = PolisId(str(client_id))
        adv_gold = to_gold(upfront_advance)
        cap_gold = to_gold(repayment_cap)
        if int(adv_gold) <= 0:
            raise ValueError("预付融资额必须为正")
        if not (0.0 < revenue_share_rate <= 1.0):
            raise ValueError("收益分成比例必须在 (0, 1] 之间")
        if int(cap_gold) < int(adv_gold):
            raise ValueError("回款封顶上限不能低于预付融资额")

        lendable = int(self.lendable_cash_of(fid))
        if int(adv_gold) > lendable:
            raise ValueError(f"{fid} 可融资额度不足：申请 {int(adv_gold)}，上限 {lendable}")

        rid = ContractId(str(rbs_id)) if rbs_id is not None else self._next_id("rbs")
        if rid in self.revenue_securities:
            raise ValueError(f"收益权证券 {rid} 已存在")

        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=tx_id or f"rbs_adv:{rid}",
                    payer_id=fid,
                    payee_id=cid,
                    amount=adv_gold,
                    reason=f"未来收益权保理预付 ({rid})",
                )
            ]
        )

        rec = RevenueBackedSecurity(
            rbs_id=rid,
            financier_id=fid,
            client_id=cid,
            upfront_advance=adv_gold,
            revenue_share_rate=revenue_share_rate,
            repayment_cap=cap_gold,
            issued_at=SimTime(self.state.clock.now),
        )
        self.revenue_securities[rid] = rec
        self.state.contracts[rid] = {
            "type": "revenue_backed_security",
            "financier_id": fid,
            "client_id": cid,
            "upfront_advance": int(adv_gold),
            "revenue_share_rate": revenue_share_rate,
            "repayment_cap": int(cap_gold),
        }
        self.state.contract_visibility[rid] = Visibility.BILATERAL
        return rec

    def remit_revenue_share(
        self,
        rbs_id: str | ContractId,
        period_revenue: float,
        tx_id: str | None = None,
    ) -> dict[str, Any]:
        """按当期贸易/税收现金流与约定比例自动划转收益分成，严格不超过回款封顶上限。"""
        rid = ContractId(str(rbs_id))
        rec = self.revenue_securities[rid]
        if rec.status == "settled" or period_revenue <= 0:
            return {
                "rbs_id": rid,
                "due": 0,
                "paid": 0,
                "remaining_cap": max(0, int(rec.repayment_cap) - int(rec.total_remitted)),
                "status": rec.status,
            }

        remaining_cap = max(0, int(rec.repayment_cap) - int(rec.total_remitted))
        raw_share = int(to_gold(period_revenue * rec.revenue_share_rate))
        due = min(remaining_cap, raw_share)
        avail = int(self.state.available_cash_of(rec.client_id))
        paid = min(due, avail)

        if paid > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=tx_id or f"rbs_remit:{rid}:{self._next_id('rem')}",
                        payer_id=rec.client_id,
                        payee_id=rec.financier_id,
                        amount=to_gold(paid),
                        reason=f"收益权证券 {rid} 当期现金流分成",
                    )
                ]
            )
            rec.total_remitted = to_gold(int(rec.total_remitted) + paid)

        new_remaining = max(0, int(rec.repayment_cap) - int(rec.total_remitted))
        if new_remaining == 0:
            rec.status = "settled"

        return {
            "rbs_id": rid,
            "due": due,
            "paid": paid,
            "remaining_cap": new_remaining,
            "status": rec.status,
        }
