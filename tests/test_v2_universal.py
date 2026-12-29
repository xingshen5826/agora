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


def test_v2_novel_studio_timescale_and_dossier():
    from agora_engine.sdk.novel_studio import compute_adaptive_timescale, export_novel_dossier

    # 1) 验证事件密度自适应放大：高密度战乱局跨度 > 低密度和平局，且严格落在 [20, 50] 历史年
    ts_calm = compute_adaptive_timescale(
        engine_weeks=78, wars_count=0, exiles_count=0, tech_count=5, diplomacy_count=600, major_finance_count=2, weather_shifts=4
    )
    ts_epic = compute_adaptive_timescale(
        engine_weeks=78, wars_count=8, exiles_count=2, tech_count=12, diplomacy_count=1800, major_finance_count=20, weather_shifts=6
    )
    assert 20 <= ts_calm.narrative_years < ts_epic.narrative_years <= 50
    assert "纪元第" in ts_epic.format_week(39)

    # 2) 用已有实盘/Mock 目录实测导出无主题历史档案 JSON + 史官体 Markdown
    sample_dir = Path("sim_outputs/v2_full_dlc_qwen38flash_live")
    if sample_dir.is_dir():
        jp, mp, dos = export_novel_dossier(sample_dir)
        assert jp.is_file() and mp.is_file()
        assert dos["theme_mode"] == "theme_agnostic"
        assert len(dos["polis_dossiers"]) == 12
        assert dos["polis_dossiers"][0]["worldbuilding_skin"]["custom_nation_name"] is None


def test_v2_four_channel_comms_and_isolation():
    from agora_engine.core.comms import DiplomaticCommsHub

    hub = DiplomaticCommsHub(["agr_north", "trade_east", "fin_crown", "mil_iron", "mil_vanguard"])

    # 1) 世界公聊：全图可见
    assert hub.post_public(week=1, sender_id="mil_iron", content="东境金矿主权归我方所有！", intent="warn") is not None
    assert len(hub.view_for("agr_north")["public_board"]) == 1
    assert len(hub.view_for("mil_vanguard")["public_board"]) == 1

    # 2) 阵营内部群：仅同阵营成员可见
    assert hub.post_faction(
        week=2,
        sender_id="agr_north",
        faction_name="Iron Pact",
        faction_members=["agr_north", "mil_iron"],
        content="本季全力保障同盟军粮",
    ) is not None
    assert "faction_chat" in hub.view_for("mil_iron", faction_name="Iron Pact")
    assert "faction_chat" not in hub.view_for("mil_vanguard", faction_name="Other")

    # 3) 自由拉群（跨阵营三方私密小群）：非群成员严禁偷看或发言
    grp = hub.create_group(week=3, creator_id="agr_north", name="三方保理密室", members=["trade_east", "fin_crown"])
    assert grp is not None and len(grp.members) == 3
    assert hub.post_group(week=3, sender_id="fin_crown", group_id=grp.group_id, content="给你们降息2%") is not None
    # 非群成员 mil_vanguard 企图发言 -> 必须被拒绝，且视图不可见该群
    assert hub.post_group(week=3, sender_id="mil_vanguard", group_id=grp.group_id, content="我想偷听") is None
    assert "group_chat" not in hub.view_for("mil_vanguard")
    assert len(hub.view_for("trade_east")["group_chat"]) == 1

    # 4) 私聊 + 统计校验
    assert hub.post_private(week=4, sender_id="trade_east", to_id="agr_north", content="私下给94折") is not None
    assert len(hub.view_for("agr_north")["private_inbox"]) == 1
    assert "private_inbox" not in hub.view_for("mil_iron")
    st = hub.summary_stats()
    assert st == {"public": 1, "faction": 1, "group": 1, "private": 1, "groups_created": 1}


