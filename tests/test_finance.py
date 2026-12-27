"""金融城邦领域模块单元测试（tests/test_finance.py）。"""

from __future__ import annotations

import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agora_engine.adapters.actuarial import DiscreteLossDistribution
from agora_engine.core.bus import CashTransferEffect, SettlementBus, WorldEvent
from agora_engine.core.config import (
    WorldConfig,
    build_world_from_config,
    preset_balanced,
    preset_belligerent,
)
from agora_engine.core.schema import Gold, PolisId, SimTime, SovereigntyStatus, Visibility, to_gold
from agora_engine.core.world_state import DomainParams, WorldState
from agora_engine.domains.finance import (
    FinanceDomain,
    SyndicateTrancheSpec,
    UnderSubscriptionRule,
    UnderwritingMode,
)
from agora_engine.domains.military import MilitaryService
from agora_engine.models.war_insurance import (
    BondCreditPolicy,
    PropertyWarPolicy,
    WarScenarioOutcome,
)


def _make_world(config: WorldConfig | None = None) -> tuple[WorldState, SettlementBus, FinanceDomain]:
    state = WorldState()
    state.register_polis(
        "fin",
        "金融城邦",
        role="finance",
        initial_cash=5000,
        params=DomainParams(
            min_reserve_ratio=0.20,
            underwriting_limit=3000.0,
            can_provide_financial_services=True,
        ),
    )
    state.register_polis("mil", "军事城邦", role="military", initial_cash=1000)
    state.register_polis("agr", "农业城邦", role="agriculture", initial_cash=1200)
    state.register_polis("trd", "贸易城邦", role="trade", initial_cash=2000)
    bus = SettlementBus(state)
    fin = FinanceDomain(state, bus, config=config)
    return state, bus, fin


