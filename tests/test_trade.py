"""贸易城邦领域模块单元测试（tests/test_trade.py）。"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agora_engine.adapters.market import Order
from agora_engine.clock import SECONDS_PER_WEEK
from agora_engine.core.bus import SettlementBus
from agora_engine.core.config import build_world_from_config, preset_balanced
from agora_engine.core.schema import AssetId, PolisId
from agora_engine.core.world_state import DomainParams, WorldState
from agora_engine.domains.trade import (
    ConsignmentService,
    EscrowClearingService,
    ExchangeService,
    GlobalExchangeService,
    LogisticsPlanner,
    MarketMakerService,
    TriPartyDistributionService,
    settle_direct_trade,
)


def _make_world() -> tuple[WorldState, SettlementBus]:
    state = WorldState()
    state.register_polis(
        "agri",
        "农业城邦",
        role="agriculture",
        initial_cash=1000,
        initial_assets={"grain": 200},
    )
    state.register_polis(
        "trade",
        "贸易城邦",
        role="trade",
        initial_cash=5000,
        initial_assets={"grain": 20},
        params=DomainParams(
            broker_fee_min=0.01,
            broker_fee_max=0.05,
            warehouse_capacity=200.0,
            can_operate_global_exchange=True,
        ),
    )
    state.register_polis(
        "consumer",
        "消费城邦",
        role="tech",
        initial_cash=6000,
        initial_assets={"grain": 10},
    )
    state.register_polis(
        "finance",
        "金融城邦",
        role="finance",
        initial_cash=8000,
        initial_assets={"grain": 0},
    )
    state.register_polis(
        "military",
        "军事城邦",
        role="military",
        initial_cash=2000,
        initial_assets={"grain": 30},
    )
    bus = SettlementBus(state)
    return state, bus


class TestTradeDomain(unittest.TestCase):
    def test_00_direct_trade_always_allowed_zero_fee(self) -> None:
        state, bus = _make_world()
        res = settle_direct_trade(
            state,
            bus,
            buyer_id="consumer",
            seller_id="agri",
            asset_id="grain",
            qty=20,
            unit_price=15.0,
            tx_id_prefix="direct_1",
        )
        self.assertEqual(int(res.total_payment), 300)
        self.assertEqual(int(state.cash_of("consumer")), 5700)
        self.assertEqual(int(state.cash_of("agri")), 1300)
        self.assertEqual(int(state.cash_of("trade")), 5000)  # 无中介抽成
        self.assertEqual(state.asset_of("consumer", "grain"), 30.0)
        self.assertEqual(state.asset_of("agri", "grain"), 180.0)
        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_01_exchange_brokerage_clear_and_atomic_settlement(self) -> None:
        state, bus = _make_world()
        exch = ExchangeService(state, bus)

        # 未注册资产与越界佣金率均应拒绝
        with self.assertRaises(KeyError):
            exch.clear_and_settle("trade", "unobtanium", [])
        with self.assertRaises(ValueError):
            exch.clear_and_settle("trade", "grain", [], commission_rate=0.10)

        orders = [
            Order("b1", "consumer", "buy", price=22.0, qty=40),
            Order("b2", "military", "buy", price=20.0, qty=20),
            Order("s1", "agri", "sell", price=18.0, qty=50),
        ]
        # 50 units cleared: best prices [18.0, 20.0], midpoint -> 19.0
        report = exch.clear_and_settle(
            broker_id="trade",
            asset_id="grain",
            orders=orders,
            commission_rate=0.04,
            fee_payer="seller",
            batch_id="batch_1",
        )
        self.assertTrue(report.cleared)
        self.assertEqual(report.clearing_price, 19.0)
        self.assertEqual(report.total_volume, 50.0)
        self.assertEqual(int(report.total_turnover), 950)
        self.assertEqual(int(report.total_commission), 38)

        # consumer 买 40 @ 19 = 760; military 买 10 @ 19 = 190
        # agri 卖 50，实收 950 - 38 = 912; trade 收佣金 38
        self.assertEqual(int(state.cash_of("consumer")), 5240)
        self.assertEqual(int(state.cash_of("military")), 1810)
        self.assertEqual(int(state.cash_of("agri")), 1912)
        self.assertEqual(int(state.cash_of("trade")), 5038)
        self.assertEqual(state.asset_of("consumer", "grain"), 50.0)
        self.assertEqual(state.asset_of("military", "grain"), 40.0)
        self.assertEqual(state.asset_of("agri", "grain"), 150.0)

        # 原子性检验：若某买方现金不足，整批拒绝且零部分写入
        bad_orders = [
            Order("b_ok", "consumer", "buy", price=50.0, qty=10),
            Order("b_poor", "military", "buy", price=50.0, qty=100),  # 5000 > military cash 1800
            Order("s_big", "agri", "sell", price=40.0, qty=110),
        ]
        cash_before = int(state.cash_of("consumer"))
        grain_before = state.asset_of("agri", "grain")
        with self.assertRaises(ValueError):
            exch.clear_and_settle("trade", "grain", bad_orders, commission_rate=0.02, batch_id="batch_fail")
        self.assertEqual(int(state.cash_of("consumer")), cash_before)
        self.assertEqual(state.asset_of("agri", "grain"), grain_before)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_02_consignment_retains_ownership_and_returns_unsold(self) -> None:
        state, bus = _make_world()
        svc = ConsignmentService(state, bus)

        rec = svc.create_consignment(
            seller_id="agri",
            broker_id="trade",
            asset_id="grain",
            qty=100,
            min_unit_price=15.0,
            commission_rate=0.05,
            duration_weeks=2.0,
            consignment_id="c1",
        )
        # 所有权仍归 agri，但可用库存被锁定 100
        self.assertEqual(state.asset_of("agri", "grain"), 200.0)
        self.assertEqual(state.available_asset_of("agri", "grain"), 100.0)
        self.assertEqual(state.asset_of("trade", "grain"), 20.0)

        # 低于底价不可售
        with self.assertRaises(ValueError):
            svc.sell_consignment("c1", "consumer", qty=20, unit_price=14.0)

        # 代销售出 60 单位 @ 20 = 1200，佣金 5% = 60，卖方净得 1140
        sale = svc.sell_consignment("c1", "consumer", qty=60, unit_price=20.0)
        self.assertEqual(int(sale.gross_value), 1200)
        self.assertEqual(int(sale.commission), 60)
        self.assertEqual(int(sale.seller_net), 1140)
        self.assertEqual(sale.remaining_qty, 40.0)
        self.assertEqual(state.asset_of("agri", "grain"), 140.0)
        self.assertEqual(state.available_asset_of("agri", "grain"), 100.0)
        self.assertEqual(state.asset_of("consumer", "grain"), 70.0)
        self.assertEqual(int(state.cash_of("agri")), 2140)
        self.assertEqual(int(state.cash_of("trade")), 5060)

        # 到期自动退回未售 40 单位，解锁卖方可用库存
        state.clock.advance_to(2.0 * SECONDS_PER_WEEK)
        returned = svc.process_expired_consignments()
        self.assertEqual(len(returned), 1)
        self.assertEqual(returned[0].returned_qty, 40.0)
        self.assertEqual(rec.status, "returned")
        self.assertEqual(state.asset_of("agri", "grain"), 140.0)
        self.assertEqual(state.available_asset_of("agri", "grain"), 140.0)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_03_market_maker_instant_buyout_and_price_risk(self) -> None:
        state, bus = _make_world()
        mm = MarketMakerService(state, bus)

        quote = mm.quote_bid_ask("trade", "grain", reference_price=20.0, spread_rate=0.10)
        self.assertLess(quote.bid_price, quote.ask_price)
        self.assertGreater(quote.max_buy_qty, 0)

        # 即时买断 50 单位 @ 18.0 -> agri 立即拿到 900 现金，trade 承担库存与价格风险
        pos, _ = mm.instant_buyout("trade", "agri", "grain", qty=50, bid_price=18.0, position_id="p1")
        self.assertEqual(int(state.cash_of("agri")), 1900)
        self.assertEqual(int(state.cash_of("trade")), 4100)
        self.assertEqual(state.asset_of("trade", "grain"), 70.0)
        self.assertEqual(state.asset_of("agri", "grain"), 150.0)

        # 顺风转售 30 单位 @ 22.0 -> 盈利 +120
        r1 = mm.resell_position("p1", "consumer", qty=30, ask_price=22.0)
        self.assertEqual(int(r1.revenue), 660)
        self.assertEqual(int(r1.trade_pnl), 120)
        self.assertEqual(r1.position_remaining_qty, 20.0)

        # 行情下跌，按当前市价 15 盯市浮亏 -60，低价止损转售 20 单位 @ 15.0 -> 亏损 -60
        self.assertEqual(int(mm.mark_to_market_pnl("p1", 15.0)), -60)
        r2 = mm.resell_position("p1", "consumer", qty=20, ask_price=15.0)
        self.assertEqual(int(r2.trade_pnl), -60)
        self.assertEqual(int(pos.realized_pnl), 60)  # +120 - 60 = +60

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_04_logistics_warehouse_and_spatial_arbitrage(self) -> None:
        state, bus = _make_world()
        state.world_map.add_route(
            "agri",
            "consumer",
            distance_seconds=300.0,
            capacity_per_week=100.0,
            base_freight_per_unit=2.0,
            toll_per_unit=1.0,
            controller_id="military",
            base_raid_risk=0.25,
            bidirectional=True,
        )
        embargoed_edge = state.world_map.add_route(
            "agri",
            "finance",
            distance_seconds=600.0,
            capacity_per_week=80.0,
            base_freight_per_unit=1.5,
            toll_per_unit=0.5,
            base_raid_risk=0.05,
            bidirectional=False,
        )
        embargoed_edge.embargoed = True

        planner = LogisticsPlanner(state, bus)

        # 1) 商路报价与裸奔 vs 护航对比
        q = planner.quote_route("agri", "consumer", qty=50, unit_value=20.0, escort_fee=100.0)
        self.assertTrue(q.usable)
        self.assertAlmostEqual(q.transit_weeks, 0.5)
        self.assertAlmostEqual(q.total_transport_cost, 150.0)
        self.assertAlmostEqual(q.bare_raid_risk, 0.25)
        self.assertAlmostEqual(q.escorted_raid_risk, 0.05)  # 80% 减损
        # 裸奔期望劫掠损失 = 50*20*0.25 = 250；护航期望损失 = 50 + 护航费 100 = 150 < 250
        self.assertEqual(q.recommended_mode, "escorted")

        # 2) 仓储评估
        wh = planner.assess_warehouse("trade", additional_qty=200.0)
        self.assertEqual(wh.current_physical_load, 20.0)
        self.assertEqual(wh.excess_qty, 20.0)
        self.assertGreater(wh.estimated_weekly_perishable_spoilage, 0.0)

        # 3) 发货结算（运费给贸易城邦、通行费与护航费给军事城邦）
        move, _ = planner.dispatch_shipment(
            owner_id="agri",
            origin="agri",
            destination="consumer",
            asset_id="grain",
            qty=50,
            escorted=True,
            logistics_provider_id="trade",
            escort_provider_id="military",
            escort_fee=100,
        )
        self.assertEqual(float(move.arrival_time), 300.0)
        self.assertEqual(int(state.cash_of("agri")), 1000 - 100 - 50 - 100)
        self.assertEqual(int(state.cash_of("trade")), 5100)
        self.assertEqual(int(state.cash_of("military")), 2000 + 50 + 100)

        # 4) 空间套利扫描（solve_spatial_equilibrium）
        local_prices = {"agri": 10.0, "consumer": 22.0, "finance": 30.0}
        opps = planner.scan_spatial_arbitrage(local_prices, escorted=True, escort_cost_per_unit=2.0)
        by_route = {o["route"]: o for o in opps}
        self.assertEqual(by_route["agri->consumer"]["status"], "profitable")
        self.assertGreater(float(by_route["agri->consumer"]["unit_arbitrage_margin"]), 0.0)
        self.assertEqual(by_route["consumer->agri"]["status"], "no_arbitrage")
        self.assertEqual(by_route["agri->finance"]["status"], "blocked_or_embargoed")

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_05_triparty_exclusive_distribution_and_capped_guarantee(self) -> None:
        state, bus = _make_world()
        tri = TriPartyDistributionService(state, bus)

        offer = tri.build_offer(
            trade_polis_id="trade",
            borrower_id="agri",
            lender_id="finance",
            asset_id="grain",
            loan_principal=2000,
            base_interest_rate=0.08,
            subsidized_rate_delta=0.03,
            guarantee_cap=500,
            exclusive_duration_weeks=4.0,
            exclusive_commission_rate=0.04,
            expected_distribution_volume=200,
            expected_unit_price=20.0,
            default_probability=0.05,
        )
        self.assertTrue(offer.affordable)
        self.assertAlmostEqual(offer.borrower_effective_rate, 0.05)
        self.assertEqual(int(offer.interest_subsidy_amount), 60)
        self.assertEqual(int(offer.expected_commission_income), 160)
        self.assertEqual(int(offer.expected_guarantee_loss), 25)
        self.assertEqual(int(offer.estimated_net_benefit), 75)

        # 生效协议：贴息 60 划给 finance，锁定担保金 500
        contract, _ = tri.activate_offer(offer, contract_id="tp1")
        self.assertEqual(int(state.cash_of("trade")), 4940)
        self.assertEqual(int(state.available_cash_of("trade")), 4440)
        self.assertEqual(int(state.cash_of("finance")), 8060)
        self.assertTrue(tri.is_exclusive_active("tp1"))

        # 借款方违约 800，但贸易城邦赔付严格封顶于 500
        payout = tri.call_guarantee("tp1", defaulted_amount=800)
        self.assertEqual(int(payout.paid_by_trade_polis), 500)
        self.assertEqual(int(payout.uncovered_shortfall), 300)
        self.assertEqual(int(payout.remaining_guarantee), 0)
        self.assertEqual(int(state.cash_of("trade")), 4440)
        self.assertEqual(int(state.available_cash_of("trade")), 4440)
        self.assertEqual(int(state.cash_of("finance")), 8560)

        # 超过独家期限后失效
        state.clock.advance_to(5.0 * SECONDS_PER_WEEK)
        self.assertFalse(tri.is_exclusive_active("tp1"))
        released = tri.release_contract("tp1", expired=True)
        self.assertEqual(int(released), 0)
        self.assertEqual(contract.status, "expired")

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_06_global_exchange_gating_and_direct_trade_open_from_preset(self) -> None:
        state = build_world_from_config(preset_balanced())
        bus = SettlementBus(state)
        exch = GlobalExchangeService(state, bus)

        # 仅 trade 具备 can_operate_global_exchange=True
        self.assertTrue(state.profiles[PolisId("trade")].params.can_operate_global_exchange)
        for non_trade in ("agriculture", "military", "finance", "tech"):
            self.assertFalse(state.profiles[PolisId(non_trade)].params.can_operate_global_exchange)
            with self.assertRaises(PermissionError):
                exch.open_exchange(non_trade, "grain")
            with self.assertRaises(PermissionError):
                exch.clear_and_settle(non_trade, "grain", [])

        # trade 可合法开设并撮合全图集中交易所
        listing = exch.open_exchange("trade", "grain")
        self.assertEqual(listing["broker_id"], PolisId("trade"))
        orders = [
            Order("b1", "finance", "buy", price=20.0, qty=30),
            Order("b2", "tech", "buy", price=18.0, qty=20),
            Order("s1", "agriculture", "sell", price=16.0, qty=40),
        ]
        report = exch.clear_and_settle("trade", "grain", orders, commission_rate=0.02, batch_id="preset_b1")
        self.assertTrue(report.cleared)
        self.assertEqual(report.total_volume, 40.0)
        self.assertGreater(int(report.total_commission), 0)

        # 双边直接贸易对任意城邦（如 agriculture 与 military）保持 100% 零佣金开放
        trade_cash_before = int(state.cash_of("trade"))
        direct = settle_direct_trade(
            state,
            bus,
            buyer_id="military",
            seller_id="agriculture",
            asset_id="grain",
            qty=10,
            unit_price=15.0,
            tx_id_prefix="preset_direct_1",
        )
        self.assertEqual(int(direct.total_payment), 150)
        self.assertEqual(int(state.cash_of("trade")), trade_cash_before)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_07_escrow_certified_trade_clearing(self) -> None:
        state = build_world_from_config(preset_balanced())
        bus = SettlementBus(state)
        escrow = EscrowClearingService(state, bus)

        # 非贸易城邦不可提供第三方托管清算
        with self.assertRaises(PermissionError):
            escrow.open_escrow("agriculture", "finance", "military", "grain", qty=10, unit_price=15.0)

        # trade 开立托管单：锁定买方现金与卖方存货
        fin_cash_0 = int(state.cash_of("finance"))
        agri_grain_0 = state.asset_of("agriculture", "grain")
        trade_cash_0 = int(state.cash_of("trade"))

        rec = escrow.open_escrow(
            escrow_agent_id="trade",
            buyer_id="finance",
            seller_id="agriculture",
            asset_id="grain",
            qty=50,
            unit_price=20.0,
            clearing_fee_rate=0.02,
            escrow_id="esc_1",
        )
        self.assertEqual(int(rec.gross_value), 1000)
        self.assertEqual(int(rec.clearing_fee), 20)
        self.assertEqual(int(state.available_cash_of("finance")), fin_cash_0 - 1000)
        self.assertEqual(state.available_asset_of("agriculture", "grain"), agri_grain_0 - 50.0)

        # 确认交割并原子清算
        res = escrow.confirm_delivery_and_settle("esc_1")
        self.assertEqual(int(res.seller_net), 980)
        self.assertEqual(int(res.clearing_fee), 20)
        self.assertEqual(int(state.cash_of("finance")), fin_cash_0 - 1000)
        self.assertEqual(int(state.available_cash_of("finance")), fin_cash_0 - 1000)
        self.assertEqual(int(state.cash_of("trade")), trade_cash_0 + 20)
        self.assertEqual(state.asset_of("agriculture", "grain"), agri_grain_0 - 50.0)
        self.assertEqual(state.available_asset_of("agriculture", "grain"), agri_grain_0 - 50.0)

        # 取消托管单应原样解锁且无资金/资产划转
        escrow.open_escrow("trade", "tech", "agriculture", "grain", qty=20, unit_price=18.0, escrow_id="esc_2")
        escrow.cancel_escrow("esc_2")
        self.assertEqual(state.available_asset_of("agriculture", "grain"), agri_grain_0 - 50.0)
        self.assertEqual(int(state.profiles[PolisId("tech")].locked_cash), 0)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)

    def test_08_multihop_hub_routing_when_direct_embargoed(self) -> None:
        state = build_world_from_config(preset_balanced())
        bus = SettlementBus(state)
        planner = LogisticsPlanner(state, bus)

        # agriculture -> military 直达商路被禁运，通过 trade 枢纽中转连通
        direct_edge = state.world_map.add_route(
            "agriculture",
            "military",
            distance_seconds=300.0,
            capacity_per_week=100.0,
            base_freight_per_unit=2.0,
            bidirectional=False,
        )
        direct_edge.embargoed = True

        state.world_map.add_route(
            "agriculture",
            "trade",
            distance_seconds=240.0,
            capacity_per_week=120.0,
            base_freight_per_unit=1.5,
            toll_per_unit=0.5,
            controller_id="finance",
            base_raid_risk=0.05,
        )
        state.world_map.add_route(
            "trade",
            "military",
            distance_seconds=360.0,
            capacity_per_week=80.0,
            base_freight_per_unit=2.0,
            toll_per_unit=0.0,
            base_raid_risk=0.10,
        )

        # 非枢纽城邦（finance）不可提供多跳贸易枢纽中转
        with self.assertRaises(PermissionError):
            planner.quote_multihop_hub_route("agriculture", "finance", "military", qty=40, unit_value=20.0)

        # trade 枢纽中转报价
        q = planner.quote_multihop_hub_route(
            origin="agriculture",
            hub_id="trade",
            destination="military",
            qty=40,
            unit_value=20.0,
            hub_margin_rate=0.03,
        )
        self.assertFalse(q.direct_route_usable)
        self.assertTrue(q.hub_route_usable)
        self.assertAlmostEqual(q.combined_transit_weeks, 1.0)  # (240 + 360) / 600
        self.assertAlmostEqual(q.combined_freight_and_toll, 160.0)  # 40*(1.5+0.5) + 40*2.0
        self.assertEqual(int(q.hub_margin_fee), 24)  # 40 * 20 * 0.03
        self.assertEqual(q.combined_capacity_per_week, 80.0)

        # 发起两段联运并校验账本守恒
        agri_cash_0 = int(state.cash_of("agriculture"))
        trade_cash_0 = int(state.cash_of("trade"))
        fin_cash_0 = int(state.cash_of("finance"))

        moves, _ = planner.dispatch_multihop_via_hub(
            owner_id="agriculture",
            origin="agriculture",
            hub_id="trade",
            destination="military",
            asset_id="grain",
            qty=40,
            unit_value=20.0,
            hub_margin_rate=0.03,
        )
        self.assertEqual(len(moves), 2)
        self.assertEqual(float(moves[0].arrival_time), 240.0)
        self.assertEqual(float(moves[1].depart_time), 240.0)
        self.assertEqual(float(moves[1].arrival_time), 600.0)

        # agriculture 付运费(60+80)+枢纽费(24)+过境费(20) = 184
        self.assertEqual(int(state.cash_of("agriculture")), agri_cash_0 - 184)
        self.assertEqual(int(state.cash_of("trade")), trade_cash_0 + 164)
        self.assertEqual(int(state.cash_of("finance")), fin_cash_0 + 20)

        ok, msg = state.verify_all_conservation()
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
