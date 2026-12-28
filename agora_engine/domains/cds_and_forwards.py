"""Agora v2.0 长期定制远期协议（Forwards）、主权主动违约与信用违约互换（CDS）引擎。

100% 纯 Python 标准库零依赖，所有资金与货物流转严格经 SettlementBus 走统一复式总账：
1. LongTermForwardBook（Layer 2 进阶）：
   - 城邦间可签署 12~24 周 OTC 长期远期锁价合约（不收交易所保证金，纯靠双边商业信用支撑）；
   - 到期自动按锁定价实物交割；若一方违约不交货或不付款，重挫四维外交账本的 commercial_reliability。
2. SovereignCDSDesk（Layer 3 华尔街 DLC）：
   - 允许债务沉重的城邦宣布【主权主动违约 / 削债重组】（declare_sovereign_default），保住国内现金流但评级跌穿至 D；
   - 支持【裸买 CDS】（Naked CDS）：任何城邦（无论是否持有对方债券）均可买入挂钩某国信用的 CDS，按精算利差每周付保费；
   - 支持【二级市场转让与平仓】（transfer_cds）：当参考国战事失利、评级暴跌导致 CDS 市值飙升时，持有人可直接高价转卖提前获利；
   - 一旦参考国触发实质违约或主动违约，所有存续 CDS 立即按 Notional * (1 - Recovery) 触发清算赔付（承保银行现金不足时按同级比例清算，绝不凭空造钱）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.bus import AssetTransferEffect, CashTransferEffect, Effect, SettlementBus
from ..core.diplomacy import MultilateralDiplomacyLedger
from ..core.pricing import (
    compute_cds_mtm_value,
    compute_cds_spread,
    compute_european_option_premium,
)
from ..core.schema import AssetId, PolisId, to_gold
from ..core.world_state import WorldState


# ---------------------------------------------------------------------------
# 1. OTC 长期双边远期锁价合约（Forwards，Layer 2）
# ---------------------------------------------------------------------------


@dataclass
class LongTermForwardContract:
    forward_id: str
    seller_id: str
    buyer_id: str
    asset_id: str
    qty: int
    locked_price: float
    signed_week: int
    delivery_week: int
    status: str = "active"  # active | settled | defaulted_seller | defaulted_buyer


class LongTermForwardBook:
    """OTC 长期双边定制远期合约簿（12~24 周，零保证金，强绑定双边商业履约信用）。"""

    def __init__(
        self,
        ws: WorldState,
        bus: SettlementBus,
        diplomacy: MultilateralDiplomacyLedger | None = None,
    ) -> None:
        self.ws = ws
        self.bus = bus
        self.diplomacy = diplomacy
        self.contracts: list[LongTermForwardContract] = []
        self._seq = 0

    def sign_forward(
        self,
        *,
        seller_id: str,
        buyer_id: str,
        asset_id: str,
        qty: int,
        locked_price: float,
        week: int,
        term_weeks: int = 16,
    ) -> LongTermForwardContract | None:
        if seller_id == buyer_id or qty <= 0 or locked_price <= 0:
            return None
        term = max(8, min(36, int(term_weeks)))
        self._seq += 1
        fid = f"FWD-{self._seq:04d}"
        c = LongTermForwardContract(
            forward_id=fid,
            seller_id=seller_id,
            buyer_id=buyer_id,
            asset_id=asset_id,
            qty=int(qty),
            locked_price=round(float(locked_price), 2),
            signed_week=week,
            delivery_week=week + term,
        )
        self.contracts.append(c)
        if self.diplomacy is not None:
            self.diplomacy.record_event(
                week=week,
                observer_id=buyer_id,
                target_id=seller_id,
                domain="commercial_reliability",
                delta=0.03,
                reason=f"签署长期远期锁价合约 {fid} ({asset_id}x{qty}@{c.locked_price})",
                symmetric=True,
                ws=self.ws,
            )
        return c

    def settle_due(self, *, week: int, tx_prefix: str = "fwdset") -> list[dict[str, Any]]:
        """到期自动实物交割；任一方履约不足记为商业违约并重挫 commercial_reliability。"""
        reports: list[dict[str, Any]] = []
        for c in self.contracts:
            if c.status != "active" or c.delivery_week > week:
                continue
            cost = int(to_gold(c.qty * c.locked_price))
            seller_avail = float(self.ws.available_asset_of(PolisId(c.seller_id), c.asset_id))
            buyer_avail = int(self.ws.available_cash_of(c.buyer_id))

            if seller_avail < c.qty:
                c.status = "defaulted_seller"
                if self.diplomacy is not None:
                    self.diplomacy.record_event(
                        week=week,
                        observer_id=c.buyer_id,
                        target_id=c.seller_id,
                        domain="commercial_reliability",
                        delta=-0.18,
                        reason=f"长期远期合约卖方违约未交货 {c.forward_id}",
                        ws=self.ws,
                    )
                reports.append({"forward_id": c.forward_id, "status": c.status, "seller": c.seller_id, "buyer": c.buyer_id})
                continue

            if buyer_avail < cost:
                c.status = "defaulted_buyer"
                if self.diplomacy is not None:
                    self.diplomacy.record_event(
                        week=week,
                        observer_id=c.seller_id,
                        target_id=c.buyer_id,
                        domain="commercial_reliability",
                        delta=-0.18,
                        reason=f"长期远期合约买方违约未付款 {c.forward_id}",
                        ws=self.ws,
                    )
                reports.append({"forward_id": c.forward_id, "status": c.status, "seller": c.seller_id, "buyer": c.buyer_id})
                continue

            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:c:{c.forward_id}",
                        payer_id=PolisId(c.buyer_id),
                        payee_id=PolisId(c.seller_id),
                        amount=to_gold(cost),
                        reason=f"长期远期合约到期货款 {c.forward_id} ({c.asset_id}x{c.qty}@{c.locked_price})",
                    ),
                    AssetTransferEffect(
                        tx_id=f"{tx_prefix}:a:{c.forward_id}",
                        sender_id=PolisId(c.seller_id),
                        receiver_id=PolisId(c.buyer_id),
                        asset_id=AssetId(c.asset_id),
                        qty=float(c.qty),
                        reason=f"长期远期合约到期交割 {c.forward_id}",
                    ),
                ]
            )
            c.status = "settled"
            if self.diplomacy is not None:
                self.diplomacy.record_event(
                    week=week,
                    observer_id=c.buyer_id,
                    target_id=c.seller_id,
                    domain="commercial_reliability",
                    delta=0.06,
                    reason=f"长期远期合约按约交割 {c.forward_id}",
                    symmetric=True,
                    ws=self.ws,
                )
            reports.append({"forward_id": c.forward_id, "status": "settled", "cost": cost, "qty": c.qty})
        return reports


# ---------------------------------------------------------------------------
# 2. 主权主动违约与信用违约互换（CDS + 二级市场转手，Layer 3 DLC）
# ---------------------------------------------------------------------------


@dataclass
class CDSContract:
    cds_id: str
    buyer_id: str                 # 当前保护买方（支持裸买，可二级市场转让变更）
    seller_id: str                # 保护卖方（通常为金融城邦）
    reference_entity: str         # 挂钩的参考主权城邦（如疯狂举债的军事邦）
    notional: int                 # 名义保护本金
    locked_annual_spread: float   # 签约时锁定的年化利差
    locked_weekly_spread: float   # 签约时锁定的周度保费率
    opened_week: int
    maturity_week: int
    status: str = "active"        # active | triggered | expired | lapsed
    total_spread_paid: int = 0
    payout_paid: int = 0
    unpaid_shortfall: int = 0
    transfer_history: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SovereignDefaultEvent:
    week: int
    defaulter_id: str
    recovery_ratio: float
    cds_triggered_count: int
    total_cds_payout: int
    total_bank_shortfall: int


class SovereignCDSDesk:
    """主权信用违约互换（CDS）交易台与主动主权违约触发中枢。"""

    def __init__(
        self,
        ws: WorldState,
        bus: SettlementBus,
        diplomacy: MultilateralDiplomacyLedger | None = None,
    ) -> None:
        self.ws = ws
        self.bus = bus
        self.diplomacy = diplomacy
        self.contracts: list[CDSContract] = []
        self.default_events: list[SovereignDefaultEvent] = []
        self._seq = 0

    def buy_cds(
        self,
        *,
        buyer_id: str,
        seller_id: str,
        reference_entity: str,
        notional: int,
        reference_implied_pd: float,
        week: int,
        term_weeks: int = 12,
        tx_prefix: str = "cdsopen",
    ) -> CDSContract | None:
        """买入 CDS（支持裸买：buyer_id 无需持有 reference_entity 的任何债券），首周即付一期保费。"""
        if buyer_id == seller_id or seller_id == reference_entity or notional < 200:
            return None
        # 审慎承保校验：卖方银行可用现金须至少覆盖名义本金的 35%
        if int(self.ws.available_cash_of(seller_id)) < int(notional * 0.35):
            return None
        sp = compute_cds_spread(implied_pd=reference_implied_pd)
        first_prem = max(5, int(round(notional * sp["weekly_spread"])))
        if int(self.ws.available_cash_of(buyer_id)) < first_prem:
            return None

        self._seq += 1
        cid = f"CDS-{self._seq:04d}"
        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:{cid}",
                    payer_id=PolisId(buyer_id),
                    payee_id=PolisId(seller_id),
                    amount=to_gold(first_prem),
                    reason=f"买入主权CDS首期保费 {cid} (挂钩 {reference_entity}, 名义{notional}, 年化{sp['annual_spread']*100:.1f}%)",
                )
            ]
        )
        c = CDSContract(
            cds_id=cid,
            buyer_id=buyer_id,
            seller_id=seller_id,
            reference_entity=reference_entity,
            notional=int(notional),
            locked_annual_spread=sp["annual_spread"],
            locked_weekly_spread=sp["weekly_spread"],
            opened_week=week,
            maturity_week=week + max(4, int(term_weeks)),
            total_spread_paid=first_prem,
        )
        self.contracts.append(c)
        return c

    def collect_weekly_spreads(self, *, week: int, tx_prefix: str = "cdswk") -> tuple[int, int]:
        """每周收取存续 CDS 的定期利差保费；到期自动结束，买方断供保费则保单失效。"""
        collected, lapsed = 0, 0
        for c in self.contracts:
            if c.status != "active":
                continue
            if week > c.maturity_week:
                c.status = "expired"
                continue
            if week == c.opened_week:
                continue  # 开仓当周已付首期
            prem = max(5, int(round(c.notional * c.locked_weekly_spread)))
            if int(self.ws.available_cash_of(c.buyer_id)) >= prem:
                self.bus.apply_effects(
                    [
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:{c.cds_id}:w{week}",
                            payer_id=PolisId(c.buyer_id),
                            payee_id=PolisId(c.seller_id),
                            amount=to_gold(prem),
                            reason=f"CDS周度利差保费 {c.cds_id} ({c.reference_entity})",
                        )
                    ]
                )
                c.total_spread_paid += prem
                collected += prem
            else:
                c.status = "lapsed"
                lapsed += 1
        return collected, lapsed

    def quote_secondary_mtm(self, *, cds_id: str, current_reference_pd: float, week: int) -> float:
        """计算某张存续 CDS 在二级市场的公允转让价值（Mark-to-Market）。"""
        c = next((x for x in self.contracts if x.cds_id == cds_id and x.status == "active"), None)
        if c is None:
            return 0.0
        cur_sp = compute_cds_spread(implied_pd=current_reference_pd)
        rem_w = max(0, c.maturity_week - week)
        return compute_cds_mtm_value(
            notional=float(c.notional),
            locked_weekly_spread=c.locked_weekly_spread,
            current_weekly_spread=cur_sp["weekly_spread"],
            remaining_weeks=rem_w,
        )

    def transfer_cds(
        self,
        *,
        cds_id: str,
        new_buyer_id: str,
        current_reference_pd: float,
        week: int,
        agreed_price: int | None = None,
        tx_prefix: str = "cdsxf",
    ) -> dict[str, Any] | None:
        """二级市场高抛低吸转手 CDS：旧买方提前落袋赚取信用利差暴涨的资本利得！"""
        c = next((x for x in self.contracts if x.cds_id == cds_id and x.status == "active"), None)
        if c is None or new_buyer_id in (c.buyer_id, c.seller_id):
            return None
        fair_mtm = self.quote_secondary_mtm(cds_id=cds_id, current_reference_pd=current_reference_pd, week=week)
        price = int(round(agreed_price if agreed_price is not None else max(10.0, fair_mtm)))
        if price <= 0 or int(self.ws.available_cash_of(new_buyer_id)) < price:
            return None

        old_buyer = c.buyer_id
        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:{c.cds_id}:w{week}",
                    payer_id=PolisId(new_buyer_id),
                    payee_id=PolisId(old_buyer),
                    amount=to_gold(price),
                    reason=f"CDS二级市场转让 {c.cds_id} ({old_buyer}->{new_buyer_id}, 挂钩{c.reference_entity})",
                )
            ]
        )
        c.buyer_id = new_buyer_id
        rec = {
            "week": week,
            "cds_id": c.cds_id,
            "from_buyer": old_buyer,
            "to_buyer": new_buyer_id,
            "price": price,
            "fair_mtm": fair_mtm,
        }
        c.transfer_history.append(rec)
        return rec

    def declare_sovereign_default(
        self,
        *,
        defaulter_id: str,
        week: int,
        recovery_ratio: float = 0.30,
        tx_prefix: str = "sovdef",
    ) -> SovereignDefaultEvent:
        """允许主权城邦宣布主动违约/削债重组：保住国内现金流，重挫信用，并立即触发全图挂钩 CDS 赔付！"""
        rec_r = max(0.0, min(0.85, float(recovery_ratio)))
        loss_given_default = 1.0 - rec_r

        # 按承保银行分组统计赔付义务，若银行现金不足则按同级比例清算（防止凭空造钱）
        by_seller: dict[str, list[CDSContract]] = {}
        for c in self.contracts:
            if c.status == "active" and c.reference_entity == defaulter_id and week <= c.maturity_week:
                by_seller.setdefault(c.seller_id, []).append(c)

        triggered_cnt = 0
        total_paid = 0
        total_shortfall = 0
        for seller_id, group in by_seller.items():
            dues = [int(round(c.notional * loss_given_default)) for c in group]
            sum_due = sum(dues)
            avail = int(self.ws.available_cash_of(seller_id))
            scale = min(1.0, avail / float(max(1, sum_due)))
            effs: list[Effect] = []
            rem_avail = avail
            for c, due in zip(group, dues):
                pay = min(rem_avail, int(round(due * scale)))
                rem_avail -= pay
                if pay > 0 and c.buyer_id != seller_id:
                    effs.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:{c.cds_id}:w{week}",
                            payer_id=PolisId(seller_id),
                            payee_id=PolisId(c.buyer_id),
                            amount=to_gold(pay),
                            reason=f"主权违约触发CDS理赔 {c.cds_id} ({defaulter_id}违约, 回收率{rec_r*100:.0f}%)",
                        )
                    )
                c.payout_paid = pay
                c.unpaid_shortfall = max(0, due - pay)
                c.status = "triggered"
                triggered_cnt += 1
                total_paid += pay
                total_shortfall += c.unpaid_shortfall
            if effs:
                self.bus.apply_effects(effs)

        # 全图对违约国金融信用重挫
        if self.diplomacy is not None:
            for obs in self.diplomacy.polis_ids:
                if obs != defaulter_id:
                    self.diplomacy.record_event(
                        week=week,
                        observer_id=obs,
                        target_id=defaulter_id,
                        domain="financial_credit",
                        delta=-0.25,
                        reason=f"主权主动违约(回收率{rec_r*100:.0f}%)",
                        ws=self.ws,
                    )

        ev = SovereignDefaultEvent(
            week=week,
            defaulter_id=defaulter_id,
            recovery_ratio=rec_r,
            cds_triggered_count=triggered_cnt,
            total_cds_payout=total_paid,
            total_bank_shortfall=total_shortfall,
        )
        self.default_events.append(ev)
        return ev


# ---------------------------------------------------------------------------
# 3. 欧式到期现金结算大宗商品期权（Call 涨价封顶权 / Put 跌价托底险，Layer 3 DLC）
# ---------------------------------------------------------------------------


@dataclass
class EuropeanOptionContract:
    option_id: str
    buyer_id: str
    seller_id: str
    asset_id: str
    option_type: str        # "call" (涨价封顶权) | "put" (跌价托底险)
    strike_price: float
    qty: int
    premium_paid: int
    opened_week: int
    expiry_week: int
    status: str = "active"  # active | exercised | expired_otm
    payout_paid: int = 0
    unpaid_shortfall: int = 0


class EuropeanOptionDesk:
    """欧式大宗商品期权交易台（Black-Scholes 精算权利金，到期自动现金差价结算）。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.contracts: list[EuropeanOptionContract] = []
        self._seq = 0

    def buy_option(
        self,
        *,
        buyer_id: str,
        seller_id: str,
        asset_id: str,
        option_type: str,
        strike_price: float,
        qty: int,
        spot_price: float,
        week: int,
        term_weeks: int = 8,
        annual_risk_free_rate: float = 0.04,
        annual_volatility: float = 0.30,
        tx_prefix: str = "optopen",
    ) -> EuropeanOptionContract | None:
        opt = option_type.lower().strip()
        if buyer_id == seller_id or opt not in ("call", "put") or qty <= 0 or strike_price <= 0:
            return None
        unit_prem = compute_european_option_premium(
            option_type=opt,
            spot_price=spot_price,
            strike_price=strike_price,
            term_weeks=term_weeks,
            annual_risk_free_rate=annual_risk_free_rate,
            annual_volatility=annual_volatility,
        )
        total_prem = max(10, int(round(unit_prem * qty)))
        if int(self.ws.available_cash_of(buyer_id)) < total_prem:
            return None
        # 卖方资本审慎校验：可用现金须至少覆盖名义价值 25%
        if int(self.ws.available_cash_of(seller_id)) < int(strike_price * qty * 0.25):
            return None

        self._seq += 1
        oid = f"OPT-{self._seq:04d}"
        label = "涨价封顶权(Call)" if opt == "call" else "跌价托底险(Put)"
        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:{oid}",
                    payer_id=PolisId(buyer_id),
                    payee_id=PolisId(seller_id),
                    amount=to_gold(total_prem),
                    reason=f"买入欧式期权权利金 {oid} {label} ({asset_id}x{qty} K={strike_price})",
                )
            ]
        )
        c = EuropeanOptionContract(
            option_id=oid,
            buyer_id=buyer_id,
            seller_id=seller_id,
            asset_id=asset_id,
            option_type=opt,
            strike_price=round(float(strike_price), 2),
            qty=int(qty),
            premium_paid=total_prem,
            opened_week=week,
            expiry_week=week + max(2, int(term_weeks)),
        )
        self.contracts.append(c)
        return c

    def settle_due(
        self,
        *,
        week: int,
        current_prices: dict[str, float],
        tx_prefix: str = "optset",
    ) -> list[dict[str, Any]]:
        """到期自动现金差价清算：实值自动行权赔付，虚值作废（买方最大亏损严格封死在权利金）。"""
        reports: list[dict[str, Any]] = []
        due_by_seller: dict[str, list[tuple[EuropeanOptionContract, int, float]]] = {}
        for c in self.contracts:
            if c.status != "active" or c.expiry_week > week:
                continue
            spot = float(current_prices.get(c.asset_id, c.strike_price))
            intrinsic = max(0.0, spot - c.strike_price) if c.option_type == "call" else max(0.0, c.strike_price - spot)
            due_gold = int(round(intrinsic * c.qty))
            if due_gold <= 0:
                c.status = "expired_otm"
                reports.append(
                    {
                        "option_id": c.option_id,
                        "status": "expired_otm",
                        "spot": spot,
                        "strike": c.strike_price,
                        "payout": 0,
                        "buyer_net_pnl": -c.premium_paid,
                    }
                )
            else:
                due_by_seller.setdefault(c.seller_id, []).append((c, due_gold, spot))

        for seller_id, items in due_by_seller.items():
            sum_due = sum(d for _, d, _ in items)
            avail = int(self.ws.available_cash_of(seller_id))
            scale = min(1.0, avail / float(max(1, sum_due)))
            rem_avail = avail
            effs: list[Effect] = []
            for c, due, spot in items:
                pay = min(rem_avail, int(round(due * scale)))
                rem_avail -= pay
                if pay > 0 and c.buyer_id != seller_id:
                    effs.append(
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:{c.option_id}:w{week}",
                            payer_id=PolisId(seller_id),
                            payee_id=PolisId(c.buyer_id),
                            amount=to_gold(pay),
                            reason=f"欧式期权到期行权结算 {c.option_id} (S={spot} vs K={c.strike_price})",
                        )
                    )
                c.payout_paid = pay
                c.unpaid_shortfall = max(0, due - pay)
                c.status = "exercised"
                reports.append(
                    {
                        "option_id": c.option_id,
                        "status": "exercised",
                        "spot": spot,
                        "strike": c.strike_price,
                        "payout": pay,
                        "unpaid_shortfall": c.unpaid_shortfall,
                        "buyer_net_pnl": pay - c.premium_paid,
                    }
                )
            if effs:
                self.bus.apply_effects(effs)
        return reports
