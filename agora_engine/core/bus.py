"""统一事件与结算总线（SettlementBus：不同工具之间的“通用语言”）。

工作机制：
1. 任何工具（拍卖、精算、战争模型、生产模型、合同模板）都不直接修改 WorldState。
2. 它们只输出标准化的 Effect（结算指令）或发布 WorldEvent（世界事件）。
3. SettlementBus 是全引擎唯一的写入入口：
   - 对一批 Effect 先做前置校验（资金/实物是否足够、资产是否已注册、交易号是否重复），再原子执行；
   - 发布 WorldEvent 时，自动把同一个事件广播给所有订阅该事件的模块（如财产险 + 债券险），收集它们生成的全部结算指令并统一清算入账。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..models.credit import Claim, liquidate_cash
from .schema import AssetId, Gold, PolisId, SimTime, to_gold
from .world_state import WorldState


# --- 标准结算指令（Canonical Effects）---

@dataclass(frozen=True)
class Effect:
    tx_id: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class CashTransferEffect(Effect):
    payer_id: PolisId = PolisId("")
    payee_id: PolisId = PolisId("")
    amount: Gold = Gold(0)
    use_locked: bool = False  # True 仅用于托管/保证金正式解冻交割


@dataclass(frozen=True)
class SystemCashEffect(Effect):
    polis_id: PolisId = PolisId("")
    delta: int = 0  # >0 系统注资/外部收益，<0 系统回收（运费等）
    use_locked: bool = False


@dataclass(frozen=True)
class AssetTransferEffect(Effect):
    sender_id: PolisId = PolisId("")
    receiver_id: PolisId = PolisId("")
    asset_id: AssetId = AssetId("")
    qty: float = 0.0
    use_locked: bool = False  # True 仅用于寄售/托管已锁定货物的正式交割


@dataclass(frozen=True)
class ProduceOrConsumeEffect(Effect):
    polis_id: PolisId = PolisId("")
    asset_id: AssetId = AssetId("")
    delta: float = 0.0  # >0 生产，<0 消费/损耗


@dataclass(frozen=True)
class LoanIssueEffect(Effect):
    lender_id: PolisId = PolisId("")
    borrower_id: PolisId = PolisId("")
    principal: Gold = Gold(0)


@dataclass(frozen=True)
class LoanRepayEffect(Effect):
    borrower_id: PolisId = PolisId("")
    lender_id: PolisId = PolisId("")
    principal_paid: Gold = Gold(0)
    interest_paid: Gold = Gold(0)


# --- 标准世界事件（Canonical World Events）---

@dataclass(frozen=True)
class WorldEvent:
    event_type: str
    time: SimTime
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class SettlementResult:
    applied_count: int
    skipped_idempotent: int
    notes: list[str] = field(default_factory=list)


EventHandler = Callable[[WorldState, WorldEvent], list[Effect]]


class SettlementBus:
    """全引擎唯一的结算与事件总线。"""

    def __init__(self, state: WorldState) -> None:
        self.state = state
        self._subscribers: dict[str, list[EventHandler]] = {}
        self._processed_effect_ids: set[str] = set()
        self.event_log: list[WorldEvent] = []

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        self._subscribers.setdefault(event_type, []).append(handler)

    def apply_effects(self, effects: list[Effect]) -> SettlementResult:
        """原子批处理：先对整批非幂等指令做全量余额/锁定/库存预检（all-or-nothing），全部合法后再统一写入。"""
        pending: list[Effect] = []
        skipped = 0
        seen_in_batch: set[str] = set()
        for eff in effects:
            if eff.tx_id is not None:
                if eff.tx_id in self._processed_effect_ids or eff.tx_id in seen_in_batch:
                    skipped += 1
                    continue
                seen_in_batch.add(eff.tx_id)
            pending.append(eff)

        # --- 阶段 1：整批前置模拟预检（防止半笔成交或挪用 locked_cash / locked_assets） ---
        sim_cash: dict[str, float] = {pid: b.cash() for pid, b in self.state.accounting.books.items()}
        sim_locked_cash: dict[str, int] = {str(pid): int(p.locked_cash) for pid, p in self.state.profiles.items()}
        sim_assets: dict[tuple[str, str], float] = {
            (str(pid), str(aid)): qty for (pid, aid), qty in self.state._inventory.items()
        }
        sim_locked_assets: dict[tuple[str, str], float] = {
            (str(pid), str(aid)): qty
            for pid, p in self.state.profiles.items()
            for aid, qty in p.locked_assets.items()
        }

        for eff in pending:
            if isinstance(eff, CashTransferEffect):
                amt = int(eff.amount)
                if amt < 0:
                    raise ValueError("转账金额不能为负")
                if amt > 0:
                    p_key = str(eff.payer_id)
                    avail = sim_cash[p_key] if eff.use_locked else (sim_cash[p_key] - sim_locked_cash.get(p_key, 0))
                    if avail + 1e-9 < amt:
                        raise ValueError(f"{eff.payer_id} 可用现金不足：需要 {amt}，可用 {avail:.0f}（总现金 {sim_cash[p_key]:.0f}，锁定 {sim_locked_cash.get(p_key, 0)}）")
                    sim_cash[p_key] -= amt
                    sim_cash[str(eff.payee_id)] += amt
            elif isinstance(eff, SystemCashEffect):
                p_key = str(eff.polis_id)
                if eff.delta < 0:
                    need = -eff.delta
                    avail = sim_cash[p_key] if eff.use_locked else (sim_cash[p_key] - sim_locked_cash.get(p_key, 0))
                    if avail + 1e-9 < need:
                        raise ValueError(f"{eff.polis_id} 可用现金不足：需要 {need}，可用 {avail:.0f}")
                sim_cash[p_key] += eff.delta
            elif isinstance(eff, AssetTransferEffect):
                qty = float(self.state.assets.normalize_qty(eff.asset_id, eff.qty))
                s_key = (str(eff.sender_id), str(eff.asset_id))
                r_key = (str(eff.receiver_id), str(eff.asset_id))
                cur = sim_assets.get(s_key, 0.0)
                locked = 0.0 if eff.use_locked else sim_locked_assets.get(s_key, 0.0)
                avail = cur - locked
                if avail + 1e-9 < qty:
                    raise ValueError(f"{eff.sender_id} 可用 {eff.asset_id} 不足：需要 {qty}，可用 {avail}（总计 {cur}，锁定 {locked}）")
                sim_assets[s_key] = cur - qty
                sim_assets[r_key] = sim_assets.get(r_key, 0.0) + qty
            elif isinstance(eff, ProduceOrConsumeEffect):
                k = (str(eff.polis_id), str(eff.asset_id))
                cur = sim_assets.get(k, 0.0)
                if cur + eff.delta < -1e-9:
                    raise ValueError(f"{eff.polis_id} 的 {eff.asset_id} 消耗超限：现有 {cur}，试图变化 {eff.delta}")
                sim_assets[k] = max(0.0, cur + eff.delta)
            elif isinstance(eff, LoanIssueEffect):
                l_key = str(eff.lender_id)
                amt = int(eff.principal)
                avail = sim_cash[l_key] - sim_locked_cash.get(l_key, 0)
                if avail + 1e-9 < amt:
                    raise ValueError(f"{eff.lender_id} 放款可用现金不足：需要 {amt}，可用 {avail:.0f}")
                sim_cash[l_key] -= amt
                sim_cash[str(eff.borrower_id)] += amt
            elif isinstance(eff, LoanRepayEffect):
                b_key = str(eff.borrower_id)
                tot = int(eff.principal_paid) + int(eff.interest_paid)
                avail = sim_cash[b_key] - sim_locked_cash.get(b_key, 0)
                if avail + 1e-9 < tot:
                    raise ValueError(f"{eff.borrower_id} 还款可用现金不足：需要 {tot}，可用 {avail:.0f}")
                sim_cash[b_key] -= tot
                sim_cash[str(eff.lender_id)] += tot
            else:
                raise TypeError(f"不支持的结算指令类型: {type(eff)}")

        # --- 阶段 2：预检全部通过，原子写入账本 ---
        applied = 0
        notes: list[str] = []
        for eff in pending:
            if isinstance(eff, CashTransferEffect):
                amt = int(eff.amount)
                if amt > 0:
                    payer_book = self.state.accounting.books[str(eff.payer_id)]
                    payee_book = self.state.accounting.books[str(eff.payee_id)]
                    payer_book.ledger.book(debit=[("equity", amt)], credit=[("cash", amt)], text=eff.reason or "支付")
                    payee_book.ledger.book(debit=[("cash", amt)], credit=[("equity", amt)], text=eff.reason or "收款")
                    notes.append(f"现金 {eff.payer_id} -> {eff.payee_id}: {amt} ({eff.reason})")
            elif isinstance(eff, SystemCashEffect):
                book = self.state.accounting.books[str(eff.polis_id)]
                if eff.delta > 0:
                    book.ledger.book(debit=[("cash", eff.delta)], credit=[("equity", eff.delta)], text=eff.reason or "系统流入")
                elif eff.delta < 0:
                    book.ledger.book(debit=[("equity", -eff.delta)], credit=[("cash", -eff.delta)], text=eff.reason or "系统回收")
                self.state.accounting._system_cash_net += eff.delta
                notes.append(f"系统现金 {eff.polis_id}: {eff.delta:+d} ({eff.reason})")
            elif isinstance(eff, AssetTransferEffect):
                qty = float(self.state.assets.normalize_qty(eff.asset_id, eff.qty))
                cur_sender = self.state.asset_of(eff.sender_id, eff.asset_id)
                cur_receiver = self.state.asset_of(eff.receiver_id, eff.asset_id)
                self.state._set_asset(eff.sender_id, eff.asset_id, cur_sender - qty)
                self.state._set_asset(eff.receiver_id, eff.asset_id, cur_receiver + qty)
                notes.append(f"资产 {eff.sender_id} -> {eff.receiver_id}: {qty:g} {eff.asset_id} ({eff.reason})")
            elif isinstance(eff, ProduceOrConsumeEffect):
                cur = self.state.asset_of(eff.polis_id, eff.asset_id)
                self.state._set_asset(eff.polis_id, eff.asset_id, max(0.0, cur + eff.delta))
                self.state._add_system_asset_delta(eff.asset_id, eff.delta)
                notes.append(f"产耗 {eff.polis_id}: {eff.delta:+g} {eff.asset_id} ({eff.reason})")
            elif isinstance(eff, LoanIssueEffect):
                self.state.accounting.issue_loan(str(eff.lender_id), str(eff.borrower_id), float(eff.principal), tx_id=eff.tx_id)
                notes.append(f"放款 {eff.lender_id} -> {eff.borrower_id}: {int(eff.principal)}")
            elif isinstance(eff, LoanRepayEffect):
                self.state.accounting.repay_loan(
                    str(eff.borrower_id),
                    str(eff.lender_id),
                    float(eff.principal_paid),
                    float(eff.interest_paid),
                    tx_id=eff.tx_id,
                )
                notes.append(
                    f"还款 {eff.borrower_id} -> {eff.lender_id}: 本金 {int(eff.principal_paid)} + 利息 {int(eff.interest_paid)}"
                )

            if eff.tx_id is not None:
                self._processed_effect_ids.add(eff.tx_id)
            applied += 1

        return SettlementResult(applied_count=applied, skipped_idempotent=skipped, notes=notes)

    def settle_claims_with_liquidation(
        self,
        payer_id: PolisId,
        claims: list[Claim],
        tx_prefix: str,
        reason: str,
    ) -> tuple[dict[str, dict[str, int]], SettlementResult]:
        """当同一付款方面临多笔到期索赔/偿付时，自动按顺位/同级比例清算并写入总账。"""
        avail = int(self.state.cash_of(payer_id))
        alloc = liquidate_cash(avail, claims)
        effects: list[Effect] = []
        for c in claims:
            paid = alloc[c.claim_id]["paid"]
            if paid > 0:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:{c.claim_id}",
                        payer_id=payer_id,
                        payee_id=PolisId(c.creditor_id),
                        amount=to_gold(paid),
                        reason=f"{reason} ({c.claim_id}，未付 {alloc[c.claim_id]['unpaid']})",
                    )
                )
        res = self.apply_effects(effects)
        return alloc, res

    def publish(self, event: WorldEvent) -> SettlementResult:
        """发布世界事件：广播给所有订阅该事件的模块，并统一结算它们产生的指令。"""
        self.event_log.append(event)
        collected: list[Effect] = []
        for handler in self._subscribers.get(event.event_type, []):
            collected.extend(handler(self.state, event))
        return self.apply_effects(collected)