def test_v2_long_forwards_sovereign_default_and_cds():
    from agora_engine.core.diplomacy import MultilateralDiplomacyLedger
    from agora_engine.domains.cds_and_forwards import LongTermForwardBook, SovereignCDSDesk

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    dip = MultilateralDiplomacyLedger(sorted(str(p) for p in ws.profiles.keys()))

    # 1) 测试 16 周 OTC 长期远期合约（正常交割 + 违约扣商业信用）
    fwd_book = LongTermForwardBook(ws, bus, diplomacy=dip)
    f1 = fwd_book.sign_forward(seller_id="agr_north", buyer_id="mil_iron", asset_id="grain", qty=20, locked_price=14.0, week=1, term_weeks=16)
    f2 = fwd_book.sign_forward(seller_id="tech_guild", buyer_id="trade_east", asset_id="arms_t4", qty=999, locked_price=40.0, week=1, term_weeks=16)
    assert f1 is not None and f2 is not None
    bus.apply_effects([ProduceOrConsumeEffect(tx_id="s:g", polis_id=PolisId("agr_north"), asset_id=AssetId("grain"), delta=30.0, reason="seed")])
    reps = fwd_book.settle_due(week=17)
    assert any(r["forward_id"] == f1.forward_id and r["status"] == "settled" for r in reps)
    assert any(r["forward_id"] == f2.forward_id and r["status"] == "defaulted_seller" for r in reps)
    assert dip.get_relation("trade_east", "tech_guild").commercial_reliability < 0.45

    # 2) 测试《大空头》完整闭环：裸买低价 CDS -> 评级暴跌后二级市场高价转手套利 -> 主权主动违约触发赔付
    cds_desk = SovereignCDSDesk(ws, bus, diplomacy=dip)
    # 战争初期 mil_vanguard 为 AA (PD=3%)，trade_east 完全不持有其债券却裸买 2000 名义本金 CDS
    cds = cds_desk.buy_cds(
        buyer_id="trade_east",
        seller_id="fin_crown",
        reference_entity="mil_vanguard",
        notional=2000,
        reference_implied_pd=0.03,
        week=5,
        term_weeks=16,
    )
    assert cds is not None
    # 战事恶化至第 10 周，mil_vanguard 信用跌至 CCC (PD=45%) -> CDS 二级市场公允市值暴涨！
    mtm_w10 = cds_desk.quote_secondary_mtm(cds_id=cds.cds_id, current_reference_pd=0.45, week=10)
    assert mtm_w10 > 200.0
    # trade_east 在二级市场高价把 CDS 转手卖给 agr_north，提前落袋赚取资本利得
    xf = cds_desk.transfer_cds(cds_id=cds.cds_id, new_buyer_id="agr_north", current_reference_pd=0.45, week=10)
    assert xf is not None and xf["from_buyer"] == "trade_east" and xf["to_buyer"] == "agr_north" and xf["price"] > 200

    # 第 12 周 mil_vanguard 宣布主权主动违约（30% 回收率）-> 触发 fin_crown 向新持有人 agr_north 赔付 1400 金币
    def_ev = cds_desk.declare_sovereign_default(defaulter_id="mil_vanguard", week=12, recovery_ratio=0.30)
    assert def_ev.cds_triggered_count == 1
    assert def_ev.total_cds_payout == 1400
    assert dip.get_relation("fin_crown", "mil_vanguard").financial_credit < 0.35

    ok, msg = ws.verify_all_conservation()
    assert ok, msg



