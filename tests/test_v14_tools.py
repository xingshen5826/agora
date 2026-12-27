"""Agora v1.4 四大一级可组合政治经济工具专项单元测试。"""

from __future__ import annotations

from pathlib import Path

from agora_engine.core.bus import SettlementBus
from agora_engine.core.config import WorldConfig, build_world_from_config
from agora_engine.core.diplomacy import MultilateralDiplomacyLedger
from agora_engine.core.schema import PolisId, SovereigntyStatus
from agora_engine.domains.v14_tools import (
    BilateralWarHedgeDesk,
    ExileRestorationOffice,
    ReconstructionTechDesk,
)


def _make_world():
    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    polis_ids = sorted(str(p) for p in ws.profiles.keys())
    dip = MultilateralDiplomacyLedger(polis_ids)
    return ws, bus, dip


def test_multilateral_diplomacy_4d_and_dependency():
    ws, _, dip = _make_world()
    # 一次商业扣货只扣 commercial_reliability，不污染 tech_confidentiality / financial_credit
    dip.record_event(
        week=5,
        observer_id="agr_north",
        target_id="trade_east",
        domain="commercial_reliability",
        delta=-0.20,
        reason="中途扣货",
        ws=ws,
    )
    rel = dip.get_relation("agr_north", "trade_east")
    assert rel.commercial_reliability < 0.40
    assert rel.financial_credit == 0.55
    assert rel.tech_confidentiality == 0.50
    # 反向关系保持不对称
    assert dip.get_relation("trade_east", "agr_north").commercial_reliability == 0.55

    # 不对称贸易依赖度
    dip.record_trade_flow(week=6, exporter="agr_north", importer="mil_iron", asset_id="grain", value_gold=800.0)
    dip.record_trade_flow(week=6, exporter="agr_north", importer="trade_east", asset_id="grain", value_gold=200.0)
    dep_mil = dip.compute_asymmetric_dependency(observer_id="mil_iron", partner_id="agr_north", week=6, ws=ws)
    dep_agr = dip.compute_asymmetric_dependency(observer_id="agr_north", partner_id="mil_iron", week=6, ws=ws)
    assert dep_mil["import_share"] == 1.0
    assert dep_agr["export_share"] == 0.8
    assert dep_mil["substitution_weeks"] > 0


