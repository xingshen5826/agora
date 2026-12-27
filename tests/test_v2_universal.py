"""Agora v2.0 通用化核心底座单元测试：
1. 底座 A：五大类配方化商品目录、Leontief 短板限产、城市专属特产权限、分类公式自动路由与物理守恒；
2. 底座 B：6 种货币多币种账本、三模式汇率制度（PEGGED 脱锚 / MACRO_FLOAT 宏观基本面 / AMM_POOL 恒定乘积）与全币种复式守恒。
"""

from __future__ import annotations

from pathlib import Path

from agora_engine.core.bus import ProduceOrConsumeEffect, SettlementBus
from agora_engine.core.catalog import (
    ProductArchetype,
    ProductCatalog,
    execute_recipe_production,
)
from agora_engine.core.config import WorldConfig, build_world_from_config
from agora_engine.core.fx import ExchangeRegime, MultiCurrencyFXDesk
from agora_engine.core.schema import AssetId, PolisId


def test_v2_catalog_recipes_and_archetype_routing():
    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)

    catalog = ProductCatalog.load_file(Path("presets/catalog_v2_default.json"))
    catalog.sync_to_world(ws)

    # 1) 验证所有 5 大原型均存在且自定义商品已自动注册进 WorldState
    archetypes = {p.archetype for p in catalog.products.values()}
    assert archetypes == {
        ProductArchetype.SURVIVAL,
        ProductArchetype.INDUSTRIAL,
        ProductArchetype.LUXURY,
        ProductArchetype.PRECIOUS_MINERAL,
        ProductArchetype.CITY_SPECIAL,
    }
    reg_ids = {a.asset_id for a in ws.assets.all_assets()}
    assert AssetId("steam_engine") in reg_ids
    assert AssetId("aether_lens") in reg_ids

    # 2) 验证 Leontief 最短板限产：steam_engine 需要 2 infra_t4 + 3 fuel
    # 给 tech_forge 投料 5 infra_t4 和 7 fuel -> 最多只能造 2 台（受 fuel 7//3=2 限制）
    bus.apply_effects(
        [
            ProduceOrConsumeEffect(tx_id="seed:inf", polis_id=PolisId("tech_forge"), asset_id=AssetId("infra_t4"), delta=10.0, reason="test seed"),
            ProduceOrConsumeEffect(tx_id="seed:fuel", polis_id=PolisId("tech_forge"), asset_id=AssetId("fuel"), delta=7.0, reason="test seed"),
        ]
    )
    res = execute_recipe_production(
        ws, bus, catalog, polis_id="tech_forge", asset_id="steam_engine", desired_batches=3, tx_prefix="t_steam"
    )
    assert res.batches_executed == 2
    assert res.output_produced == 2.0
    assert res.limiting_factor == "input:fuel"
    assert ws.available_asset_of(PolisId("tech_forge"), "steam_engine") == 2.0
    assert ws.available_asset_of(PolisId("tech_forge"), "fuel") == 1.0

    # 3) 验证城市专属特产权限拦截：aether_lens 仅限 tech_academy 生产
    bus.apply_effects(
        [
            ProduceOrConsumeEffect(tx_id="seed:b1", polis_id=PolisId("tech_forge"), asset_id=AssetId("bullion"), delta=3.0, reason="test seed"),
            ProduceOrConsumeEffect(tx_id="seed:b2", polis_id=PolisId("tech_academy"), asset_id=AssetId("bullion"), delta=3.0, reason="test seed"),
            ProduceOrConsumeEffect(tx_id="seed:i2", polis_id=PolisId("tech_academy"), asset_id=AssetId("infra_t4"), delta=3.0, reason="test seed"),
        ]
    )
    blocked = execute_recipe_production(
        ws, bus, catalog, polis_id="tech_forge", asset_id="aether_lens", desired_batches=1, tx_prefix="t_blk"
    )
    assert blocked.batches_executed == 0
    assert "exclusive_polis_restricted" in blocked.limiting_factor

    ok_spec = execute_recipe_production(
        ws, bus, catalog, polis_id="tech_academy", asset_id="aether_lens", desired_batches=2, tx_prefix="t_ok"
    )
    assert ok_spec.batches_executed == 2
    assert ws.available_asset_of(PolisId("tech_academy"), "aether_lens") == 2.0

    # 4) 验证按大类自动路由便利收益（灾年生存品 > 丰年生存品；黄金抵押储备品 y=0）
    assert catalog.compute_convenience_yield("grain", weather_code="drought") > catalog.compute_convenience_yield(
        "grain", weather_code="bountiful"
    )
    assert catalog.compute_convenience_yield("bullion", weather_code="drought") == 0.0
    assert catalog.compute_collateral_value("bullion", 10.0) > 0.0

    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_v2_fx_six_currencies_and_three_regimes():
    desk = MultiCurrencyFXDesk.load_file(Path("presets/currencies_v2_default.json"))
    assert len(desk.currencies) == 6  # >= 5 种货币要求

    # 给做市池和城邦注资
    for ccy in desk.currencies:
        desk.seed_balance(desk.dealer_id, ccy, 10000.0)
    desk.seed_balance("fin_crown", "CRN", 3000.0)
    desk.seed_balance("fin_mercantile", "MRC", 3000.0)
    desk.seed_balance("mil_iron", "IRN", 2000.0)
    desk.seed_balance("tech_academy", "ARC", 2000.0)
    desk.seed_balance("agr_north", "GRN", 2000.0)

    # 1) 验证 MACRO_FLOAT：IRN 高通胀(25%)且贸易逆差 -> 贬值；ARC 低通胀高利率+贸易顺差 -> 升值
    irn_before = desk.currencies["IRN"].rate_to_base
    arc_before = desk.currencies["ARC"].rate_to_base
    desk.update_weekly_rates(
        macro_inputs={
            "IRN": {"inflation_rate": 0.25, "interest_rate": 0.03, "trade_balance_ratio": -0.20},
            "ARC": {"inflation_rate": 0.00, "interest_rate": 0.09, "trade_balance_ratio": 0.25},
        }
    )
    assert desk.currencies["IRN"].rate_to_base < irn_before
    assert desk.currencies["ARC"].rate_to_base > arc_before

    # 2) 验证 AMM_POOL（MRC）：大额卖出 MRC 换 GLD -> 池中 MRC 增加、GLD 减少，MRC 汇率下跌且带滑点
    mrc_rate_0 = desk.cross_rate("MRC", "GLD")
    tr_amm = desk.convert(trader_id="fin_mercantile", sell_currency="MRC", buy_currency="GLD", sell_amount=2000.0, week=1)
    assert tr_amm is not None
    assert tr_amm.effective_rate < mrc_rate_0  # 恒定乘积滑点 + 点差
    assert desk.cross_rate("MRC", "GLD") < mrc_rate_0

    # 3) 验证 PEGGED（CRN）储备枯竭触发脱锚贬值：初始储备 2500、警戒线 500，大额抛售 2200 CRN 换 GLD
    tr_peg = desk.convert(trader_id="fin_crown", sell_currency="CRN", buy_currency="GLD", sell_amount=2200.0, week=2)
    assert tr_peg is not None
    desk.update_weekly_rates(macro_inputs={})
    assert desk.currencies["CRN"].depegged is True
    assert desk.currencies["CRN"].rate_to_base < 1.0

    # 4) 验证跨非基准货币交叉换汇（IRN -> ARC）与全图 6 种货币 100% 复式守恒
    tr_cross = desk.convert(trader_id="mil_iron", sell_currency="IRN", buy_currency="ARC", sell_amount=500.0, week=3)
    assert tr_cross is not None and tr_cross.buy_amount > 0
    ok_fx, msg_fx = desk.verify_fx_conservation()
    assert ok_fx, msg_fx

    # 5) 验证一键全局切换汇率制度
    desk.set_global_regime(ExchangeRegime.MACRO_FLOAT)
    assert all(s.regime == ExchangeRegime.MACRO_FLOAT for c, s in desk.currencies.items() if c != "GLD")


