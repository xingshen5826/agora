"""最简账本与存量管理（第 3.3、5.2 节）。

原则：
- 现金、仓库粮食、在途粮食、贷款债权债务分开记录，禁止同一批货被重复出售。
- 普通买卖与借还款只改变货币归属；系统新增/系统回收单独记账，保证：
  期末货币 = 期初货币 + 系统新增 - 系统回收
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Polis:
    id: str
    name: str
    cash: int = 0
    grain: int = 0
    grain_shortage_total: int = 0


@dataclass
class InTransitShipment:
    shipment_id: str
    sender_id: str
    receiver_id: str
    qty: int
    depart_time: float
    arrival_time: float
    escorted: bool = False
    delivered: bool = False
    lost_qty: int = 0


@dataclass
class LoanContract:
    loan_id: str
    lender_id: str
    borrower_id: str
    principal: int
    interest: int
    issued_time: float
    due_time: float
    repaid_amount: int = 0
    status: str = "active"  # active | repaid | defaulted

    @property
    def total_due(self) -> int:
        return self.principal + self.interest

    @property
    def remaining_due(self) -> int:
        return max(0, self.total_due - self.repaid_amount)


@dataclass
class LedgerEntry:
    time: float
    kind: str
    description: str
    cash_deltas: dict[str, int] = field(default_factory=dict)
    grain_deltas: dict[str, int] = field(default_factory=dict)
    system_cash_delta: int = 0   # >0 系统注资/外部收益，<0 系统回收（如运费）
    system_grain_delta: int = 0  # >0 粮食生产，<0 粮食消费/劫掠损耗


class WorldLedger:
    def __init__(self, polises: list[Polis]) -> None:
        self.polises: dict[str, Polis] = {p.id: p for p in polises}
        self.shipments: list[InTransitShipment] = []
        self.loans: list[LoanContract] = []
        self.entries: list[LedgerEntry] = []
        self._initial_cash: int = sum(p.cash for p in polises)
        self._initial_grain: int = sum(p.grain for p in polises)
        self._shipment_seq: int = 0
        self._loan_seq: int = 0

    def get(self, polis_id: str) -> Polis:
        return self.polises[polis_id]

    def transfer_cash(self, time: float, payer_id: str, payee_id: str, amount: int, desc: str) -> None:
        if amount < 0:
            raise ValueError("金额不能为负")
        if amount == 0:
            return
        payer = self.polises[payer_id]
        payee = self.polises[payee_id]
        if payer.cash < amount:
            raise ValueError(f"{payer.name} 现金不足：需要 {amount}，现有 {payer.cash}")
        payer.cash -= amount
        payee.cash += amount
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="cash_transfer",
                description=desc,
                cash_deltas={payer_id: -amount, payee_id: amount},
            )
        )

    def system_cash_flow(self, time: float, polis_id: str, delta: int, kind: str, desc: str) -> None:
        """记录城邦与系统之间的现金流入/流出（如运费回收、投资投入与回报、劫掠过路费）。"""
        polis = self.polises[polis_id]
        if delta < 0 and polis.cash < -delta:
            raise ValueError(f"{polis.name} 现金不足：需要 {-delta}，现有 {polis.cash}")
        polis.cash += delta
        self.entries.append(
            LedgerEntry(
                time=time,
                kind=kind,
                description=desc,
                cash_deltas={polis_id: delta},
                system_cash_delta=delta,
            )
        )

    def produce_grain(self, time: float, polis_id: str, qty: int, desc: str) -> None:
        if qty <= 0:
            return
        polis = self.polises[polis_id]
        polis.grain += qty
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="grain_production",
                description=desc,
                grain_deltas={polis_id: qty},
                system_grain_delta=qty,
            )
        )

    def consume_grain(self, time: float, polis_id: str, qty: int, desc: str) -> int:
        """消费粮食；库存不足时记录缺口，不靠把负数归零凭空造粮。返回实际缺口。"""
        if qty <= 0:
            return 0
        polis = self.polises[polis_id]
        actual = min(polis.grain, qty)
        shortage = qty - actual
        polis.grain -= actual
        polis.grain_shortage_total += shortage
        note = desc if shortage == 0 else f"{desc}（库存不足！实耗 {actual}，缺口 {shortage}）"
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="grain_consumption",
                description=note,
                grain_deltas={polis_id: -actual},
                system_grain_delta=-actual,
            )
        )
        return shortage

    def transfer_grain_instant(self, time: float, sender_id: str, receiver_id: str, qty: int, desc: str) -> None:
        if qty <= 0:
            raise ValueError("粮食数量必须为正")
        sender = self.polises[sender_id]
        receiver = self.polises[receiver_id]
        if sender.grain < qty:
            raise ValueError(f"{sender.name} 粮食不足：需要 {qty}，现有 {sender.grain}")
        sender.grain -= qty
        receiver.grain += qty
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="grain_transfer",
                description=desc,
                grain_deltas={sender_id: -qty, receiver_id: qty},
            )
        )

    def dispatch_grain(
        self,
        time: float,
        sender_id: str,
        receiver_id: str,
        qty: int,
        arrival_time: float,
        desc: str,
        escorted: bool = False,
    ) -> InTransitShipment:
        """发运粮食：立刻从发件方仓库扣除，转入在途记录，避免重复出售。"""
        if qty <= 0:
            raise ValueError("发运数量必须为正")
        sender = self.polises[sender_id]
        if sender.grain < qty:
            raise ValueError(f"{sender.name} 粮食不足：需要 {qty}，现有 {sender.grain}")
        sender.grain -= qty
        self._shipment_seq += 1
        shipment = InTransitShipment(
            shipment_id=f"SHP-{self._shipment_seq:03d}",
            sender_id=sender_id,
            receiver_id=receiver_id,
            qty=qty,
            depart_time=time,
            arrival_time=arrival_time,
            escorted=escorted,
        )
        self.shipments.append(shipment)
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="grain_dispatch",
                description=desc,
                grain_deltas={sender_id: -qty},
            )
        )
        return shipment

    def lose_in_transit_grain(self, time: float, shipment: InTransitShipment, loss_qty: int, desc: str) -> int:
        """途中劫掠/损耗：扣减在途货物数量，并记录为系统粮食流出。"""
        if shipment.delivered:
            raise ValueError("已交货的货运单不能发生途中损耗")
        actual_loss = min(shipment.qty, max(0, loss_qty))
        shipment.qty -= actual_loss
        shipment.lost_qty += actual_loss
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="transit_loss",
                description=desc,
                system_grain_delta=-actual_loss,
            )
        )
        return actual_loss

    def deliver_shipment(self, time: float, shipment: InTransitShipment, desc: str) -> None:
        if shipment.delivered:
            raise ValueError(f"货运单 {shipment.shipment_id} 已完成交货，不能重复交割")
        shipment.delivered = True
        receiver = self.polises[shipment.receiver_id]
        if shipment.qty > 0:
            receiver.grain += shipment.qty
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="grain_delivery",
                description=desc,
                grain_deltas={shipment.receiver_id: shipment.qty} if shipment.qty > 0 else {},
            )
        )

    def issue_loan(
        self,
        time: float,
        lender_id: str,
        borrower_id: str,
        principal: int,
        interest: int,
        due_time: float,
        desc: str,
    ) -> LoanContract:
        """放款：出借方现金减少、借款方现金增加，同时登记债权债务，不凭空创造货币。"""
        self._loan_seq += 1
        loan = LoanContract(
            loan_id=f"LN-{self._loan_seq:03d}",
            lender_id=lender_id,
            borrower_id=borrower_id,
            principal=principal,
            interest=interest,
            issued_time=time,
            due_time=due_time,
        )
        self.transfer_cash(time, lender_id, borrower_id, principal, desc)
        self.loans.append(loan)
        return loan

    def settle_loan(self, time: float, loan: LoanContract) -> tuple[bool, int, int]:
        """到期还款：先用借款人现有现金偿付（不能透支未来收入）。返回 (是否全额还清, 实付金额, 违约欠款)。"""
        if loan.status != "active":
            return (loan.status == "repaid", 0, loan.remaining_due)
        borrower = self.polises[loan.borrower_id]
        due = loan.remaining_due
        pay = min(borrower.cash, due)
        if pay > 0:
            self.transfer_cash(
                time,
                loan.borrower_id,
                loan.lender_id,
                pay,
                f"贷款 {loan.loan_id} 到期还款 {pay} 金币（应还 {due}）",
            )
            loan.repaid_amount += pay
        shortfall = loan.remaining_due
        if shortfall == 0:
            loan.status = "repaid"
            return (True, pay, 0)
        loan.status = "defaulted"
        self.entries.append(
            LedgerEntry(
                time=time,
                kind="loan_default",
                description=f"贷款 {loan.loan_id} 违约！实还 {pay}，尚欠 {shortfall} 金币",
            )
        )
        return (False, pay, shortfall)

    def in_transit_grain(self) -> int:
        return sum(s.qty for s in self.shipments if not s.delivered)

    def verify_conservation(self) -> tuple[bool, str]:
        """校验全世界现金守恒与粮食守恒。"""
        current_cash = sum(p.cash for p in self.polises.values())
        net_system_cash = sum(e.system_cash_delta for e in self.entries)
        expected_cash = self._initial_cash + net_system_cash

        current_grain = sum(p.grain for p in self.polises.values()) + self.in_transit_grain()
        net_system_grain = sum(e.system_grain_delta for e in self.entries)
        expected_grain = self._initial_grain + net_system_grain

        cash_ok = current_cash == expected_cash
        grain_ok = current_grain == expected_grain
        if cash_ok and grain_ok:
            return (
                True,
                f"账本守恒通过（现金 {current_cash} = 期初 {self._initial_cash} + 系统净流入 {net_system_cash:+d}；"
                f"粮食 {current_grain} = 期初 {self._initial_grain} + 产耗净变 {net_system_grain:+d}）",
            )
        return (
            False,
            f"账本异常！现金 {current_cash} vs 预期 {expected_cash}；粮食 {current_grain} vs 预期 {expected_grain}",
        )
