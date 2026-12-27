"""多主体复式总账适配层（基于 abcFinance · Apache-2.0）。

解决 T01 与第 3.3 节的全部会计要求：
- 每个城邦拥有独立的 abcFinance.Ledger（资产：现金、应收贷款、存货；负债：应付贷款；权益：净资产；损益：利息收入、利息支出、债务豁免损益、减值准备）。
- 跨城邦交易原子入账，支持幂等交易号（重复发送同一笔还款指令不会二次扣款）。
- 严格区分“债权人单方计提减值”与“双方正式豁免债务”：单方减值绝不抹去债务人应付余额。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from abcFinance import Ledger


def _signed_balance(ledger: Ledger, account: str, normal_side: str) -> float:
    side, amount = ledger.get_balance(account)
    side_name = getattr(side, "name", str(side)).upper()
    if amount == 0:
        return 0.0
    return float(amount) if side_name == normal_side else -float(amount)


@dataclass
class PolisBook:
    polis_id: str
    name: str
    ledger: Ledger

    def cash(self) -> float:
        return _signed_balance(self.ledger, "cash", "DEBIT")

    def loans_receivable(self) -> float:
        return _signed_balance(self.ledger, "loans_receivable", "DEBIT")

    def impairment_allowance(self) -> float:
        return _signed_balance(self.ledger, "impairment_allowance", "CREDIT")

    def loans_payable(self) -> float:
        return _signed_balance(self.ledger, "loans_payable", "CREDIT")

    def equity(self) -> float:
        return _signed_balance(self.ledger, "equity", "CREDIT")

    def net_worth(self) -> float:
        """实时净资产 = 总资产（扣减值准备后） - 总负债。"""
        assets = self.cash() + self.loans_receivable() - self.impairment_allowance()
        liabilities = self.loans_payable()
        return assets - liabilities

    def snapshot(self) -> dict[str, float]:
        return {
            "cash": self.cash(),
            "loans_receivable": self.loans_receivable(),
            "impairment_allowance": self.impairment_allowance(),
            "loans_payable": self.loans_payable(),
            "net_worth": self.net_worth(),
        }


class MultiPolisAccounting:
    """跨城邦复式总账管理器（封装 abcFinance.Ledger）。"""

    def __init__(self) -> None:
        self.books: dict[str, PolisBook] = {}
        self.processed_tx_ids: set[str] = set()
        self.journal: list[dict[str, Any]] = []
        self._initial_world_cash: float = 0.0
        self._system_cash_net: float = 0.0

    def register_polis(self, polis_id: str, name: str, initial_cash: float = 0.0) -> PolisBook:
        if polis_id in self.books:
            raise ValueError(f"城邦 {polis_id} 已存在")
        ledger = Ledger()
        ledger.make_asset_accounts(["cash", "loans_receivable"])
        ledger.make_liability_accounts(["loans_payable", "impairment_allowance"])
        ledger.make_flow_accounts(
            ["interest_income", "interest_expense", "debt_forgiveness_gain", "debt_forgiveness_loss", "impairment_loss"]
        )
        if initial_cash > 0:
            ledger.book(debit=[("cash", initial_cash)], credit=[("equity", initial_cash)], text="期初建账")
        self._initial_world_cash += initial_cash
        book = PolisBook(polis_id=polis_id, name=name, ledger=ledger)
        self.books[polis_id] = book
        return book

    def _check_idempotent(self, tx_id: str | None) -> bool:
        """返回 True 表示该笔交易已处理过（应直接跳过，避免重复扣款）。"""
        if tx_id is None:
            return False
        if tx_id in self.processed_tx_ids:
            return True
        self.processed_tx_ids.add(tx_id)
        return False

    def issue_loan(
        self,
        lender_id: str,
        borrower_id: str,
        principal: float,
        tx_id: str | None = None,
    ) -> bool:
        """放款：出借人现金转应收，借款人现金增、应付增，全世界现金总额不变（T01）。"""
        if self._check_idempotent(tx_id):
            return False
        lender = self.books[lender_id]
        borrower = self.books[borrower_id]
        if lender.cash() < principal:
            raise ValueError(f"{lender.name} 现金不足：需要 {principal}，现有 {lender.cash()}")

        lender.ledger.book(
            debit=[("loans_receivable", principal)],
            credit=[("cash", principal)],
            text=f"放款给 {borrower_id}",
        )
        borrower.ledger.book(
            debit=[("cash", principal)],
            credit=[("loans_payable", principal)],
            text=f"向 {lender_id} 借款",
        )
        self.journal.append({"tx_id": tx_id, "kind": "issue_loan", "from": lender_id, "to": borrower_id, "amount": principal})
        return True

    def repay_loan(
        self,
        borrower_id: str,
        lender_id: str,
        principal_paid: float,
        interest_paid: float = 0.0,
        tx_id: str | None = None,
    ) -> bool:
        """还本付息：本金冲减双方应收应付，利息记入损益；支持幂等防重（T01）。"""
        if self._check_idempotent(tx_id):
            return False
        total = principal_paid + interest_paid
        borrower = self.books[borrower_id]
        lender = self.books[lender_id]
        if borrower.cash() < total:
            raise ValueError(f"{borrower.name} 现金不足：需要 {total}，现有 {borrower.cash()}")

        if principal_paid > 0:
            borrower.ledger.book(
                debit=[("loans_payable", principal_paid)],
                credit=[("cash", principal_paid)],
                text=f"偿还 {lender_id} 本金",
            )
            lender.ledger.book(
                debit=[("cash", principal_paid)],
                credit=[("loans_receivable", principal_paid)],
                text=f"收回 {borrower_id} 本金",
            )
        if interest_paid > 0:
            borrower.ledger.book(
                debit=[("interest_expense", interest_paid)],
                credit=[("cash", interest_paid)],
                text=f"支付 {lender_id} 利息",
            )
            lender.ledger.book(
                debit=[("cash", interest_paid)],
                credit=[("interest_income", interest_paid)],
                text=f"收取 {borrower_id} 利息",
            )
        self.journal.append(
            {
                "tx_id": tx_id,
                "kind": "repay_loan",
                "from": borrower_id,
                "to": lender_id,
                "principal": principal_paid,
                "interest": interest_paid,
            }
        )
        return True

    def forgive_debt(
        self,
        lender_id: str,
        borrower_id: str,
        amount: float,
        tx_id: str | None = None,
    ) -> bool:
        """双方正式豁免债务：同时核销出借人应收与借款人应付，双方净资产一减一增，世界现金不变（T01）。"""
        if self._check_idempotent(tx_id):
            return False
        lender = self.books[lender_id]
        borrower = self.books[borrower_id]
        lender.ledger.book(
            debit=[("debt_forgiveness_loss", amount)],
            credit=[("loans_receivable", amount)],
            text=f"正式豁免 {borrower_id} 债务",
        )
        borrower.ledger.book(
            debit=[("loans_payable", amount)],
            credit=[("debt_forgiveness_gain", amount)],
            text=f"获 {lender_id} 正式豁免债务",
        )
        self.journal.append({"tx_id": tx_id, "kind": "forgive_debt", "lender": lender_id, "borrower": borrower_id, "amount": amount})
        return True

    def record_unilateral_impairment(
        self,
        lender_id: str,
        amount: float,
        tx_id: str | None = None,
    ) -> bool:
        """债权人单方计提减值：只影响债权人自身减值准备与净资产，绝不抹去债务人欠款（T01）。"""
        if self._check_idempotent(tx_id):
            return False
        lender = self.books[lender_id]
        lender.ledger.book(
            debit=[("impairment_loss", amount)],
            credit=[("impairment_allowance", amount)],
            text="单方计提信用减值准备",
        )
        self.journal.append({"tx_id": tx_id, "kind": "impairment", "lender": lender_id, "amount": amount})
        return True

    def world_cash_total(self) -> float:
        return sum(b.cash() for b in self.books.values())

    def verify_world_balance(self) -> tuple[bool, str]:
        """校验世界现金守恒 + 债权债务对称（所有应收 == 所有应付）。"""
        total_cash = self.world_cash_total()
        expected_cash = self._initial_world_cash + self._system_cash_net
        total_recv = sum(b.loans_receivable() for b in self.books.values())
        total_pay = sum(b.loans_payable() for b in self.books.values())

        cash_ok = abs(total_cash - expected_cash) < 1e-6
        debt_ok = abs(total_recv - total_pay) < 1e-6
        if cash_ok and debt_ok:
            return (
                True,
                f"复式总账校验通过（世界现金 {total_cash:.2f}，总应收 {total_recv:.2f} == 总应付 {total_pay:.2f}）",
            )
        return (
            False,
            f"复式总账异常！现金 {total_cash:.2f} vs 预期 {expected_cash:.2f}；总应收 {total_recv:.2f} vs 总应付 {total_pay:.2f}",
        )