def test_v2_feature_layers_and_browser_json_export():
    import json
    from agora_engine.core.browser_json import export_browser_bundle, validate_browser_action
    from agora_engine.core.features import FeatureFlags

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    catalog = ProductCatalog.load_file(Path("presets/catalog_v2_default.json"))
    catalog.sync_to_world(ws)
    fx_desk = MultiCurrencyFXDesk.load_file(Path("presets/currencies_v2_default.json"))

    # 1) Layer 1 核心版：始终开启核心功能（含已下放的常设保险与跨区套利），关闭其余进阶与 DLC
    f_core = FeatureFlags.load_file(Path("presets/features_core.json"))
    assert f_core.is_enabled("unified_double_entry_ledger") is True
    assert f_core.is_enabled("standing_war_and_transit_insurance") is True
    assert f_core.is_enabled("cross_hub_arbitrage") is True
    assert f_core.is_enabled("public_war_bonds") is False
    assert f_core.is_enabled("multi_currency_fx_engine") is False
    assert validate_browser_action({"polis_id": "agr_north", "action": "market_orders"}, f_core)[0] is True
    assert validate_browser_action({"polis_id": "fin_crown", "action": "bilateral_war_hedge"}, f_core)[0] is False

    # 1B) Custom 自定义混搭模式：Layer 1 常开 + 只单独挑出 Layer 3 的多货币外汇与双向对冲
    f_custom = FeatureFlags.custom(["multi_currency_fx_engine", "bilateral_war_hedge_bundle"])
    assert f_custom.is_enabled("standing_war_and_transit_insurance") is True  # Layer 1 始终开
    assert f_custom.is_enabled("multi_currency_fx_engine") is True            # 自选开启
    assert f_custom.is_enabled("bilateral_war_hedge_bundle") is True          # 自选开启
    assert f_custom.is_enabled("ccp_futures_and_market_maker") is False       # 未勾选保持关闭

    # 核心版导出 JSON：自动隐藏 fx 与 luxury/city_special
    b_core = export_browser_bundle(ws=ws, features=f_core, catalog=catalog, fx_desk=fx_desk)
    assert b_core["fx"] is None
    assert all(p["archetype"] not in ("luxury", "city_special") for p in b_core["catalog"])

    # 2) Layer 1+2 进阶版：开启保险/战争债/城市特产，关闭期货与外汇 DLC
    f_adv = FeatureFlags.load_file(Path("presets/features_advanced.json"))
    assert f_adv.is_action_allowed("insurance_action") is True
    assert f_adv.is_action_allowed("war_bond") is True
    assert f_adv.is_action_allowed("futures_order") is False
    assert f_adv.is_action_allowed("fx_convert") is False

    # 3) Layer 1+2+3 DLC 完整版：全开并导出纯 JSON 文件给浏览器
    f_dlc = FeatureFlags.load_file(Path("presets/features_dlc_full.json"))
    assert f_dlc.is_action_allowed("bilateral_war_hedge") is True
    assert f_dlc.is_action_allowed("fx_convert") is True
    out_file = Path("sim_outputs/v2_browser_bundle_sample.json")
    b_dlc = export_browser_bundle(ws=ws, features=f_dlc, catalog=catalog, fx_desk=fx_desk, out_path=out_file)
    assert b_dlc["fx"] is not None and len(b_dlc["fx"]["rates"]) == 6
    assert any(p["asset_id"] == "aether_lens" for p in b_dlc["catalog"])
    # 确认可无损 round-trip 解析为纯 JSON
    reloaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert reloaded["protocol"] == "agora-browser-json"
    assert len(reloaded["world_state"]["polises"]) == 12