def test_v2_european_options_call_and_put():
    import math
    from agora_engine.core.pricing import compute_european_option_premium
    from agora_engine.domains.cds_and_forwards import EuropeanOptionDesk

    # 1) 验证 Black-Scholes 看涨-看跌平价关系（loading=0 时：C - P == S - K*e^(-rT)）
    s, k, r, t = 16.0, 16.0, 0.04, 8 / 52.0
    c0 = compute_european_option_premium(option_type="call", spot_price=s, strike_price=k, term_weeks=8, annual_risk_free_rate=r, annual_volatility=0.35, loading_factor=0.0)
    p0 = compute_european_option_premium(option_type="put", spot_price=s, strike_price=k, term_weeks=8, annual_risk_free_rate=r, annual_volatility=0.35, loading_factor=0.0)
    assert abs((c0 - p0) - (s - k * math.exp(-r * t))) < 1e-2

    # 2) 验证涨价封顶权(Call)与跌价托底险(Put)到期现金清算
    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    desk = EuropeanOptionDesk(ws, bus)

    # mil_iron 买粮食 Call (K=18, qty=100) 防大旱涨价；agr_north 买粮食 Put (K=14, qty=100) 防丰年滞销
    opt_call = desk.buy_option(buyer_id="mil_iron", seller_id="fin_crown", asset_id="grain", option_type="call", strike_price=18.0, qty=100, spot_price=15.0, week=1, term_weeks=8)
    opt_put = desk.buy_option(buyer_id="agr_north", seller_id="fin_crown", asset_id="grain", option_type="put", strike_price=14.0, qty=100, spot_price=15.0, week=1, term_weeks=8)
    assert opt_call is not None and opt_put is not None

    # 第 9 周遭遇大旱，粮价暴涨至 26.0 -> Call 行权大赚 (26-18)*100=800；Put 虚值作废仅亏权利金
    reps = desk.settle_due(week=9, current_prices={"grain": 26.0})
    rep_c = next(x for x in reps if x["option_id"] == opt_call.option_id)
    rep_p = next(x for x in reps if x["option_id"] == opt_put.option_id)
    assert rep_c["status"] == "exercised" and rep_c["payout"] == 800 and rep_c["buyer_net_pnl"] > 0
    assert rep_p["status"] == "expired_otm" and rep_p["payout"] == 0 and rep_p["buyer_net_pnl"] == -opt_put.premium_paid

    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_v2_sensitivity_scanner_and_guardrails():
    from agora_engine.core.sensitivity import (
        ParameterSpec,
        render_markdown_report,
        run_sensitivity_scan,
    )

    # 用确定性解析响应模型快速验证 OAT 弹性排序、通配符缩放、安全边界与 Markdown 渲染
    def _fake_runner(cfg, weeks, seed, tier, fx):
        scale = float(cfg["rates"]["domestic_tax_cash_scale"])
        avg_tax = sum(p["tax_rate"] for p in cfg["initial_polises"].values()) / len(cfg["initial_polises"])
        freight = float(cfg["trade_and_war"]["default_freight_per_unit"])
        m2_growth = (scale - 2.85) * 40.0 + (avg_tax - 0.1425) * 200.0
        cpi_infl = (scale - 2.85) * 15.0 + 0.0 * freight
        return {
            "cpi_inflation_pct": round(cpi_infl, 2),
            "money_supply_growth_pct": round(m2_growth, 2),
            "wars_count": 2,
            "exiled_polises": [{}] * (5 if scale > 4.5 else 1),
            "conservation": [True, "ok"],
            "macro_leverage_metrics": {
                "world": {"wealth_multiple": 1.25},
                "trade_leverage": {"trade_capital_leverage": 1.8},
                "finance_leverage": {"bank_equity_multiplier": 1.4},
            },
        }

    specs = (
        ParameterSpec("rates.domestic_tax_cash_scale", "国内税收货币化系数"),
        ParameterSpec("initial_polises.*.tax_rate", "各城邦实际税率"),
        ParameterSpec("trade_and_war.default_freight_per_unit", "基准单位运费"),
    )
    report = run_sensitivity_scan(
        preset_path=Path("presets/world_12_balanced_v2.json"),
        parameters=specs,
        weeks=12,
        delta_pct=0.20,
        probe_top_n=1,
        runner=_fake_runner,
    )
    ranking = report["sensitivity_ranking"]
    assert ranking[0]["path"] == "rates.domestic_tax_cash_scale"
    assert ranking[-1]["path"] == "trade_and_war.default_freight_per_unit"
    assert ranking[-1]["composite_sensitivity"] == 0.0
    # 1.8x (5.13 > 4.5) 应触发“大面积灭国”告警，安全上限应低于 5.13
    probe0 = report["safe_operating_ranges"][0]
    assert probe0["all_points_healthy"] is False
    assert probe0["safe_max"] is not None and probe0["safe_max"] < 4.5
    md = render_markdown_report(report)
    assert "参数敏感性体检报告" in md and "国内税收货币化系数" in md

    # 验证拉弗曲线（高税率见顶回落）
    from agora_engine.core.fiscal import laffer_compliance_factor

    eff_15 = 0.15 * laffer_compliance_factor(0.15)
    eff_26 = 0.26 * laffer_compliance_factor(0.26)
    eff_42 = 0.42 * laffer_compliance_factor(0.42)
    assert eff_26 > eff_15 and eff_42 < eff_26, (eff_15, eff_26, eff_42)


