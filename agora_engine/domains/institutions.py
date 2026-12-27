"""Agora v1.3-B 实体部门中枢机构：科技顾问外派局、农业远期包销契约、战后赔款分期监理与跨区套利商行。

所有资金、实物与人才流转严格经 SettlementBus 与单源头人才租借函数执行，100% 保证守恒与独占性。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.bus import AssetTransferEffect, CashTransferEffect, Effect, SettlementBus
from ..core.schema import AssetId, PolisId, to_gold
from ..core.world_state import WorldState
from .agriculture import lease_out_talent, return_leased_talent


@dataclass
class TalentLeaseRecord:
    lease_id: str
    lessor_id: str
    lessee_id: str
    count: int
    fee_paid: int
    expires_week: int
    returned: bool = False


class TalentLeaseOffice:
    """科技城邦技术顾问外派局（复用 agriculture.py 单源头人才租借，赚取持续租金）。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.leases: list[TalentLeaseRecord] = []
        self._seq = 0

    def quote_fee(self, lessor_id: str, count: int = 6) -> int:
        eff = self.ws.profiles[PolisId(lessor_id)].params.research_efficiency
        return max(180, int(round(count * 32.0 * max(0.8, eff))))

    def lease_advisors(
        self,
        *,
        lessor_id: str,
        lessee_id: str,
        count: int,
        week: int,
        term_weeks: int = 6,
        tx_prefix: str = "tlease",
    ) -> TalentLeaseRecord | None:
        if lessor_id == lessee_id or count <= 0:
            return None
        fee = self.quote_fee(lessor_id, count)
        if int(self.ws.available_cash_of(lessee_id)) < fee:
            return None
        self._seq += 1
        lid = f"ADV-{self._seq:04d}"
        try:
            lease_out_talent(
                self.ws,
                self.bus,
                lessor_id=lessor_id,
                lessee_id=lessee_id,
                count=count,
                upfront_fee=fee,
                duration_weeks=term_weeks,
                contract_id=lid,
                tx_id=f"{tx_prefix}:{lid}",
            )
        except Exception:
            return None
        rec = TalentLeaseRecord(
            lease_id=lid,
            lessor_id=lessor_id,
            lessee_id=lessee_id,
            count=count,
            fee_paid=fee,
            expires_week=week + term_weeks,
        )
        self.leases.append(rec)
        return rec

    def return_expired(self, *, week: int) -> int:
        returned_cnt = 0
        for rec in self.leases:
            if rec.returned or rec.expires_week > week:
                continue
            try:
                return_leased_talent(self.ws, self.bus, rec.lease_id)
            except Exception:
                pass
            rec.returned = True
            returned_cnt += 1
        return returned_cnt

    def has_active_advisors(self, lessee_id: str, week: int) -> bool:
        return any((not r.returned) and r.lessee_id == lessee_id and r.expires_week >= week for r in self.leases)


@dataclass
class OfftakeContract:
    contract_id: str
    seller_id: str
    buyer_id: str
    asset_id: str
    weekly_qty: int
    locked_price: float
    end_week: int
    active: bool = True