def test_v2_zero_dep_bidirectional_and_dual_time():
    from agora_engine.adapters.actuarial import price_compound_with_aggregate
    from agora_engine.core.browser_json import AgoraEmbeddedSession
    from agora_engine.core.features import FeatureFlags
    from agora_engine.core.time_adapter import DualTimeController, TimeMode

    # 1) 验证纯 Python 零外部依赖复合泊松精算（不依赖 aggregate 库）
    comp = price_compound_with_aggregate(
        expected_claims=2.0, losses=[0.0, 100.0, 500.0], probabilities=[0.7, 0.2, 0.1], use_external_aggregate=False
    )
    assert abs(comp["expected_total_loss"] - 140.0) < 1e-4
    assert comp["tvar_95"] >= comp["var_95"] > 0

    # 2) 验证回合制“全员点击下一周” + 双向实时 JSON 同步（Inbound + Outbound）
    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    catalog = ProductCatalog.load_file(Path("presets/catalog_v2_default.json"))
    fx_desk = MultiCurrencyFXDesk.load_file(Path("presets/currencies_v2_default.json"))
    for ccy in fx_desk.currencies:
        fx_desk.seed_balance(fx_desk.dealer_id, ccy, 5000.0)
    fx_desk.seed_balance("agr_north", "GRN", 1000.0)

    session = AgoraEmbeddedSession(
        ws=ws,
        bus=bus,
        features=FeatureFlags.full_dlc(),
        catalog=catalog,
        fx_desk=fx_desk,
        time_mode="turn_based",
        human_players=["agr_north", "tech_forge"],
    )

    # 外部游戏 -> Agora 实时注入城市产出（给 tech_forge 注入原料以制造蒸汽机）
    ing = session.ingest_external_state(
        {
            "polises": {
                "tech_forge": {
                    "inventory_deltas": {"infra_t4": 4.0, "fuel": 6.0},
                    "reason": "外部城建模块同步本周矿厂产出",
                }
            }
        }
    )
    assert ing["ok"] is True

    # 玩家提交 JSON 动作（回合制下先入队，不抢跑）
    q1 = session.submit_action(
        {"polis_id": "tech_forge", "action": "produce_recipe", "params": {"asset_id": "steam_engine", "batches": 2}}
    )
    q2 = session.submit_action(
        {"polis_id": "agr_north", "action": "fx_convert", "params": {"sell_currency": "GRN", "buy_currency": "GLD", "amount": 200.0}}
    )
    assert q1["ok"] and q1["status"] == "queued_for_next_turn"
    assert q2["ok"] and q2["status"] == "queued_for_next_turn"

    # 只有 agr_north 点击“下一周” -> 等待 tech_forge，不推进
    r1 = session.mark_player_ready("agr_north")
    assert r1["ready_status"]["all_ready"] is False
    assert r1["ready_status"]["waiting_for_players"] == ["tech_forge"]
    assert r1["step_report"] is None

    # tech_forge 也点击“下一周” -> 自动触发确定性整周结算并推进到第 1 周
    r2 = session.mark_player_ready("tech_forge")
    assert r2["ready_status"]["all_ready"] is True
    assert r2["step_report"]["advanced"] is True
    assert r2["step_report"]["current_week"] == 1
    assert r2["step_report"]["actions_settled"] == 2
    assert r2["step_report"]["conservation"][0] is True
    assert ws.available_asset_of(PolisId("tech_forge"), "steam_engine") == 2.0

    # 拉取增量事件流 + 导出纯 JSON 快照
    events = session.pop_events()
    assert any(e["type"] == "turn_advanced" for e in events)
    snap = session.export_snapshot()
    assert snap["time_status"]["current_week"] == 1
    assert snap["time_status"]["time_mode"] == "turn_based"

    # 3) 验证双时间模式时长量化与连续模式 pro_rata 积分
    assert session.time_ctrl.quantize_duration_seconds(0.4) == 600.0  # 回合制向上取整为 1 整周
    cont_ctrl = DualTimeController(ws.clock, mode=TimeMode.CONTINUOUS)
    assert cont_ctrl.quantize_duration_seconds(0.5) == 300.0
    step_c = cont_ctrl.advance_continuous(300.0)
    assert abs(step_c.pro_rata_weeks - 0.5) < 1e-6


