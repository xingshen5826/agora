"""农业城邦领域模块单元测试（tests/test_agriculture.py）。"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agora_engine.core.bus import SettlementBus, SystemCashEffect
from agora_engine.core.config import WorldConfig, build_world_from_config, preset_balanced
from agora_engine.core.schema import AssetId, Gold, PolisId, to_gold
from agora_engine.core.world_state import DomainParams, LandAllocation, WorldState
from agora_engine.domains.agriculture import (
    SupplyContractOffer,
    advance_natural_population_and_talent,
    apply_capital_maintenance_and_depreciation,
    buyout_talent,
    create_supply_contract,
    evaluate_food_export_leverage,
    execute_supply_delivery,
    get_agri_storage_tier,
    get_crop_tier,
    lease_out_talent,
    reallocate_land,
    return_leased_talent,
    run_weekly_agriculture_cycle,
    run_weekly_harvest_and_storage,
    unlock_agri_storage_tier,
    unlock_crop_tier,
    verify_talent_exclusivity,
)


def _make_world() -> tuple[WorldState, SettlementBus, WorldConfig]:
    cfg = WorldConfig()
    state = WorldState()
    bus = SettlementBus(state)

    agri_tpl = cfg.initial_polises["agriculture"]
    state.register_polis(
        "agri",
        agri_tpl.display_name,
        role="agriculture",
        initial_cash=agri_tpl.initial_cash,
        initial_assets={"grain": agri_tpl.initial_grain},
        population=agri_tpl.population,
        talent=agri_tpl.talent,
        land=LandAllocation(
            total_land=agri_tpl.total_land,
            farmland=agri_tpl.farmland,
            housing_land=agri_tpl.housing_land,
            commercial_land=agri_tpl.commercial_land,
            research_land=agri_tpl.research_land,
            military_land=agri_tpl.military_land,
            soil_fertility=agri_tpl.soil_fertility,
        ),
        params=DomainParams(
            capital_stock=agri_tpl.capital_stock,
            troops=agri_tpl.troops,
            warehouse_capacity=agri_tpl.warehouse_capacity,
        ),
    )

    tech_tpl = cfg.initial_polises["tech"]
    state.register_polis(
        "tech",
        tech_tpl.display_name,
        role="tech",
        initial_cash=tech_tpl.initial_cash,
        initial_assets={"grain": tech_tpl.initial_grain},
        population=tech_tpl.population,
        talent=tech_tpl.talent,
        land=LandAllocation(
            total_land=tech_tpl.total_land,
            farmland=tech_tpl.farmland,
            housing_land=tech_tpl.housing_land,
            commercial_land=tech_tpl.commercial_land,
            research_land=tech_tpl.research_land,
            military_land=tech_tpl.military_land,
        ),
        params=DomainParams(
            capital_stock=tech_tpl.capital_stock,
            troops=tech_tpl.troops,
            warehouse_capacity=tech_tpl.warehouse_capacity,
        ),
    )
    return state, bus, cfg


class TestAgricultureDomain(unittest.TestCase):
    def test_land_reallocation_valid_and_overflow_rejected(self) -> None:
        state, bus, _ = _make_world()
        land = state.profiles[PolisId("agri")].land
        expected_idle = land.total_land - (130.0 + 30.0 + land.commercial_land + land.research_land + land.military_land)
        rep = reallocate_land(state, "agri", farmland=130.0, housing_land=30.0, bus=bus)
        self.assertEqual(rep.farmland, 130.0)
        self.assertEqual(rep.housing_land, 30.0)
        self.assertAlmostEqual(rep.idle_land, expected_idle, places=4)
        self.assertEqual(bus.event_log[-1].event_type, "agriculture.land_reallocated")

        # 超出 total_land 时必须拒绝且保持原值不被污染
        with self.assertRaises(ValueError):
            reallocate_land(state, "agri", farmland=land.total_land, housing_land=30.0)
        self.assertEqual(state.profiles[PolisId("agri")].land.farmland, 130.0)

        with self.assertRaises(ValueError):
            reallocate_land(state, "agri", military_land=-1.0)

    def test_weekly_harvest_shortage_tracking_and_excess_spoilage(self) -> None:
        state, bus, cfg = _make_world()
        # 正常丰收 + 超库容额外损耗
        prof = state.profiles[PolisId("agri")]
        prof.params.warehouse_capacity = 200.0
        prof.params.spoilage_rate = 0.02
        prof.params.excess_spoilage_rate = 0.10

        rep = run_weekly_harvest_and_storage(state, bus, "agri", config=cfg, week_index=1)
        self.assertGreater(rep.produced_grain, 0)
        self.assertEqual(rep.shortage_ratio, 0.0)
        self.assertGreater(rep.excess_over_warehouse, 0.0)
        self.assertGreater(rep.spoiled_grain, 0)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

        # 极端缺粮：零库存 + 零农田，不得假归零，必须真实记录 shortage_ratio = 1.0
        state_famine = WorldState()
        bus_famine = SettlementBus(state_famine)
        state_famine.register_polis(
            "famine",
            "饥荒测试邦",
            initial_cash=100,
            initial_assets={"grain": 0},
            population=1000,
            talent=10,
            land=LandAllocation(total_land=50.0, farmland=0.0, housing_land=20.0, commercial_land=0.0, research_land=0.0, military_land=0.0),
        )
        famine_rep = run_weekly_harvest_and_storage(state_famine, bus_famine, "famine", config=cfg, week_index=1)
        self.assertEqual(famine_rep.produced_grain, 0)
        self.assertEqual(famine_rep.consumed_grain, 0)
        self.assertEqual(famine_rep.required_grain, 10)
        self.assertEqual(famine_rep.shortage_ratio, 1.0)
        self.assertEqual(state_famine.profiles[PolisId("famine")].facts.recent_grain_shortage_ratio, 1.0)
        ok_f, msg_f = state_famine.verify_all_conservation()
        self.assertTrue(ok_f, msg_f)

    def test_natural_population_growth_housing_cap_and_talent_birth_rate(self) -> None:
        state, bus, cfg = _make_world()
        prof = state.profiles[PolisId("agri")]
        # 充足住房：population=1500, housing_land=50 -> cap=2500 (occ=0.6 <= 0.8)
        reallocate_land(state, "agri", farmland=100.0, housing_land=50.0)
        prof.params.base_talent_birth_rate = 0.02
        pop_before = prof.population.population
        talent_before = prof.population.talent

        # 连续推进 10 周，验证小数累计最终转化为整名人才
        total_births = 0
        for _ in range(10):
            g = advance_natural_population_and_talent(state, "agri", config=cfg, bus=bus)
            total_births += g.natural_births
            self.assertEqual(g.housing_factor, 1.0)

        self.assertEqual(prof.population.population, pop_before + total_births)
        self.assertGreaterEqual(prof.population.talent, talent_before + 1)

        # 住房已满：housing_land=10 -> cap=500 < current population，增长必须被封顶为 0
        reallocate_land(state, "agri", housing_land=10.0)
        capped = advance_natural_population_and_talent(state, "agri", config=cfg)
        self.assertEqual(capped.natural_births, 0)
        self.assertEqual(capped.housing_factor, 0.0)

    def test_talent_buyout_and_lease_exclusivity(self) -> None:
        state, bus, _ = _make_world()
        agri_pop = state.profiles[PolisId("agri")].population
        tech_pop = state.profiles[PolisId("tech")].population
        agri_talent_0 = agri_pop.talent
        tech_talent_0 = tech_pop.talent
        agri_cash_0 = int(state.cash_of("agri"))
        tech_cash_0 = int(state.cash_of("tech"))
        total_pop_before = agri_pop.population + tech_pop.population
        total_talent_before = agri_talent_0 + tech_talent_0

        # 1) 永久买断 5 名人才
        bo = buyout_talent(state, bus, "agri", "tech", count=5, price=500, tx_id="bo:1")
        self.assertEqual(bo.seller_remaining_talent, agri_talent_0 - 5)
        self.assertEqual(bo.buyer_new_talent, tech_talent_0 + 5)
        self.assertEqual(agri_pop.population + tech_pop.population, total_pop_before)
        self.assertEqual(agri_pop.talent + tech_pop.talent, total_talent_before)
        self.assertEqual(int(state.cash_of("agri")), agri_cash_0 + 500)
        self.assertEqual(int(state.cash_of("tech")), tech_cash_0 - 500)

        # 2) 租借外派 10 名人才：出租方 effective_talent -10，承租方 +10，全图排他性守恒
        lease = lease_out_talent(state, bus, "agri", "tech", count=10, upfront_fee=200, fee_per_week=50, duration_weeks=4)
        self.assertEqual(lease.lessor_effective_talent, agri_talent_0 - 15)
        self.assertEqual(lease.lessee_effective_talent, tech_talent_0 + 15)
        excl_ok, excl_msg = verify_talent_exclusivity(state)
        self.assertTrue(excl_ok, excl_msg)

        # 承租方占用 (tech_talent_0 + 10) 个岗位后，不能直接归还 10 名（否则剩余不足）
        busy_slots = tech_talent_0 + 10
        ok_slot, _ = state.profiles[PolisId("tech")].talent_slots.assign("research", busy_slots, tech_pop.effective_talent)
        self.assertTrue(ok_slot)
        with self.assertRaises(ValueError):
            return_leased_talent(state, bus, lease.contract_id, count=10)

        # 释放岗位后正常归还
        state.profiles[PolisId("tech")].talent_slots.assign("research", tech_talent_0, tech_pop.effective_talent)
        ret = return_leased_talent(state, bus, lease.contract_id)
        self.assertEqual(ret.status, "completed")
        self.assertEqual(ret.lessor_effective_talent, agri_talent_0 - 5)
        self.assertEqual(ret.lessee_effective_talent, tech_talent_0 + 5)

        excl_ok2, excl_msg2 = verify_talent_exclusivity(state)
        self.assertTrue(excl_ok2, excl_msg2)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_supply_contract_food_leverage_and_capital_delta_k(self) -> None:
        state, bus, cfg = _make_world()
        # 制造目标城邦粮食缺口以便测试出口筹码
        state.profiles[PolisId("tech")].land.farmland = 0.0
        state.profiles[PolisId("tech")].params.grain_consumption_per_100_pop = 5.0

        lev = evaluate_food_export_leverage(state, "agri", "tech", config=cfg)
        self.assertGreater(lev.target_weekly_deficit, 0.0)
        self.assertGreater(lev.leverage_score, 0.5)
        self.assertGreater(lev.recommended_min_weekly_qty, 0)

        cid = create_supply_contract(
            state,
            bus,
            SupplyContractOffer(
                supplier_id=PolisId("agri"),
                buyer_id=PolisId("tech"),
                min_weekly_qty=20,
                unit_price=to_gold(10),
                duration_weeks=2,
                exclusive=True,
            ),
        )
        # 低于最低采购量必须报错
        with self.assertRaises(ValueError):
            execute_supply_delivery(state, bus, cid, qty=10)

        deliv = execute_supply_delivery(state, bus, cid, qty=25)
        self.assertEqual(deliv.delivered_qty, 25)
        self.assertEqual(int(deliv.total_payment), 250)
        self.assertEqual(state.profiles[PolisId("agri")].facts.last_week_exports, 250.0)
        self.assertEqual(state.profiles[PolisId("tech")].facts.last_week_imports, 250.0)

        # 资本折旧 δK 与设施修复投资
        state.profiles[PolisId("agri")].params.facility_integrity = 0.80
        cap = apply_capital_maintenance_and_depreciation(
            state,
            bus,
            "agri",
            investment_gold=100,
            repair_ratio=0.5,
            tx_id="cap:1",
        )
        self.assertGreater(cap.depreciation_delta_k, 0.0)
        self.assertGreater(cap.new_facility_integrity, 0.80)
        self.assertEqual(state.profiles[PolisId("agri")].facts.last_week_investment, 100.0)

        # 一键完整周结算
        full = run_weekly_agriculture_cycle(state, bus, "agri", config=cfg, week_index=2, investment_gold=20)
        self.assertGreater(full.harvest.produced_grain, 0)
        self.assertGreaterEqual(full.population.new_population, 1500)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_tiered_crop_and_storage_caps_on_asymmetric_world(self) -> None:
        cfg = preset_balanced()
        state = build_world_from_config(cfg)
        bus = SettlementBus(state)

        # 给农业城邦注入研究经费以测试解锁至 Tier 10
        bus.apply_effects([SystemCashEffect(polis_id=PolisId("agriculture"), delta=2000, reason="测试注资")])

        agri_p = state.profiles[PolisId("agriculture")].params
        base_tfp = agri_p.farm_tfp
        base_cap = agri_p.warehouse_capacity
        base_spoil = agri_p.spoilage_rate
        base_excess = agri_p.excess_spoilage_rate

        # 农业城邦（max_agri_tier=10）可平滑升至 Tier 8 再升至 Tier 10
        crop8 = unlock_crop_tier(state, bus, "agriculture", target_tier=8)
        self.assertEqual(crop8.new_tier, 8)
        self.assertGreater(crop8.new_farm_tfp, base_tfp * 1.8)

        crop10 = unlock_crop_tier(state, bus, "agriculture", target_tier=10)
        self.assertEqual(crop10.new_tier, 10)
        self.assertEqual(get_crop_tier(state, "agriculture"), 10)
        self.assertGreater(crop10.new_farm_tfp, crop8.new_farm_tfp)

        # 农储技术同步可达 Tier 10：容量大幅扩张，损耗率大幅下降
        stor10 = unlock_agri_storage_tier(state, bus, "agriculture", target_tier=10)
        self.assertEqual(stor10.new_tier, 10)
        self.assertEqual(get_agri_storage_tier(state, "agriculture"), 10)
        self.assertGreater(stor10.new_warehouse_capacity, base_cap * 3.0)
        self.assertLess(stor10.new_spoilage_rate, base_spoil * 0.30)
        self.assertLess(stor10.new_excess_spoilage_rate, base_excess * 0.30)

        # 金融城邦与军事城邦（max_agri_tier=3）可通用耕作与解锁至 Tier 3，但无法突破 Tier 4
        fin_crop3 = unlock_crop_tier(state, bus, "finance", target_tier=3)
        self.assertEqual(fin_crop3.new_tier, 3)
        with self.assertRaises(ValueError):
            unlock_crop_tier(state, bus, "finance", target_tier=4)

        mil_stor3 = unlock_agri_storage_tier(state, bus, "military", target_tier=3)
        self.assertEqual(mil_stor3.new_tier, 3)
        with self.assertRaises(ValueError):
            unlock_agri_storage_tier(state, bus, "military", target_tier=4)

        # 非农业城邦依然可以正常执行基础周农业生产
        fin_harvest = run_weekly_harvest_and_storage(state, bus, "finance", config=cfg, week_index=1)
        self.assertGreater(fin_harvest.produced_grain, 0)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
