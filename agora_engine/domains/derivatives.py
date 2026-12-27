"""v1.2 中央交易所大宗期货清算（CCP）、三方标准仓单质押与三方保理分销引擎。

设计原则：
- 为城邦提供可选的高级交易与多方金融工具箱，不强制使用，由城邦按利益自主决定；
- 所有保证金、手续费、仓单托管、保理垫资与到期差价清算均严格经 SettlementBus 入统一总账，
  100% 保证资金与实物资产守恒。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.bus import AssetTransferEffect, CashTransferEffect, Effect, SettlementBus
from ..core.pricing import compute_futures_fair_price
from ..core.schema import AssetId, PolisId, to_gold
from ..core.world_state import WorldState
from .commodities import DEFAULT_REFERENCE_PRICES

FUTURES_ASSETS: tuple[str, ...] = ("grain", "bullion", "fuel", "infra_t4", "arms_t4")
RECEIPT_ASSETS: tuple[str, ...] = ("grain_t4", "infra_t4", "arms_t4", "fuel", "bullion")


@dataclass
class FuturesOrder:
    trader_id: str
    hub_id: str
    asset_id: str
    side: str  # "long" (buy future) | "short" (sell future)
    strike_price: float
    qty: int


@dataclass
class FuturesContract:
    contract_id: str
    hub_id: str
    asset_id: str
    long_id: str
    short_id: str
    strike_price: float
    qty: int
    margin_each: int
    open_week: int
    settle_week: int
    settled: bool = False


class FuturesClearingHouse:
    """贸易城邦中央对手方（CCP）大宗商品期货清算所。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.contracts: list[FuturesContract] = []
        self._seq = 0

    def match_orders(
        self,
        orders: list[FuturesOrder],
        *,
        week: int,
        term_weeks: int = 6,
        margin_ratio: float = 0.20,
        fee_ratio: float = 0.015,
        tx_prefix: str = "fut",
    ) -> list[FuturesContract]:
        """按 (hub_id, asset_id) 撮合多空期货挂单，向双方收 20% 保证金与 1.5% 交易所手续费。"""
        opened: list[FuturesContract] = []
        buckets: dict[tuple[str, str], list[FuturesOrder]] = {}
        for o in orders:
            if o.asset_id in FUTURES_ASSETS and o.qty > 0 and o.strike_price > 0:
                buckets.setdefault((o.hub_id, o.asset_id), []).append(o)

        for (hub_id, asset_id), group in buckets.items():
            longs = sorted([o for o in group if o.side == "long"], key=lambda x: -x.strike_price)
            shorts = sorted([o for o in group if o.side == "short"], key=lambda x: x.strike_price)
            li, si = 0, 0
            while li < len(longs) and si < len(shorts):
                lo, sh = longs[li], shorts[si]
                if lo.trader_id == sh.trader_id:
                    si += 1
                    continue
                if lo.strike_price < sh.strike_price:
                    break
                qty = min(lo.qty, sh.qty)
                strike = round((lo.strike_price + sh.strike_price) / 2.0, 2)
                notional = strike * qty
                margin = max(20, int(to_gold(notional * margin_ratio)))
                fee = max(2, int(to_gold(notional * fee_ratio)))
                if int(self.ws.available_cash_of(lo.trader_id)) < margin + fee:
                    li += 1
                    continue
                if int(self.ws.available_cash_of(sh.trader_id)) < margin + fee:
                    si += 1
                    continue

                self._seq += 1
                cid = f"FUT-{self._seq:04d}"
                effs: list[Effect] = []
                if lo.trader_id != hub_id:
                    effs.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:ml:{cid}",
                            payer_id=PolisId(lo.trader_id),
                            payee_id=PolisId(hub_id),
                            amount=to_gold(margin + fee),
                            reason=f"期货多头保证金+手续费 {cid} ({asset_id}@{strike})",
                        )
                    )
                if sh.trader_id != hub_id:
                    effs.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:ms:{cid}",
                            payer_id=PolisId(sh.trader_id),
                            payee_id=PolisId(hub_id),
                            amount=to_gold(margin + fee),
                            reason=f"期货空头保证金+手续费 {cid} ({asset_id}@{strike})",
                        )
                    )
                if effs:
                    self.bus.apply_effects(effs)

                c = FuturesContract(
                    contract_id=cid,
                    hub_id=hub_id,
                    asset_id=asset_id,
                    long_id=lo.trader_id,
                    short_id=sh.trader_id,
                    strike_price=strike,
                    qty=qty,
                    margin_each=margin,
                    open_week=week,
                    settle_week=week + term_weeks,
                )
                self.contracts.append(c)
                opened.append(c)
                lo.qty -= qty
                sh.qty -= qty
                if lo.qty <= 0:
                    li += 1
                if sh.qty <= 0:
                    si += 1
        return opened

    def settle_due(
        self,
        *,
        week: int,
        exchange_prices: dict[str, dict[str, float]],
        tx_prefix: str = "futset",
    ) -> list[dict[str, Any]]:
        """到期按现货参考价自动进行现金差价清算（盈亏以保证金为上限，100% 复式守恒）。"""
        settled_reports: list[dict[str, Any]] = []
        for c in self.contracts:
            if c.settled or c.settle_week > week:
                continue
            spot = float(
                exchange_prices.get(c.hub_id, {}).get(
                    c.asset_id, DEFAULT_REFERENCE_PRICES.get(c.asset_id, c.strike_price)
                )
            )
            pnl_long = int(round((spot - c.strike_price) * c.qty))
            # 盈亏在双方保证金范围内由清算所划转（保证清算所绝不穿仓）
            capped_pnl = max(-c.margin_each, min(c.margin_each, pnl_long))
            long_return = c.margin_each + capped_pnl
            short_return = c.margin_each - capped_pnl

            effs: list[Effect] = []
            avail_hub = int(self.ws.available_cash_of(c.hub_id))
            pay_long = min(long_return, avail_hub) if c.long_id != c.hub_id else 0
            if pay_long > 0:
                effs.append(
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:l:{c.contract_id}",
                        payer_id=PolisId(c.hub_id),
                        payee_id=PolisId(c.long_id),
                        amount=to_gold(pay_long),
                        reason=f"期货到期结算多头 {c.contract_id} (spot={spot} vs strike={c.strike_price})",
                    )
                )
                avail_hub -= pay_long
            pay_short = min(short_return, avail_hub) if c.short_id != c.hub_id else 0
            if pay_short > 0:
                effs.append(
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:s:{c.contract_id}",
                        payer_id=PolisId(c.hub_id),
                        payee_id=PolisId(c.short_id),
                        amount=to_gold(pay_short),
                        reason=f"期货到期结算空头 {c.contract_id} (spot={spot} vs strike={c.strike_price})",
                    )
                )
            if effs:
                self.bus.apply_effects(effs)
            c.settled = True
            settled_reports.append(
                {
                    "contract_id": c.contract_id,
                    "hub": c.hub_id,
                    "asset": c.asset_id,
                    "long": c.long_id,
                    "short": c.short_id,
                    "strike": c.strike_price,
                    "spot": spot,
                    "pnl_long": capped_pnl,
                }
            )
        return settled_reports

    def open_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "id": c.contract_id,
                "hub": c.hub_id,
                "asset": c.asset_id,
                "long": c.long_id,
                "short": c.short_id,
                "strike": c.strike_price,
                "qty": c.qty,
                "settle_week": c.settle_week,
            }
            for c in self.contracts
            if not c.settled
        ][-8:]


