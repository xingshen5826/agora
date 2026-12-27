"""第二步原型：多周粮食产耗 + 金融城邦普通贷款 + 护航与途中劫掠（第 8 节）。

核心验证目标：
1. 上一周的库存、现金、违约记录会真实影响下一周的选择。
2. 给农业国 A 增加来自金融城邦 F 的期限贷款，检验“借钱绕开中间商”何时划算、何时反而不划算。
3. 运输途中可触发劫掠，检验“雇佣军事城邦 M 护航 vs 裸奔赌运气 vs 交给贸易商 B 承担风险”的权衡。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from .clock import SECONDS_PER_WEEK, WorldClock
from .ledger import InTransitShipment, LoanContract, Polis, WorldLedger


class RouteMode(str, Enum):
    SELL_TO_B = "sell_to_b"              # 卖给贸易商 B（即时收钱，无运输风险）
    DIRECT_UNESCORTED = "direct_bare"    # 直售 C（无护航，省护航费，可能遇劫）
    DIRECT_ESCORTED = "direct_escort"    # 直售 C（雇军事城邦 M 护航，免于被劫）
    HOLD = "hold"                        # 本周不卖，留作库存


class RaidResponse(str, Enum):
    PAY_TOLL = "pay_toll"        # 付过路费保货（若现金不够则只能强闯）
    FORCE_THROUGH = "force"      # 强行突破，损失部分在途粮食


@dataclass
class Step2Config:
    # 生产与消费（每周）
    a_weekly_production: int = 10
    a_weekly_consumption: int = 4
    c_weekly_consumption: int = 6

    # 价格与物流
    b_unit_price: int = 120
    c_unit_price_normal: int = 145
    c_unit_price_shortage: int = 165   # C 库存吃紧（< 6）时愿意出更高价
    freight_fee: int = 100
    escort_fee: int = 120              # 支付给军事城邦 M
    transit_seconds: float = 90.0

    # 金融城邦 F 贷款（利率区间 8% - 15%）
    loan_principal: int = 1100
    loan_rate_normal: float = 0.10     # 信用良好：10%（利息 110）
    loan_rate_risky: float = 0.15      # 曾违约：15%（利息 165）
    loan_duration: float = 120.0       # 到期时间（标准秒），晚于到货 90s，给正常回款留窗口

    # 限时投资机会（每周前 60s 内）
    invest_cost: int = 1100
    invest_payout: int = 1350          # 净赚 250
    invest_payout_delay: float = 90.0

    # 途中劫掠（t_start + 45s 发生）
    raid_time_offset: float = 45.0
    raid_toll: int = 220               # 过路费
    raid_grain_loss: int = 4           # 强闯损失粮食


@dataclass
class PendingRaid:
    week: int
    shipment: InTransitShipment
    toll: int
    grain_loss: int
    resolved: bool = False


class Step2World:
    """支持多周连续推进的第二步沙盒世界。"""

    def __init__(self, speed: float = 1.0, raid_enabled: bool = True) -> None:
        self.cfg = Step2Config()
        self.clock = WorldClock(speed=speed)
        self.raid_enabled = raid_enabled
        self.week: int = 1
        self.week_start_time: float = 0.0
        self.ledger = WorldLedger(
            [
                Polis(id="A", name="农业国 A（你）", cash=0, grain=10),
                Polis(id="B", name="贸易商 B", cash=3000, grain=0),
                Polis(id="C", name="消费国 C", cash=4000, grain=6),
                Polis(id="F", name="金融城邦 F", cash=5000, grain=0),
                Polis(id="M", name="军事城邦 M", cash=1000, grain=0),
            ]
        )
        self.a_has_defaulted: bool = False
        self.current_week_loan: LoanContract | None = None
        self.current_week_invested: bool = False
        self.current_week_route: RouteMode | None = None
        self.pending_raid: PendingRaid | None = None
        self.week_notes: list[str] = []

    @property
    def a(self) -> Polis:
        return self.ledger.get("A")

    @property
    def b(self) -> Polis:
        return self.ledger.get("B")

    @property
    def c(self) -> Polis:
        return self.ledger.get("C")

    @property
    def f(self) -> Polis:
        return self.ledger.get("F")

    @property
    def m(self) -> Polis:
        return self.ledger.get("M")

    def current_c_unit_price(self) -> int:
        return self.cfg.c_unit_price_shortage if self.c.grain < self.cfg.c_weekly_consumption else self.cfg.c_unit_price_normal

    def current_loan_rate(self) -> float:
        return self.cfg.loan_rate_risky if self.a_has_defaulted else self.cfg.loan_rate_normal

    def current_loan_interest(self) -> int:
        return int(round(self.cfg.loan_principal * self.current_loan_rate()))

    def take_loan(self) -> str:
        """向金融城邦 F 借一笔期限贷款。"""
        if self.current_week_loan is not None:
            raise ValueError("本周已申请过贷款")
        now = self.clock.now
        principal = self.cfg.loan_principal
        interest = self.current_loan_interest()
        due_time = self.week_start_time + self.cfg.loan_duration
        loan = self.ledger.issue_loan(
            now,
            "F",
            "A",
            principal,
            interest,
            due_time,
            f"F 向 A 发放贷款 {principal} 金币（整期利率 {self.current_loan_rate()*100:.0f}%，到期应还 {principal + interest}）",
        )
        self.current_week_loan = loan

        def on_due() -> None:
            ok, paid, shortfall = self.ledger.settle_loan(self.clock.now, loan)
            if not ok:
                self.a_has_defaulted = True
                self.week_notes.append(f"贷款 {loan.loan_id} 违约（实还 {paid}，欠 {shortfall}），下周 F 将提高你的利率至 15%！")
            else:
                self.week_notes.append(f"贷款 {loan.loan_id} 已按期全额还清（{paid} 金币）。")

        self.clock.schedule(due_time, f"贷款 {loan.loan_id} 到期还款", on_due)
        return f"已从金融城邦 F 借入 {principal} 金币，t={due_time:.0f}s 到期应还 {principal + interest} 金币。"

    def take_investment(self) -> str:
        """参与本周限时投资（投入 1,100，90s 后收回 1,350）。"""
        if self.current_week_invested:
            raise ValueError("本周已参与过限时投资")
        if self.a.cash < self.cfg.invest_cost:
            raise ValueError(f"现金不足：需要 {self.cfg.invest_cost}，当前 {self.a.cash}")
        now = self.clock.now
        payout_time = self.week_start_time + self.cfg.invest_payout_delay
        self.current_week_invested = True
        self.ledger.system_cash_flow(
            now, "A", -self.cfg.invest_cost, "investment_outflow", f"A 投入限时投资 {self.cfg.invest_cost} 金币"
        )

        def on_payout() -> None:
            self.ledger.system_cash_flow(
                self.clock.now,
                "A",
                self.cfg.invest_payout,
                "investment_payout",
                f"限时投资到期，A 收回 {self.cfg.invest_payout} 金币（净赚 {self.cfg.invest_payout - self.cfg.invest_cost}）",
            )

        self.clock.schedule(payout_time, "限时投资到期回款", on_payout)
        return f"已投入 {self.cfg.invest_cost} 金币，将于 t={payout_time:.0f}s 收回 {self.cfg.invest_payout} 金币。"

    def choose_trade(self, mode: RouteMode, qty: int | None = None) -> str:
        """决定本周如何处理粮食。默认出售全部可用粮食（保留 0 或指定数量）。"""
        if self.current_week_route is not None:
            raise ValueError("本周已决定过粮食销售方案")
        self.current_week_route = mode
        now = self.clock.now
        arrival = self.week_start_time + self.cfg.transit_seconds

        if mode == RouteMode.HOLD:
            return f"本周选择保留全部 {self.a.grain} 单位粮食。"

        sell_qty = self.a.grain if qty is None else min(qty, self.a.grain)
        if sell_qty <= 0:
            return "当前没有可出售的粮食，转为保留。"

        c_price = self.current_c_unit_price()

        if mode == RouteMode.SELL_TO_B:
            total_b = sell_qty * self.cfg.b_unit_price
            self.ledger.transfer_grain_instant(now, "A", "B", sell_qty, f"A 向 B 即时出售 {sell_qty} 单位粮食")
            self.ledger.transfer_cash(now, "B", "A", total_b, f"B 支付买断款 {total_b} 金币")
            shipment = self.ledger.dispatch_grain(
                now, "B", "C", sell_qty, arrival, f"B 自行发运 {sell_qty} 单位粮食至 C（B 承担运输与护航）", escorted=True
            )

            def settle_b() -> None:
                t = self.clock.now
                self.ledger.deliver_shipment(t, shipment, f"B 的 {shipment.qty} 单位粮食抵达 C")
                self.ledger.transfer_cash(t, "C", "B", shipment.qty * c_price, f"C 向 B 支付货款 {shipment.qty * c_price} 金币")
                self.ledger.system_cash_flow(t, "B", -self.cfg.freight_fee, "freight_fee", f"B 支付运费 {self.cfg.freight_fee} 金币")

            self.clock.schedule(arrival, "B 转售 C 到货结算", settle_b)
            return f"已向贸易商 B 卖出 {sell_qty} 单位粮食，立刻收到 {total_b} 金币。"

        # 直售 C（可选护航）
        escorted = mode == RouteMode.DIRECT_ESCORTED
        if escorted:
            if self.a.cash < self.cfg.escort_fee:
                raise ValueError(f"雇佣军事城邦 M 护航需预付 {self.cfg.escort_fee} 现金，当前现金 {self.a.cash} 不足（可先向 F 贷款）。")
            self.ledger.transfer_cash(now, "A", "M", self.cfg.escort_fee, f"A 预付军事城邦 M 护航费 {self.cfg.escort_fee} 金币")

        shipment = self.ledger.dispatch_grain(
            now,
            "A",
            "C",
            sell_qty,
            arrival,
            f"A 直发 {sell_qty} 单位粮食至 C（{'军事护航' if escorted else '无护航'}，预计 t={arrival:.0f}s 到货）",
            escorted=escorted,
        )

        # 途中劫掠检查（仅无护航且开启劫掠时）
        if self.raid_enabled and not escorted:
            raid_time = self.week_start_time + self.cfg.raid_time_offset

            def trigger_raid() -> None:
                self.pending_raid = PendingRaid(
                    week=self.week,
                    shipment=shipment,
                    toll=self.cfg.raid_toll,
                    grain_loss=min(self.cfg.raid_grain_loss, shipment.qty),
                )
                self.week_notes.append(
                    f"警报！t={self.clock.now:.0f}s 无护航商队遭遇劫掠：可付过路费 {self.cfg.raid_toll}，或强闯损失 {self.pending_raid.grain_loss} 单位粮食。"
                )

            self.clock.schedule(raid_time, "商队途中遭遇劫掠", trigger_raid)

        def settle_a() -> None:
            t = self.clock.now
            # 若劫掠未处理，默认按强闯处理
            if self.pending_raid and not self.pending_raid.resolved:
                self.resolve_raid(RaidResponse.FORCE_THROUGH)
            delivered_qty = shipment.qty
            self.ledger.deliver_shipment(t, shipment, f"A 直发的 {delivered_qty} 单位粮食抵达 C")
            if delivered_qty > 0:
                self.ledger.transfer_cash(t, "C", "A", delivered_qty * c_price, f"C 向 A 支付货款 {delivered_qty * c_price} 金币（单价 {c_price}）")
            if self.a.cash >= self.cfg.freight_fee:
                self.ledger.system_cash_flow(t, "A", -self.cfg.freight_fee, "freight_fee", f"A 支付运费 {self.cfg.freight_fee} 金币")

        self.clock.schedule(arrival, "A 直售 C 到货结算", settle_a)
        return (
            f"已直发 {sell_qty} 单位粮食至 C（单价 {c_price}，{'已雇 M 护航' if escorted else '无护航'}），"
            f"预计 t={arrival:.0f}s 到货。"
        )

    def resolve_raid(self, response: RaidResponse) -> str:
        """处理途中劫掠事件。"""
        if not self.pending_raid or self.pending_raid.resolved:
            raise ValueError("当前没有待处理的劫掠事件")
        raid = self.pending_raid
        t = self.clock.now
        if response == RaidResponse.PAY_TOLL:
            if self.a.cash < raid.toll:
                # 现金不足被迫强闯
                lost = self.ledger.lose_in_transit_grain(
                    t, raid.shipment, raid.grain_loss, f"A 现金不足 {raid.toll} 无法交过路费，被迫强闯损失 {raid.grain_loss} 单位在途粮食"
                )
                raid.resolved = True
                return f"现金不足 {raid.toll}，被迫强闯，损失了 {lost} 单位粮食（剩余 {raid.shipment.qty} 单位继续运往 C）。"
            self.ledger.system_cash_flow(t, "A", -raid.toll, "raid_toll", f"A 支付劫掠过路费 {raid.toll} 金币，保全全部在途粮食")
            raid.resolved = True
            return f"已支付过路费 {raid.toll} 金币，商队平安放行。"

        lost = self.ledger.lose_in_transit_grain(
            t, raid.shipment, raid.grain_loss, f"A 商队强行突破劫掠，损失 {raid.grain_loss} 单位在途粮食"
        )
        raid.resolved = True
        return f"商队强行突破，损失 {lost} 单位粮食，剩余 {raid.shipment.qty} 单位继续运往 C。"

    def advance_to_raid_or_week_end(self) -> str:
        """推进时间：如果半路有劫掠则停在劫掠点等待玩家抉择，否则直接结算到本周结束。"""
        raid_time = self.week_start_time + self.cfg.raid_time_offset
        if self.raid_enabled and self.current_week_route == RouteMode.DIRECT_UNESCORTED and self.clock.now < raid_time:
            self.clock.advance_to(raid_time)
            if self.pending_raid and not self.pending_raid.resolved:
                return "RAID_PENDING"
        return self.finish_week()

    def finish_week(self) -> str:
        """推进到本周结束（t_start + 600s），结算所有到货、回款、贷款到期以及本周产耗。"""
        week_end = self.week_start_time + SECONDS_PER_WEEK
        self.clock.advance_to(week_end)

        # 周末粮食生产与消费
        self.ledger.consume_grain(week_end, "A", self.cfg.a_weekly_consumption, f"第 {self.week} 周末 A 人口消耗 {self.cfg.a_weekly_consumption} 单位粮食")
        self.ledger.produce_grain(week_end, "A", self.cfg.a_weekly_production, f"第 {self.week} 周末 A 农田新产 {self.cfg.a_weekly_production} 单位粮食")
        c_short = self.ledger.consume_grain(week_end, "C", self.cfg.c_weekly_consumption, f"第 {self.week} 周末 C 人口消耗 {self.cfg.c_weekly_consumption} 单位粮食")
        if c_short > 0:
            self.week_notes.append(f"消费国 C 出现粮食缺口 {c_short} 单位，下周 C 收购价将涨至 {self.cfg.c_unit_price_shortage}！")

        # 准备下一周
        self.week += 1
        self.week_start_time = week_end
        self.current_week_loan = None
        self.current_week_invested = False
        self.current_week_route = None
        self.pending_raid = None
        return "WEEK_FINISHED"
