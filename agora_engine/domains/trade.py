"""贸易城邦领域模块（Trade Polis Domain）。

核心设计原则（创始人铁律）：
- 任何城邦之间**永远允许直接贸易**，贸易城邦绝不享有强制垄断权。
- 贸易城邦只能通过提供速度、流动性（即时买断/做市）、更低物流/撮合成本、风险吸收或市场信息差来赚取佣金或价差。
- 所有现金与实物资产变动必须经由 `SettlementBus` 原子结算，不得直接篡改 `WorldState` 账本或库存。

包含五大服务模块：
1. 交易所与经纪撮合服务（ExchangeService）：封装 `clear_uniform_double_auction`，收取 `broker_fee_min..max` 区间佣金，并通过 `SettlementBus` 原子结算。
2. 寄售服务（ConsignmentService）：卖方保留资产所有权，贸易城邦代销抽佣，并具备明确的未售退回机制。
3. 做市/即时买断服务（MarketMakerService）：报出买/卖双边价差，即时向卖方支付现金提供流动性，自担库存与价格波动风险并安排转售。
4. 物流、仓储与商路规划（LogisticsPlanner）：读取 `NumericMap` 与 `compute_route_metrics` 报价耗时、运费+通行费与裸奔/护航风险对比，并通过 `solve_spatial_equilibrium` 扫描空间套利机会。
5. 三方独家经销与贴息担保助手（TriPartyDistributionService，第 4.4 节 / T07）：贸易城邦向贷款方补贴部分利息并出具封顶担保，换取有期限的独家经销权。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Literal

from ..adapters.market import (
    AuctionClearingResult,
    Fill,
    Order,
    SpatialRoute,
    clear_uniform_double_auction,
    solve_spatial_equilibrium,
)
from ..clock import SECONDS_PER_WEEK
from ..core.bus import (
    AssetTransferEffect,
    CashTransferEffect,
    Effect,
    SettlementBus,
    SettlementResult,
    SystemCashEffect,
)
from ..core.config import WorldConfig
from ..core.metrics import compute_route_metrics
from ..core.schema import (
    AssetCategory,
    AssetId,
    ContractId,
    Gold,
    PolisId,
    SimTime,
    Visibility,
    to_gold,
)
from ..core.world_map import InTransitMovement
from ..core.world_state import WorldState


def _as_polis(polis_id: str | PolisId) -> PolisId:
    return PolisId(str(polis_id))


def _as_asset(asset_id: str | AssetId) -> AssetId:
    return AssetId(str(asset_id))


def _validate_broker_fee_rate(state: WorldState, broker_id: PolisId, fee_rate: float) -> float:
    prof = state.profiles[broker_id]
    lo = prof.params.broker_fee_min
    hi = prof.params.broker_fee_max
    if fee_rate < lo - 1e-9 or fee_rate > hi + 1e-9:
        raise ValueError(
            f"经纪佣金率 {fee_rate:.4f} 超出 {broker_id} 允许区间 [{lo:.4f}, {hi:.4f}]"
        )
    return float(fee_rate)


def _require_global_exchange_capability(
    state: WorldState,
    operator_id: PolisId,
    service_name: str,
) -> None:
    """校验城邦是否具备全图集中交易所/贸易枢纽清算资质（由 DomainParams 驱动，绝不硬编码 role）。"""
    prof = state.profiles[operator_id]
    if not prof.params.can_operate_global_exchange:
        raise PermissionError(
            f"{operator_id} 不具备全图集中交易所资质 (can_operate_global_exchange=False)，无法提供{service_name}"
        )


def _lock_asset(state: WorldState, polis_id: PolisId, asset_id: AssetId, qty: float) -> None:
    prof = state.profiles[polis_id]
    prof.locked_assets[asset_id] = prof.locked_assets.get(asset_id, 0.0) + float(qty)


def _unlock_asset(state: WorldState, polis_id: PolisId, asset_id: AssetId, qty: float) -> None:
    prof = state.profiles[polis_id]
    remaining = prof.locked_assets.get(asset_id, 0.0) - float(qty)
    if remaining <= 1e-9:
        prof.locked_assets.pop(asset_id, None)
    else:
        prof.locked_assets[asset_id] = remaining


def _lock_cash(state: WorldState, polis_id: PolisId, amount: Gold) -> None:
    prof = state.profiles[polis_id]
    prof.locked_cash = to_gold(int(prof.locked_cash) + int(amount))


def _unlock_cash(state: WorldState, polis_id: PolisId, amount: Gold) -> None:
    prof = state.profiles[polis_id]
    prof.locked_cash = to_gold(max(0, int(prof.locked_cash) - int(amount)))


# =====================================================================
# 0. 直接贸易结算助手（体现核心规则：无中介费的直接双边贸易永远允许）
# =====================================================================


@dataclass(frozen=True)
class DirectTradeResult:
    buyer_id: PolisId
    seller_id: PolisId
    asset_id: AssetId
    qty: float
    unit_price: float
    total_payment: Gold
    settlement: SettlementResult


def settle_direct_trade(
    state: WorldState,
    bus: SettlementBus,
    buyer_id: str | PolisId,
    seller_id: str | PolisId,
    asset_id: str | AssetId,
    qty: float | int,
    unit_price: float,
    tx_id_prefix: str = "direct",
) -> DirectTradeResult:
    """无贸易中介参与的双边直接贸易（零佣金，永远允许）。"""
    buyer = _as_polis(buyer_id)
    seller = _as_polis(seller_id)
    aid = _as_asset(asset_id)
    if buyer == seller:
        raise ValueError("买方与卖方不能为同一城邦")
    if unit_price <= 0:
        raise ValueError(f"单价必须为正: {unit_price}")
    norm_qty = float(state.assets.normalize_qty(aid, qty))
    if norm_qty <= 0:
        raise ValueError(f"成交数量必须为正: {qty}")

    total_pay = to_gold(norm_qty * unit_price)
    if int(state.available_cash_of(buyer)) < int(total_pay):
        raise ValueError(
            f"买方 {buyer} 可用现金不足：需要 {int(total_pay)}，可用 {int(state.available_cash_of(buyer))}"
        )
    if state.available_asset_of(seller, aid) + 1e-9 < norm_qty:
        raise ValueError(
            f"卖方 {seller} 可用 {aid} 不足：需要 {norm_qty}，可用 {state.available_asset_of(seller, aid)}"
        )

    effects: list[Effect] = [
        CashTransferEffect(
            tx_id=f"{tx_id_prefix}:cash",
            payer_id=buyer,
            payee_id=seller,
            amount=total_pay,
            reason=f"直接贸易货款: {norm_qty:g} {aid}",
        ),
        AssetTransferEffect(
            tx_id=f"{tx_id_prefix}:asset",
            sender_id=seller,
            receiver_id=buyer,
            asset_id=aid,
            qty=norm_qty,
            reason=f"直接贸易交割: {norm_qty:g} {aid}",
        ),
    ]
    res = bus.apply_effects(effects)
    return DirectTradeResult(
        buyer_id=buyer,
        seller_id=seller,
        asset_id=aid,
        qty=norm_qty,
        unit_price=unit_price,
        total_payment=total_pay,
        settlement=res,
    )


# =====================================================================
# 1. 交易所与经纪撮合服务（Exchange & Brokerage Service）
# =====================================================================


@dataclass(frozen=True)
class MatchedTradeLeg:
    buyer_id: PolisId
    seller_id: PolisId
    qty: float
    price: float
    gross_value: Gold
    commission: Gold
    buyer_pays: Gold
    seller_receives: Gold


@dataclass
class ExchangeSettlementReport:
    broker_id: PolisId
    asset_id: AssetId
    cleared: bool
    clearing_price: float | None
    price_low: float | None
    price_high: float | None
    total_volume: float
    total_turnover: Gold
    commission_rate: float
    total_commission: Gold
    legs: list[MatchedTradeLeg] = field(default_factory=list)
    settlement: SettlementResult | None = None
    auction: AuctionClearingResult | None = None
    note: str = ""


class ExchangeService:
    """基于统一价双向拍卖的全图集中交易所与经纪撮合服务（要求 `can_operate_global_exchange=True`）。"""

    def __init__(self, state: WorldState, bus: SettlementBus) -> None:
        self.state = state
        self.bus = bus
        self._batch_seq = 0
        self.active_exchanges: dict[tuple[PolisId, AssetId], dict[str, object]] = {}

    def open_exchange(
        self,
        broker_id: str | PolisId,
        asset_id: str | AssetId,
    ) -> dict[str, object]:
        """开设面向全图多城邦的集中交易所挂牌市场（仅 `can_operate_global_exchange=True` 城邦可开设）。"""
        broker = _as_polis(broker_id)
        aid = _as_asset(asset_id)
        self.state.assets.get(aid)
        _require_global_exchange_capability(self.state, broker, "全图集中交易所挂牌")

        info: dict[str, object] = {
            "broker_id": broker,
            "asset_id": aid,
            "opened_at": self.state.clock.now,
            "market_info_level": self.state.profiles[broker].params.market_info_level,
        }
        self.active_exchanges[(broker, aid)] = info
        return info

    @staticmethod
    def _normalize_fills_for_indivisible(
        buy_fills: list[Fill],
        sell_fills: list[Fill],
    ) -> tuple[list[tuple[PolisId, float]], list[tuple[PolisId, float]]]:
        """若不可分资产在同价按比例分配时出现小数，则保守向下取整并对齐买卖总量。"""
        b_list = [[_as_polis(f.trader_id), float(math.floor(f.qty + 1e-9))] for f in buy_fills]
        s_list = [[_as_polis(f.trader_id), float(math.floor(f.qty + 1e-9))] for f in sell_fills]
        b_list = [x for x in b_list if x[1] > 0]
        s_list = [x for x in s_list if x[1] > 0]

        sum_b = int(sum(x[1] for x in b_list))
        sum_s = int(sum(x[1] for x in s_list))
        target = min(sum_b, sum_s)

        def _trim(side: list[list], tgt: int) -> list[tuple[PolisId, float]]:
            rem = tgt
            out: list[tuple[PolisId, float]] = []
            for pid, q in side:
                if rem <= 0:
                    break
                take = min(int(q), rem)
                if take > 0:
                    out.append((pid, float(take)))
                    rem -= take
            return out

        return _trim(b_list, target), _trim(s_list, target)

    def clear_and_settle(
        self,
        broker_id: str | PolisId,
        asset_id: str | AssetId,
        orders: list[Order],
        commission_rate: float | None = None,
        fee_payer: Literal["seller", "buyer", "split"] = "seller",
        midpoint: bool = True,
        batch_id: str | None = None,
    ) -> ExchangeSettlementReport:
        """执行统一价双向拍卖，校验全图交易所资质及全部资金与存货后经由 SettlementBus 原子结算。"""
        broker = _as_polis(broker_id)
        aid = _as_asset(asset_id)
        spec = self.state.assets.get(aid)
        _require_global_exchange_capability(self.state, broker, "全图集中交易所撮合")

        if commission_rate is None:
            rate = self.state.profiles[broker].params.broker_fee_min
        else:
            rate = _validate_broker_fee_rate(self.state, broker, commission_rate)

        if fee_payer not in ("seller", "buyer", "split"):
            raise ValueError(f"不支持的佣金承担方式: {fee_payer}")

        auction = clear_uniform_double_auction(orders, midpoint=midpoint)
        if not auction.cleared or auction.clearing_price is None or auction.total_volume <= 0:
            return ExchangeSettlementReport(
                broker_id=broker,
                asset_id=aid,
                cleared=False,
                clearing_price=auction.clearing_price,
                price_low=auction.price_low,
                price_high=auction.price_high,
                total_volume=0.0,
                total_turnover=Gold(0),
                commission_rate=rate,
                total_commission=Gold(0),
                auction=auction,
                note=auction.note,
            )

        buy_fills = [f for f in auction.fills if f.side == "buy"]
        sell_fills = [f for f in auction.fills if f.side == "sell"]

        if spec.indivisible:
            buys_norm, sells_norm = self._normalize_fills_for_indivisible(buy_fills, sell_fills)
        else:
            buys_norm = [(_as_polis(f.trader_id), float(f.qty)) for f in buy_fills if f.qty > 0]
            sells_norm = [(_as_polis(f.trader_id), float(f.qty)) for f in sell_fills if f.qty > 0]

        if not buys_norm or not sells_norm:
            return ExchangeSettlementReport(
                broker_id=broker,
                asset_id=aid,
                cleared=False,
                clearing_price=auction.clearing_price,
                price_low=auction.price_low,
                price_high=auction.price_high,
                total_volume=0.0,
                total_turnover=Gold(0),
                commission_rate=rate,
                total_commission=Gold(0),
                auction=auction,
                note="不可分资产取整后无有效整数成交量",
            )

        # 将买卖成交配对成具体交割腿
        price = auction.clearing_price
        legs: list[MatchedTradeLeg] = []
        b_idx = 0
        s_idx = 0
        b_rem = buys_norm[0][1]
        s_rem = sells_norm[0][1]

        while b_idx < len(buys_norm) and s_idx < len(sells_norm):
            buyer = buys_norm[b_idx][0]
            seller = sells_norm[s_idx][0]
            qty = min(b_rem, s_rem)
            if qty > 1e-9:
                norm_qty = float(self.state.assets.normalize_qty(aid, qty))
                gross = to_gold(norm_qty * price)
                comm = to_gold(int(gross) * rate)
                if fee_payer == "seller":
                    buyer_pays = gross
                    seller_receives = to_gold(int(gross) - int(comm))
                elif fee_payer == "buyer":
                    buyer_pays = to_gold(int(gross) + int(comm))
                    seller_receives = gross
                else:  # split
                    buyer_fee = to_gold(int(comm) / 2.0)
                    seller_fee = to_gold(int(comm) - int(buyer_fee))
                    buyer_pays = to_gold(int(gross) + int(buyer_fee))
                    seller_receives = to_gold(int(gross) - int(seller_fee))

                legs.append(
                    MatchedTradeLeg(
                        buyer_id=buyer,
                        seller_id=seller,
                        qty=norm_qty,
                        price=price,
                        gross_value=gross,
                        commission=comm,
                        buyer_pays=buyer_pays,
                        seller_receives=seller_receives,
                    )
                )
            b_rem -= qty
            s_rem -= qty
            if b_rem <= 1e-9:
                b_idx += 1
                if b_idx < len(buys_norm):
                    b_rem = buys_norm[b_idx][1]
            if s_rem <= 1e-9:
                s_idx += 1
                if s_idx < len(sells_norm):
                    s_rem = sells_norm[s_idx][1]

        # 原子前置校验：统计每个参与方的总现金支出与总资产支出，确保全批次要么全部成功，要么零写入失败
        required_cash: dict[PolisId, int] = {}
        required_asset: dict[PolisId, float] = {}
        for leg in legs:
            if leg.buyer_id != leg.seller_id:
                required_cash[leg.buyer_id] = required_cash.get(leg.buyer_id, 0) + int(leg.buyer_pays)
                required_asset[leg.seller_id] = required_asset.get(leg.seller_id, 0.0) + leg.qty
            else:
                # 自成交仅可能产生佣金支出
                if leg.buyer_id != broker:
                    required_cash[leg.buyer_id] = required_cash.get(leg.buyer_id, 0) + int(leg.commission)

        for pid, need_cash in required_cash.items():
            avail = int(self.state.available_cash_of(pid))
            if avail < need_cash:
                raise ValueError(
                    f"交易所原子校验失败：买方 {pid} 可用现金不足（需要 {need_cash}，可用 {avail}）"
                )
        for pid, need_qty in required_asset.items():
            avail_qty = self.state.available_asset_of(pid, aid)
            if avail_qty + 1e-9 < need_qty:
                raise ValueError(
                    f"交易所原子校验失败：卖方 {pid} 可用 {aid} 不足（需要 {need_qty}，可用 {avail_qty}）"
                )

        self._batch_seq += 1
        bid_str = batch_id or f"b{self._batch_seq}"
        effects: list[Effect] = []

        for i, leg in enumerate(legs):
            if leg.buyer_id != leg.seller_id:
                if int(leg.seller_receives) > 0:
                    effects.append(
                        CashTransferEffect(
                            tx_id=f"exch:{bid_str}:leg{i}:net",
                            payer_id=leg.buyer_id,
                            payee_id=leg.seller_id,
                            amount=leg.seller_receives,
                            reason=f"交易所成交货款({aid} x {leg.qty:g} @ {price})",
                        )
                    )
                if int(leg.commission) > 0 and leg.buyer_id != broker:
                    effects.append(
                        CashTransferEffect(
                            tx_id=f"exch:{bid_str}:leg{i}:fee",
                            payer_id=leg.buyer_id,
                            payee_id=broker,
                            amount=leg.commission,
                            reason=f"交易所经纪佣金({rate*100:.2f}%)",
                        )
                    )
                effects.append(
                    AssetTransferEffect(
                        tx_id=f"exch:{bid_str}:leg{i}:asset",
                        sender_id=leg.seller_id,
                        receiver_id=leg.buyer_id,
                        asset_id=aid,
                        qty=leg.qty,
                        reason=f"交易所实物交割({aid} x {leg.qty:g})",
                    )
                )
            elif int(leg.commission) > 0 and leg.buyer_id != broker:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"exch:{bid_str}:leg{i}:fee",
                        payer_id=leg.buyer_id,
                        payee_id=broker,
                        amount=leg.commission,
                        reason=f"交易所自成交佣金({rate*100:.2f}%)",
                    )
                )

        settlement = self.bus.apply_effects(effects)
        total_vol = sum(leg.qty for leg in legs)
        total_turnover = to_gold(sum(int(leg.gross_value) for leg in legs))
        total_comm = to_gold(sum(int(leg.commission) for leg in legs))

        return ExchangeSettlementReport(
            broker_id=broker,
            asset_id=aid,
            cleared=True,
            clearing_price=price,
            price_low=auction.price_low,
            price_high=auction.price_high,
            total_volume=total_vol,
            total_turnover=total_turnover,
            commission_rate=rate,
            total_commission=total_comm,
            legs=legs,
            settlement=settlement,
            auction=auction,
            note=f"出清价 {price}，成交 {total_vol:g} {aid}，总佣金 {int(total_comm)}",
        )


GlobalExchangeService = ExchangeService


# =====================================================================
# 1B. 第三方托管与认证清算服务（Escrow / Certified Trade Clearing）
# =====================================================================


@dataclass
class EscrowRecord:
    escrow_id: str
    escrow_agent_id: PolisId
    buyer_id: PolisId
    seller_id: PolisId
    asset_id: AssetId
    qty: float
    unit_price: float
    gross_value: Gold
    clearing_fee_rate: float
    clearing_fee: Gold
    created_at: SimTime
    status: Literal["locked", "settled", "cancelled"] = "locked"


@dataclass(frozen=True)
class EscrowSettlementResult:
    escrow_id: str
    buyer_id: PolisId
    seller_id: PolisId
    escrow_agent_id: PolisId
    asset_id: AssetId
    qty: float
    gross_value: Gold
    clearing_fee: Gold
    seller_net: Gold
    settlement: SettlementResult


class EscrowClearingService:
    """第三方托管与认证清算（要求托管方 `can_operate_global_exchange=True`）。

    机制：
    - 锁定买方应付现金（`locked_cash`）与卖方待交割实物（`locked_assets`），防止违约或重复承诺；
    - 买方/枢纽确认收货后，经由 `SettlementBus` 原子释放并结算货款、实物与清算费；
    - 若交易取消，原样解锁双方资金与存货，不发生账面划转。
    """

    def __init__(self, state: WorldState, bus: SettlementBus) -> None:
        self.state = state
        self.bus = bus
        self.records: dict[str, EscrowRecord] = {}
        self._seq = 0

    def open_escrow(
        self,
        escrow_agent_id: str | PolisId,
        buyer_id: str | PolisId,
        seller_id: str | PolisId,
        asset_id: str | AssetId,
        qty: float | int,
        unit_price: float,
        clearing_fee_rate: float | None = None,
        escrow_id: str | None = None,
    ) -> EscrowRecord:
        agent = _as_polis(escrow_agent_id)
        buyer = _as_polis(buyer_id)
        seller = _as_polis(seller_id)
        aid = _as_asset(asset_id)
        self.state.assets.get(aid)
        _require_global_exchange_capability(self.state, agent, "第三方托管清算(Escrow)")

        if buyer == seller:
            raise ValueError("托管交易的买方与卖方不能相同")
        if agent in (buyer, seller):
            raise ValueError("托管清算方必须为独立第三方")
        if unit_price <= 0:
            raise ValueError("托管单价必须为正")
        norm_qty = float(self.state.assets.normalize_qty(aid, qty))
        if norm_qty <= 0:
            raise ValueError("托管数量必须为正")

        rate = (
            self.state.profiles[agent].params.broker_fee_min
            if clearing_fee_rate is None
            else _validate_broker_fee_rate(self.state, agent, clearing_fee_rate)
        )
        gross = to_gold(norm_qty * unit_price)
        fee = to_gold(int(gross) * rate)

        if int(self.state.available_cash_of(buyer)) < int(gross):
            raise ValueError(
                f"买方 {buyer} 可用现金不足以锁定托管款：需要 {int(gross)}，可用 {int(self.state.available_cash_of(buyer))}"
            )
        if self.state.available_asset_of(seller, aid) + 1e-9 < norm_qty:
            raise ValueError(
                f"卖方 {seller} 可用 {aid} 不足以锁定托管货：需要 {norm_qty}，可用 {self.state.available_asset_of(seller, aid)}"
            )

        self._seq += 1
        eid = escrow_id or f"escrow_{self._seq}"
        if eid in self.records:
            raise ValueError(f"托管单号已存在: {eid}")

        _lock_cash(self.state, buyer, gross)
        _lock_asset(self.state, seller, aid, norm_qty)

        rec = EscrowRecord(
            escrow_id=eid,
            escrow_agent_id=agent,
            buyer_id=buyer,
            seller_id=seller,
            asset_id=aid,
            qty=norm_qty,
            unit_price=float(unit_price),
            gross_value=gross,
            clearing_fee_rate=rate,
            clearing_fee=fee,
            created_at=SimTime(self.state.clock.now),
            status="locked",
        )
        self.records[eid] = rec
        ckey = ContractId(f"escrow:{eid}")
        self.state.contracts[ckey] = {
            "type": "escrow_clearing",
            "escrow_agent_id": agent,
            "buyer_id": buyer,
            "seller_id": seller,
            "asset_id": aid,
            "qty": norm_qty,
            "gross_value": int(gross),
            "clearing_fee": int(fee),
            "status": "locked",
        }
        self.state.contract_visibility[ckey] = Visibility.BILATERAL
        return rec

    def confirm_delivery_and_settle(
        self,
        escrow_id: str,
        tx_id_prefix: str | None = None,
    ) -> EscrowSettlementResult:
        if escrow_id not in self.records:
            raise KeyError(f"未找到托管单: {escrow_id}")
        rec = self.records[escrow_id]
        if rec.status != "locked":
            raise ValueError(f"托管单 {escrow_id} 当前状态为 {rec.status}，不可结算")

        seller_net = to_gold(int(rec.gross_value) - int(rec.clearing_fee))
        if int(self.state.cash_of(rec.buyer_id)) < int(rec.gross_value):
            raise ValueError(f"买方 {rec.buyer_id} 账面现金不足以完成托管交割")
        if self.state.asset_of(rec.seller_id, rec.asset_id) + 1e-9 < rec.qty:
            raise ValueError(f"卖方 {rec.seller_id} 持有 {rec.asset_id} 不足以完成托管交割")

        prefix = tx_id_prefix or f"escrow:{escrow_id}"
        effects: list[Effect] = []
        if int(seller_net) > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{prefix}:net",
                    payer_id=rec.buyer_id,
                    payee_id=rec.seller_id,
                    amount=seller_net,
                    reason=f"托管交割货款净额({rec.asset_id} x {rec.qty:g})",
                )
            )
        if int(rec.clearing_fee) > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{prefix}:fee",
                    payer_id=rec.buyer_id,
                    payee_id=rec.escrow_agent_id,
                    amount=rec.clearing_fee,
                    reason=f"第三方托管清算费({rec.clearing_fee_rate*100:.2f}%)",
                )
            )
        effects.append(
            AssetTransferEffect(
                tx_id=f"{prefix}:asset",
                sender_id=rec.seller_id,
                receiver_id=rec.buyer_id,
                asset_id=rec.asset_id,
                qty=rec.qty,
                reason=f"托管实物交割({rec.asset_id} x {rec.qty:g})",
            )
        )

        settlement = self.bus.apply_effects(effects)
        _unlock_cash(self.state, rec.buyer_id, rec.gross_value)
        _unlock_asset(self.state, rec.seller_id, rec.asset_id, rec.qty)
        rec.status = "settled"
        self.state.contracts[ContractId(f"escrow:{escrow_id}")]["status"] = "settled"

        return EscrowSettlementResult(
            escrow_id=escrow_id,
            buyer_id=rec.buyer_id,
            seller_id=rec.seller_id,
            escrow_agent_id=rec.escrow_agent_id,
            asset_id=rec.asset_id,
            qty=rec.qty,
            gross_value=rec.gross_value,
            clearing_fee=rec.clearing_fee,
            seller_net=seller_net,
            settlement=settlement,
        )

    def cancel_escrow(self, escrow_id: str) -> EscrowRecord:
        if escrow_id not in self.records:
            raise KeyError(f"未找到托管单: {escrow_id}")
        rec = self.records[escrow_id]
        if rec.status != "locked":
            return rec
        _unlock_cash(self.state, rec.buyer_id, rec.gross_value)
        _unlock_asset(self.state, rec.seller_id, rec.asset_id, rec.qty)
        rec.status = "cancelled"
        self.state.contracts[ContractId(f"escrow:{escrow_id}")]["status"] = "cancelled"
        return rec


# =====================================================================
# 2. 寄售服务（Consignment Service：卖方保留所有权，代销抽佣，未售退回）
# =====================================================================


@dataclass
class ConsignmentRecord:
    consignment_id: str
    seller_id: PolisId
    broker_id: PolisId
    asset_id: AssetId
    initial_qty: float
    remaining_qty: float
    sold_qty: float
    returned_qty: float
    min_unit_price: float
    commission_rate: float
    created_at: SimTime
    expires_at: SimTime | None
    status: Literal["active", "filled", "returned"] = "active"


@dataclass(frozen=True)
class ConsignmentSaleResult:
    consignment_id: str
    buyer_id: PolisId
    qty_sold: float
    unit_price: float
    gross_value: Gold
    commission: Gold
    seller_net: Gold
    remaining_qty: float
    settlement: SettlementResult


@dataclass(frozen=True)
class ConsignmentReturnResult:
    consignment_id: str
    seller_id: PolisId
    asset_id: AssetId
    returned_qty: float
    reason: str


class ConsignmentService:
    """寄售代销服务：寄售期间所有权仍归卖方，仅锁定可用库存防重复承诺；未售部分显式退回解锁。"""

    def __init__(self, state: WorldState, bus: SettlementBus) -> None:
        self.state = state
        self.bus = bus
        self.records: dict[str, ConsignmentRecord] = {}
        self._seq = 0

    def create_consignment(
        self,
        seller_id: str | PolisId,
        broker_id: str | PolisId,
        asset_id: str | AssetId,
        qty: float | int,
        min_unit_price: float,
        commission_rate: float | None = None,
        duration_weeks: float | None = None,
        consignment_id: str | None = None,
    ) -> ConsignmentRecord:
        seller = _as_polis(seller_id)
        broker = _as_polis(broker_id)
        aid = _as_asset(asset_id)
        if seller == broker:
            raise ValueError("卖方与寄售贸易城邦不能相同")
        if min_unit_price <= 0:
            raise ValueError("最低代销单价必须为正")

        norm_qty = float(self.state.assets.normalize_qty(aid, qty))
        if norm_qty <= 0:
            raise ValueError("寄售数量必须为正")

        rate = (
            self.state.profiles[broker].params.broker_fee_min
            if commission_rate is None
            else _validate_broker_fee_rate(self.state, broker, commission_rate)
        )

        avail = self.state.available_asset_of(seller, aid)
        if avail + 1e-9 < norm_qty:
            raise ValueError(f"卖方 {seller} 可用 {aid} 不足：需要 {norm_qty}，可用 {avail}")

        self._seq += 1
        cid = consignment_id or f"consign_{self._seq}"
        if cid in self.records:
            raise ValueError(f"寄售单号已存在: {cid}")

        now = SimTime(self.state.clock.now)
        expires = (
            SimTime(self.state.clock.now + duration_weeks * SECONDS_PER_WEEK)
            if duration_weeks is not None
            else None
        )

        # 所有权不转移（仍计入 seller 资产），仅锁定可用额度避免重复出售
        _lock_asset(self.state, seller, aid, norm_qty)

        rec = ConsignmentRecord(
            consignment_id=cid,
            seller_id=seller,
            broker_id=broker,
            asset_id=aid,
            initial_qty=norm_qty,
            remaining_qty=norm_qty,
            sold_qty=0.0,
            returned_qty=0.0,
            min_unit_price=float(min_unit_price),
            commission_rate=rate,
            created_at=now,
            expires_at=expires,
            status="active",
        )
        self.records[cid] = rec
        contract_key = ContractId(f"consignment:{cid}")
        self.state.contracts[contract_key] = {
            "type": "consignment",
            "seller_id": seller,
            "broker_id": broker,
            "asset_id": aid,
            "qty": norm_qty,
            "min_unit_price": float(min_unit_price),
            "commission_rate": rate,
            "expires_at": expires,
            "status": "active",
        }
        self.state.contract_visibility[contract_key] = Visibility.BILATERAL
        return rec

    def sell_consignment(
        self,
        consignment_id: str,
        buyer_id: str | PolisId,
        qty: float | int,
        unit_price: float,
        tx_id_prefix: str | None = None,
    ) -> ConsignmentSaleResult:
        if consignment_id not in self.records:
            raise KeyError(f"未找到寄售单: {consignment_id}")
        rec = self.records[consignment_id]
        if rec.status != "active":
            raise ValueError(f"寄售单 {consignment_id} 当前状态为 {rec.status}，不可成交")
        if rec.expires_at is not None and self.state.clock.now > float(rec.expires_at) + 1e-9:
            raise ValueError(f"寄售单 {consignment_id} 已过期，请先执行未售退回")

        buyer = _as_polis(buyer_id)
        if buyer == rec.seller_id:
            raise ValueError("买方不能是寄售卖方本人")
        if unit_price + 1e-9 < rec.min_unit_price:
            raise ValueError(f"成交价 {unit_price} 低于寄售底价 {rec.min_unit_price}")

        norm_qty = float(self.state.assets.normalize_qty(rec.asset_id, qty))
        if norm_qty <= 0 or norm_qty > rec.remaining_qty + 1e-9:
            raise ValueError(f"代销成交量非法：请求 {norm_qty}，剩余 {rec.remaining_qty}")

        gross = to_gold(norm_qty * unit_price)
        comm = to_gold(int(gross) * rec.commission_rate)
        seller_net = to_gold(int(gross) - int(comm))

        if int(self.state.available_cash_of(buyer)) < int(gross):
            raise ValueError(
                f"买方 {buyer} 可用现金不足：需要 {int(gross)}，可用 {int(self.state.available_cash_of(buyer))}"
            )
        if self.state.asset_of(rec.seller_id, rec.asset_id) + 1e-9 < norm_qty:
            raise ValueError(f"卖方 {rec.seller_id} 持有 {rec.asset_id} 不足")

        prefix = tx_id_prefix or f"consign:{consignment_id}:sale:{rec.sold_qty + norm_qty:g}"
        effects: list[Effect] = []
        if int(seller_net) > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{prefix}:net",
                    payer_id=buyer,
                    payee_id=rec.seller_id,
                    amount=seller_net,
                    reason=f"寄售货款净额({rec.asset_id} x {norm_qty:g})",
                )
            )
        if int(comm) > 0 and buyer != rec.broker_id:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{prefix}:fee",
                    payer_id=buyer,
                    payee_id=rec.broker_id,
                    amount=comm,
                    reason=f"寄售代销佣金({rec.commission_rate*100:.2f}%)",
                )
            )
        effects.append(
            AssetTransferEffect(
                tx_id=f"{prefix}:asset",
                sender_id=rec.seller_id,
                receiver_id=buyer,
                asset_id=rec.asset_id,
                qty=norm_qty,
                reason=f"寄售实物交割({rec.asset_id} x {norm_qty:g})",
            )
        )

        settlement = self.bus.apply_effects(effects)

        _unlock_asset(self.state, rec.seller_id, rec.asset_id, norm_qty)
        rec.sold_qty += norm_qty
        rec.remaining_qty = max(0.0, rec.remaining_qty - norm_qty)
        if rec.remaining_qty <= 1e-9:
            rec.remaining_qty = 0.0
            rec.status = "filled"
            self.state.contracts[ContractId(f"consignment:{consignment_id}")]["status"] = "filled"

        return ConsignmentSaleResult(
            consignment_id=consignment_id,
            buyer_id=buyer,
            qty_sold=norm_qty,
            unit_price=unit_price,
            gross_value=gross,
            commission=comm,
            seller_net=seller_net,
            remaining_qty=rec.remaining_qty,
            settlement=settlement,
        )

    def return_unsold(
        self,
        consignment_id: str,
        reason: str = "unsold_return",
    ) -> ConsignmentReturnResult:
        """显式退回未售寄售存货：解除卖方锁定额度，所有权始终未离手。"""
        if consignment_id not in self.records:
            raise KeyError(f"未找到寄售单: {consignment_id}")
        rec = self.records[consignment_id]
        if rec.status != "active":
            return ConsignmentReturnResult(
                consignment_id=consignment_id,
                seller_id=rec.seller_id,
                asset_id=rec.asset_id,
                returned_qty=0.0,
                reason=f"already_{rec.status}",
            )

        ret_qty = rec.remaining_qty
        if ret_qty > 0:
            _unlock_asset(self.state, rec.seller_id, rec.asset_id, ret_qty)
        rec.returned_qty = ret_qty
        rec.remaining_qty = 0.0
        rec.status = "returned"
        self.state.contracts[ContractId(f"consignment:{consignment_id}")]["status"] = "returned"
        return ConsignmentReturnResult(
            consignment_id=consignment_id,
            seller_id=rec.seller_id,
            asset_id=rec.asset_id,
            returned_qty=ret_qty,
            reason=reason,
        )

    def process_expired_consignments(self) -> list[ConsignmentReturnResult]:
        """扫描已到期的在途寄售单并自动执行未售退回。"""
        now = self.state.clock.now
        results: list[ConsignmentReturnResult] = []
        for cid, rec in self.records.items():
            if rec.status == "active" and rec.expires_at is not None and now >= float(rec.expires_at) - 1e-9:
                results.append(self.return_unsold(cid, reason="expired_auto_return"))
        return results


# =====================================================================
# 3. 做市 / 即时买断服务（Market-Making & Instant Buyout）
# =====================================================================


@dataclass(frozen=True)
class MarketMakerQuote:
    broker_id: PolisId
    asset_id: AssetId
    reference_price: float
    bid_price: float
    ask_price: float
    spread_rate: float
    max_buy_qty: float
    max_sell_qty: float
    note: str = ""


@dataclass
class BuyoutPosition:
    position_id: str
    broker_id: PolisId
    seller_id: PolisId
    asset_id: AssetId
    qty_bought: float
    qty_remaining: float
    unit_cost: float
    total_cost: Gold
    realized_revenue: Gold = Gold(0)
    realized_cost_basis: Gold = Gold(0)
    realized_pnl: Gold = Gold(0)


@dataclass(frozen=True)
class ResaleResult:
    position_id: str
    broker_id: PolisId
    buyer_id: PolisId
    asset_id: AssetId
    qty_sold: float
    unit_price: float
    revenue: Gold
    trade_pnl: Gold
    position_remaining_qty: float
    settlement: SettlementResult


class MarketMakerService:
    """做市商与即时买断服务：报出买卖价差、立即支付现金收购并自担库存与价格波动风险。"""

    def __init__(self, state: WorldState, bus: SettlementBus) -> None:
        self.state = state
        self.bus = bus
        self.positions: dict[str, BuyoutPosition] = {}
        self._seq = 0

    def quote_bid_ask(
        self,
        broker_id: str | PolisId,
        asset_id: str | AssetId,
        reference_price: float,
        spread_rate: float = 0.08,
        inventory_skew_factor: float = 0.05,
        max_qty: float | None = None,
    ) -> MarketMakerQuote:
        """根据参考价、价差率与当前仓位占比生成做市双边报价。"""
        broker = _as_polis(broker_id)
        aid = _as_asset(asset_id)
        spec = self.state.assets.get(aid)
        if reference_price <= 0:
            raise ValueError("参考价格必须为正")
        if spread_rate < 0 or spread_rate >= 1.0:
            raise ValueError(f"价差率非法: {spread_rate}")

        prof = self.state.profiles[broker]
        current_stock = self.state.asset_of(broker, aid)
        cap = max(1.0, prof.params.warehouse_capacity)
        # 库存占仓越高，轻微下调中心价以反映库存与价格风险
        inv_ratio = min(1.0, current_stock / cap)
        skew = inv_ratio * inventory_skew_factor
        mid = reference_price * max(0.5, 1.0 - skew)

        half_spread = spread_rate / 2.0
        bid_price = round(max(0.01, mid * (1.0 - half_spread)), 4)
        ask_price = round(mid * (1.0 + half_spread), 4)

        avail_cash = float(self.state.available_cash_of(broker))
        raw_buy_cap = avail_cash / bid_price if bid_price > 0 else 0.0
        raw_sell_cap = self.state.available_asset_of(broker, aid)

        if max_qty is not None:
            raw_buy_cap = min(raw_buy_cap, float(max_qty))
            raw_sell_cap = min(raw_sell_cap, float(max_qty))

        max_buy = float(int(math.floor(raw_buy_cap + 1e-9))) if spec.indivisible else round(raw_buy_cap, 4)
        max_sell = float(int(math.floor(raw_sell_cap + 1e-9))) if spec.indivisible else round(raw_sell_cap, 4)

        return MarketMakerQuote(
            broker_id=broker,
            asset_id=aid,
            reference_price=reference_price,
            bid_price=bid_price,
            ask_price=ask_price,
            spread_rate=spread_rate,
            max_buy_qty=max_buy,
            max_sell_qty=max_sell,
            note=f"买价 {bid_price} / 卖价 {ask_price}（库存占比 {inv_ratio*100:.1f}%）",
        )

    def instant_buyout(
        self,
        broker_id: str | PolisId,
        seller_id: str | PolisId,
        asset_id: str | AssetId,
        qty: float | int,
        bid_price: float,
        position_id: str | None = None,
        tx_id_prefix: str | None = None,
    ) -> tuple[BuyoutPosition, SettlementResult]:
        """即时买断：贸易城邦立即支付现金，取得实物所有权并承担后续跌价/滞销风险。"""
        broker = _as_polis(broker_id)
        seller = _as_polis(seller_id)
        aid = _as_asset(asset_id)
        if broker == seller:
            raise ValueError("买断方与卖方不能相同")
        if bid_price <= 0:
            raise ValueError("买断价必须为正")

        norm_qty = float(self.state.assets.normalize_qty(aid, qty))
        if norm_qty <= 0:
            raise ValueError("买断数量必须为正")

        total_cost = to_gold(norm_qty * bid_price)
        if int(self.state.available_cash_of(broker)) < int(total_cost):
            raise ValueError(
                f"贸易城邦 {broker} 可用现金不足：需要 {int(total_cost)}，可用 {int(self.state.available_cash_of(broker))}"
            )
        if self.state.available_asset_of(seller, aid) + 1e-9 < norm_qty:
            raise ValueError(
                f"卖方 {seller} 可用 {aid} 不足：需要 {norm_qty}，可用 {self.state.available_asset_of(seller, aid)}"
            )

        self._seq += 1
        pid = position_id or f"mm_pos_{self._seq}"
        if pid in self.positions:
            raise ValueError(f"做市仓位编号已存在: {pid}")

        prefix = tx_id_prefix or f"buyout:{pid}"
        effects: list[Effect] = [
            CashTransferEffect(
                tx_id=f"{prefix}:cash",
                payer_id=broker,
                payee_id=seller,
                amount=total_cost,
                reason=f"即时买断付款({aid} x {norm_qty:g} @ {bid_price})",
            ),
            AssetTransferEffect(
                tx_id=f"{prefix}:asset",
                sender_id=seller,
                receiver_id=broker,
                asset_id=aid,
                qty=norm_qty,
                reason=f"即时买断收货({aid} x {norm_qty:g})",
            ),
        ]
        res = self.bus.apply_effects(effects)

        pos = BuyoutPosition(
            position_id=pid,
            broker_id=broker,
            seller_id=seller,
            asset_id=aid,
            qty_bought=norm_qty,
            qty_remaining=norm_qty,
            unit_cost=float(bid_price),
            total_cost=total_cost,
        )
        self.positions[pid] = pos
        return pos, res

    def resell_position(
        self,
        position_id: str,
        buyer_id: str | PolisId,
        qty: float | int,
        ask_price: float,
        tx_id_prefix: str | None = None,
    ) -> ResaleResult:
        """从买断仓位中安排转售，按实际成交价计算已实现盈亏（可赚可亏）。"""
        if position_id not in self.positions:
            raise KeyError(f"未找到做市仓位: {position_id}")
        pos = self.positions[position_id]
        buyer = _as_polis(buyer_id)
        if buyer == pos.broker_id:
            raise ValueError("转售买方不能是贸易城邦自身")
        if ask_price <= 0:
            raise ValueError("转售单价必须为正")

        norm_qty = float(self.state.assets.normalize_qty(pos.asset_id, qty))
        if norm_qty <= 0 or norm_qty > pos.qty_remaining + 1e-9:
            raise ValueError(f"转售数量非法：请求 {norm_qty}，仓位剩余 {pos.qty_remaining}")

        revenue = to_gold(norm_qty * ask_price)
        if int(self.state.available_cash_of(buyer)) < int(revenue):
            raise ValueError(
                f"买方 {buyer} 可用现金不足：需要 {int(revenue)}，可用 {int(self.state.available_cash_of(buyer))}"
            )
        if self.state.available_asset_of(pos.broker_id, pos.asset_id) + 1e-9 < norm_qty:
            raise ValueError(f"贸易城邦 {pos.broker_id} 可用 {pos.asset_id} 不足")

        prefix = tx_id_prefix or f"resale:{position_id}:{pos.qty_bought - pos.qty_remaining + norm_qty:g}"
        effects: list[Effect] = [
            CashTransferEffect(
                tx_id=f"{prefix}:cash",
                payer_id=buyer,
                payee_id=pos.broker_id,
                amount=revenue,
                reason=f"做市转售收款({pos.asset_id} x {norm_qty:g} @ {ask_price})",
            ),
            AssetTransferEffect(
                tx_id=f"{prefix}:asset",
                sender_id=pos.broker_id,
                receiver_id=buyer,
                asset_id=pos.asset_id,
                qty=norm_qty,
                reason=f"做市转售交割({pos.asset_id} x {norm_qty:g})",
            ),
        ]
        res = self.bus.apply_effects(effects)

        cost_basis = to_gold(norm_qty * pos.unit_cost)
        trade_pnl = to_gold(int(revenue) - int(cost_basis))
        pos.qty_remaining = max(0.0, pos.qty_remaining - norm_qty)
        pos.realized_revenue = to_gold(int(pos.realized_revenue) + int(revenue))
        pos.realized_cost_basis = to_gold(int(pos.realized_cost_basis) + int(cost_basis))
        pos.realized_pnl = to_gold(int(pos.realized_revenue) - int(pos.realized_cost_basis))

        return ResaleResult(
            position_id=position_id,
            broker_id=pos.broker_id,
            buyer_id=buyer,
            asset_id=pos.asset_id,
            qty_sold=norm_qty,
            unit_price=ask_price,
            revenue=revenue,
            trade_pnl=trade_pnl,
            position_remaining_qty=pos.qty_remaining,
            settlement=res,
        )

    def mark_to_market_pnl(self, position_id: str, current_market_price: float) -> Gold:
        """按当前市价评估剩余库存的未实现浮动盈亏。"""
        if position_id not in self.positions:
            raise KeyError(f"未找到做市仓位: {position_id}")
        pos = self.positions[position_id]
        return to_gold(pos.qty_remaining * (current_market_price - pos.unit_cost))


# =====================================================================
# 4. 物流、仓储与商路规划（Logistics, Warehousing & Route Planning）
# =====================================================================


@dataclass(frozen=True)
class RouteComparisonQuote:
    origin: PolisId
    destination: PolisId
    usable: bool
    qty: float
    capacity_per_week: float
    capacity_sufficient: bool
    distance_seconds: float
    transit_weeks: float
    freight_cost: float
    toll_cost: float
    total_transport_cost: float
    bare_raid_risk: float
    escorted_raid_risk: float
    escort_fee: float
    bare_expected_loss: float
    escorted_expected_loss: float
    bare_expected_total_cost: float
    escorted_expected_total_cost: float
    recommended_mode: Literal["bare", "escorted", "blocked"]


@dataclass(frozen=True)
class MultiHopHubQuote:
    origin: PolisId
    hub_id: PolisId
    destination: PolisId
    qty: float
    direct_route_usable: bool
    hub_route_usable: bool
    leg1_quote: RouteComparisonQuote
    leg2_quote: RouteComparisonQuote
    combined_transit_weeks: float
    combined_freight_and_toll: float
    hub_margin_rate: float
    hub_margin_fee: Gold
    total_hub_route_cost: float
    combined_capacity_per_week: float
    combined_raid_risk: float
    note: str = ""


@dataclass(frozen=True)
class WarehouseStatus:
    polis_id: PolisId
    warehouse_capacity: float
    current_physical_load: float
    projected_load: float
    free_capacity: float
    utilization_rate: float
    excess_qty: float
    estimated_weekly_perishable_spoilage: float


class LogisticsPlanner:
    """商路报价、护航风险对比、仓储评估、在途发货与空间套利扫描器。"""

    def __init__(
        self,
        state: WorldState,
        bus: SettlementBus,
        config: WorldConfig | None = None,
    ) -> None:
        self.state = state
        self.bus = bus
        self.config = config or WorldConfig()
        self._move_seq = 0

    def quote_route(
        self,
        origin: str | PolisId,
        destination: str | PolisId,
        qty: float,
        unit_value: float = 0.0,
        escort_fee: float = 0.0,
    ) -> RouteComparisonQuote:
        """读取 NumericMap 与 compute_route_metrics，对比裸奔与护航的耗时、成本及期望劫掠损失。"""
        if qty < 0:
            raise ValueError("运输数量不能为负")
        orig = _as_polis(origin)
        dest = _as_polis(destination)
        edge = self.state.world_map.get_route(orig, dest)
        bare_m = compute_route_metrics(self.state, orig, dest, escorted=False, config=self.config)
        esc_m = compute_route_metrics(self.state, orig, dest, escorted=True, config=self.config)

        usable = bool(bare_m["usable"])
        freight = round(qty * edge.base_freight_per_unit, 4)
        toll = round(qty * edge.toll_per_unit, 4)
        total_transport = round(freight + toll, 4)

        bare_risk = float(bare_m["effective_raid_risk"])
        esc_risk = float(esc_m["effective_raid_risk"])
        cargo_val = qty * max(0.0, unit_value)
        bare_loss = round(cargo_val * bare_risk, 4)
        esc_loss = round(cargo_val * esc_risk, 4)

        bare_total = round(total_transport + bare_loss, 4)
        esc_total = round(total_transport + escort_fee + esc_loss, 4)

        if not usable:
            rec_mode: Literal["bare", "escorted", "blocked"] = "blocked"
        elif esc_total < bare_total:
            rec_mode = "escorted"
        else:
            rec_mode = "bare"

        return RouteComparisonQuote(
            origin=orig,
            destination=dest,
            usable=usable,
            qty=float(qty),
            capacity_per_week=edge.capacity_per_week,
            capacity_sufficient=qty <= edge.capacity_per_week + 1e-9,
            distance_seconds=edge.distance_seconds,
            transit_weeks=float(bare_m["transit_weeks"]),
            freight_cost=freight,
            toll_cost=toll,
            total_transport_cost=total_transport,
            bare_raid_risk=bare_risk,
            escorted_raid_risk=esc_risk,
            escort_fee=float(escort_fee),
            bare_expected_loss=bare_loss,
            escorted_expected_loss=esc_loss,
            bare_expected_total_cost=bare_total,
            escorted_expected_total_cost=esc_total,
            recommended_mode=rec_mode,
        )

    def assess_warehouse(
        self,
        polis_id: str | PolisId,
        additional_qty: float = 0.0,
    ) -> WarehouseStatus:
        """评估城邦当前实物仓储占用、余量与易腐品周损耗预估。"""
        pid = _as_polis(polis_id)
        prof = self.state.profiles[pid]
        cap = prof.params.warehouse_capacity

        physical_load = 0.0
        perishable_load = 0.0
        for spec in self.state.assets.all_assets():
            if spec.category in (AssetCategory.COMMODITY, AssetCategory.EQUIPMENT):
                qty = self.state.asset_of(pid, spec.asset_id)
                physical_load += qty
                if spec.perishable:
                    perishable_load += qty

        projected = physical_load + max(0.0, float(additional_qty))
        free_cap = max(0.0, cap - projected)
        util = projected / cap if cap > 0 else float("inf")
        excess = max(0.0, projected - cap)

        # 易腐品损耗：仓内部分按 spoilage_rate，超出仓储上限部分叠加 excess_spoilage_rate
        excess_perishable = min(perishable_load, max(0.0, physical_load - cap))
        normal_perishable = max(0.0, perishable_load - excess_perishable)
        est_spoilage = (
            normal_perishable * prof.params.spoilage_rate
            + excess_perishable * (prof.params.spoilage_rate + prof.params.excess_spoilage_rate)
        )

        return WarehouseStatus(
            polis_id=pid,
            warehouse_capacity=cap,
            current_physical_load=round(physical_load, 4),
            projected_load=round(projected, 4),
            free_capacity=round(free_cap, 4),
            utilization_rate=round(util, 4) if util != float("inf") else util,
            excess_qty=round(excess, 4),
            estimated_weekly_perishable_spoilage=round(est_spoilage, 4),
        )

    def dispatch_shipment(
        self,
        owner_id: str | PolisId,
        origin: str | PolisId,
        destination: str | PolisId,
        asset_id: str | AssetId,
        qty: float | int,
        escorted: bool = False,
        logistics_provider_id: str | PolisId | None = None,
        escort_provider_id: str | PolisId | None = None,
        escort_fee: int | float = 0,
        movement_id: str | None = None,
        tx_id_prefix: str | None = None,
    ) -> tuple[InTransitMovement, SettlementResult]:
        """按商路参数结算运费、过境费与护航费（全走 SettlementBus），并登记在途货运对象。"""
        owner = _as_polis(owner_id)
        orig = _as_polis(origin)
        dest = _as_polis(destination)
        aid = _as_asset(asset_id)
        norm_qty = float(self.state.assets.normalize_qty(aid, qty))
        if norm_qty <= 0:
            raise ValueError("发货数量必须为正")

        quote = self.quote_route(orig, dest, norm_qty, escort_fee=float(escort_fee))
        if not quote.usable:
            raise ValueError(f"商路 {orig}->{dest} 处于封锁、禁运或零运力状态")
        if not quote.capacity_sufficient:
            raise ValueError(
                f"发货量 {norm_qty} 超过商路 {orig}->{dest} 周运力上限 {quote.capacity_per_week}"
            )

        edge = self.state.world_map.get_route(orig, dest)
        freight_gold = to_gold(quote.freight_cost)
        toll_gold = to_gold(quote.toll_cost)
        escort_gold = to_gold(escort_fee) if escorted else Gold(0)

        # 统计实际现金净流出并做原子前置校验
        total_outflow = 0
        lp = _as_polis(logistics_provider_id) if logistics_provider_id is not None else None
        ep = _as_polis(escort_provider_id) if escort_provider_id is not None else None

        if int(freight_gold) > 0 and lp != owner:
            total_outflow += int(freight_gold)
        if int(toll_gold) > 0 and edge.controller_id != owner:
            total_outflow += int(toll_gold)
        if int(escort_gold) > 0 and ep != owner:
            total_outflow += int(escort_gold)

        if int(self.state.available_cash_of(owner)) < total_outflow:
            raise ValueError(
                f"{owner} 可用现金不足以支付物流/通行/护航费：需要 {total_outflow}，可用 {int(self.state.available_cash_of(owner))}"
            )

        self._move_seq += 1
        mid = movement_id or f"ship_{self._move_seq}"
        prefix = tx_id_prefix or f"logistics:{mid}"
        effects: list[Effect] = []

        if int(freight_gold) > 0:
            if lp is not None and lp != owner:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{prefix}:freight",
                        payer_id=owner,
                        payee_id=lp,
                        amount=freight_gold,
                        reason=f"物流运费({orig}->{dest}, {aid} x {norm_qty:g})",
                    )
                )
            elif lp is None:
                effects.append(
                    SystemCashEffect(
                        tx_id=f"{prefix}:freight",
                        polis_id=owner,
                        delta=-int(freight_gold),
                        reason=f"系统基础运费({orig}->{dest})",
                    )
                )

        if int(toll_gold) > 0:
            if edge.controller_id is not None and edge.controller_id != owner:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{prefix}:toll",
                        payer_id=owner,
                        payee_id=edge.controller_id,
                        amount=toll_gold,
                        reason=f"商路通行费({orig}->{dest})",
                    )
                )
            elif edge.controller_id is None:
                effects.append(
                    SystemCashEffect(
                        tx_id=f"{prefix}:toll",
                        polis_id=owner,
                        delta=-int(toll_gold),
                        reason=f"系统通行费({orig}->{dest})",
                    )
                )

        if int(escort_gold) > 0:
            if ep is not None and ep != owner:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{prefix}:escort",
                        payer_id=owner,
                        payee_id=ep,
                        amount=escort_gold,
                        reason=f"商路护航费({orig}->{dest})",
                    )
                )
            elif ep is None:
                effects.append(
                    SystemCashEffect(
                        tx_id=f"{prefix}:escort",
                        polis_id=owner,
                        delta=-int(escort_gold),
                        reason=f"系统护航费({orig}->{dest})",
                    )
                )

        res = self.bus.apply_effects(effects)
        depart = SimTime(self.state.clock.now)
        arrival = SimTime(self.state.clock.now + edge.distance_seconds)
        movement = InTransitMovement(
            movement_id=mid,
            kind="cargo",
            owner_id=owner,
            origin=orig,
            destination=dest,
            depart_time=depart,
            arrival_time=arrival,
            asset_id=aid,
            qty=norm_qty,
            escorted=escorted,
            completed=False,
        )
        self.state.world_map.movements.append(movement)
        return movement, res

    def scan_spatial_arbitrage(
        self,
        local_prices: dict[str, float],
        escorted: bool = False,
        escort_cost_per_unit: float = 0.0,
        include_raid_risk_premium: bool = True,
    ) -> list[dict[str, float | str]]:
        """结合 NumericMap、compute_route_metrics 与 solve_spatial_equilibrium 扫描跨城邦套利机会。"""
        spatial_routes: list[SpatialRoute] = []
        for (orig, dest), edge in self.state.world_map.edges.items():
            o_str, d_str = str(orig), str(dest)
            if o_str not in local_prices or d_str not in local_prices:
                continue
            m = compute_route_metrics(self.state, orig, dest, escorted=escorted, config=self.config)
            unit_cost = float(m["total_unit_cost"])
            if escorted and escort_cost_per_unit > 0:
                unit_cost += float(escort_cost_per_unit)
            if include_raid_risk_premium:
                unit_cost += local_prices[o_str] * float(m["effective_raid_risk"])

            spatial_routes.append(
                SpatialRoute(
                    origin=o_str,
                    destination=d_str,
                    unit_transport_cost=round(unit_cost, 4),
                    capacity=edge.capacity_per_week,
                    embargoed=not bool(m["usable"]),
                )
            )
        return solve_spatial_equilibrium(local_prices, spatial_routes)

    def quote_multihop_hub_route(
        self,
        origin: str | PolisId,
        hub_id: str | PolisId,
        destination: str | PolisId,
        qty: float,
        unit_value: float = 0.0,
        hub_margin_rate: float | None = None,
        escorted: bool = False,
        escort_fee_leg1: float = 0.0,
        escort_fee_leg2: float = 0.0,
    ) -> MultiHopHubQuote:
        """多跳贸易枢纽中转报价（A -> TradeHub -> C，用于直达商路缺失或遭禁运时绕道）。"""
        orig = _as_polis(origin)
        hub = _as_polis(hub_id)
        dest = _as_polis(destination)
        if len({orig, hub, dest}) < 3:
            raise ValueError("多跳中转的起点、枢纽与终点必须互不相同")
        _require_global_exchange_capability(self.state, hub, "多跳贸易枢纽中转")

        rate = (
            self.state.profiles[hub].params.broker_fee_min
            if hub_margin_rate is None
            else _validate_broker_fee_rate(self.state, hub, hub_margin_rate)
        )

        # 检查直达商路是否可用
        try:
            direct_m = compute_route_metrics(self.state, orig, dest, escorted=escorted, config=self.config)
            direct_usable = bool(direct_m["usable"])
        except KeyError:
            direct_usable = False

        leg1 = self.quote_route(orig, hub, qty, unit_value=unit_value, escort_fee=escort_fee_leg1)
        leg2 = self.quote_route(hub, dest, qty, unit_value=unit_value, escort_fee=escort_fee_leg2)

        hub_usable = leg1.usable and leg2.usable
        combined_weeks = round(leg1.transit_weeks + leg2.transit_weeks, 4)
        combined_ft = round(leg1.total_transport_cost + leg2.total_transport_cost, 4)
        combined_cap = min(leg1.capacity_per_week, leg2.capacity_per_week)

        r1 = leg1.escorted_raid_risk if escorted else leg1.bare_raid_risk
        r2 = leg2.escorted_raid_risk if escorted else leg2.bare_raid_risk
        combined_risk = round(1.0 - (1.0 - r1) * (1.0 - r2), 4)

        fee_base = qty * unit_value if unit_value > 0 else combined_ft
        hub_fee = to_gold(fee_base * rate)
        escort_total = (escort_fee_leg1 + escort_fee_leg2) if escorted else 0.0
        total_cost = round(combined_ft + int(hub_fee) + escort_total, 4)

        return MultiHopHubQuote(
            origin=orig,
            hub_id=hub,
            destination=dest,
            qty=float(qty),
            direct_route_usable=direct_usable,
            hub_route_usable=hub_usable,
            leg1_quote=leg1,
            leg2_quote=leg2,
            combined_transit_weeks=combined_weeks,
            combined_freight_and_toll=combined_ft,
            hub_margin_rate=rate,
            hub_margin_fee=hub_fee,
            total_hub_route_cost=total_cost,
            combined_capacity_per_week=combined_cap,
            combined_raid_risk=combined_risk,
            note=(
                f"{orig}->{hub}->{dest} 中转可用（直达{'可用' if direct_usable else '不可用/禁运'}），"
                f"合并耗时 {combined_weeks} 周，运费+通行费 {combined_ft} + 枢纽加价 {int(hub_fee)}"
            ),
        )

    def dispatch_multihop_via_hub(
        self,
        owner_id: str | PolisId,
        origin: str | PolisId,
        hub_id: str | PolisId,
        destination: str | PolisId,
        asset_id: str | AssetId,
        qty: float | int,
        unit_value: float = 0.0,
        hub_margin_rate: float | None = None,
        escorted: bool = False,
        escort_provider_id: str | PolisId | None = None,
        escort_fee_leg1: int | float = 0,
        escort_fee_leg2: int | float = 0,
        tx_id_prefix: str | None = None,
    ) -> tuple[list[InTransitMovement], SettlementResult]:
        """经由贸易枢纽执行两段中转联运，结算两段运费/通行费/护航费与枢纽中转加价（全走 SettlementBus）。"""
        owner = _as_polis(owner_id)
        orig = _as_polis(origin)
        hub = _as_polis(hub_id)
        dest = _as_polis(destination)
        aid = _as_asset(asset_id)
        norm_qty = float(self.state.assets.normalize_qty(aid, qty))
        if norm_qty <= 0:
            raise ValueError("中转数量必须为正")

        q = self.quote_multihop_hub_route(
            orig,
            hub,
            dest,
            norm_qty,
            unit_value=unit_value,
            hub_margin_rate=hub_margin_rate,
            escorted=escorted,
            escort_fee_leg1=float(escort_fee_leg1),
            escort_fee_leg2=float(escort_fee_leg2),
        )
        if not q.hub_route_usable:
            raise ValueError(f"中转路径 {orig}->{hub}->{dest} 不可用")
        if norm_qty > q.combined_capacity_per_week + 1e-9:
            raise ValueError(
                f"中转量 {norm_qty} 超过路径瓶颈运力 {q.combined_capacity_per_week}"
            )

        edge1 = self.state.world_map.get_route(orig, hub)
        edge2 = self.state.world_map.get_route(hub, dest)
        ep = _as_polis(escort_provider_id) if escort_provider_id is not None else None

        leg1_freight = to_gold(q.leg1_quote.freight_cost)
        leg2_freight = to_gold(q.leg2_quote.freight_cost)
        leg1_toll = to_gold(q.leg1_quote.toll_cost)
        leg2_toll = to_gold(q.leg2_quote.toll_cost)
        esc1 = to_gold(escort_fee_leg1) if escorted else Gold(0)
        esc2 = to_gold(escort_fee_leg2) if escorted else Gold(0)

        # 原子前置校验总支出
        total_outflow = 0
        for amt, payee in [
            (leg1_freight, hub),
            (leg2_freight, hub),
            (q.hub_margin_fee, hub),
            (leg1_toll, edge1.controller_id),
            (leg2_toll, edge2.controller_id),
            (esc1, ep),
            (esc2, ep),
        ]:
            if int(amt) > 0 and payee != owner:
                total_outflow += int(amt)

        if int(self.state.available_cash_of(owner)) < total_outflow:
            raise ValueError(
                f"{owner} 可用现金不足以支付多跳中转总费用：需要 {total_outflow}，可用 {int(self.state.available_cash_of(owner))}"
            )

        self._move_seq += 1
        base_id = f"hubship_{self._move_seq}"
        prefix = tx_id_prefix or f"multihop:{base_id}"
        effects: list[Effect] = []

        def _append_fee(tag: str, amount: Gold, payee: PolisId | None, reason: str) -> None:
            if int(amount) <= 0:
                return
            if payee is not None and payee != owner:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{prefix}:{tag}",
                        payer_id=owner,
                        payee_id=payee,
                        amount=amount,
                        reason=reason,
                    )
                )
            elif payee is None:
                effects.append(
                    SystemCashEffect(
                        tx_id=f"{prefix}:{tag}",
                        polis_id=owner,
                        delta=-int(amount),
                        reason=reason,
                    )
                )

        _append_fee("leg1_freight", leg1_freight, hub, f"中转首段运费({orig}->{hub})")
        _append_fee("leg2_freight", leg2_freight, hub, f"中转次段运费({hub}->{dest})")
        _append_fee("hub_margin", q.hub_margin_fee, hub, f"贸易枢纽中转服务费({orig}->{hub}->{dest})")
        _append_fee("leg1_toll", leg1_toll, edge1.controller_id, f"中转首段通行费({orig}->{hub})")
        _append_fee("leg2_toll", leg2_toll, edge2.controller_id, f"中转次段通行费({hub}->{dest})")
        _append_fee("leg1_escort", esc1, ep, f"中转首段护航费({orig}->{hub})")
        _append_fee("leg2_escort", esc2, ep, f"中转次段护航费({hub}->{dest})")

        res = self.bus.apply_effects(effects)

        t0 = self.state.clock.now
        t1 = t0 + edge1.distance_seconds
        t2 = t1 + edge2.distance_seconds
        m1 = InTransitMovement(
            movement_id=f"{base_id}_leg1",
            kind="cargo",
            owner_id=owner,
            origin=orig,
            destination=hub,
            depart_time=SimTime(t0),
            arrival_time=SimTime(t1),
            asset_id=aid,
            qty=norm_qty,
            escorted=escorted,
            completed=False,
        )
        m2 = InTransitMovement(
            movement_id=f"{base_id}_leg2",
            kind="cargo",
            owner_id=owner,
            origin=hub,
            destination=dest,
            depart_time=SimTime(t1),
            arrival_time=SimTime(t2),
            asset_id=aid,
            qty=norm_qty,
            escorted=escorted,
            completed=False,
        )
        self.state.world_map.movements.extend([m1, m2])
        return [m1, m2], res


# =====================================================================
# 5. 三方独家经销与贴息担保助手（Section 4.4 / T07）
# =====================================================================


@dataclass(frozen=True)
class TriPartyDistributionOffer:
    trade_polis_id: PolisId
    borrower_id: PolisId
    lender_id: PolisId
    asset_id: AssetId
    loan_principal: Gold
    base_interest_rate: float
    subsidized_rate_delta: float
    borrower_effective_rate: float
    interest_subsidy_amount: Gold
    borrower_interest_amount: Gold
    guarantee_cap: Gold
    exclusive_duration_weeks: float
    exclusive_commission_rate: float
    expected_commission_income: Gold
    expected_guarantee_loss: Gold
    estimated_net_benefit: Gold
    affordable: bool
    note: str = ""


@dataclass
class TriPartyDistributionContract:
    contract_id: str
    offer: TriPartyDistributionOffer
    activated_at: SimTime
    expires_at: SimTime
    guarantee_drawn: Gold = Gold(0)
    status: Literal["active", "closed", "expired"] = "active"

    @property
    def remaining_guarantee(self) -> Gold:
        return to_gold(max(0, int(self.offer.guarantee_cap) - int(self.guarantee_drawn)))


@dataclass(frozen=True)
class GuaranteePayoutResult:
    contract_id: str
    requested_default_amount: Gold
    paid_by_trade_polis: Gold
    uncovered_shortfall: Gold
    remaining_guarantee: Gold
    settlement: SettlementResult


class TriPartyDistributionService:
    """三方独家经销与贴息担保服务（第 4.4 节 / T07）。

    机制：
    - 贸易城邦向贷款方补贴借款方部分利息（即时或签约结算），并锁定一笔封顶担保金；
    - 作为对价，借款方在约定期限内授予贸易城邦指定资产的独家经销权（合同登记，仍不破坏引擎层的直接贸易自由原则）；
    - 若借款方违约，贷款方可在封顶额度内向贸易城邦追偿；到期或结清后释放剩余锁定担保金。
    """

    def __init__(self, state: WorldState, bus: SettlementBus) -> None:
        self.state = state
        self.bus = bus
        self.contracts: dict[str, TriPartyDistributionContract] = {}
        self._seq = 0

    def build_offer(
        self,
        trade_polis_id: str | PolisId,
        borrower_id: str | PolisId,
        lender_id: str | PolisId,
        asset_id: str | AssetId,
        loan_principal: int | float,
        base_interest_rate: float,
        subsidized_rate_delta: float,
        guarantee_cap: int | float,
        exclusive_duration_weeks: float,
        exclusive_commission_rate: float,
        expected_distribution_volume: float = 0.0,
        expected_unit_price: float = 0.0,
        default_probability: float = 0.05,
    ) -> TriPartyDistributionOffer:
        """构建并测算三方贴息担保 + 独家经销报价方案。"""
        tp = _as_polis(trade_polis_id)
        borrower = _as_polis(borrower_id)
        lender = _as_polis(lender_id)
        aid = _as_asset(asset_id)
        self.state.assets.get(aid)

        if len({tp, borrower, lender}) < 3:
            raise ValueError("三方协议的贸易城邦、借款方与贷款方必须为三个不同城邦")
        principal = to_gold(loan_principal)
        if int(principal) <= 0:
            raise ValueError("贷款本金必须为正")
        if base_interest_rate <= 0:
            raise ValueError("基础利率必须为正")
        if subsidized_rate_delta <= 0 or subsidized_rate_delta > base_interest_rate + 1e-9:
            raise ValueError("贴息幅度必须大于 0 且不超过基础利率")
        cap = to_gold(guarantee_cap)
        if int(cap) < 0:
            raise ValueError("担保上限不能为负")
        if exclusive_duration_weeks <= 0:
            raise ValueError("独家经销期限必须为正")
        if not (0.0 <= default_probability <= 1.0):
            raise ValueError("违约概率必须在 [0, 1] 之间")

        comm_rate = _validate_broker_fee_rate(self.state, tp, exclusive_commission_rate)
        eff_rate = round(max(0.0, base_interest_rate - subsidized_rate_delta), 6)
        subsidy_amt = to_gold(int(principal) * subsidized_rate_delta)
        borrower_interest = to_gold(int(principal) * eff_rate)

        exp_comm = to_gold(max(0.0, expected_distribution_volume) * max(0.0, expected_unit_price) * comm_rate)
        exp_guar_loss = to_gold(int(cap) * default_probability)
        est_net = to_gold(int(exp_comm) - int(subsidy_amt) - int(exp_guar_loss))

        avail_cash = int(self.state.available_cash_of(tp))
        affordable = avail_cash >= int(subsidy_amt) + int(cap)

        return TriPartyDistributionOffer(
            trade_polis_id=tp,
            borrower_id=borrower,
            lender_id=lender,
            asset_id=aid,
            loan_principal=principal,
            base_interest_rate=base_interest_rate,
            subsidized_rate_delta=subsidized_rate_delta,
            borrower_effective_rate=eff_rate,
            interest_subsidy_amount=subsidy_amt,
            borrower_interest_amount=borrower_interest,
            guarantee_cap=cap,
            exclusive_duration_weeks=exclusive_duration_weeks,
            exclusive_commission_rate=comm_rate,
            expected_commission_income=exp_comm,
            expected_guarantee_loss=exp_guar_loss,
            estimated_net_benefit=est_net,
            affordable=affordable,
            note=(
                f"借款方利率由 {base_interest_rate*100:.2f}% 降至 {eff_rate*100:.2f}%，"
                f"贸易方贴息 {int(subsidy_amt)}、封顶担保 {int(cap)}，换取 {exclusive_duration_weeks:g} 周 {aid} 独家经销"
            ),
        )

    def activate_offer(
        self,
        offer: TriPartyDistributionOffer,
        contract_id: str | None = None,
        tx_id_prefix: str | None = None,
    ) -> tuple[TriPartyDistributionContract, SettlementResult]:
        """生效三方协议：通过 SettlementBus 支付贴息给贷款方，锁定封顶担保现金并登记有期限独家经销合同。"""
        need_cash = int(offer.interest_subsidy_amount) + int(offer.guarantee_cap)
        avail = int(self.state.available_cash_of(offer.trade_polis_id))
        if avail < need_cash:
            raise ValueError(
                f"贸易城邦 {offer.trade_polis_id} 可用现金不足：贴息+担保需 {need_cash}，可用 {avail}"
            )

        self._seq += 1
        cid = contract_id or f"triparty_{self._seq}"
        if cid in self.contracts:
            raise ValueError(f"三方协议编号已存在: {cid}")

        prefix = tx_id_prefix or f"triparty:{cid}"
        effects: list[Effect] = []
        if int(offer.interest_subsidy_amount) > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{prefix}:subsidy",
                    payer_id=offer.trade_polis_id,
                    payee_id=offer.lender_id,
                    amount=offer.interest_subsidy_amount,
                    reason=f"三方协议贴息({offer.borrower_id} 贷款本金 {int(offer.loan_principal)})",
                )
            )
        settlement = self.bus.apply_effects(effects)

        if int(offer.guarantee_cap) > 0:
            _lock_cash(self.state, offer.trade_polis_id, offer.guarantee_cap)

        now = SimTime(self.state.clock.now)
        expires = SimTime(self.state.clock.now + offer.exclusive_duration_weeks * SECONDS_PER_WEEK)
        contract = TriPartyDistributionContract(
            contract_id=cid,
            offer=offer,
            activated_at=now,
            expires_at=expires,
            guarantee_drawn=Gold(0),
            status="active",
        )
        self.contracts[cid] = contract

        ckey = ContractId(f"triparty:{cid}")
        self.state.contracts[ckey] = {
            "type": "triparty_exclusive_distribution",
            "trade_polis_id": offer.trade_polis_id,
            "borrower_id": offer.borrower_id,
            "lender_id": offer.lender_id,
            "asset_id": offer.asset_id,
            "loan_principal": int(offer.loan_principal),
            "interest_subsidy": int(offer.interest_subsidy_amount),
            "guarantee_cap": int(offer.guarantee_cap),
            "exclusive_commission_rate": offer.exclusive_commission_rate,
            "activated_at": float(now),
            "expires_at": float(expires),
            "status": "active",
        }
        self.state.contract_visibility[ckey] = Visibility.BILATERAL
        return contract, settlement

    def is_exclusive_active(self, contract_id: str, at_time: float | None = None) -> bool:
        """检查独家经销权在指定时刻（默认当前世界时钟）是否仍处于有效期内。"""
        if contract_id not in self.contracts:
            raise KeyError(f"未找到三方协议: {contract_id}")
        c = self.contracts[contract_id]
        t = self.state.clock.now if at_time is None else float(at_time)
        return c.status == "active" and t <= float(c.expires_at) + 1e-9

    def call_guarantee(
        self,
        contract_id: str,
        defaulted_amount: int | float,
        tx_id_prefix: str | None = None,
    ) -> GuaranteePayoutResult:
        """借款方违约时触发封顶担保赔付：严格以剩余担保上限封顶，经由 SettlementBus 赔付贷款方。"""
        if contract_id not in self.contracts:
            raise KeyError(f"未找到三方协议: {contract_id}")
        c = self.contracts[contract_id]
        if c.status != "active":
            raise ValueError(f"三方协议 {contract_id} 已处于 {c.status} 状态，不可再触发担保")

        req = to_gold(defaulted_amount)
        if int(req) <= 0:
            raise ValueError("违约追偿金额必须为正")

        rem_cap = int(c.remaining_guarantee)
        payout = to_gold(min(int(req), rem_cap))
        shortfall = to_gold(int(req) - int(payout))

        if int(payout) > 0 and int(self.state.cash_of(c.offer.trade_polis_id)) < int(payout):
            raise ValueError(f"贸易城邦 {c.offer.trade_polis_id} 现金不足以履行担保赔付")

        prefix = tx_id_prefix or f"triparty:{contract_id}:guarantee:{int(c.guarantee_drawn) + int(payout)}"
        effects: list[Effect] = []
        if int(payout) > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{prefix}:payout",
                    payer_id=c.offer.trade_polis_id,
                    payee_id=c.offer.lender_id,
                    amount=payout,
                    reason=f"三方协议封顶担保赔付({contract_id})",
                )
            )
        settlement = self.bus.apply_effects(effects)

        if int(payout) > 0:
            _unlock_cash(self.state, c.offer.trade_polis_id, payout)
            c.guarantee_drawn = to_gold(int(c.guarantee_drawn) + int(payout))

        return GuaranteePayoutResult(
            contract_id=contract_id,
            requested_default_amount=req,
            paid_by_trade_polis=payout,
            uncovered_shortfall=shortfall,
            remaining_guarantee=c.remaining_guarantee,
            settlement=settlement,
        )

    def release_contract(
        self,
        contract_id: str,
        expired: bool = False,
    ) -> Gold:
        """结清或到期释放剩余锁定担保金，并终止独家经销权。"""
        if contract_id not in self.contracts:
            raise KeyError(f"未找到三方协议: {contract_id}")
        c = self.contracts[contract_id]
        if c.status != "active":
            return Gold(0)

        released = c.remaining_guarantee
        if int(released) > 0:
            _unlock_cash(self.state, c.offer.trade_polis_id, released)

        c.status = "expired" if expired else "closed"
        self.state.contracts[ContractId(f"triparty:{contract_id}")]["status"] = c.status
        return released