def test_bilateral_war_hedge_and_joint_settlement():
    ws, bus, dip = _make_world()
    desk = BilateralWarHedgeDesk(ws, bus, diplomacy=dip)

    rec = desk.issue_bilateral_war_hedge(
        insurer_id="fin_crown",
        attacker_id="mil_iron",
        defender_id="agr_north",
        bond_beneficiary_id="trade_east",
        bond_principal=800,
        week=10,
        attacker_power=600.0,
        defender_power=500.0,
    )
    assert rec is not None
    assert rec.is_bilateral is True
    assert rec.prop_premium > 0 and rec.bond_premium > 0

    # 惨胜场景：防守方战损 1000，进攻方仅兑付债券 250 -> 两份保单由同一战事联动理赔
    reports = desk.settle_for_war_outcome(
        attacker_id="mil_iron",
        defender_id="agr_north",
        actual_defender_loss=1000.0,
        actual_bond_payout=250.0,
        week=12,
    )
    assert len(reports) == 1
    rep = reports[0]
    assert rep["prop_paid"] > 0
    assert rep["bond_paid"] > 0
    assert rep["unpaid_shortfall"] == 0
    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_reconstruction_tech_swap_and_excluded_buyer():
    ws, bus, dip = _make_world()
    desk = ReconstructionTechDesk(ws, bus, diplomacy=dip)

    # 给 tech_academy 预置一项已掌握技术
    ws.profiles[PolisId("tech_academy")].params.owned_techs.add("irrigation_v1")
    rec = desk.issue_reconstruction_tech_swap(
        lender_id="fin_crown",
        borrower_id="tech_academy",
        tech_id="irrigation_v1",
        principal=1000,
        normal_rate=0.08,
        tech_market_value=800.0,
        week=15,
        max_grants=2,
        excluded_buyers=["mil_iron"],
    )
    assert rec is not None
    assert rec.concessional_rate < 0.08

    # 企图卖给被排除对象 mil_iron -> 必须被拦截，且扣减 tech_confidentiality
    blocked = desk.sell_sublicense(right_id=rec.right_id, buyer_id="mil_iron", price_gold=400, week=16)
    assert blocked is None
    assert dip.get_relation("tech_academy", "fin_crown").tech_confidentiality < 0.50

    # 合规卖给 agr_north -> 成功并解锁技术
    sold = desk.sell_sublicense(right_id=rec.right_id, buyer_id="agr_north", price_gold=400, week=16)
    assert sold is not None
    assert "irrigation_v1" in ws.profiles[PolisId("agr_north")].params.owned_techs
    assert sold["remaining_grants"] == 1

    # 分期还款正常执行
    paid, defaults = desk.collect_weekly_repayments(week=17)
    assert paid > 0 and defaults == 0
    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_exile_restoration_with_overseas_deposit_and_debt_preservation():
    ws, bus, dip = _make_world()
    office = ExileRestorationOffice(ws, bus, diplomacy=dip)

    # 模拟 agr_south 战败流亡，且手里现金不足但有海外银行存款
    prof = ws.profiles[PolisId("agr_south")]
    prof.sovereignty = SovereigntyStatus.EXILE
    prof.land.farmland = 0.0
    prof.land.total_land = 0.0
    deposits = {"fin_mercantile": {"agr_south": 2000}}

    rest = office.purchase_land_for_restoration(
        exile_id="agr_south",
        seller_id="agr_north",
        land_units=60.0,
        avg_grain_price=16.0,
        week=20,
        deposit_ledger=deposits,
        preserved_debt=950.0,
    )
    assert rest is not None
    assert prof.sovereignty == SovereigntyStatus.INDEPENDENT
    assert prof.land.farmland >= 60.0
    assert rest.preserved_debt == 950.0  # 完整保留原债务，杜绝亡国洗债
    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_futures_convenience_yield_and_cpi_inflation():
    from agora_engine.core.pricing import compute_cpi_index, compute_futures_fair_price

    spot = 20.0
    # 灾年（大旱）现货紧缺，便利收益 y 飙升 -> 期货贴水 Backwardation (F < S)
    f_drought = compute_futures_fair_price(
        spot_price=spot, weekly_deposit_rate=0.001, spoilage_rate=0.015, weather_code="drought", asset_id="grain"
    )
    # 丰年现货充裕，便利收益 y 趋近 0 -> 期货升水 Contango (F > S)
    f_bountiful = compute_futures_fair_price(
        spot_price=spot, weekly_deposit_rate=0.001, spoilage_rate=0.015, weather_code="bountiful", asset_id="grain"
    )
    assert f_drought < spot, f"灾年高便利收益应形成期货贴水(Backwardation), 实际 F={f_drought} vs S={spot}"
    assert f_bountiful > spot, f"丰年低便利收益应形成期货升水(Contango), 实际 F={f_bountiful} vs S={spot}"
    assert f_drought < f_bountiful

    # CPI 价格指数测试：价格整体上涨 10% -> CPI = 110.0, inflation = +10.0%
    base = {"grain": 15.0, "grain_t4": 25.0, "infra_t4": 30.0, "fuel": 24.0, "culture_t4": 32.0, "arms_t4": 45.0}
    cur = {k: v * 1.10 for k, v in base.items()}
    cpi, infl = compute_cpi_index(current_prices=cur, base_prices=base)
    assert abs(cpi - 110.0) < 1e-6
    assert abs(infl - 0.10) < 1e-6