def generate_market_maker_futures_orders(
    ws: WorldState,
    *,
    trade_hubs: list[str],
    exchange_prices: dict[str, dict[str, float]],
    weekly_deposit_rate: float,
    weather_code: str,
    spread: float = 0.03,
) -> tuple[list[FuturesOrder], dict[str, dict[str, float]]]:
    """贸易城邦大宗做市商（Market Maker）：按持有成本模型自动提供常设期货双边报价，解决冷启动。"""
    mm_orders: list[FuturesOrder] = []
    fair_table: dict[str, dict[str, float]] = {}
    for hub in trade_hubs:
        fair_table[hub] = {}
        avail_cash = int(ws.available_cash_of(hub))
        for asset in FUTURES_ASSETS:
            spot = float(exchange_prices.get(hub, {}).get(asset, DEFAULT_REFERENCE_PRICES.get(asset, 20.0)))
            fair = compute_futures_fair_price(
                spot_price=spot,
                weekly_deposit_rate=weekly_deposit_rate,
                spoilage_rate=0.015,
                weather_code=weather_code,
                asset_id=asset,
                term_weeks=6,
            )
            fair_table[hub][asset] = fair
            if avail_cash >= 1200:
                mm_qty = 25 if asset == "grain" else (12 if asset in ("fuel", "infra_t4") else 6)
                mm_orders.append(FuturesOrder(hub, hub, asset, "long", round(fair * (1.0 - spread), 2), mm_qty))
                mm_orders.append(FuturesOrder(hub, hub, asset, "short", round(fair * (1.0 + spread), 2), mm_qty))
    return mm_orders, fair_table