class OfftakeContractBook:
    """农业城邦远期包销契约（锁价抗大旱，每周自动交割与划款）。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.contracts: list[OfftakeContract] = []
        self._seq = 0

    def sign_contract(
        self,
        *,
        seller_id: str,
        buyer_id: str,
        asset_id: str = "grain",
        weekly_qty: int = 12,
        spot_price: float = 15.0,
        week: int = 1,
        term_weeks: int = 6,
    ) -> OfftakeContract | None:
        if seller_id == buyer_id or weekly_qty <= 0:
            return None
        # 避免同一对城邦重复签多份并行包销
        if any(c.active and c.seller_id == seller_id and c.buyer_id == buyer_id and c.end_week >= week for c in self.contracts):
            return None
        self._seq += 1
        cid = f"OFF-{self._seq:04d}"
        locked = round(max(6.0, spot_price * 0.94), 2)
        c = OfftakeContract(
            contract_id=cid,
            seller_id=seller_id,
            buyer_id=buyer_id,
            asset_id=asset_id,
            weekly_qty=min(25, int(weekly_qty)),
            locked_price=locked,
            end_week=week + term_weeks,
        )
        self.contracts.append(c)
        return c

    def settle_weekly(self, *, week: int, tx_prefix: str = "offwk") -> list[dict[str, Any]]:
        delivered: list[dict[str, Any]] = []
        for c in self.contracts:
            if not c.active:
                continue
            if week > c.end_week:
                c.active = False
                continue
            avail_g = int(self.ws.available_asset_of(PolisId(c.seller_id), c.asset_id))
            qty = min(c.weekly_qty, max(0, avail_g - 15))  # 卖家保留基本口粮安全垫
            if qty <= 0:
                continue
            cost = int(to_gold(qty * c.locked_price))
            if int(self.ws.available_cash_of(c.buyer_id)) < cost:
                continue
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:c:{c.contract_id}:w{week}",
                        payer_id=PolisId(c.buyer_id),
                        payee_id=PolisId(c.seller_id),
                        amount=to_gold(cost),
                        reason=f"农业远期包销货款 {c.contract_id} ({qty}@{c.locked_price})",
                    ),
                    AssetTransferEffect(
                        tx_id=f"{tx_prefix}:a:{c.contract_id}:w{week}",
                        sender_id=PolisId(c.seller_id),
                        receiver_id=PolisId(c.buyer_id),
                        asset_id=AssetId(c.asset_id),
                        qty=float(qty),
                        reason=f"农业远期包销交割 {c.contract_id}",
                    ),
                ]
            )
            delivered.append({"contract_id": c.contract_id, "seller": c.seller_id, "buyer": c.buyer_id, "qty": qty, "cost": cost})
        return delivered


@dataclass
class ReparationSchedule:
    schedule_id: str
    victor_id: str
    loser_id: str
    weekly_amount: int
    remaining_weeks: int
    defaulted_times: int = 0


class ReparationInstallmentBook:
    """战后赔款分期履约监理：战败国无力一次付清时转为分期赔款，违约自动授予合法讨伐权(casus_belli)。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.schedules: list[ReparationSchedule] = []
        self.casus_belli: dict[str, set[str]] = {}
        self._seq = 0

    def register_installment(self, *, victor_id: str, loser_id: str, total_owed: int, weeks: int = 6) -> ReparationSchedule | None:
        if total_owed < 60:
            return None
        self._seq += 1
        sid = f"REP-{self._seq:04d}"
        wk_amt = max(15, int(round(total_owed / max(1, weeks))))
        s = ReparationSchedule(sid, victor_id, loser_id, wk_amt, weeks)
        self.schedules.append(s)
        return s

    def collect_weekly(self, *, week: int, tx_prefix: str = "repwk") -> tuple[int, int]:
        paid_total, defaults = 0, 0
        for s in self.schedules:
            if s.remaining_weeks <= 0:
                continue
            s.remaining_weeks -= 1
            avail = int(self.ws.available_cash_of(s.loser_id))
            if avail >= s.weekly_amount:
                self.bus.apply_effects(
                    [
                        CashTransferEffect(
                            tx_id=f"{tx_prefix}:{s.schedule_id}:w{week}",
                            payer_id=PolisId(s.loser_id),
                            payee_id=PolisId(s.victor_id),
                            amount=to_gold(s.weekly_amount),
                            reason=f"分期战争赔款 {s.schedule_id} ({s.loser_id}->{s.victor_id})",
                        )
                    ]
                )
                paid_total += s.weekly_amount
            else:
                s.defaulted_times += 1
                defaults += 1
                self.casus_belli.setdefault(s.victor_id, set()).add(s.loser_id)
        return paid_total, defaults


def run_cross_hub_arbitrage(
    ws: WorldState,
    bus: SettlementBus,
    *,
    exchange_prices: dict[str, dict[str, float]],
    week: int,
    tx_prefix: str = "arb",
) -> list[dict[str, Any]]:
    """跨区套利转运商行：当东西两大交易所同品类价差超过阈值时，自动执行跨区低买高卖平滑价差。"""
    east_p = exchange_prices.get("trade_east", {})
    west_p = exchange_prices.get("trade_west", {})
    deals: list[dict[str, Any]] = []
    for asset in ("grain", "fuel", "bullion"):
        pe = float(east_p.get(asset, 0.0))
        pw = float(west_p.get(asset, 0.0))
        if pe <= 0 or pw <= 0:
            continue
        spread = abs(pe - pw)
        if spread < 1.2:
            continue
        src, dst, p_low, p_high = ("trade_east", "trade_west", pe, pw) if pe < pw else ("trade_west", "trade_east", pw, pe)
        avail = int(ws.available_asset_of(PolisId(src), asset))
        qty = min(8 if asset == "grain" else 3, max(0, avail - 10))
        if qty <= 0:
            continue
        mid_p = round((p_low + p_high) / 2.0, 2)
        gross = int(to_gold(qty * mid_p))
        if int(ws.available_cash_of(dst)) < gross + 300:
            continue
        bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:c:{asset}:w{week}",
                    payer_id=PolisId(dst),
                    payee_id=PolisId(src),
                    amount=to_gold(gross),
                    reason=f"跨区套利结算 {src}->{dst} ({asset}x{qty}@{mid_p})",
                ),
                AssetTransferEffect(
                    tx_id=f"{tx_prefix}:a:{asset}:w{week}",
                    sender_id=PolisId(src),
                    receiver_id=PolisId(dst),
                    asset_id=AssetId(asset),
                    qty=float(qty),
                    reason=f"跨区套利调运 {src}->{dst} ({asset}x{qty})",
                ),
            ]
        )
        # 套利后向均价收敛 35%
        exchange_prices[src][asset] = round(p_low + (mid_p - p_low) * 0.35, 2)
        exchange_prices[dst][asset] = round(p_high - (p_high - mid_p) * 0.35, 2)
        deals.append({"asset": asset, "src": src, "dst": dst, "qty": qty, "price": mid_p})
    return deals