def test_v2_zero_print_monetary_policy_transmission():
    from agora_engine.core.browser_json import AgoraEmbeddedSession
    from agora_engine.core.bus import SettlementBus
    from agora_engine.core.config import WorldConfig, build_world_from_config
    from agora_engine.core.features import FeatureFlags
    from agora_engine.core.fx import ExchangeRegime, MultiCurrencyFXDesk
    from agora_engine.core.monetary_policy import MonetaryPolicyBoard
    from agora_engine.core.pricing import compute_bank_deposit_rate

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    init_total_cash = sum(int(ws.cash_of(p)) for p in ws.profiles)

    board = MonetaryPolicyBoard([str(p) for p in ws.profiles])

    # 1) 加息 +200 bps：存款利率、放贷利率同步上行，零基础货币增发
    m_before = compute_bank_deposit_rate(
        bank_available_cash=5000.0,
        bank_deposit_liabilities=4000.0,
        bank_loans_outstanding=2000.0,
        annual_inflation_rate=0.02,
        policy_rate_offset=board.stance_of("fin_crown").policy_rate_offset,
        reserve_ratio=board.stance_of("fin_crown").reserve_ratio,
    )
    board.set_policy_rate("fin_crown", delta_bps=200, week=3, reason="抗通胀加息200bp")
    m_after = compute_bank_deposit_rate(
        bank_available_cash=5000.0,
        bank_deposit_liabilities=4000.0,
        bank_loans_outstanding=2000.0,
        annual_inflation_rate=0.02,
        policy_rate_offset=board.stance_of("fin_crown").policy_rate_offset,
        reserve_ratio=board.stance_of("fin_crown").reserve_ratio,
    )
    assert abs((m_after.annual_deposit_rate - m_before.annual_deposit_rate) - 0.02) < 1e-4
    assert board.effective_lending_rate("fin_crown", 0.05) == 0.07

    # 2) 升准 20% -> 40% 收缩可贷额度，降准 -> 10% 释放存量可贷额度（零印钞）
    lend_20 = board.max_lendable_cash("fin_crown", available_cash=5000.0, deposit_liabilities=4000.0)
    board.set_reserve_ratio("fin_crown", target_ratio=0.40, week=4, reason="收紧银根升准")
    lend_40 = board.max_lendable_cash("fin_crown", available_cash=5000.0, deposit_liabilities=4000.0)
    board.set_reserve_ratio("fin_crown", target_ratio=0.10, week=5, reason="缓解钱荒降准")
    lend_10 = board.max_lendable_cash("fin_crown", available_cash=5000.0, deposit_liabilities=4000.0)
    assert lend_40 < lend_20 < lend_10
    assert (lend_40, lend_20, lend_10) == (3400.0, 4200.0, 4600.0)

    # 3) 外汇 IRP 传导：加息方货币相对降息方货币升值
    fx = MultiCurrencyFXDesk.load_file(Path("presets/currencies_v2_default.json"))
    fx.currencies["CRN"].regime = ExchangeRegime.MACRO_FLOAT
    fx.currencies["IRN"].regime = ExchangeRegime.MACRO_FLOAT
    r_crn_0 = fx.currencies["CRN"].rate_to_base
    r_irn_0 = fx.currencies["IRN"].rate_to_base
    board.set_policy_rate("mil_iron", target_bps=-200, week=5, reason="降息刺激")
    fx.update_weekly_rates(
        macro_inputs={
            "CRN": {"inflation_rate": 0.02, "interest_rate": board.effective_fx_interest_rate("fin_crown"), "trade_balance_ratio": 0.0},
            "IRN": {"inflation_rate": 0.02, "interest_rate": board.effective_fx_interest_rate("mil_iron"), "trade_balance_ratio": 0.0},
        },
        base_inflation=0.02,
        base_interest_rate=0.04,
    )
    assert fx.currencies["CRN"].rate_to_base > r_crn_0
    assert fx.currencies["IRN"].rate_to_base < r_irn_0

    # 4) 浏览器双向会话支持 set_policy_rate / set_reserve_ratio 且全图现金 100% 守恒
    session = AgoraEmbeddedSession(ws=ws, bus=bus, features=FeatureFlags.full_dlc(), time_mode="continuous")
    res1 = session.submit_action({"polis_id": "fin_crown", "action": "set_policy_rate", "params": {"delta_bps": 100}})
    res2 = session.submit_action({"polis_id": "fin_crown", "action": "set_reserve_ratio", "params": {"target_ratio": 0.30}})
    assert res1["ok"] and res2["ok"]
    snap = session.export_snapshot()
    assert snap["monetary_policy"]["stances"]["fin_crown"]["policy_rate_bps"] == 100
    assert snap["monetary_policy"]["stances"]["fin_crown"]["reserve_ratio"] == 0.30

    assert sum(int(ws.cash_of(p)) for p in ws.profiles) == init_total_cash
    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_v2_crisis_advisor_tooltips_and_non_invasive_execution():
    from agora_engine.core.browser_json import AgoraEmbeddedSession
    from agora_engine.core.bus import SettlementBus
    from agora_engine.core.config import WorldConfig, build_world_from_config
    from agora_engine.core.features import FeatureFlags

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    init_total_cash = sum(int(ws.cash_of(p)) for p in ws.profiles)

    session = AgoraEmbeddedSession(ws=ws, bus=bus, features=FeatureFlags.full_dlc(), time_mode="continuous")

    # 1) 验证全部工具面板极简效果速查卡（Tooltip）完整导出
    tips = session.export_tool_tooltips()
    for key in ("set_tax_rate", "set_policy_rate", "set_reserve_ratio", "buy_option", "open_cds", "declare_sovereign_default"):
        assert key in tips
        assert tips[key]["summary"] and tips[key]["cost_or_risk"]

    # 2) 玩家自行把税率拉到 38%（跌入拉弗右侧），验证只读诊断不改变世界状态
    r_tax = session.submit_action({"polis_id": "mil_iron", "action": "set_tax_rate", "params": {"target_rate": 0.38}})
    assert r_tax["ok"] is True
    diag_mil = session.get_crisis_advisories("mil_iron", outstanding_debt=8000.0, sovereign_rating="CCC")
    assert diag_mil["has_crisis"] is True
    alert_types = {a["crisis_type"] for a in diag_mil["alerts"]}
    assert "laffer_overtax" in alert_types and "sovereign_debt_distress" in alert_types
    # 诊断后若玩家选择拒绝（不调 execute），状态丝毫不变
    assert ws.profiles["mil_iron"].params.tax_rate == 0.38

    # 3) 玩家主动采纳“减税休养方案”，自动回调至 22%
    exec_res = session.execute_advisory_package("mil_iron", "mil_iron:laffer_cut_to_optimal", outstanding_debt=8000.0, sovereign_rating="CCC")
    assert exec_res["ok"] is True
    assert ws.profiles["mil_iron"].params.tax_rate == 0.22

    # 4) 金融城邦遭遇 35% 恶性通胀，采纳“鹰派紧缩组合”（加息+150bp + 升准至28%）
    diag_fin = session.get_crisis_advisories("fin_crown", annual_cpi_inflation=0.35, grain_spot_price=24.0)
    assert any(a["crisis_type"] == "inflation_spike" for a in diag_fin["alerts"])
    exec_fin = session.execute_advisory_package(
        "fin_crown", "fin_crown:inflation_hike_and_tighten", annual_cpi_inflation=0.35, grain_spot_price=24.0
    )
    assert exec_fin["ok"] is True
    assert session.policy_board.stance_of("fin_crown").policy_rate_bps == 150
    assert session.policy_board.stance_of("fin_crown").reserve_ratio == 0.28

    # 全程零凭空印钞，100% 复式守恒
    assert sum(int(ws.cash_of(p)) for p in ws.profiles) == init_total_cash
    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_dev_tool_llm_cost_saver_end_to_end():
    # 兼容从 v2.1.1 旧版更新器首次升级时未包含 tools/ 白名单的过渡态
    if not Path("tools/llm_cost_saver/__init__.py").is_file():
        return
    from tools.llm_cost_saver import (
        BudgetExceededError,
        CostSavingClient,
        LosslessPromptCompactor,
        PrefixCacheOptimizer,
        diagnose_prompt_waste,
    )

    # 1) 验证缓存杀手识别与无损 JSON 瘦身
    bad_sys = "你是策略AI，现在是第 12 回合 (2026-12-28)。"
    audit = PrefixCacheOptimizer(min_cache_tokens=1024).audit_system_prompt(bad_sys)
    assert audit.cache_ready is False
    assert len(audit.cache_breakers) >= 2

    compactor = LosslessPromptCompactor(drop_zero_fields=("debt",), list_window_limits={"logs": 2})
    raw_state = {
        "turn": 12,
        "cash": 1234.56789,
        "debt": 0,
        "empty_str": "",
        "none_val": None,
        "logs": ["w1", "w2", "w3", "w4"],
    }
    compact_str, stats = compactor.compact_json(raw_state)
    assert '"debt"' not in compact_str and '"empty_str"' not in compact_str and '"w1"' not in compact_str
    assert '"w4"' in compact_str and stats.saved_chars_pct > 30.0

    # 2) 验证透明客户端：路由、关闭常规思考链、缓存记账、空闲跳帧、预算熔断
    captured_calls = []

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_calls.append(kwargs)
            return {
                "choices": [{"message": {"content": '{"action":"hold"}'}}],
                "usage": {
                    "prompt_tokens": 1600,
                    "prompt_tokens_details": {"cached_tokens": 1200},
                    "completion_tokens": 80,
                },
            }

    class _FakeClient:
        def __init__(self):
            self.chat = type("_Chat", (), {"completions": _FakeCompletions()})()

    saver = CostSavingClient(
        _FakeClient(),
        cheap_model="qwen3.8-flash",
        strong_model="qwen-plus",
        budget_cny=0.0008,
        disable_thinking_on_routine=True,
        enable_idle_skip=True,
    )
    static_rules = "静态世界规则。" * 400
    r1 = saver.chat_json(agent_id="a1", system_static=static_rules, state_dict={"turn": 1, "cash": 500})
    assert r1 == '{"action":"hold"}'
    assert captured_calls[0]["model"] == "qwen3.8-flash"
    assert captured_calls[0]["extra_body"]["enable_thinking"] is False

    # 同状态第 2 回合触发空闲跳帧（不增加真实 API 调用）
    r2 = saver.chat_json(agent_id="a1", system_static=static_rules, state_dict={"turn": 2, "cash": 500})
    assert r2 == '{"action":"hold"}' and len(captured_calls) == 1 and saver.tracker.skipped_idle_calls == 1

    # 关键回合自动切强模型且不强关思考链
    r3 = saver.chat_json(agent_id="a1", system_static=static_rules, state_dict={"turn": 3, "cash": 400}, is_critical=True)
    assert captured_calls[1]["model"] == "qwen-plus" and "extra_body" not in captured_calls[1]
    assert saver.tracker.cache_hit_rate_pct == 75.0 and saver.tracker.saved_pct > 40.0

    # 触发预算护栏熔断
    hit_guardrail = False
    try:
        for i in range(10):
            saver.chat_json(agent_id="a1", system_static=static_rules, state_dict={"turn": 10 + i, "cash": 400 + i})
    except BudgetExceededError:
        hit_guardrail = True
    assert hit_guardrail is True

    # 3) 验证 10 秒 Prompt 体检报告
    diag = diagnose_prompt_waste(system_prompt=bad_sys, sample_state=raw_state, current_cost_per_run_cny=10.0)
    assert 0.0 < diag["estimated_new_cost_cny"] < 10.0


