"""Tech & IP Polis 模块单元测试（tests/test_tech.py）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agora_engine.clock import SECONDS_PER_WEEK
from agora_engine.core import (
    DomainParams,
    PolisId,
    SettlementBus,
    WorldState,
    compute_polis_metrics,
    preset_balanced,
    to_gold,
)
from agora_engine.core.config import build_world_from_config
from agora_engine.domains.tech import (
    JointParticipant,
    RDStatus,
    TechCategory,
    TechEngine,
    advance_natural_population_and_talent,
    buyout_talent,
    lease_out_talent,
    return_leased_talent,
    verify_talent_exclusivity,
)


def _setup_world() -> tuple[WorldState, SettlementBus, TechEngine]:
    ws = WorldState()
    bus = SettlementBus(ws)
    ws.register_polis(
        "TECH",
        "科技城邦 T",
        role="tech",
        initial_cash=5000,
        population=800,
        talent=40,
        params=DomainParams(research_efficiency=2.0, base_talent_birth_rate=0.02),
    )
    ws.register_polis(
        "AGR",
        "农业城邦 A",
        role="agriculture",
        initial_cash=5000,
        population=1500,
        talent=20,
        params=DomainParams(farm_tfp=1.0, research_efficiency=1.0),
    )
    ws.register_polis(
        "FIN",
        "金融城邦 B",
        role="finance",
        initial_cash=8000,
        population=900,
        talent=30,
        params=DomainParams(research_efficiency=1.0),
    )
    ws.register_polis(
        "MIL",
        "军事城邦 M",
        role="military",
        initial_cash=6000,
        population=1200,
        talent=20,
        params=DomainParams(combat_power_per_troop=1.0, troops=100, research_efficiency=1.0),
    )
    ws.register_polis(
        "RIV",
        "竞争城邦 C",
        role="trade",
        initial_cash=6000,
        population=1000,
        talent=20,
        params=DomainParams(farm_tfp=1.0, research_efficiency=1.0),
    )
    engine = TechEngine(ws, bus)
    return ws, bus, engine


def test_talent_natural_buyout_lease_and_slots() -> None:
    ws, bus, engine = _setup_world()

    # 1) 复用 agriculture.py 统一入口：自然人口与人才增长（无教育/留学）
    ws.profiles[PolisId("AGR")].land.housing_land = 50.0  # 房容 2500 > 1500
    g = advance_natural_population_and_talent(ws, "AGR", bus=bus)
    assert g.natural_births > 0 and g.new_population > 1500

    # 2) 复用 agriculture.py 统一入口：永久买断人才（资金走 SettlementBus）
    agr_talent_before = ws.profiles[PolisId("AGR")].population.talent
    buyout_talent(ws, bus, seller_id="TECH", buyer_id="AGR", count=5, price=500)
    assert ws.profiles[PolisId("TECH")].population.talent == 35
    assert ws.profiles[PolisId("AGR")].population.talent == agr_talent_before + 5
    assert ws.cash_of("TECH") == 5500 and ws.cash_of("AGR") == 4500

    # 3) 复用 agriculture.py 统一入口：临时租借人才 + tech 岗位联动
    lease = lease_out_talent(ws, bus, lessor_id="TECH", lessee_id="MIL", count=10, upfront_fee=300, duration_weeks=4)
    assert ws.profiles[PolisId("TECH")].population.effective_talent == 25
    assert ws.profiles[PolisId("MIL")].population.effective_talent == 30
    assert compute_polis_metrics(ws, "MIL").effective_talent == 30
    ok_excl, msg_excl = verify_talent_exclusivity(ws)
    assert ok_excl, msg_excl

    # 承租方用租入人才占用研发/业务岗位后，未释放前禁止归还租借人才
    ok, _ = engine.occupy_talent_slots("MIL", "ops", 25)
    assert ok
    try:
        return_leased_talent(ws, bus, lease.contract_id)
        raise AssertionError("承租方未释放岗位前不应允许归还人才")
    except ValueError:
        pass

    engine.release_talent_slots("MIL", "ops")
    return_leased_talent(ws, bus, lease.contract_id)
    assert ws.profiles[PolisId("TECH")].population.effective_talent == 35
    assert ws.profiles[PolisId("MIL")].population.effective_talent == 20

    ok_cons, msg = ws.verify_all_conservation()
    assert ok_cons, msg


def test_rd_modes_and_exclusivity_buyout() -> None:
    ws, bus, engine = _setup_world()

    # 1) 自研：占用人才岗位，到期自动释放并写入农业 TFP 加成
    p_self = engine.start_self_rd("TECH", "irrigation_v1", auto_schedule=True)
    assert ws.profiles[PolisId("TECH")].talent_slots.used_slots == 10
    assert ws.cash_of("TECH") == 4400  # 5000 - 600
    # research_efficiency=2.0 -> 3 周 / 2 = 1.5 周 = 900s
    assert float(p_self.completes_at) == 900.0

    ws.clock.advance_to(900.0)
    assert p_self.status == RDStatus.COMPLETED
    assert ws.profiles[PolisId("TECH")].talent_slots.used_slots == 0
    assert ws.profiles[PolisId("TECH")].params.farm_tfp == 1.25
    assert "irrigation_v1" in ws.profiles[PolisId("TECH")].params.owned_techs
    assert ws.asset_of("TECH", "tech:irrigation_v1") == 1.0

    # 2) 联合研发：TECH + MIL 分摊资金与人才，共享成果与分成
    p_joint = engine.start_joint_rd(
        tech_id="composite_armor_v1",
        owner_polis_id="TECH",
        participants=[
            JointParticipant(PolisId("TECH"), talent_slots=8, funding=to_gold(400)),
            JointParticipant(
                PolisId("MIL"),
                talent_slots=4,
                funding=to_gold(400),
                grant_improvement_right=True,
                revenue_share_ratio=0.25,
            ),
        ],
    )
    assert ws.profiles[PolisId("TECH")].talent_slots.used_slots == 8
    assert ws.profiles[PolisId("MIL")].talent_slots.used_slots == 4

    ws.clock.advance_to(float(p_joint.completes_at))
    engine.complete_rd_project(p_joint.project_id)
    assert ws.profiles[PolisId("MIL")].params.combat_power_per_troop == 1.2
    assert ws.asset_of("MIL", "tech:composite_armor_v1") == 1.0
    assert ws.profiles[PolisId("TECH")].talent_slots.used_slots == 0

    # 验证联合研发收益分成生效：TECH 向 AGR 售许可 1000 -> MIL 自动分得 250，TECH 得 750
    tech_before = int(ws.cash_of("TECH"))
    mil_before = int(ws.cash_of("MIL"))
    engine.grant_usage_license("composite_armor_v1", "AGR", price=1000)
    assert int(ws.cash_of("MIL")) == mil_before + 250
    assert int(ws.cash_of("TECH")) == tech_before + 750

    # 3) 研发排他买断（第 4.7 节）：MIL 付费让 TECH 在 10 周内不得为 RIV 研发
    excl = engine.sign_exclusivity_buyout(
        buyer_id="MIL",
        tech_polis_id="TECH",
        excluded_rivals=["RIV"],
        duration_seconds=10 * SECONDS_PER_WEEK,
        fee=400,
        breach_penalty=900,
    )
    try:
        engine.start_commissioned_rd("RIV", "TECH", "cold_storage_v1", commission_fee=800)
        raise AssertionError("排他窗口期内应拦截竞争对手受托研发")
    except PermissionError:
        pass

    # 若选择违约接单：自动赔付违约金、下调双边 tech_secrecy 并广播事件
    mil_cash_pre_breach = int(ws.cash_of("MIL"))
    p_comm = engine.start_commissioned_rd(
        "RIV",
        "TECH",
        "cold_storage_v1",
        commission_fee=800,
        client_owns_ip=True,
        allow_breach=True,
    )
    assert excl.breached
    assert int(ws.cash_of("MIL")) == mil_cash_pre_breach + 900
    assert ws.get_relation("MIL", "TECH").tech_secrecy < 0.5
    assert any(ev.event_type == "RDExclusivityBreached" for ev in bus.event_log)
    # 委托方 RIV 人才不被占用，仅占用受托方 TECH 人才
    assert ws.profiles[PolisId("RIV")].talent_slots.used_slots == 0
    assert ws.profiles[PolisId("TECH")].talent_slots.used_slots == 8

    ws.clock.advance_to(float(p_comm.completes_at))
    ip_cold = engine.complete_rd_project(p_comm.project_id)
    assert ip_cold.owner_id == PolisId("RIV")
    assert ws.profiles[PolisId("RIV")].params.warehouse_capacity == 1250.0
    assert abs(ws.profiles[PolisId("RIV")].params.spoilage_rate - 0.015) < 1e-6

    ok_cons, msg = ws.verify_all_conservation()
    assert ok_cons, msg


def test_section_4_5_sublicense_rights_and_valuation_decay() -> None:
    ws, _, engine = _setup_world()

    # 场景 4.5：科技国 TECH 拥有 irrigation_v1，授予金融国 FIN 30 周最多 3 次再许可权（不可转卖、不可自行改进）
    engine.register_existing_ip("irrigation_v1", "TECH")
    val_monopoly = engine.evaluate_tech_value("irrigation_v1")
    assert val_monopoly.active_holder_count == 1 and val_monopoly.diffusion_factor == 1.0

    sub = engine.grant_sublicense_right(
        tech_id="irrigation_v1",
        holder_id="FIN",
        max_grants=2,
        duration_seconds=30 * SECONDS_PER_WEEK,
        excluded_recipients=["MIL"],  # 合同排除 MIL，但未排除 RIV
        can_transfer_sublicense=False,
        can_improve=False,
        issued_licenses_survive_expiry=False,
    )

    # 释放 TECH 任意业务岗位不会抹除既有 IP 与再许可合同
    engine.occupy_talent_slots("TECH", "lab_ops", 15)
    engine.release_talent_slots("TECH", "lab_ops")
    assert "irrigation_v1" in engine.ip_records
    assert sub.right_id in engine.ip_records["irrigation_v1"].sublicense_rights

    # FIN 不能转卖再许可权
    try:
        engine.transfer_sublicense_right("irrigation_v1", sub.right_id, "AGR", price=500)
        raise AssertionError("can_transfer_sublicense=False 必须禁止转卖")
    except PermissionError:
        pass

    # FIN 不能向被排除的 MIL 出售许可
    try:
        engine.exercise_sublicense("irrigation_v1", sub.right_id, "MIL", price=900)
        raise AssertionError("excluded_recipients 中的城邦不可受让")
    except PermissionError:
        pass

    # FIN 不能自行研发下一代技术 irrigation_v2（无 improvement_right）
    try:
        engine.start_self_rd("FIN", "irrigation_v2")
        raise AssertionError("仅有再许可权不得研发下一代改进技术")
    except PermissionError:
        pass

    # FIN 可向未被排除的 RIV 与 AGR 销售使用许可（最多 2 次）
    engine.exercise_sublicense("irrigation_v1", sub.right_id, "RIV", price=900)
    engine.exercise_sublicense("irrigation_v1", sub.right_id, "AGR", price=800)
    assert sub.remaining_grants == 0
    assert ws.asset_of("RIV", "tech:irrigation_v1") == 1.0
    assert ws.profiles[PolisId("RIV")].params.farm_tfp == 1.25
    assert ws.profiles[PolisId("AGR")].params.farm_tfp == 1.25

    # 名额用尽后第 3 次销售应被拦截
    try:
        engine.exercise_sublicense("irrigation_v1", sub.right_id, "MIL", price=700)
        raise AssertionError("名额用尽后应拦截")
    except ValueError:
        pass

    # 扩散衰减：3 国持有（TECH + RIV + AGR）后估值显著低于垄断期
    val_diffused = engine.evaluate_tech_value("irrigation_v1")
    assert val_diffused.active_holder_count == 3
    assert val_diffused.fair_value < val_monopoly.fair_value

    # 原始所有权人 TECH 保留改进权，可研发下一代 irrigation_v2
    p_v2 = engine.start_self_rd("TECH", "irrigation_v2")
    ws.clock.advance_to(float(p_v2.completes_at))
    engine.complete_rd_project(p_v2.project_id)
    assert "irrigation_v2" in ws.profiles[PolisId("TECH")].params.owned_techs

    # 下一代技术出现后，旧代 irrigation_v1 估值发生替代衰减
    val_obsolete = engine.evaluate_tech_value("irrigation_v1")
    assert val_obsolete.unlocked_successor_count == 1
    assert val_obsolete.fair_value < val_diffused.fair_value

    # 再许可权到期后，随再许可权终止的许可自动失效并撤销加成、回收许可资产
    ws.clock.advance_to(float(sub.expires_at) + 1.0)
    expired = engine.expire_licenses()
    assert len(expired) == 2
    assert ws.profiles[PolisId("RIV")].params.farm_tfp == 1.0
    assert ws.asset_of("RIV", "tech:irrigation_v1") == 0.0
    # 原始所有权人 TECH 仍保留使用权与加成
    assert "irrigation_v1" in ws.profiles[PolisId("TECH")].params.owned_techs

    ok_cons, msg = ws.verify_all_conservation()
    assert ok_cons, msg


def test_asymmetric_tech_tier_cap_and_frontier_access() -> None:
    ws = build_world_from_config(preset_balanced())
    bus = SettlementBus(ws)
    engine = TechEngine(ws, bus)

    # 给农业/军事/科技补充充足测试现金以专注于验证科技树上限与跨国获取机制
    from agora_engine.core import SystemCashEffect

    bus.apply_effects(
        [
            SystemCashEffect(tx_id="test-fund-agr", polis_id=PolisId("agriculture"), delta=10000, reason="测试注资"),
            SystemCashEffect(tx_id="test-fund-mil", polis_id=PolisId("military"), delta=10000, reason="测试注资"),
            SystemCashEffect(tx_id="test-fund-tech", polis_id=PolisId("tech"), delta=10000, reason="测试注资"),
        ]
    )

    assert ws.profiles[PolisId("tech")].params.max_tech_tier == 10
    assert ws.profiles[PolisId("agriculture")].params.max_tech_tier == 4
    assert ws.profiles[PolisId("military")].params.max_tech_tier == 4

    # 1) 基础科技（Tier 1..4）对所有城邦通用开放：agriculture 可自研 Tier 4
    p_t4 = engine.start_self_rd("agriculture", "industrial_automation_v4")
    ws.clock.advance_to(float(p_t4.completes_at))
    engine.complete_rd_project(p_t4.project_id)
    assert "industrial_automation_v4" in ws.profiles[PolisId("agriculture")].params.owned_techs

    # 2) agriculture 与 military 无法自研 Tier 8..10，也无法彼此联合或互相委托研发 Tier 8+
    for pid in ("agriculture", "military"):
        try:
            engine.start_self_rd(pid, "precision_hydroponics_v8")
            raise AssertionError(f"{pid} 不应突破 max_tech_tier=4 自研 Tier 8")
        except PermissionError:
            pass

    try:
        engine.start_joint_rd(
            tech_id="precision_hydroponics_v8",
            owner_polis_id="agriculture",
            participants=[
                JointParticipant(PolisId("agriculture"), talent_slots=8, funding=to_gold(700)),
                JointParticipant(PolisId("military"), talent_slots=8, funding=to_gold(700)),
            ],
        )
        raise AssertionError("两个 Tier 4 城邦联合研发不应突破 Tier 4 上限")
    except PermissionError:
        pass

    try:
        engine.start_commissioned_rd("agriculture", "military", "precision_hydroponics_v8", commission_fee=2000)
        raise AssertionError("委托同为 Tier 4 的城邦不应研发 Tier 8")
    except PermissionError:
        pass

    # 3) tech（max_tech_tier=10）可自研 Tier 10 前沿科技，并向 agriculture 发放使用许可
    p_t10 = engine.start_self_rd("tech", "frontier_synthesis_v10")
    ws.clock.advance_to(float(p_t10.completes_at))
    engine.complete_rd_project(p_t10.project_id)
    assert "frontier_synthesis_v10" in ws.profiles[PolisId("tech")].params.owned_techs

    # 途径 A：非科技城邦通过购买许可获得 Tier 10 能力
    agr_tfp_before = ws.profiles[PolisId("agriculture")].params.farm_tfp
    engine.grant_usage_license("frontier_synthesis_v10", "agriculture", price=2500)
    assert "frontier_synthesis_v10" in ws.profiles[PolisId("agriculture")].params.owned_techs
    assert ws.profiles[PolisId("agriculture")].params.farm_tfp > agr_tfp_before

    # 途径 B：非科技城邦委托 tech（Tier 10）受托研发 Tier 9 军事前沿科技
    p_comm_t9 = engine.start_commissioned_rd(
        client_id="military",
        researcher_id="tech",
        tech_id="alloy_ballistics_v9",
        commission_fee=2500,
        client_owns_ip=True,
    )
    ws.clock.advance_to(float(p_comm_t9.completes_at))
    ip_t9 = engine.complete_rd_project(p_comm_t9.project_id)
    assert ip_t9.owner_id == PolisId("military")
    assert "alloy_ballistics_v9" in ws.profiles[PolisId("military")].params.owned_techs

    # 途径 C1：非科技城邦通过向 tech 租借高阶人才，临时抬升有效科研上限以攻克 Tier 8
    lease = lease_out_talent(ws, bus, lessor_id="tech", lessee_id="agriculture", count=4, upfront_fee=600, duration_weeks=10)
    assert engine.effective_research_tier("agriculture") == 8  # 4 + 4 = 8 <= 10
    p_t8 = engine.start_self_rd("agriculture", "precision_hydroponics_v8")
    ws.clock.advance_to(float(p_t8.completes_at))
    engine.complete_rd_project(p_t8.project_id)
    assert "precision_hydroponics_v8" in ws.profiles[PolisId("agriculture")].params.owned_techs
    return_leased_talent(ws, bus, lease.contract_id)
    assert engine.effective_research_tier("agriculture") == 4  # 归还后恢复基础上限 4

    # 途径 C2：非科技城邦与 tech 联合研发也可突破自身上限（校验项目成功启动与完成）
    from agora_engine.domains.tech import TechBonus, TechSpec

    engine.register_tech_spec(
        TechSpec(
            tech_id="frontier_bio_v8",
            display_name="前沿生物育种",
            category=TechCategory.AGRICULTURE,
            tech_tier=8,
            base_research_cost=to_gold(1200),
            base_duration_seconds=4.0 * SECONDS_PER_WEEK,
            required_talent=14,
            base_market_value=to_gold(2800),
            bonus=TechBonus(farm_tfp_mult=1.20),
        )
    )
    p_joint_t8 = engine.start_joint_rd(
        tech_id="frontier_bio_v8",
        owner_polis_id="agriculture",
        participants=[
            JointParticipant(PolisId("agriculture"), talent_slots=6, funding=to_gold(800)),
            JointParticipant(PolisId("tech"), talent_slots=8, funding=to_gold(400)),
        ],
    )
    ws.clock.advance_to(float(p_joint_t8.completes_at))
    engine.complete_rd_project(p_joint_t8.project_id)
    assert "frontier_bio_v8" in ws.profiles[PolisId("agriculture")].params.owned_techs
    assert "frontier_bio_v8" in ws.profiles[PolisId("tech")].params.owned_techs

    ok_cons, msg = ws.verify_all_conservation()
    assert ok_cons, msg


if __name__ == "__main__":
    test_talent_natural_buyout_lease_and_slots()
    test_rd_modes_and_exclusivity_buyout()
    test_section_4_5_sublicense_rights_and_valuation_decay()
    test_asymmetric_tech_tier_cap_and_frontier_access()
    print("ALL TECH TESTS PASSED: 人才自然/买断/租借 + 四类研发模式 + 4.5细粒度IP + 扩散与代际衰减 + 非对称科技上限与前沿跨国获取 + 全局守恒 全部通过！")