def issue_warehouse_receipt_pledge(
    ws: WorldState,
    bus: SettlementBus,
    *,
    owner_id: str,
    hub_id: str,
    bank_id: str,
    asset_id: str,
    qty: int,
    receipt_collateral_book: dict[tuple[str, str], float],
    exchange_prices: dict[str, dict[str, float]],
    tx_id_prefix: str,
) -> dict[str, Any] | None:
    """三方标准仓单质押：货主存货至贸易邦仓库（付1%托管费），凭仓单向金融邦登记贷款抵押品。"""
    if asset_id not in RECEIPT_ASSETS or qty <= 0 or owner_id in (hub_id, bank_id):
        return None
    actual = min(int(qty), int(ws.available_asset_of(PolisId(owner_id), asset_id)))
    if actual <= 0:
        return None
    ref_p = float(exchange_prices.get(hub_id, {}).get(asset_id, DEFAULT_REFERENCE_PRICES.get(asset_id, 25.0)))
    gross_val = actual * ref_p
    custody_fee = max(2, int(to_gold(gross_val * 0.01)))
    if int(ws.available_cash_of(owner_id)) < custody_fee:
        return None

    bus.apply_effects(
        [
            AssetTransferEffect(
                tx_id=f"{tx_id_prefix}:asset",
                sender_id=PolisId(owner_id),
                receiver_id=PolisId(hub_id),
                asset_id=AssetId(asset_id),
                qty=float(actual),
                reason=f"标准仓单入库 {owner_id}->{hub_id} ({asset_id}x{actual})",
            ),
            CashTransferEffect(
                tx_id=f"{tx_id_prefix}:fee",
                payer_id=PolisId(owner_id),
                payee_id=PolisId(hub_id),
                amount=to_gold(custody_fee),
                reason=f"仓单托管费 {owner_id}->{hub_id}",
            ),
        ]
    )
    pledged_val = round(gross_val * 0.85, 2)
    receipt_collateral_book[(owner_id, bank_id)] = receipt_collateral_book.get((owner_id, bank_id), 0.0) + pledged_val
    return {
        "owner": owner_id,
        "hub": hub_id,
        "bank": bank_id,
        "asset": asset_id,
        "qty": actual,
        "collateral_added": pledged_val,
        "custody_fee": custody_fee,
    }


@dataclass
class TriPartyFactoringDeal:
    deal_id: str
    seller_id: str
    trader_id: str
    bank_id: str
    asset_id: str
    qty: int
    advance_paid: int
    repay_due: int
    settle_week: int
    settled: bool = False


class TriPartyFactoringService:
    """三方保理分销（货主 + 贸易邦承销 + 金融邦提前垫资 75%），各取所需。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.deals: list[TriPartyFactoringDeal] = []
        self._seq = 0

    def create_deal(
        self,
        *,
        seller_id: str,
        trader_id: str,
        bank_id: str,
        asset_id: str,
        qty: int,
        week: int,
        exchange_prices: dict[str, dict[str, float]],
        tx_prefix: str,
    ) -> TriPartyFactoringDeal | None:
        if asset_id not in RECEIPT_ASSETS or qty <= 0 or seller_id in (trader_id, bank_id):
            return None
        actual = min(int(qty), int(self.ws.available_asset_of(PolisId(seller_id), asset_id)))
        if actual <= 0:
            return None
        ref_p = float(exchange_prices.get(trader_id, {}).get(asset_id, DEFAULT_REFERENCE_PRICES.get(asset_id, 25.0)))
        gross = actual * ref_p
        advance = int(to_gold(gross * 0.75))
        repay_due = int(to_gold(gross * 0.80))  # 金融邦赚 5% 账期利差，贸易邦拿货赚 20% 经销毛利
        if advance <= 0 or int(self.ws.available_cash_of(bank_id)) < advance + 500:
            return None

        self._seq += 1
        did = f"TPF-{self._seq:04d}"
        self.bus.apply_effects(
            [
                AssetTransferEffect(
                    tx_id=f"{tx_prefix}:goods:{did}",
                    sender_id=PolisId(seller_id),
                    receiver_id=PolisId(trader_id),
                    asset_id=AssetId(asset_id),
                    qty=float(actual),
                    reason=f"三方保理委托交货 {did} ({seller_id}->{trader_id})",
                ),
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:adv:{did}",
                    payer_id=PolisId(bank_id),
                    payee_id=PolisId(seller_id),
                    amount=to_gold(advance),
                    reason=f"三方保理提前垫资 {did} ({bank_id}->{seller_id})",
                ),
            ]
        )
        deal = TriPartyFactoringDeal(
            deal_id=did,
            seller_id=seller_id,
            trader_id=trader_id,
            bank_id=bank_id,
            asset_id=asset_id,
            qty=actual,
            advance_paid=advance,
            repay_due=repay_due,
            settle_week=week + 4,
        )
        self.deals.append(deal)
        return deal

    def settle_due(self, *, week: int, tx_prefix: str) -> int:
        settled = 0
        for d in self.deals:
            if d.settled or d.settle_week > week:
                continue
            pay = min(d.repay_due, int(self.ws.available_cash_of(d.trader_id)))
            if pay > 0:
                self.bus.apply_effects(
                    [
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:rep:{d.deal_id}",
                            payer_id=PolisId(d.trader_id),
                            payee_id=PolisId(d.bank_id),
                            amount=to_gold(pay),
                            reason=f"三方保理到期回款 {d.deal_id} ({d.trader_id}->{d.bank_id})",
                        )
                    ]
                )
            d.settled = True
            settled += 1
        return settled