def test_v2_recipe_cash_atomic_and_multi_unit_upkeep():
    from agora_engine.core.bus import ProduceOrConsumeEffect, SettlementBus
    from agora_engine.core.catalog import (
        ProductArchetype,
        ProductCatalog,
        ProductDefinition,
        ProductRecipe,
        execute_recipe_production,
    )
    from agora_engine.core.config import WorldConfig, build_world_from_config
    from agora_engine.core.schema import AssetId, PolisId
    from agora_engine.core.world_state import UnitTypeSpec
    from agora_engine.domains.military import MilitaryService

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)

    # 1) 配方原生支持“实物 + 现金 + 人口 + 指定用地(military_land)”原子扣减
    cat = ProductCatalog([
        ProductDefinition(
            asset_id="cavalry_kit",
            display_name="重骑兵成军包",
            archetype=ProductArchetype.INDUSTRIAL,
            tier=3,
            base_price=120.0,
            recipe=ProductRecipe(
                inputs={"grain": 10.0},
                cash_input=300.0,
                output_qty=1.0,
                population_cost=5,
                land_required=10.0,
                land_type="military_land",
                max_batches_per_week=10,
            ),
        )
    ])
    cat.sync_to_world(ws)
    pid = PolisId("mil_iron")
    bus.apply_effects([ProduceOrConsumeEffect(tx_id="seed_g", polis_id=pid, asset_id=AssetId("grain"), delta=200.0, reason="seed")])

    cash_0 = int(ws.available_cash_of(pid))
    grain_0 = float(ws.available_asset_of(pid, "grain"))
    pop_0 = ws.profiles[pid].population.population

    # 正常执行 2 批：扣 20 粮 + 600 金 + 10 人口，产出 2 套重骑兵包
    res_ok = execute_recipe_production(ws, bus, cat, polis_id="mil_iron", asset_id="cavalry_kit", desired_batches=2, tx_prefix="cav1")
    assert res_ok.batches_executed == 2 and res_ok.cash_spent == 600.0 and res_ok.population_spent == 10
    assert int(ws.available_cash_of(pid)) == cash_0 - 600
    assert float(ws.available_asset_of(pid, "grain")) == grain_0 - 20.0
    assert ws.profiles[pid].population.population == pop_0 - 10

    # 复现战时补员超支拦截（strict_batch_count=True）：请求 10 批需要 3000 金，现金不足直接全笔拦截、零扣减
    cash_before_ov = int(ws.available_cash_of(pid))
    grain_before_ov = float(ws.available_asset_of(pid, "grain"))
    res_block = execute_recipe_production(
        ws, bus, cat, polis_id="mil_iron", asset_id="cavalry_kit", desired_batches=10, tx_prefix="cav_ov", strict_batch_count=True
    )
    assert res_block.batches_executed == 0 and res_block.limiting_factor == "cash"
    assert int(ws.available_cash_of(pid)) == cash_before_ov
    assert float(ws.available_asset_of(pid, "grain")) == grain_before_ov

    # 2) 多兵种四档（弓/盾/骑/砲）原生维护费分账与战力核算
    params = ws.profiles[pid].params
    for spec in (
        UnitTypeSpec("archer", "弓手", upkeep_per_week=0.2, combat_power=1.2),
        UnitTypeSpec("shield", "盾兵", upkeep_per_week=0.3, combat_power=1.4),
        UnitTypeSpec("cavalry", "骑兵", upkeep_per_week=0.8, combat_power=2.6),
        UnitTypeSpec("artillery", "砲兵", upkeep_per_week=1.5, combat_power=4.0),
    ):
        params.register_unit_spec(spec)
    params.set_unit_count("archer", 100)     # 20
    params.set_unit_count("shield", 100)     # 30
    params.set_unit_count("cavalry", 50)     # 40
    params.set_unit_count("artillery", 20)   # 30 -> 合计 120 金/周
    assert params.troops == 270
    assert params.total_weekly_upkeep() == 120.0
    assert params.total_combat_power() == 100 * 1.2 + 100 * 1.4 + 50 * 2.6 + 20 * 4.0

    mil_svc = MilitaryService(ws, bus)
    rep = mil_svc.pay_weekly_upkeep("mil_iron", weeks=1.0)
    assert int(rep.due_gold) == 120 and int(rep.paid_gold) == 120
    assert rep.breakdown == {"archer": 20.0, "shield": 30.0, "cavalry": 40.0, "artillery": 30.0}

    # 3) 扩展用地 custom_land 与分商品损耗覆盖
    ws.profiles[pid].land.custom_land["port_land"] = 12.0
    assert ws.profiles[pid].land.land_of("port_land") == 12.0
    params.asset_spoilage_overrides["fresh_meat"] = 0.08
    assert params.spoilage_rate_for("fresh_meat") == 0.08
    assert params.spoilage_rate_for("grain") == params.spoilage_rate

    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_v2_transfer_payments_tribute_and_duchy_hierarchy():
    from agora_engine.core.browser_json import AgoraEmbeddedSession
    from agora_engine.core.bus import SettlementBus
    from agora_engine.core.config import WorldConfig, build_world_from_config
    from agora_engine.core.features import FeatureFlags

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    init_total_cash = sum(int(ws.cash_of(p)) for p in ws.profiles)
    init_total_grain = sum(float(ws.available_asset_of(p, "grain")) for p in ws.profiles)

    session = AgoraEmbeddedSession(
        ws=ws,
        bus=bus,
        features=FeatureFlags.full_dlc(),
        time_mode="turn_based",
        human_players=["fin_crown"],
    )

    # 1) 声明多层级公国结构：agr_north(农镇) 与 mil_iron(边疆军镇) 隶属于都城 fin_crown
    assert session.submit_action({"polis_id": "agr_north", "action": "set_realm_parent", "params": {"parent_id": "fin_crown"}})["ok"]
    assert session.submit_action({"polis_id": "mil_iron", "action": "set_realm_parent", "params": {"parent_id": "fin_crown"}})["ok"]

    # 2) 自下而上定期纳贡：农镇每周上缴 10% 可用现金 + 20 单位粮食给都城（保底留存 500 金）
    assert session.submit_action({
        "polis_id": "agr_north",
        "action": "create_standing_transfer",
        "params": {
            "rule_id": "tribute_agr_to_cap",
            "kind": "tribute",
            "to_id": "fin_crown",
            "cash_share_of_available": 0.10,
            "asset_transfers": {"grain": 20.0},
            "min_sender_cash_reserve": 500.0,
            "start_week": 1,
            "memo": "公国农镇周度纳贡",
        },
    })["ok"]

    # 3) 自上而下财政转移支付：都城向边疆军镇拨付 400 金专项军饷
    assert session.submit_action({
        "polis_id": "fin_crown",
        "action": "transfer_payment",
        "params": {
            "to_id": "mil_iron",
            "cash_amount": 400.0,
            "kind": "defense_subsidy",
            "memo": "边疆军镇军饷拨款",
        },
    })["ok"]

    agr_cash_0 = int(ws.cash_of("agr_north"))
    agr_grain_0 = float(ws.available_asset_of("agr_north", "grain"))
    mil_cash_0 = int(ws.cash_of("mil_iron"))

    # 4) 回合推进：一次性拨款 + 第 1 周定期纳贡自动结算
    step = session.mark_player_ready("fin_crown")
    assert step["step_report"]["advanced"] is True
    assert int(ws.cash_of("mil_iron")) == mil_cash_0 + 400
    assert int(ws.cash_of("agr_north")) < agr_cash_0
    assert float(ws.available_asset_of("agr_north", "grain")) == agr_grain_0 - 20.0

    # 5) 验证拖欠保护（绝不扣穿保命现金底线，差额记入拖欠账本）
    rec_arrear = session.transfer_book.execute_transfer(
        from_id="agr_north",
        to_id="fin_crown",
        cash_amount=999999.0,
        kind="tribute",
        week=1,
        min_sender_cash_reserve=500.0,
        allow_partial=True,
    )
    assert int(ws.cash_of("agr_north")) == 500
    assert rec_arrear.cash_shortfall > 0

    # 6) 公国合并视图 + 全图现金与粮食 100% 守恒（零凭空印钞）
    realm = session.get_realm_summary("fin_crown")
    assert set(realm["members"]) == {"fin_crown", "agr_north", "mil_iron"}
    assert realm["net_cash_transfer_by_member"]["mil_iron"] == 400.0
    assert realm["net_cash_transfer_by_member"]["agr_north"] < 0
    assert sum(int(ws.cash_of(p)) for p in ws.profiles) == init_total_cash
    assert abs(sum(float(ws.available_asset_of(p, "grain")) for p in ws.profiles) - init_total_grain) < 1e-6

    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_v2_multi_unit_asset_upkeep_recruit_and_war_casualties():
    from agora_engine.core.bus import ProduceOrConsumeEffect, SettlementBus
    from agora_engine.core.config import WorldConfig, build_world_from_config
    from agora_engine.core.metrics import compute_polis_metrics
    from agora_engine.core.schema import AssetId, PolisId
    from agora_engine.core.transfers import StandingTransferRule, TransferKind, TransferPaymentBook
    from agora_engine.core.world_state import UnitTypeSpec
    from agora_engine.domains.military import MilitaryService

    cfg = WorldConfig.load_json(Path("presets/world_12_balanced_v2.json"))
    ws = build_world_from_config(cfg)
    bus = SettlementBus(ws)
    mil = MilitaryService(ws, bus)

    pid = PolisId("mil_iron")
    params = ws.profiles[pid].params
    # 清零初始单标量兵力，改用多兵种规格（含实物军粮维护 upkeep_inputs 与募兵投入 recruit_inputs）
    params.troops = 0
    params.register_unit_spec(
        UnitTypeSpec(
            "shield", "盾兵", upkeep_per_week=0.3, upkeep_inputs={"grain": 0.1},
            combat_power=1.4, recruit_cash_cost=5.0, recruit_inputs={"grain": 1.0}, attrition_mult=0.6
        )
    )
    params.register_unit_spec(
        UnitTypeSpec(
            "cavalry", "骑兵", upkeep_per_week=0.8, upkeep_inputs={"grain": 0.2},
            combat_power=2.6, recruit_cash_cost=20.0, recruit_inputs={"grain": 2.0}, attrition_mult=1.5
        )
    )
    bus.apply_effects([ProduceOrConsumeEffect(tx_id="seed_mil_g", polis_id=pid, asset_id=AssetId("grain"), delta=200.0, reason="seed")])

    # 1) 原生多兵种一键募兵 + 超支严格拦截
    r_sh = mil.recruit_unit("mil_iron", "shield", 50, strict=True)
    r_cv = mil.recruit_unit("mil_iron", "cavalry", 20, strict=True)
    assert r_sh.recruited == 50 and r_cv.recruited == 20 and params.troops == 70
    # 故意请求超额骑兵 -> 严格模式直接拦截、零扣减
    cash_before_ov = int(ws.available_cash_of(pid))
    r_ov = mil.recruit_unit("mil_iron", "cavalry", 500, strict=True)
    assert r_ov.recruited == 0 and r_ov.limiting_factor in ("barracks", "cash", "input:grain")
    assert int(ws.available_cash_of(pid)) == cash_before_ov

    # 2) metrics.py 自动使用多兵种总战力与总维护费
    m = compute_polis_metrics(ws, pid, cfg)
    assert abs(m.instant_combat_power - (50 * 1.4 + 20 * 2.6)) < 1e-2
    assert abs(m.estimated_weekly_army_upkeep - (50 * 0.3 + 20 * 0.8)) < 1e-2

    # 3) pay_weekly_upkeep 同批次同步扣金饷 + 实物军粮（50*0.1 + 20*0.2 = 9.0 粮）
    grain_before = float(ws.available_asset_of(pid, "grain"))
    rep = mil.pay_weekly_upkeep("mil_iron", weeks=1.0)
    assert int(rep.due_gold) == 31 and int(rep.paid_gold) == 31
    assert rep.assets_due == {"grain": 9.0} and rep.assets_paid == {"grain": 9.0} and not rep.assets_shortfall
    assert abs(float(ws.available_asset_of(pid, "grain")) - (grain_before - 9.0)) < 1e-4

    # 4) resolve_war 战损自动同步扣减 unit_roster，杜绝 troops 与 unit_roster 撕裂
    mil.resolve_war("mil_iron", "agr_north", duration_weeks=2.0, intensity=1.0)
    assert params.troops == sum(params.unit_roster.values())

    # 5) 分成制实物纳贡（按库存比例 10% 上缴粮食）
    tbook = TransferPaymentBook(ws, bus)
    tbook.add_standing_rule(
        StandingTransferRule(
            rule_id="share_grain",
            kind=TransferKind.TRIBUTE,
            from_id="agr_north",
            to_id="fin_crown",
            asset_share_of_available={"grain": 0.10},
            start_week=1,
        )
    )
    agr_g0 = float(ws.available_asset_of("agr_north", "grain"))
    fin_g0 = float(ws.available_asset_of("fin_crown", "grain"))
    recs = tbook.settle_weekly(week=1)
    expected_g = round(agr_g0 * 0.10, 4)
    assert len(recs) == 1 and abs(recs[0].assets_paid.get("grain", 0.0) - expected_g) < 1e-3
    assert abs(float(ws.available_asset_of("fin_crown", "grain")) - (fin_g0 + expected_g)) < 1e-3

    ok, msg = ws.verify_all_conservation()
    assert ok, msg


def test_v2_scaling_benchmark_and_role_mix_study():
    from agora_engine.core.scaling_benchmark import (
        allocate_roles_for_n,
        render_study_markdown,
        run_full_scaling_and_mix_study,
    )

    assert sum(allocate_roles_for_n(8).values()) == 8
    assert allocate_roles_for_n(8)["trade"] >= 2 and allocate_roles_for_n(8)["finance"] >= 2
    assert allocate_roles_for_n(12) == {"agriculture": 2, "tech": 3, "military": 3, "trade": 2, "finance": 2}
    assert allocate_roles_for_n(15) == {"agriculture": 3, "tech": 3, "military": 3, "trade": 3, "finance": 3}
    study = run_full_scaling_and_mix_study(weeks=12, n_grid=(3, 8, 12, 18))
    by_n = {r["n_polises"]: r for r in study["scale_sweep"]}
    assert by_n[3]["fit_grade"] == "UNSUITABLE"
    assert by_n[8]["conservation_ok"] is True and by_n[12]["conservation_ok"] is True
    assert by_n[18]["topology"] == "regional_hub" and by_n[18]["conservation_ok"] is True
    md = render_study_markdown(study)
    assert "城邦规模（N）适应性边界" in md and "12 国" in md















