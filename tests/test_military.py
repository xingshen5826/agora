"""军事城邦领域模块单元测试（tests/test_military.py）。"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agora_engine.core.bus import CashTransferEffect, SettlementBus, WorldEvent
from agora_engine.core.config import WorldConfig, build_world_from_config, preset_balanced
from agora_engine.core.metrics import compute_polis_metrics, compute_route_metrics
from agora_engine.core.schema import AssetId, ContractId, PolisId, to_gold
from agora_engine.core.world_state import DomainParams, LandAllocation, WorldState
from agora_engine.domains.military import (
    WAR_RESOLVED_EVENT,
    CoercionLevel,
    CommitmentMode,
    MilitaryConfig,
    MilitaryContractKind,
    MilitaryService,
    WarOutcome,
    arms_asset_id_for_tier,
    tier_combat_multiplier,
)
from agora_engine.models.war_insurance import BondCreditPolicy, PropertyWarPolicy


def _make_world() -> tuple[WorldState, SettlementBus, MilitaryService]:
    state = WorldState()
    state.register_polis(
        "mil",
        "军事城邦",
        role="military",
        initial_cash=3000,
        initial_assets={"grain": 200, "iron": 100, "coal": 100, "arms": 50},
        population=1200,
        talent=20,
        land=LandAllocation(total_land=110, farmland=30, housing_land=25, commercial_land=10, research_land=10, military_land=35),
        params=DomainParams(troops=200, combat_power_per_troop=1.3, military_training_efficiency=1.2, upkeep_per_troop_week=0.2),
    )
    state.register_polis(
        "agr",
        "农业城邦",
        role="agriculture",
        initial_cash=2000,
        initial_assets={"grain": 500},
        population=1500,
        talent=30,
        land=LandAllocation(total_land=200, farmland=120, housing_land=35, commercial_land=15, research_land=10, military_land=10),
        params=DomainParams(troops=60, combat_power_per_troop=1.0, capital_stock=1000.0, upkeep_per_troop_week=0.1),
    )
    state.register_polis(
        "trd",
        "贸易城邦",
        role="trade",
        initial_cash=3000,
        initial_assets={"grain": 150},
        population=1000,
        talent=35,
        land=LandAllocation(total_land=70, farmland=10, housing_land=20, commercial_land=35, research_land=2, military_land=3),
        params=DomainParams(troops=40, combat_power_per_troop=1.0, capital_stock=1200.0),
    )
    state.register_polis(
        "fin",
        "金融城邦",
        role="finance",
        initial_cash=5000,
        initial_assets={"grain": 100},
        population=900,
        talent=50,
    )
    state.world_map.add_route(
        "agr",
        "trd",
        distance_seconds=600.0,
        capacity_per_week=200.0,
        base_freight_per_unit=5.0,
        toll_per_unit=2.0,
        controller_id="mil",
        base_raid_risk=0.25,
    )
    bus = SettlementBus(state)
    svc = MilitaryService(state, bus, world_config=WorldConfig(), military_config=MilitaryConfig())
    return state, bus, svc


class TestMilitaryDomain(unittest.TestCase):
    def test_recruitment_training_and_upkeep(self) -> None:
        state, _, svc = _make_world()
        # agr military_land=10 -> barracks cap = 200, existing troops=60 -> max recruitable = 140
        rec = svc.recruit_troops("agr", 200)
        self.assertEqual(rec.barracks_capacity, 200)
        self.assertEqual(rec.recruited, 140)
        self.assertEqual(state.profiles[PolisId("agr")].params.troops_in_training, 140)
        self.assertEqual(int(state.cash_of("agr")), 2000 - int(rec.recruitment_cost))

        # 推进训练：10 * 4 * 1.0 = 40/周
        tr1 = svc.advance_training("agr", weeks=1.0)
        self.assertEqual(tr1.graduated, 40)
        self.assertEqual(tr1.total_troops, 100)
        self.assertEqual(tr1.remaining_in_training, 100)

        # 提高训练效率后加速毕业
        state.profiles[PolisId("agr")].params.military_training_efficiency = 2.0
        tr2 = svc.advance_training("agr", weeks=1.0)
        self.assertEqual(tr2.graduated, 80)
        self.assertEqual(tr2.total_troops, 180)

        # 周维持费 via SettlementBus SystemCashEffect
        cash_before = int(state.cash_of("agr"))
        upkeep = svc.pay_weekly_upkeep("agr", weeks=2.0)
        self.assertEqual(int(upkeep.due_gold), 36)  # 180 * 0.1 * 2
        self.assertEqual(int(upkeep.paid_gold), 36)
        self.assertEqual(int(upkeep.shortfall_gold), 0)
        self.assertEqual(int(state.cash_of("agr")), cash_before - 36)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_arms_export_and_permanent_troop_transfer(self) -> None:
        state, _, svc = _make_world()
        svc.produce_arms("mil", qty=20, iron_per_arm=1, coal_per_arm=1)
        self.assertEqual(state.asset_of("mil", "arms"), 70.0)
        self.assertEqual(state.asset_of("mil", "iron"), 80.0)

        svc.export_arms("mil", "agr", qty=30, unit_price=10.0)
        self.assertEqual(state.asset_of("mil", "arms"), 40.0)
        self.assertEqual(state.asset_of("agr", "arms"), 30.0)
        self.assertEqual(int(state.cash_of("agr")), 1700)

        # 永久转让 20 名自由部队
        mil_pop_before = state.profiles[PolisId("mil")].population.population
        agr_pop_before = state.profiles[PolisId("agr")].population.population
        svc.transfer_troops_permanently("mil", "agr", troop_count=20, total_fee=250)
        self.assertEqual(state.profiles[PolisId("mil")].params.troops, 180)
        self.assertEqual(state.profiles[PolisId("agr")].params.troops, 80)
        self.assertEqual(state.profiles[PolisId("mil")].population.population, mil_pop_before - 20)
        self.assertEqual(state.profiles[PolisId("agr")].population.population, agr_pop_before + 20)
        self.assertEqual(int(state.cash_of("agr")), 1450)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_mercenary_escort_hard_cap_and_soft_overcommit_breach(self) -> None:
        state, _, svc = _make_world()
        # mil has 200 troops
        svc.sign_service_contract(
            "escort_1",
            "mil",
            "trd",
            MilitaryContractKind.ESCORT,
            troops_promised=120,
            fee=300,
            mode=CommitmentMode.HARD_CAP,
            route=("agr", "trd"),
        )
        self.assertEqual(svc.available_free_troops("mil"), 80)

        # 硬上限模式拒绝超卖
        with self.assertRaises(ValueError):
            svc.sign_service_contract(
                "def_fail",
                "mil",
                "agr",
                MilitaryContractKind.DEFENSE_PACT,
                troops_promised=100,
                fee=250,
                mode=CommitmentMode.HARD_CAP,
            )

        # 软超卖模式允许签下第二份合同（总承诺 240 > 200）
        svc.sign_service_contract(
            "def_2",
            "mil",
            "agr",
            MilitaryContractKind.DEFENSE_PACT,
            troops_promised=120,
            fee=300,
            mode=CommitmentMode.SOFT_OVERCOMMIT,
            breach_penalty_per_troop=5.0,
        )
        self.assertEqual(state.profiles[PolisId("mil")].params.committed_troops, 240)
        self.assertEqual(svc.available_free_troops("mil"), 0)

        # 单客户单独呼救可足额履约
        single = svc.activate_service_contracts("mil", ["escort_1"])
        self.assertFalse(single.overcommitted)
        self.assertEqual(single.rows[0].troop_shortfall, 0)
        self.assertEqual(int(single.rows[0].fee_paid), 300)

        # 两客户同时呼救 -> 暴露软超卖缺口（各分得 100，缺口 20），触发违约赔付并降低军事互信
        trust_trd_before = state.get_relation("trd", "mil").military_trust
        dual = svc.activate_service_contracts("mil", ["escort_1", "def_2"])
        self.assertTrue(dual.overcommitted)
        self.assertEqual(dual.total_demanded, 240)
        for row in dual.rows:
            self.assertEqual(row.troops_delivered, 100)
            self.assertEqual(row.troop_shortfall, 20)
            self.assertGreater(int(row.breach_penalty_paid), 0)
        self.assertLess(state.get_relation("trd", "mil").military_trust, trust_trd_before)

        # 解除合同释放承诺兵力
        svc.release_service_contract("def_2")
        self.assertEqual(state.profiles[PolisId("mil")].params.committed_troops, 120)
        self.assertEqual(svc.available_free_troops("mil"), 80)

        # 护航降低商路风险校验
        bare = compute_route_metrics(state, "agr", "trd", escorted=False)
        esc = compute_route_metrics(state, "agr", "trd", escorted=True)
        self.assertLess(float(esc["effective_raid_risk"]), float(bare["effective_raid_risk"]))

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_graduated_coercion_preserves_unrelated_contracts(self) -> None:
        state, _, svc = _make_world()
        # 预置两份无关双边合同（金融借贷与科技许可）
        c_loan = ContractId("fin_loan_01")
        c_ip = ContractId("tech_ip_01")
        state.contracts[c_loan] = {"domain": "finance", "active": True}
        state.contracts[c_ip] = {"domain": "tech", "active": True}

        # 1) 过境通行费
        r_toll = svc.execute_coercion_action(
            CoercionLevel.TRANSIT_TOLL, "mil", "trd", route=("agr", "trd"), qty=50
        )
        self.assertEqual(int(r_toll.cash_transferred), 100)  # 50 * 2.0
        self.assertIn(c_loan, r_toll.preserved_contract_ids)
        self.assertIn(c_ip, r_toll.preserved_contract_ids)

        # 2) 选择性扣押货物
        r_seize = svc.execute_coercion_action(
            CoercionLevel.SELECTIVE_SEIZURE, "mil", "agr", asset_id="grain", qty=40
        )
        self.assertEqual(r_seize.asset_seized, (AssetId("grain"), 40.0))
        self.assertEqual(state.asset_of("mil", "grain"), 240.0)
        self.assertIn(c_loan, r_seize.preserved_contract_ids)

        # 3) 劫掠
        r_raid = svc.execute_coercion_action(CoercionLevel.RAID, "mil", "agr", asset_id="grain", qty=20)
        self.assertGreater(int(r_raid.cash_transferred), 0)
        self.assertGreater(r_raid.facility_damage, 0.0)
        self.assertIn(c_ip, r_raid.preserved_contract_ids)

        # 4) 有限冲突
        r_lim = svc.execute_coercion_action(CoercionLevel.LIMITED_CONFLICT, "mil", "agr", duration_weeks=1.0)
        self.assertIsNotNone(r_lim.war_report)
        self.assertIn(c_loan, r_lim.preserved_contract_ids)
        self.assertIn(c_ip, r_lim.preserved_contract_ids)

        # 5) 商路禁运设置不抹除合同
        svc.set_route_control_policy("mil", "agr", "trd", toll_per_unit=5.0, embargoed=True)
        self.assertFalse(compute_route_metrics(state, "agr", "trd")["usable"])
        self.assertTrue(state.contracts[c_loan]["active"])
        self.assertTrue(state.contracts[c_ip]["active"])

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_war_resolution_counters_and_single_canonical_event_for_dual_insurance(self) -> None:
        state, bus, svc = _make_world()

        # 模拟金融城邦同时订阅财产险与债券信用险，读取同一个 WarResolved 事件
        prop_policy = PropertyWarPolicy(premium=80.0, coverage_ratio=0.70, deductible=0.0, cap=700.0)
        bond_policy = BondCreditPolicy(premium=120.0, guaranteed_floor=1050.0, cap=1050.0)
        seen_events: list[WorldEvent] = []
        payouts: dict[str, int] = {}

        def property_insurer(ws: WorldState, ev: WorldEvent) -> list:
            seen_events.append(ev)
            loss = float(ev.payload["defender_asset_loss"])
            pay = to_gold(prop_policy.payout(loss))
            payouts["property"] = int(pay)
            if int(pay) <= 0:
                return []
            return [
                CashTransferEffect(
                    tx_id=f"ins:prop:{ev.payload['war_id']}",
                    payer_id=PolisId("fin"),
                    payee_id=PolisId(ev.payload["defender_id"]),
                    amount=pay,
                    reason="战争财产险理赔",
                )
            ]

        def bond_insurer(ws: WorldState, ev: WorldEvent) -> list:
            seen_events.append(ev)
            actual = float(ev.payload["bond_actual_payout"])
            pay = to_gold(bond_policy.payout(actual))
            payouts["bond"] = int(pay)
            if int(pay) <= 0:
                return []
            return [
                CashTransferEffect(
                    tx_id=f"ins:bond:{ev.payload['war_id']}",
                    payer_id=PolisId("fin"),
                    payee_id=PolisId("trd"),  # 假设贸易城邦持有进攻方战争债券
                    amount=pay,
                    reason="战争债券信用险理赔",
                )
            ]

        bus.subscribe(WAR_RESOLVED_EVENT, property_insurer)
        bus.subscribe(WAR_RESOLVED_EVENT, bond_insurer)

        # 场景 A：优势进攻 -> VICTORY
        rep = svc.resolve_war(
            "mil",
            "agr",
            duration_weeks=4.0,
            war_bond_due=1150.0,
            defender_insured_asset_base=1000.0,
        )
        self.assertEqual(rep.outcome, WarOutcome.VICTORY)
        self.assertEqual(len(seen_events), 2)
        self.assertIs(seen_events[0], seen_events[1])  # 两个保单读取完全相同的唯一事件实例

        # 验证权威事件必需字段齐全
        for key in (
            "attacker_id",
            "defender_id",
            "outcome",
            "defender_asset_loss",
            "attacker_war_cost",
            "bond_actual_payout",
            "facility_damage",
        ):
            self.assertIn(key, rep.event.payload)

        # 验证 FactualHistoryCounters 与厌战度同步更新
        self.assertEqual(state.profiles[PolisId("mil")].facts.cumulative_war_weeks, 4.0)
        self.assertEqual(state.profiles[PolisId("agr")].facts.cumulative_war_weeks, 4.0)
        self.assertEqual(state.profiles[PolisId("mil")].facts.recent_war_casualties, rep.attacker_casualties)
        self.assertGreater(compute_polis_metrics(state, "agr").war_exhaustion, 0.0)
        self.assertGreater(payouts["property"], 0)
        self.assertEqual(payouts["bond"], 0)  # 战胜全额兑付 1150 >= 1050，债券险无需赔付

        # 场景 B：弱势进攻 -> DEFEAT（触发债券信用险赔付）
        rep_defeat = svc.resolve_war(
            "trd",
            "mil",
            duration_weeks=3.0,
            war_bond_due=1150.0,
            defeat_bond_recovery_ratio=0.20,
        )
        self.assertEqual(rep_defeat.outcome, WarOutcome.DEFEAT)
        self.assertAlmostEqual(rep_defeat.bond_actual_payout, 230.0)
        self.assertGreater(payouts["bond"], 0)

        # 场景 C：势均力敌 -> STALEMATE
        state2, _, svc2 = _make_world()
        state2.profiles[PolisId("agr")].params.troops = 100
        state2.profiles[PolisId("trd")].params.troops = 115
        rep_stale = svc2.resolve_war("trd", "agr", duration_weeks=2.0)
        self.assertEqual(rep_stale.outcome, WarOutcome.STALEMATE)

        ok1, msg1 = state.verify_all_conservation()
        self.assertTrue(ok1, msg1)
        ok2, msg2 = state2.verify_all_conservation()
        self.assertTrue(ok2, msg2)

    def test_asymmetric_military_tiers_cost_attrition_and_cross_polis_access(self) -> None:
        cfg = preset_balanced()
        state = build_world_from_config(cfg)
        bus = SettlementBus(state)
        svc = MilitaryService(state, bus, world_config=cfg)

        # 1) 等级上限校验：军事城邦可达 Tier 10，农业上限 4，金融上限 3
        with self.assertRaises(ValueError):
            svc.produce_arms("agriculture", qty=5, iron_per_arm=0, coal_per_arm=0, tier=5)
        with self.assertRaises(ValueError):
            svc.recruit_troops("finance", count=10, tier=4)
        with self.assertRaises(ValueError):
            svc.upgrade_troop_tier("finance", target_tier=4)

        # 2) 制造成本非对称性：同等制造 10 套 Tier 3 军备，军事(0.65x) 显著便宜于 农业(1.25x)
        mil_cash_0 = int(state.cash_of("military"))
        agr_cash_0 = int(state.cash_of("agriculture"))
        svc.produce_arms("military", qty=10, iron_per_arm=0, coal_per_arm=0, tier=3)
        svc.produce_arms("agriculture", qty=10, iron_per_arm=0, coal_per_arm=0, tier=3)
        mil_spent = mil_cash_0 - int(state.cash_of("military"))
        agr_spent = agr_cash_0 - int(state.cash_of("agriculture"))
        self.assertLess(mil_spent, agr_spent)

        # 3) 军事城邦可制造 Tier 10 军备并整训升级至 Tier 10 部队（战力平滑放大）
        base_power = state.profiles[PolisId("military")].params.combat_power_per_troop
        svc.produce_arms("military", qty=20, iron_per_arm=0, coal_per_arm=0, tier=10)
        self.assertEqual(state.asset_of("military", arms_asset_id_for_tier(10)), 20.0)
        up = svc.upgrade_troop_tier("military", target_tier=10)
        self.assertEqual(up.new_tier, 10)
        self.assertAlmostEqual(up.new_combat_power_per_troop, round(base_power * tier_combat_multiplier(10), 4))

        # 4) 跨城邦获取高等级军事能力：金融(上限3)与农业(上限4)可向军事城邦采购 T10 军备、精锐部队与 T10 佣兵
        svc.export_arms("military", "finance", qty=10, unit_price=25.0, tier=10)
        self.assertEqual(state.asset_of("finance", arms_asset_id_for_tier(10)), 10.0)

        fin_power_before = state.profiles[PolisId("finance")].params.combat_power_per_troop
        svc.transfer_troops_permanently("military", "finance", troop_count=20, total_fee=400)
        self.assertGreater(state.profiles[PolisId("finance")].params.combat_power_per_troop, fin_power_before)

        merc = svc.sign_service_contract(
            "merc_t10",
            "military",
            "agriculture",
            MilitaryContractKind.MERCENARY,
            troops_promised=50,
            fee=300,
            troop_tier=10,
        )
        self.assertEqual(merc.troop_tier, 10)
        self.assertGreater(svc.contract_combat_power("merc_t10"), 50.0 * base_power)

        # 5) 战损减员非对称性：同等兵力与单兵战力交战，军事城邦(0.55x)伤亡显著低于 1.0x 对手
        w_attr = build_world_from_config(cfg)
        b_attr = SettlementBus(w_attr)
        s_attr = MilitaryService(w_attr, b_attr, world_config=cfg)
        w_attr.profiles[PolisId("military")].params.troops = 100
        w_attr.profiles[PolisId("military")].params.combat_power_per_troop = 1.0
        w_attr.profiles[PolisId("agriculture")].params.troops = 100
        w_attr.profiles[PolisId("agriculture")].params.combat_power_per_troop = 1.0
        # 抵消本土防御加成，使双方有效战力完全 1:1，纯粹检验 troop_attrition_multiplier
        w_attr.profiles[PolisId("military")].params.combat_power_per_troop = s_attr.config.defender_home_bonus
        rep = s_attr.resolve_war("military", "agriculture", duration_weeks=4.0)
        self.assertEqual(rep.outcome, WarOutcome.STALEMATE)
        self.assertLess(rep.attacker_casualties, rep.defender_casualties)

        ok1, msg1 = state.verify_all_conservation()
        self.assertTrue(ok1, msg1)
        ok2, msg2 = w_attr.verify_all_conservation()
        self.assertTrue(ok2, msg2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