class TestFinanceDomain(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. Direct term loans: quote, reserve ratio, issue, repay, rollover,
    #    liquidation, unilateral impairment vs formal forgiveness (T01)
    # ------------------------------------------------------------------
    def test_loan_quote_reserve_issue_rollover_repay(self) -> None:
        cfg = preset_belligerent()
        state, _, fin = _make_world(config=cfg)

        # Reserve check: 5000 cash with 20% reserve -> max lendable 4000
        self.assertEqual(int(fin.lendable_cash_of("fin")), 4000)

        # Quote reads WorldConfig.interest_rates (belligerent war min=0.10, max=0.14)
        quote = fin.quote_loan(
            lender_id="fin",
            borrower_id="mil",
            requested_principal=1000,
            collateral_value=0.0,
            is_war_purpose=True,
            borrower_net_weekly_cashflow=50.0,
        )
        self.assertTrue(quote.can_lend)
        self.assertAlmostEqual(quote.min_rate, 0.10)
        self.assertAlmostEqual(quote.max_rate, 0.14)

        # Exceeding reserve-adjusted lendable cash must fail
        with self.assertRaises(ValueError):
            fin.issue_term_loan("fin", "mil", principal=4100, interest_rate=0.10)

        # Issue loan of 1000 @ 10%
        loan = fin.issue_term_loan("fin", "mil", principal=1000, interest_rate=0.10, term_weeks=4.0)
        self.assertEqual(int(state.cash_of("fin")), 4000)
        self.assertEqual(int(state.cash_of("mil")), 2000)
        self.assertEqual(int(loan.outstanding_interest), 100)
        self.assertEqual(state.contract_visibility[loan.loan_id], Visibility.BILATERAL)

        # Rollover: pays accrued interest (100), extends due date, accrues new interest (120)
        old_due = float(loan.due_at)
        fin.rollover_loan(loan.loan_id, extra_term_weeks=4.0, new_interest_rate=0.12, pay_accrued_interest=True)
        self.assertEqual(loan.rollover_count, 1)
        self.assertGreater(float(loan.due_at), old_due)
        self.assertEqual(int(loan.outstanding_interest), 120)
        self.assertEqual(int(state.cash_of("fin")), 4100)
        self.assertEqual(int(state.cash_of("mil")), 1900)

        # Full repayment (1000 principal + 120 interest)
        res = fin.repay_loan(loan.loan_id)
        self.assertEqual(res["status"], "repaid")
        self.assertEqual(res["principal_paid"], 1000)
        self.assertEqual(res["interest_paid"], 120)
        self.assertEqual(state.accounting.books["mil"].loans_payable(), 0.0)
        self.assertEqual(state.accounting.books["fin"].loans_receivable(), 0.0)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_unilateral_impairment_vs_formal_forgiveness_t01(self) -> None:
        state, _, fin = _make_world()
        loan = fin.issue_term_loan("fin", "mil", principal=1000, interest_rate=0.10)
        fin_nw_before = state.accounting.books["fin"].net_worth()
        mil_pay_before = state.accounting.books["mil"].loans_payable()

        # Unilateral impairment: reduces lender net worth ONLY, borrower payable UNCHANGED
        fin.record_unilateral_impairment(loan.loan_id, 400)
        self.assertEqual(state.accounting.books["fin"].impairment_allowance(), 400.0)
        self.assertEqual(state.accounting.books["fin"].net_worth(), fin_nw_before - 400.0)
        self.assertEqual(state.accounting.books["mil"].loans_payable(), mil_pay_before)
        self.assertEqual(int(loan.outstanding_principal), 1000)

        # Formal debt forgiveness: reduces BOTH lender receivable and borrower payable
        fin.forgive_loan_debt(loan.loan_id, 300)
        self.assertEqual(state.accounting.books["fin"].loans_receivable(), 700.0)
        self.assertEqual(state.accounting.books["mil"].loans_payable(), 700.0)
        self.assertEqual(int(loan.outstanding_principal), 700)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_multi_loan_pro_rata_liquidation(self) -> None:
        state, bus, fin = _make_world()
        state.register_polis(
            "fin2",
            "第二金融城邦",
            role="finance",
            initial_cash=3000,
            params=DomainParams(can_provide_financial_services=True),
        )
        l1 = fin.issue_term_loan("fin", "mil", principal=1000, interest_rate=0.0, priority=1)
        l2 = fin.issue_term_loan("fin2", "mil", principal=1000, interest_rate=0.0, priority=1)
        # Drain mil cash down to 1000 (50% of total 2000 owed)
        bus.apply_effects(
            [CashTransferEffect(tx_id="drain", payer_id=PolisId("mil"), payee_id=PolisId("agr"), amount=Gold(2000))]
        )
        self.assertEqual(int(state.cash_of("mil")), 1000)

        alloc = fin.settle_matured_loans_for_borrower("mil")
        self.assertEqual(alloc[str(l1.loan_id)]["paid"], 500)
        self.assertEqual(alloc[str(l2.loan_id)]["paid"], 500)
        self.assertEqual(int(l1.outstanding_principal), 500)
        self.assertEqual(int(l2.outstanding_principal), 500)
        self.assertEqual(state.profiles[PolisId("mil")].params.prior_defaults, 1)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    # ------------------------------------------------------------------
    # 2. War bond underwriting & distribution (Section 4.1)
    # ------------------------------------------------------------------
    def test_war_bond_backstop_own_and_maturity(self) -> None:
        state, _, fin = _make_world()
        bond = fin.create_war_bond_issue(
            issuer_id="mil",
            underwriter_id="fin",
            war_target_id="agr",
            target_amount=1000,
            coupon_rate=0.15,
            underwriting_mode=UnderwritingMode.BACKSTOP,
            underwriting_fee_rate=0.05,
        )
        # Must disclose war target publicly
        self.assertEqual(state.contract_visibility[bond.bond_id], Visibility.PUBLIC)
        self.assertEqual(state.contracts[bond.bond_id]["war_target_id"], PolisId("agr"))

        # External investor subscribes 400; underwriter own-subscribes 200; backstop fills 400
        fin.subscribe_war_bond(bond.bond_id, "trd", 400)
        fin.subscribe_war_bond(bond.bond_id, "fin", 200)
        close_res = fin.close_war_bond_issue(bond.bond_id)

        self.assertEqual(close_res["status"], "active")
        self.assertEqual(close_res["raised_amount"], 1000)
        self.assertEqual(close_res["own_subscription"], 200)
        self.assertEqual(close_res["backstop_used"], 400)
        self.assertEqual(close_res["underwriting_fee"], 50)
        self.assertEqual(close_res["net_proceeds"], 950)
        self.assertEqual(int(state.cash_of("mil")), 1950)

        # Victory maturity: pays 115% (trd gets 460, fin gets 690)
        mat_res = fin.settle_war_bond_maturity(bond.bond_id, victory=True)
        self.assertEqual(mat_res["status"], "matured")
        self.assertEqual(mat_res["total_paid"], 1150)
        self.assertEqual(mat_res["allocations"][f"{bond.bond_id}:trd"]["paid"], 460)
        self.assertEqual(mat_res["allocations"][f"{bond.bond_id}:fin"]["paid"], 690)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_war_bond_under_subscription_rules(self) -> None:
        state, _, fin = _make_world()

        # Rule 1: REFUND
        b_ref = fin.create_war_bond_issue(
            issuer_id="mil",
            underwriter_id="fin",
            war_target_id="agr",
            target_amount=1000,
            coupon_rate=0.15,
            underwriting_mode=UnderwritingMode.AGENCY,
            under_subscription_rule=UnderSubscriptionRule.REFUND,
        )
        trd_before = int(state.cash_of("trd"))
        fin.subscribe_war_bond(b_ref.bond_id, "trd", 400)
        res_ref = fin.close_war_bond_issue(b_ref.bond_id)
        self.assertEqual(res_ref["status"], "cancelled_refunded")
        self.assertEqual(int(state.cash_of("trd")), trd_before)

        # Rule 2: SCALE_DOWN
        b_scale = fin.create_war_bond_issue(
            issuer_id="mil",
            underwriter_id="fin",
            war_target_id="agr",
            target_amount=1000,
            coupon_rate=0.15,
            underwriting_mode=UnderwritingMode.AGENCY,
            underwriting_fee_rate=0.05,
            under_subscription_rule=UnderSubscriptionRule.SCALE_DOWN,
        )
        fin.subscribe_war_bond(b_scale.bond_id, "trd", 600)
        res_scale = fin.close_war_bond_issue(b_scale.bond_id)
        self.assertEqual(res_scale["status"], "active")
        self.assertTrue(res_scale["scaled_down"])
        self.assertEqual(res_scale["target_amount"], 600)
        self.assertEqual(res_scale["raised_amount"], 600)

        # Rule 3: PARTIAL_ACCEPT
        b_part = fin.create_war_bond_issue(
            issuer_id="mil",
            underwriter_id="fin",
            war_target_id="agr",
            target_amount=1000,
            coupon_rate=0.15,
            underwriting_mode=UnderwritingMode.AGENCY,
            underwriting_fee_rate=0.05,
            under_subscription_rule=UnderSubscriptionRule.PARTIAL_ACCEPT,
        )
        fin.subscribe_war_bond(b_part.bond_id, "trd", 500)
        res_part = fin.close_war_bond_issue(b_part.bond_id)
        self.assertEqual(res_part["status"], "active")
        self.assertFalse(res_part["scaled_down"])
        self.assertEqual(res_part["target_amount"], 1000)
        self.assertEqual(res_part["raised_amount"], 500)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    # ------------------------------------------------------------------
    # 3. Insurance underwriting (Section 4.2, T05/T06)
    # ------------------------------------------------------------------
    def test_transport_insurance_pricing_and_claim_t05(self) -> None:
        state, _, fin = _make_world()
        dist = DiscreteLossDistribution(losses=[0.0, 200.0, 1000.0], probabilities=[0.85, 0.10, 0.05])
        quote = fin.price_transport_insurance(dist, insured_value=1000.0, deductible=100.0, cap=800.0, loading_factor=0.20)
        # Expected payout: 0.85*0 + 0.10*100 + 0.05*800 = 50.0
        self.assertAlmostEqual(quote["layer"].expected_payout, 50.0)
        self.assertEqual(int(quote["commercial_premium"]), 60)

        # Compound portfolio via aggregate
        port = fin.price_transport_portfolio(expected_claims=5.0, losses=[100.0, 500.0], probabilities=[0.8, 0.2])
        self.assertGreater(port["expected_total_loss"], 0.0)
        self.assertGreaterEqual(port["tvar_95"], port["var_95"])

        # Issue & settle transport claim
        pol = fin.issue_transport_policy("fin", "trd", insured_value=1000, premium=60, deductible=100.0, cap=800.0)
        claim_res = fin.settle_transport_claim(pol.policy_id, actual_loss=1000.0)
        self.assertEqual(claim_res["paid"], 800)
        self.assertEqual(claim_res["unpaid"], 0)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_dual_war_underwriting_shared_event_and_pro_rata_liquidation_t06(self) -> None:
        state, bus, fin = _make_world()
        # Drain fin cash so it only has 600 before collecting premiums (200+200 -> 1000 total cash)
        bus.apply_effects(
            [CashTransferEffect(tx_id="drain_fin", payer_id=PolisId("fin"), payee_id=PolisId("trd"), amount=Gold(4400))]
        )
        self.assertEqual(int(state.cash_of("fin")), 600)

        prop_pol = PropertyWarPolicy(premium=200.0, coverage_ratio=0.70, deductible=0.0, cap=700.0)
        bond_pol = BondCreditPolicy(premium=200.0, guaranteed_floor=1050.0, cap=1050.0)

        # Pre-trade dual underwriting evaluation
        scenarios = [
            WarScenarioOutcome("attacker_win", 0.4, asset_loss=1000.0, bond_actual_payout=1150.0),
            WarScenarioOutcome("stalemate_both_hit", 0.3, asset_loss=1000.0, bond_actual_payout=350.0),
            WarScenarioOutcome("defender_win", 0.3, asset_loss=0.0, bond_actual_payout=250.0),
        ]
        report = fin.evaluate_war_dual_risk(scenarios, prop_pol, bond_pol, insurer_id="fin")
        self.assertGreater(report.max_cash_shortfall, 0.0)

        p_rec = fin.underwrite_property_war_policy("war_1", "fin", "agr", prop_pol)
        b_rec = fin.underwrite_bond_credit_policy("war_1", "fin", "trd", bond_pol)
        self.assertEqual(int(state.cash_of("fin")), 1000)

        # Publish ONE WarResolved event where BOTH policies trigger simultaneously:
        # property payout = 700, bond payout = 1050 - 350 = 700 -> total 1400 > 1000 cash -> pro-rata 500 each!
        bus.publish(
            WorldEvent(
                event_type="WarResolved",
                time=SimTime(600.0),
                payload={"war_id": "war_1", "asset_loss": 1000.0, "bond_actual_payout": 350.0},
            )
        )
        self.assertEqual(int(p_rec.claimed_amount), 700)
        self.assertEqual(int(b_rec.claimed_amount), 700)
        self.assertEqual(int(p_rec.paid_amount), 500)
        self.assertEqual(int(b_rec.paid_amount), 500)
        self.assertEqual(p_rec.status, "partially_settled")
        self.assertEqual(b_rec.status, "partially_settled")
        self.assertEqual(int(state.cash_of("fin")), 0)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    # ------------------------------------------------------------------
    # 4. Overseas deposits & custody (Section 4.3)
    # ------------------------------------------------------------------
    def test_overseas_deposit_exile_withdrawal_freeze_and_insolvency(self) -> None:
        state, bus, fin = _make_world()

        fin.deposit_overseas("agr", "fin", 600)
        fin.deposit_overseas("trd", "fin", 600)
        self.assertEqual(int(state.profiles[PolisId("agr")].overseas_deposits[PolisId("fin")]), 600)

        # Exile agr; it can still withdraw part of its overseas deposit to survive
        state.profiles[PolisId("agr")].sovereignty = SovereigntyStatus.EXILE
        rem = fin.withdraw_overseas("agr", "fin", 200)
        self.assertEqual(int(rem), 400)
        self.assertEqual(int(state.cash_of("agr")), 800)

        # Freeze agr's deposit -> withdrawal blocked
        fin.freeze_overseas_deposit("fin", "agr")
        with self.assertRaises(PermissionError):
            fin.withdraw_overseas("agr", "fin", 100)
        fin.unfreeze_overseas_deposit("fin", "agr")

        # Bank insolvency: drain fin cash down to 500 while owing agr 400 + trd 600 = 1000 -> 50% pro-rata
        excess = int(state.cash_of("fin")) - 500
        bus.apply_effects(
            [CashTransferEffect(tx_id="bank_run", payer_id=PolisId("fin"), payee_id=PolisId("mil"), amount=to_gold(excess))]
        )
        liq = fin.liquidate_insolvent_bank("fin")
        self.assertEqual(liq["allocations"]["dep:agr"]["paid"], 200)
        self.assertEqual(liq["allocations"]["dep:trd"]["paid"], 300)
        self.assertEqual(liq["total_paid"], 500)
        self.assertEqual(liq["total_unpaid"], 500)
        self.assertNotIn(PolisId("fin"), state.profiles[PolisId("agr")].overseas_deposits)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    # ------------------------------------------------------------------
    # 5. Cross-domain WarResolved integration (#8) & universal access (#7)
    # ------------------------------------------------------------------
    def test_dual_war_underwriting_with_military_canonical_war_resolved_event(self) -> None:
        state, bus, fin = _make_world()
        # Give mil and agr troops so MilitaryDomain.resolve_war produces real casualties,
        # defender_asset_loss, and bond_actual_payout in a single canonical WarResolved event
        state.profiles[PolisId("mil")].params.troops = 120
        state.profiles[PolisId("agr")].params.troops = 100
        mil_dom = MilitaryService(state, bus)

        # Drain fin cash so after collecting 200 premiums it has 300 cash (tight for dual claim)
        bus.apply_effects(
            [CashTransferEffect(tx_id="tight_fin", payer_id=PolisId("fin"), payee_id=PolisId("trd"), amount=Gold(4900))]
        )
        prop_pol = PropertyWarPolicy(premium=100.0, coverage_ratio=1.0, deductible=0.0, cap=500.0)
        bond_pol = BondCreditPolicy(premium=100.0, guaranteed_floor=1000.0, cap=1000.0)

        p_rec = fin.underwrite_property_war_policy("war_canon_1", "fin", "agr", prop_pol)
        b_rec = fin.underwrite_bond_credit_policy("war_canon_1", "fin", "trd", bond_pol)
        self.assertEqual(int(state.cash_of("fin")), 300)

        report = mil_dom.resolve_war(
            attacker_id="mil",
            defender_id="agr",
            duration_weeks=4.0,
            war_bond_due=1000.0,
            defender_insured_asset_base=2000.0,
            war_id="war_canon_1",
        )
        # Canonical payload uses defender_asset_loss (> 0) and bond_actual_payout (< 1000 in non-victory)
        self.assertGreater(report.defender_asset_loss, 0.0)
        self.assertGreater(int(p_rec.claimed_amount), 0)
        self.assertGreater(int(b_rec.claimed_amount), 0)
        # Tight cash (300) forces symmetric pro-rata settlement across both policies (floor rounding leaves <=1 dust)
        total_paid = int(p_rec.paid_amount) + int(b_rec.paid_amount)
        self.assertGreaterEqual(total_paid, 299)
        self.assertLessEqual(total_paid, 300)
        self.assertEqual(p_rec.status, "partially_settled")
        self.assertEqual(b_rec.status, "partially_settled")
        self.assertEqual(int(state.cash_of("fin")), 300 - total_paid)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_asymmetric_financial_services_gate_with_balanced_world(self) -> None:
        cfg = preset_balanced()
        state = build_world_from_config(cfg)
        bus = SettlementBus(state)
        fin = FinanceDomain(state, bus, config=cfg)

        # Verify balanced archetype params for finance
        self.assertEqual(int(state.cash_of("finance")), 12000)
        self.assertEqual(state.profiles[PolisId("finance")].params.underwriting_limit, 6000.0)
        self.assertTrue(state.profiles[PolisId("finance")].params.can_provide_financial_services)
        for non_fin in ("agriculture", "tech", "trade", "military"):
            self.assertFalse(state.profiles[PolisId(non_fin)].params.can_provide_financial_services)

        # Non-finance polises cannot act as commercial financial providers
        q_blocked = fin.quote_loan("trade", "military", requested_principal=500)
        self.assertFalse(q_blocked.can_lend)
        with self.assertRaises(PermissionError):
            fin.issue_term_loan("trade", "military", principal=500, interest_rate=0.06)
        with self.assertRaises(PermissionError):
            fin.create_war_bond_issue("military", "agriculture", "trade", target_amount=500, coupon_rate=0.12)
        with self.assertRaises(PermissionError):
            fin.issue_transport_policy("trade", "agriculture", insured_value=500, premium=30)
        with self.assertRaises(PermissionError):
            fin.underwrite_property_war_policy("w1", "military", "agriculture", PropertyWarPolicy(premium=50.0, cap=300.0))
        with self.assertRaises(PermissionError):
            fin.deposit_overseas("agriculture", "trade", 200)
        with self.assertRaises(PermissionError):
            fin.issue_syndicated_loan(
                "trade",
                "military",
                [SyndicateTrancheSpec("trade", 500, 0.08, priority=1)],
            )
        with self.assertRaises(PermissionError):
            fin.issue_revenue_backed_security("trade", "agriculture", 500, 0.2, 600)

        # Finance CAN provide all commercial services while non-finance polises act as clients/investors/depositors
        loan = fin.issue_term_loan("finance", "agriculture", principal=800, interest_rate=0.05)
        self.assertEqual(loan.lender_id, PolisId("finance"))
        bond = fin.create_war_bond_issue(
            "military", "finance", "agriculture", target_amount=1000, coupon_rate=0.14, underwriting_mode=UnderwritingMode.BACKSTOP
        )
        fin.subscribe_war_bond(bond.bond_id, "trade", 600)  # non-finance investor allowed
        close_res = fin.close_war_bond_issue(bond.bond_id)
        self.assertEqual(close_res["status"], "active")
        bal = fin.deposit_overseas("tech", "finance", 300)  # non-finance depositor allowed
        self.assertEqual(int(bal), 300)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_syndicated_loan_senior_junior_tranche_waterfall(self) -> None:
        cfg = preset_balanced()
        state = build_world_from_config(cfg)
        bus = SettlementBus(state)
        fin = FinanceDomain(state, bus, config=cfg)

        # Finance arranges a 2000 syndicated loan to military: Senior (finance, priority=1) + Junior (trade, priority=2)
        synd = fin.issue_syndicated_loan(
            arranger_id="finance",
            borrower_id="military",
            tranches=[
                SyndicateTrancheSpec(participant_id="finance", principal=1000, interest_rate=0.10, priority=1, label="senior"),
                SyndicateTrancheSpec(participant_id="trade", principal=1000, interest_rate=0.15, priority=2, label="junior"),
            ],
            arrangement_fee_rate=0.02,
        )
        self.assertEqual(int(synd.arrangement_fee), 40)
        self.assertEqual(state.accounting.books["military"].loans_payable(), 2000.0)

        # Drain military cash down to 1300 so Senior (1100 due) is paid 100% and Junior (1150 due) gets only 200
        excess = int(state.cash_of("military")) - 1300
        bus.apply_effects(
            [CashTransferEffect(tx_id="drain_mil_synd", payer_id=PolisId("military"), payee_id=PolisId("tech"), amount=to_gold(excess))]
        )
        res = fin.settle_syndicated_loan(synd.syndicate_id)
        self.assertEqual(res["status"], "defaulted")
        senior_t, junior_t = synd.tranches
        self.assertEqual(res["allocations"][senior_t.tranche_id]["paid"], 1100)
        self.assertEqual(res["allocations"][senior_t.tranche_id]["unpaid"], 0)
        self.assertEqual(senior_t.status, "repaid")
        self.assertEqual(res["allocations"][junior_t.tranche_id]["paid"], 200)
        self.assertEqual(res["allocations"][junior_t.tranche_id]["unpaid"], 950)
        self.assertEqual(junior_t.status, "defaulted")
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_revenue_backed_security_factoring_and_capped_remittance(self) -> None:
        cfg = preset_balanced()
        state = build_world_from_config(cfg)
        bus = SettlementBus(state)
        fin = FinanceDomain(state, bus, config=cfg)

        agr_before = int(state.cash_of("agriculture"))
        fin_before = int(state.cash_of("finance"))
        rbs = fin.issue_revenue_backed_security(
            financier_id="finance",
            client_id="agriculture",
            upfront_advance=1000,
            revenue_share_rate=0.25,
            repayment_cap=1200,
        )
        self.assertEqual(int(state.cash_of("agriculture")), agr_before + 1000)
        self.assertEqual(int(state.cash_of("finance")), fin_before - 1000)

        # Remit 25% of 2000 = 500, then 500, then capped at remaining 200
        r1 = fin.remit_revenue_share(rbs.rbs_id, period_revenue=2000.0)
        self.assertEqual(r1["paid"], 500)
        self.assertEqual(r1["status"], "active")
        r2 = fin.remit_revenue_share(rbs.rbs_id, period_revenue=2000.0)
        self.assertEqual(r2["paid"], 500)
        self.assertEqual(r2["status"], "active")
        r3 = fin.remit_revenue_share(rbs.rbs_id, period_revenue=2000.0)
        self.assertEqual(r3["due"], 200)
        self.assertEqual(r3["paid"], 200)
        self.assertEqual(r3["remaining_cap"], 0)
        self.assertEqual(r3["status"], "settled")

        # Further remittances after cap reached pay 0
        r4 = fin.remit_revenue_share(rbs.rbs_id, period_revenue=2000.0)
        self.assertEqual(r4["paid"], 0)
        self.assertEqual(int(state.cash_of("finance")), fin_before + 200)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
