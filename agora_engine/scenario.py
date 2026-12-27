"""第一步原型：第一笔粮食交易（第 8 节）。

- 第 1 轮（基准局）：农业国 A 持有 10 单位粮食、0 现金。
  1) 卖给贸易商 B：立刻收 1,200；B 转运给 C，90 秒后收 1,450、付 100 运费，净赚 150。
  2) 直售消费国 C：立刻发运，90 秒后交货收 1,450、付 100 运费，净收 1,350。
  3) 保留粮食：不交易，保留 10 单位粮食。

- 第 2 轮（流动性反转）：只改一个条件——
  在 60 标准秒内投入 1,100 现金，可在第 90 标准秒收回 1,350（净赚 250）。
  未来应收不能提前抵账，因此直售 C 会因第 60 秒现金为 0 错过投资。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .clock import WorldClock
from .ledger import Polis, WorldLedger


class TradeChoice(str, Enum):
    SELL_TO_B = "sell_to_b"
    DIRECT_TO_C = "direct_to_c"
    HOLD = "hold"


@dataclass(frozen=True)
class ScenarioConfig:
    round_number: int = 1
    grain_qty: int = 10
    b_unit_price: int = 120          # B 即时收购单价 -> 总额 1,200
    c_unit_price: int = 145          # C 到货收购单价 -> 总额 1,450
    freight_fee: int = 100           # 运费（到货时扣除，记为系统回收/承运方支出）
    transit_seconds: float = 90.0    # 运输耗时（标准秒）
    # 第 2 轮投资机会参数
    has_investment: bool = False
    invest_deadline: float = 60.0    # 投资截止时刻（标准秒）
    invest_cost: int = 1100          # 需立即支付的现金
    invest_payout: int = 1350        # 到期收回现金（净赚 250）
    invest_payout_time: float = 90.0 # 回报到账时刻（标准秒）


class GrainTradeScenario:
    def __init__(self, round_number: int = 1, speed: float = 1.0) -> None:
        if round_number not in (1, 2):
            raise ValueError("round_number 仅支持 1 或 2")
        self.config = ScenarioConfig(
            round_number=round_number,
            has_investment=(round_number == 2),
        )
        self.clock = WorldClock(speed=speed)
        self.ledger = WorldLedger(
            [
                Polis(id="A", name="农业国 A（你）", cash=0, grain=self.config.grain_qty),
                Polis(id="B", name="贸易商 B", cash=2000, grain=0),
                Polis(id="C", name="消费国 C", cash=2000, grain=0),
            ]
        )
        self.trade_choice: TradeChoice | None = None
        self.invested: bool = False
        self.finished: bool = False

    @property
    def a(self) -> Polis:
        return self.ledger.get("A")

    @property
    def b(self) -> Polis:
        return self.ledger.get("B")

    @property
    def c(self) -> Polis:
        return self.ledger.get("C")

    def choose_trade(self, choice: TradeChoice) -> str:
        """在 t=0 做出粮食交易决策。"""
        if self.trade_choice is not None:
            raise ValueError("本轮已经做过粮食交易选择")
        self.trade_choice = choice
        cfg = self.config
        now = self.clock.now
        arrival = now + cfg.transit_seconds

        if choice == TradeChoice.SELL_TO_B:
            total_b = cfg.grain_qty * cfg.b_unit_price
            self.ledger.transfer_grain_instant(
                now, "A", "B", cfg.grain_qty, f"A 向 B 即时交付 {cfg.grain_qty} 单位粮食"
            )
            self.ledger.transfer_cash(
                now, "B", "A", total_b, f"B 支付即时买断货款 {total_b} 金币"
            )
            # B 自行发运给 C，承担运费与等待
            shipment = self.ledger.dispatch_grain(
                now, "B", "C", cfg.grain_qty, arrival, f"B 将 {cfg.grain_qty} 单位粮食发运至 C"
            )

            def settle_b_to_c() -> None:
                t = self.clock.now
                total_c = cfg.grain_qty * cfg.c_unit_price
                self.ledger.deliver_shipment(t, shipment, f"B 发运的 {cfg.grain_qty} 单位粮食抵达 C")
                self.ledger.transfer_cash(t, "C", "B", total_c, f"C 向 B 支付到货款 {total_c} 金币")
                self.ledger.system_cash_flow(
                    t, "B", -cfg.freight_fee, "freight_fee", f"B 支付运费 {cfg.freight_fee} 金币（承运方/系统回收）"
                )

            self.clock.schedule(arrival, "B 转售 C 到货结算", settle_b_to_c)
            return f"你已将 {cfg.grain_qty} 单位粮食卖给贸易商 B，立刻收到 {total_b} 金币。"

        if choice == TradeChoice.DIRECT_TO_C:
            shipment = self.ledger.dispatch_grain(
                now, "A", "C", cfg.grain_qty, arrival, f"A 直发 {cfg.grain_qty} 单位粮食至 C（预计 {arrival:.0f} 标准秒到货）"
            )

            def settle_a_to_c() -> None:
                t = self.clock.now
                total_c = cfg.grain_qty * cfg.c_unit_price
                self.ledger.deliver_shipment(t, shipment, f"A 直发的 {cfg.grain_qty} 单位粮食抵达 C")
                self.ledger.transfer_cash(t, "C", "A", total_c, f"C 向 A 支付到货款 {total_c} 金币")
                self.ledger.system_cash_flow(
                    t, "A", -cfg.freight_fee, "freight_fee", f"A 支付运费 {cfg.freight_fee} 金币（承运方/系统回收）"
                )

            self.clock.schedule(arrival, "A 直售 C 到货结算", settle_a_to_c)
            return (
                f"你已将 {cfg.grain_qty} 单位粮食直发消费国 C，当前现金 0；"
                f"预计 {cfg.transit_seconds:.0f} 标准秒后到货净收 {cfg.grain_qty * cfg.c_unit_price - cfg.freight_fee} 金币。"
            )

        return f"你选择保留全部 {cfg.grain_qty} 单位粮食，当前现金 0。"

    def can_invest(self) -> tuple[bool, str]:
        cfg = self.config
        if not cfg.has_investment:
            return False, "本轮（第 1 轮）没有额外投资机会。"
        if self.invested:
            return False, "你已经参与过该投资机会。"
        if self.clock.now > cfg.invest_deadline:
            return False, f"已超过截止时间（{cfg.invest_deadline:.0f} 标准秒），投资机会已关闭。"
        if self.a.cash < cfg.invest_cost:
            return (
                False,
                f"当前可用现金 {self.a.cash} 不足 {cfg.invest_cost}（未来应收货款不能提前抵账）。",
            )
        return True, f"可用现金 {self.a.cash} 充足，可投入 {cfg.invest_cost}，第 {cfg.invest_payout_time:.0f} 标准秒收回 {cfg.invest_payout}。"

    def take_investment(self) -> str:
        ok, reason = self.can_invest()
        if not ok:
            raise ValueError(reason)
        cfg = self.config
        now = self.clock.now
        self.invested = True
        self.ledger.system_cash_flow(
            now, "A", -cfg.invest_cost, "investment_outflow", f"A 投入限时投资项目 {cfg.invest_cost} 金币"
        )

        def settle_investment() -> None:
            t = self.clock.now
            self.ledger.system_cash_flow(
                t, "A", cfg.invest_payout, "investment_payout", f"限时投资到期，A 收回 {cfg.invest_payout} 金币（净赚 {cfg.invest_payout - cfg.invest_cost}）"
            )

        self.clock.schedule(cfg.invest_payout_time, "限时投资回报到账", settle_investment)
        return (
            f"你投入了 {cfg.invest_cost} 金币（剩余现金 {self.a.cash}），"
            f"将在第 {cfg.invest_payout_time:.0f} 标准秒收回 {cfg.invest_payout} 金币。"
        )

    def advance_to_end(self) -> list[str]:
        """推进到本轮最终结算时刻（90 标准秒）。"""
        fired = self.clock.advance_to(self.config.transit_seconds)
        self.finished = True
        return fired

    def explain_outcome(self) -> str:
        """用游戏内因果解释本轮结果。"""
        cfg = self.config
        if cfg.round_number == 1:
            if self.trade_choice == TradeChoice.SELL_TO_B:
                return (
                    "结论：在第 1 轮没有紧急用钱需求时，卖给贸易商 B 立刻拿到 1,200 金币，"
                    "但比直售 C（90 秒后净收 1,350）少赚了 150——这 150 变成了 B 承担等待与转售的利润。"
                )
            if self.trade_choice == TradeChoice.DIRECT_TO_C:
                return (
                    "结论：在没有现金流压力的情况下，直售 C 绕开了中间商，90 秒后净收 1,350，"
                    "比卖给 B（1,200）多赚 150。"
                )
            return "结论：你保留了 10 单位粮食，现金为 0，没有获得贸易收益，也保留了实物库存。"

        # 第 2 轮
        if self.trade_choice == TradeChoice.SELL_TO_B and self.invested:
            return (
                "结论：卖给 B 虽然在粮食上少赚了 150，但提前拿到的 1,200 现金让你抓住了 60 秒内的投资机会（净赚 250），"
                "最终手头 1,450 金币，反超直售 C（1,350）整整 100 金币。这就是中间商提供的“流动性价值”。"
            )
        if self.trade_choice == TradeChoice.SELL_TO_B and not self.invested:
            return (
                "结论：你卖给 B 提前拿到了 1,200 现金，但没有参与限时投资，最终只有 1,200 金币（低于直售的 1,350）。"
                "提前变现只有在“现金能派上用场”时才值回让利。"
            )
        if self.trade_choice == TradeChoice.DIRECT_TO_C:
            return (
                "结论：直售 C 虽然在 90 秒后净收 1,350，但在 60 秒投资截止前你手头现金为 0（未来应收不能提前抵账），"
                "错过了净赚 250 的投资机会；若改卖给 B 并投资，本可拿到 1,450。"
            )
        return "结论：保留粮食让你手头现金为 0，错过了限时投资，最终仍持有 10 单位粮食、0 现金。"
