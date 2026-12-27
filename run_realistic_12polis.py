"""Agora 12 城邦真实拟真版模拟（52 游戏周 · 修复全部 6 项结构性问题 · 统一总账）。

全面落地的 6 项真实机制：
1. 地理不对称（纯数值拓扑，无图形依赖）：
   - 东区（枢纽 trade_east）：agr_north, mil_iron, tech_academy, fin_crown（距枢纽 0.5 周，运费 1.5，低劫掠 4%）
   - 西区（枢纽 trade_west）：agr_south, mil_vanguard, mil_guard, tech_forge, fin_mercantile（距枢纽 0.5 周，运费 1.5，低劫掠 4%）
   - 中央产粮带（agr_delta）：距东西两枢纽均 0.5 周，主动向高价区套利供粮
   - 东西干线（trade_east <-> trade_west）：1.0 周，运费 2.0，劫掠 6%
   - 跨区长途直连：2.5 周（1500s），高运费 6.5/单位，高无护航劫掠风险 20%
2. 真实双向拍卖出清价：东西两家贸易城邦分别运行 ExchangeService（统一价双向拍卖），由各国按本地紧缺度与边际成本报真实买/卖单出清，取消硬编码查表价！
3. 真实在途物流、运费扣减与途中劫掠：成交货物真实扣运费、进入在途队列、按路线 distance_seconds 到期交割；无护航高风险航线发生真实在途劫损，凸显军事护航与区域枢纽价值。
4. 零预设战事表 —— 军事城邦自主算账开战与盟友威慑：
   - 军事城邦每周自主计算【预期战争净收益 = 胜率*(赔款 + 25%粮仓掠夺 + 10%农田割地估值) - 战费 - 债息 - 厌战成本】；
   - 仅当净收益显著为正且厌战可控时自主宣战；若目标有强盟友协防导致净收益转负，则自然产生“威慑成功未开战”！
   - 提高真实战争激励：战胜方除现金赔款外，真实掠夺防守方 25% 存粮并吞并 10% 农田（永久扩大战后产出与税基）！
5. 混合真实税制：国内税收 = 基础内需税 + 真实贸易成交流转税（`turnover_tax_share=0.45`），与市场冷热强挂钩，保持温和通胀。
6. 强化版原子 SettlementBus + 统一总账（master_ledger.csv）：防锁定资金挪用、批量原子预检、12 城邦全部经济分录写入同一张总账表。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import time

from agora_engine.adapters.market import Order
from agora_engine.clock import SECONDS_PER_WEEK
from agora_engine.core.bus import (
    AssetTransferEffect,
    CashTransferEffect,
    Effect,
    ProduceOrConsumeEffect,
    SettlementBus,
    SystemCashEffect,
)
from agora_engine.core.config import WorldConfig, build_world_from_config
from agora_engine.core.fiscal import collect_weekly_domestic_tax
from agora_engine.core.metrics import compute_polis_metrics, compute_route_metrics
from agora_engine.core.schema import AssetId, PolisId, SimTime, to_gold
from agora_engine.core.telemetry import compute_world_telemetry
from agora_engine.core.world_map import InTransitMovement
from agora_engine.domains.agriculture import (
    estimate_crop_tier_cost,
    get_crop_tier,
    run_weekly_agriculture_cycle,
    unlock_crop_tier,
    verify_talent_exclusivity,
)
from agora_engine.domains.finance import (
    FinanceDomain,
    UnderSubscriptionRule,
    UnderwritingMode,
)
from agora_engine.domains.military import MilitaryContractKind, MilitaryService, WarOutcome
from agora_engine.domains.tech import TechEngine
from agora_engine.domains.trade import ExchangeService
from agora_engine.models.war_insurance import BondCreditPolicy, PropertyWarPolicy

BASE_12_PRESET = Path("presets/world_12_conflict.json")
REALISTIC_PRESET = Path("presets/world_12_realistic.json")
OUTPUT_DIR = Path("sim_outputs/world_12_realistic")
TOTAL_WEEKS = 52

EAST_REGION = {"agr_north", "mil_iron", "tech_academy", "fin_crown", "trade_east"}
WEST_REGION = {"agr_south", "mil_vanguard", "mil_guard", "tech_forge", "fin_mercantile", "trade_west"}
CENTRAL_POLIS = "agr_delta"


@dataclass
class ActionRecord:
    time: float
    week: int
    actor: str
    counterparty: str
    domain: str
    trigger: str
    outcome: str
    reason: str
    qty: str = ""
    amount: str = ""
    ref_id: str = ""


class UnifiedMasterLedgerBus(SettlementBus):
    """继承强化版原子 SettlementBus，并把 12 城邦全部经济分录写入同一张统一总账表。"""

    def __init__(self, state) -> None:
        super().__init__(state)
        self.master_entries: list[dict] = []
        self._entry_seq = 0

    def apply_effects(self, effects: list[Effect]):
        res = super().apply_effects(effects)
        cur_t = self.state.clock.now
        cur_w = int(cur_t // SECONDS_PER_WEEK)
        world_cash = round(self.state.accounting.world_cash_total(), 2)
        world_recv = round(sum(b.loans_receivable() for b in self.state.accounting.books.values()), 2)
        world_pay = round(sum(b.loans_payable() for b in self.state.accounting.books.values()), 2)

        for eff in effects:
            self._entry_seq += 1
            cls_name = type(eff).__name__
            debit_acc, credit_acc, amt, asset_tag = "", "", 0.0, "GOLD"
            if cls_name == "CashTransferEffect":
                debit_acc, credit_acc, amt = f"{eff.payee_id}:cash", f"{eff.payer_id}:cash", float(int(eff.amount))
            elif cls_name == "SystemCashEffect":
                if eff.delta >= 0:
                    debit_acc, credit_acc, amt = f"{eff.polis_id}:cash", "SYSTEM:injection", float(eff.delta)
                else:
                    debit_acc, credit_acc, amt = "SYSTEM:sink", f"{eff.polis_id}:cash", float(-eff.delta)
            elif cls_name == "LoanIssueEffect":
                debit_acc = f"{eff.lender_id}:loans_receivable / {eff.borrower_id}:cash"
                credit_acc = f"{eff.lender_id}:cash / {eff.borrower_id}:loans_payable"
                amt = float(int(eff.principal))
            elif cls_name == "LoanRepayEffect":
                debit_acc = f"{eff.lender_id}:cash / {eff.borrower_id}:loans_payable"
                credit_acc = f"{eff.borrower_id}:cash / {eff.lender_id}:loans_receivable"
                amt = float(int(eff.principal_paid) + int(eff.interest_paid))
            elif cls_name == "AssetTransferEffect":
                debit_acc, credit_acc, amt, asset_tag = f"{eff.receiver_id}:inv:{eff.asset_id}", f"{eff.sender_id}:inv:{eff.asset_id}", float(eff.qty), str(eff.asset_id)
            elif cls_name == "ProduceOrConsumeEffect":
                asset_tag = str(eff.asset_id)
                if eff.delta >= 0:
                    debit_acc, credit_acc, amt = f"{eff.polis_id}:inv:{eff.asset_id}", "SYSTEM:production", float(eff.delta)
                else:
                    debit_acc, credit_acc, amt = "SYSTEM:consumption_or_loss", f"{eff.polis_id}:inv:{eff.asset_id}", float(-eff.delta)

            self.master_entries.append(
                {
                    "entry_id": self._entry_seq,
                    "sim_time": round(cur_t, 2),
                    "week": cur_w,
                    "tx_id": eff.tx_id or "",
                    "effect_type": cls_name,
                    "asset": asset_tag,
                    "debit_account": debit_acc,
                    "credit_account": credit_acc,
                    "amount": round(amt, 4),
                    "reason": eff.reason,
                    "world_cash_after": world_cash,
                    "world_receivables_after": world_recv,
                    "world_payables_after": world_pay,
                }
            )
        return res


def build_realistic_preset() -> WorldConfig:
    cfg = WorldConfig.load_json(BASE_12_PRESET)
    cfg.preset_name = "world_12_realistic"
    cfg.description = (
        "12 城邦真实拟真版：不对称地理拓扑 + 区域双向拍卖真实出清价 + 真实在途物流/运费/劫掠 + "
        "军事自主算账开战与盟友威慑（含粮仓掠夺与割地）+ 混合流转税温和通胀"
    )
    cfg.production.grain_output_scale = 0.056
    cfg.production.grain_production_cost_per_unit = 1.5
    cfg.rates.domestic_tax_cash_scale = 2.75
    cfg.trade_and_war.default_broker_fee_min = 0.02
    cfg.trade_and_war.default_broker_fee_max = 0.06
    cfg.trade_and_war.escort_risk_reduction = 0.80
    cfg.save_json(REALISTIC_PRESET)
    return cfg


def build_asymmetric_map(ws) -> dict[str, int]:
    """构建真实地理不对称纯数值网络（东区枢纽 / 西区枢纽 / 中央三角洲 / 跨区高风险长途）。"""
    polis_ids = sorted(str(p) for p in ws.profiles.keys())
    counts = {"regional_hub": 0, "east_west_trunk": 0, "long_haul_direct": 0}
    for i in range(len(polis_ids)):
        for j in range(i + 1, len(polis_ids)):
            a, b = polis_ids[i], polis_ids[j]
            pair = {a, b}
            if pair == {"trade_east", "trade_west"}:
                ws.world_map.add_route(a, b, distance_seconds=600.0, capacity_per_week=1500.0, base_freight_per_unit=2.0, toll_per_unit=0.0, base_raid_risk=0.06, bidirectional=True)
                counts["east_west_trunk"] += 1
            elif ("trade_east" in pair and (a in EAST_REGION or a == CENTRAL_POLIS) and (b in EAST_REGION or b == CENTRAL_POLIS)):
                ws.world_map.add_route(a, b, distance_seconds=300.0, capacity_per_week=1200.0, base_freight_per_unit=1.5, toll_per_unit=0.0, base_raid_risk=0.04, bidirectional=True)
                counts["regional_hub"] += 1
            elif ("trade_west" in pair and (a in WEST_REGION or a == CENTRAL_POLIS) and (b in WEST_REGION or b == CENTRAL_POLIS)):
                ws.world_map.add_route(a, b, distance_seconds=300.0, capacity_per_week=1200.0, base_freight_per_unit=1.5, toll_per_unit=0.0, base_raid_risk=0.04, bidirectional=True)
                counts["regional_hub"] += 1
            elif (a in EAST_REGION and b in EAST_REGION) or (a in WEST_REGION and b in WEST_REGION):
                # 同区内部直连：1.2 周，运费 3.5，无护航劫掠风险 12%
                ws.world_map.add_route(a, b, distance_seconds=720.0, capacity_per_week=700.0, base_freight_per_unit=3.5, toll_per_unit=0.0, base_raid_risk=0.12, bidirectional=True)
                counts["long_haul_direct"] += 1
            else:
                # 跨区长途直连：2.5 周，高运费 6.5，高劫掠风险 20%
                ws.world_map.add_route(a, b, distance_seconds=1500.0, capacity_per_week=500.0, base_freight_per_unit=6.5, toll_per_unit=0.0, base_raid_risk=0.20, bidirectional=True)
                counts["long_haul_direct"] += 1
    return counts


def _weekly_grain_need(ws, pid: str) -> float:
    prof = ws.profiles[PolisId(pid)]
    return (prof.population.population / 100.0) * prof.params.grain_consumption_per_100_pop


def _adjust_trust(ws, a: str, b: str, *, mil: float = 0.0, trade: float = 0.0, fin: float = 0.0) -> None:
    for u, v in ((a, b), (b, a)):
        rel = ws.get_relation(u, v)
        rel.military_trust = round(max(0.0, min(1.0, rel.military_trust + mil)), 4)
        rel.trade_fulfillment = round(max(0.0, min(1.0, rel.trade_fulfillment + trade)), 4)
        rel.financial_credit = round(max(0.0, min(1.0, rel.financial_credit + fin)), 4)


def run_simulation() -> dict:
    t0_wall = time.perf_counter()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    cfg = build_realistic_preset()
    shutil.copy2(REALISTIC_PRESET, OUTPUT_DIR / "world_12_realistic_snapshot.json")

    ws = build_world_from_config(cfg, speed=1.0)
    bus = UnifiedMasterLedgerBus(ws)

    finance_dom = FinanceDomain(ws, bus, config=cfg)
    # 提高科技扩散衰减（0.38）防止单一科技城邦无限滚雪球垄断现金
    tech_eng = TechEngine(ws, bus, diffusion_decay_rate=0.38, next_gen_decay_factor=0.40)
    exchange_svc = ExchangeService(ws, bus)
    military_svc = MilitaryService(ws, bus, world_config=cfg)

    map_summary = build_asymmetric_map(ws)
    polis_ids = sorted(str(pid) for pid in ws.profiles.keys())
    agri_ids = [p for p in polis_ids if p.startswith("agr_")]
    trade_ids = [p for p in polis_ids if p.startswith("trade_")]
    fin_ids = [p for p in polis_ids if p.startswith("fin_")]
    mil_ids = [p for p in polis_ids if p.startswith("mil_")]

    for tid in trade_ids:
        exchange_svc.open_exchange(tid, "grain")

    # 初始地缘格局：金融/贸易枢纽雇佣军事保护伞，两大扩张军邦对立
    _adjust_trust(ws, "mil_guard", "agr_north", mil=+0.28)
    _adjust_trust(ws, "mil_guard", "trade_east", mil=+0.25)
    _adjust_trust(ws, "mil_guard", "fin_mercantile", mil=+0.26)
    _adjust_trust(ws, "mil_iron", "fin_crown", mil=+0.26)
    _adjust_trust(ws, "mil_iron", "trade_west", mil=+0.15)
    _adjust_trust(ws, "mil_vanguard", "agr_south", mil=-0.25)
    _adjust_trust(ws, "mil_vanguard", "mil_iron", mil=-0.22)

    actions: list[ActionRecord] = []
    weekly_rows: list[dict] = []
    telemetry_log: list[dict] = []
    war_log: list[dict] = []
    deterrence_log: list[dict] = []

    exchange_stats = {t: {"cleared_batches": 0, "volume": 0, "turnover": 0, "commission": 0, "prices": []} for t in trade_ids}
    finance_stats = {f: {"loans": 0, "loan_gold": 0, "bonds": 0, "policies": 0, "rbs": 0} for f in fin_ids}
    logistics_stats = {"shipments_dispatched": 0, "shipments_delivered": 0, "freight_paid": 0, "raided_grain": 0, "escorted_shipments": 0}

    cash_flow = {
        "domestic_tax_in": 0,
        "base_tax_in": 0,
        "turnover_tax_in": 0,
        "military_upkeep_out": 0,
        "grain_prod_cost_out": 0,
        "freight_out": 0,
        "capital_maint_out": 0,
        "tech_rd_out": 0,
        "arms_and_upgrades_out": 0,
        "war_cost_out": 0,
    }
    grain_flow = {"produced": 0, "consumed": 0, "spoiled": 0, "raided": 0}
    tx_seq = 0
    mov_seq = 0
    last_region_price = {"trade_east": 18.0, "trade_west": 18.0}
    active_escorts: dict[str, float] = {}  # client_id -> expires_at
    last_war_week: dict[str, int] = {m: -10 for m in mil_ids}
    in_transit_grain_by_dest: dict[str, float] = {p: 0.0 for p in polis_ids}

    def next_tx(tag: str) -> str:
        nonlocal tx_seq
        tx_seq += 1
        return f"r12:{tag}:{tx_seq}"

    def dispatch_real_grain_shipment(sender: str, receiver: str, qty: int, week: int) -> None:
        """真实物流：立刻扣除卖方粮食进入在途、扣真实运费、按路线 distance_seconds 到期交割，无护航高风险航线发生真实劫损。"""
        nonlocal mov_seq
        if qty <= 0:
            return
        escorted = active_escorts.get(sender, -1.0) >= ws.clock.now or active_escorts.get(receiver, -1.0) >= ws.clock.now
        rm = compute_route_metrics(ws, sender, receiver, escorted=escorted, config=cfg)
        edge = ws.world_map.get_route(sender, receiver)
        freight = int(to_gold(qty * edge.base_freight_per_unit))

        # 运费由买方承担（若买方现金略紧则按可用现金支付）
        pay_freight = min(freight, int(ws.available_cash_of(receiver)))
        effects: list[Effect] = [
            ProduceOrConsumeEffect(
                tx_id=next_tx(f"ship_out_{sender}_{receiver}"),
                polis_id=PolisId(sender),
                asset_id=AssetId("grain"),
                delta=-float(qty),
                reason=f"发运在途粮食至 {receiver}（耗时 {edge.distance_seconds:.0f}s，{'护航' if escorted else '无护航'}）",
            )
        ]
        if pay_freight > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=next_tx(f"freight_{receiver}"),
                    polis_id=PolisId(receiver),
                    delta=-pay_freight,
                    reason=f"支付商路运费 {sender}->{receiver}（{qty}×{edge.base_freight_per_unit}）",
                )
            )
        bus.apply_effects(effects)
        cash_flow["freight_out"] += pay_freight
        logistics_stats["shipments_dispatched"] += 1
        logistics_stats["freight_paid"] += pay_freight
        if escorted:
            logistics_stats["escorted_shipments"] += 1

        # 确定性途中劫损（基于路线有效劫掠率：护航可减损 80%）
        eff_risk = float(rm["effective_raid_risk"])
        raided = int(round(qty * eff_risk)) if (not escorted and eff_risk >= 0.08) else (1 if (not escorted and eff_risk >= 0.04 and qty >= 25) else 0)
        raided = min(qty - 1, max(0, raided)) if qty > 1 else 0
        delivered_qty = qty - raided

        mov_seq += 1
        arrival = ws.clock.now + edge.distance_seconds
        mov = InTransitMovement(
            movement_id=f"MOV-{mov_seq:04d}",
            kind="cargo",
            owner_id=PolisId(receiver),
            origin=PolisId(sender),
            destination=PolisId(receiver),
            depart_time=SimTime(ws.clock.now),
            arrival_time=SimTime(arrival),
            asset_id=AssetId("grain"),
            qty=float(delivered_qty),
            escorted=escorted,
        )
        ws.world_map.movements.append(mov)
        in_transit_grain_by_dest[receiver] += delivered_qty
        if raided > 0:
            grain_flow["raided"] += raided
            logistics_stats["raided_grain"] += raided

        def _on_arrive(m_obj=mov, dest=receiver, d_qty=delivered_qty, r_qty=raided) -> None:
            m_obj.completed = True
            in_transit_grain_by_dest[dest] = max(0.0, in_transit_grain_by_dest[dest] - d_qty)
            if d_qty > 0:
                bus.apply_effects(
                    [
                        ProduceOrConsumeEffect(
                            tx_id=next_tx(f"ship_in_{m_obj.movement_id}"),
                            polis_id=PolisId(dest),
                            asset_id=AssetId("grain"),
                            delta=float(d_qty),
                            reason=f"在途商队 {m_obj.movement_id} 抵达 {dest}（途损 {r_qty}）",
                        )
                    ]
                )
            logistics_stats["shipments_delivered"] += 1

        ws.clock.schedule(arrival, f"deliver:{mov.movement_id}", _on_arrive)

    def active_debt_of(pid: str) -> tuple[int, int]:
        tot, df = 0, 0
        for ln in finance_dom.loans.values():
            if str(ln.borrower_id) == pid:
                rem = int(ln.outstanding_principal) + int(ln.outstanding_interest)
                if ln.status in ("active", "defaulted"):
                    tot += rem
                if ln.status == "defaulted":
                    df += rem
        return tot, df

    def snapshot(week: int) -> list[dict]:
        rows = []
        for pid in polis_ids:
            prof = ws.profiles[PolisId(pid)]
            m = compute_polis_metrics(ws, pid, config=cfg)
            dt, dd = active_debt_of(pid)
            rows.append(
                {
                    "week": week,
                    "sim_seconds": int(round(ws.clock.now)),
                    "polis": pid,
                    "role": prof.role,
                    "east_price": last_region_price["trade_east"],
                    "west_price": last_region_price["trade_west"],
                    "total_cash": int(ws.cash_of(pid)),
                    "grain": int(round(ws.asset_of(pid, "grain"))),
                    "in_transit_in": round(in_transit_grain_by_dest[pid], 1),
                    "farmland": round(prof.land.farmland, 1),
                    "population": prof.population.population,
                    "troops": prof.params.troops,
                    "integrity": round(prof.params.facility_integrity, 3),
                    "debt_outstanding": dt,
                    "debt_defaulted": dd,
                    "stability": m.stability,
                    "war_exhaustion": m.war_exhaustion,
                }
            )
        return rows

    weekly_rows.extend(snapshot(0))

    def schedule_loan_due(loan) -> None:
        def _on_due() -> None:
            res = finance_dom.settle_matured_loans_for_borrower(
                loan.borrower_id, loan_ids=[loan.loan_id], tx_prefix=next_tx(f"ldue_{loan.loan_id}")
            )
            info = res.get(str(loan.loan_id), {"paid": 0, "unpaid": 0})
            _adjust_trust(ws, str(loan.borrower_id), str(loan.lender_id), fin=(-0.10 if info["unpaid"] > 0 else +0.03))

        ws.clock.schedule(float(loan.due_at), f"loan_due:{loan.loan_id}", _on_due)

    def borrow_best_quote(borrower: str, gap: int, is_war: bool, purpose: str, week: int) -> bool:
        if gap <= 0 or borrower in fin_ids:
            return True
        m = compute_polis_metrics(ws, borrower, config=cfg)
        net_cf = m.macro.tax_revenue_t * cfg.rates.domestic_tax_cash_scale * 0.6 - m.estimated_weekly_army_upkeep
        best = None
        for fid in fin_ids:
            q = finance_dom.quote_loan(fid, borrower, requested_principal=gap, is_war_purpose=is_war, borrower_net_weekly_cashflow=net_cf)
            if q.can_lend and q.max_principal >= gap:
                w_pos = 0.25 if ((fid == "fin_mercantile" and not is_war) or (fid == "fin_crown" and is_war)) else 0.65
                rate = round(q.min_rate + w_pos * (q.max_rate - q.min_rate), 4)
                if best is None or rate < best[0]:
                    best = (rate, fid)
        if best is None:
            return False
        rate, winner = best
        ln = finance_dom.issue_term_loan(winner, borrower, principal=gap, interest_rate=rate, term_weeks=4.0, is_war_purpose=is_war, tx_id=next_tx(f"ln_{winner}_{borrower}"))
        schedule_loan_due(ln)
        finance_stats[winner]["loans"] += 1
        finance_stats[winner]["loan_gold"] += gap
        actions.append(ActionRecord(ws.clock.now, week, borrower, winner, "finance", purpose, "executed", f"{winner} 放贷 {gap}（利率 {rate*100:.2f}%）", amount=str(gap), ref_id=str(ln.loan_id)))
        return True

    # 科技竞争研发队列
    rd_queues = {
        "tech_academy": ["irrigation_v1", "cold_storage_v1", "irrigation_v2", "precision_hydroponics_v8"],
        "tech_forge": ["composite_armor_v1", "industrial_automation_v4", "alloy_ballistics_v9"],
    }
    rd_started: set[str] = set()
    licensed_pairs: set[tuple[str, str]] = set()
    war_seq = 0

    for week in range(1, TOTAL_WEEKS + 1):
        # --- 1A. 区域护航与安全合同（提高和平期军事城邦真实创收：每 4 周 200 金币） ---
        if week % 4 == 1:
            for tid, region_mils in (("trade_east", ["mil_iron", "mil_guard"]), ("trade_west", ["mil_vanguard", "mil_guard"])):
                if int(ws.available_cash_of(tid)) < 900:
                    continue
                avail = [m for m in region_mils if military_svc.available_free_troops(m) >= 35]
                if not avail:
                    continue
                chosen = max(avail, key=lambda m: ws.get_relation(tid, m).military_trust)
                fee = 200
                sc = military_svc.sign_service_contract(
                    contract_id=f"esc_{tid}_{chosen}_w{week}",
                    provider_id=chosen, client_id=tid,
                    kind=MilitaryContractKind.ESCORT, troops_promised=35, fee=fee,
                    duration_seconds=4.0 * SECONDS_PER_WEEK, troop_tier=4,
                )
                active_escorts[tid] = ws.clock.now + 4.0 * SECONDS_PER_WEEK
                _adjust_trust(ws, tid, chosen, mil=+0.03)
                ws.clock.schedule(ws.clock.now + 4.0 * SECONDS_PER_WEEK, f"rel_esc:{sc.contract_id}", lambda c=sc.contract_id: military_svc.release_service_contract(c))

        # --- 1B. 东西两大区域集中交易所真实双向拍卖（无硬编码粮价！） ---
        # 中央 agr_delta 观察上周东西区出清价，把余粮挂往价格更高的交易所（空间套利！）
        delta_target_hub = "trade_east" if last_region_price["trade_east"] >= last_region_price["trade_west"] else "trade_west"
        hub_members = {
            "trade_east": [p for p in EAST_REGION if p != "trade_east"] + ([CENTRAL_POLIS] if delta_target_hub == "trade_east" else []),
            "trade_west": [p for p in WEST_REGION if p != "trade_west"] + ([CENTRAL_POLIS] if delta_target_hub == "trade_west" else []),
        }

        for hub_id in ("trade_east", "trade_west"):
            orders: list[Order] = []
            ord_idx = 0
            # 各区域成员按真实库存紧缺度报买单，或按余粮与边际成本报卖单
            for pid in hub_members[hub_id]:
                w_need = _weekly_grain_need(ws, pid)
                avail_g = ws.available_asset_of(pid, "grain") + in_transit_grain_by_dest[pid]
                cover = avail_g / max(1e-9, w_need)

                if pid in agri_ids:
                    surplus = int(ws.available_asset_of(pid, "grain") - 3.0 * w_need)
                    if surplus >= 10:
                        # 农业国报卖价随自身库存压力浮动（库存多则降价促销，库存紧则惜售提价）
                        ask = 14.0 if cover > 15 else (16.0 if cover > 8 else 19.0)
                        ord_idx += 1
                        orders.append(Order(f"s_{hub_id}_{week}_{ord_idx}", pid, "sell", price=ask, qty=min(surplus, 90)))
                else:
                    if cover < 3.0:
                        want = int(round(max(8.0, 4.2 * w_need - avail_g)))
                        # 买方出价随缺粮紧迫度陡增（<1周饥荒愿出 30，<2周愿出 23，正常补库出 19）
                        bid = 30.0 if cover < 1.0 else (23.0 if cover < 2.0 else 19.0)
                        max_cost = int(to_gold(want * (bid + 2.0)))
                        if int(ws.available_cash_of(pid)) < max_cost:
                            borrow_best_quote(pid, max_cost - int(ws.available_cash_of(pid)), False, f"auc_grain_w{week}", week)
                        affordable = int(ws.available_cash_of(pid) // (bid + 2.0))
                        buy_qty = min(want, affordable)
                        if buy_qty >= 4:
                            ord_idx += 1
                            orders.append(Order(f"b_{hub_id}_{week}_{ord_idx}", pid, "buy", price=bid, qty=buy_qty))

            # 贸易枢纽自身也作为大仓参与挂单调节供需（有余粮时卖、库存低时买）
            h_need = _weekly_grain_need(ws, hub_id)
            h_g = ws.available_asset_of(hub_id, "grain") + in_transit_grain_by_dest[hub_id]
            if h_g < 4.0 * h_need and int(ws.available_cash_of(hub_id)) >= 800:
                ord_idx += 1
                orders.append(Order(f"bh_{hub_id}_{week}_{ord_idx}", hub_id, "buy", price=17.0, qty=35))

            if any(o.side == "buy" for o in orders) and any(o.side == "sell" for o in orders):
                # 用统一价双向拍卖撮合（不直接瞬移资产，改为结算现金+佣金，实物走真实在途物流！）
                from agora_engine.adapters.market import clear_uniform_double_auction

                auc = clear_uniform_double_auction(orders, midpoint=True)
                if auc.cleared and auc.clearing_price is not None and auc.total_volume > 0:
                    cp = round(float(auc.clearing_price), 2)
                    last_region_price[hub_id] = cp
                    fee_rate = 0.03 if hub_id == "trade_east" else 0.035

                    # 把买单和卖单撮合配对：钱立刻通过 SettlementBus 结清并给贸易枢纽付佣金，粮食走真实在途物流！
                    buy_fills = [f for f in auc.fills if f.side == "buy" and int(round(f.qty)) > 0]
                    sell_fills = [f for f in auc.fills if f.side == "sell" and int(round(f.qty)) > 0]
                    s_rem = [[f.trader_id, int(round(f.qty))] for f in sell_fills]
                    b_rem = [[f.trader_id, int(round(f.qty))] for f in buy_fills]

                    si, bi = 0, 0
                    batch_vol, batch_turn, batch_comm = 0, 0, 0
                    while si < len(s_rem) and bi < len(b_rem):
                        seller_id, sq = s_rem[si]
                        buyer_id, bq = b_rem[bi]
                        if seller_id == buyer_id:
                            bi += 1
                            continue
                        qty = min(sq, bq)
                        avail_s = int(ws.available_asset_of(seller_id, "grain"))
                        qty = min(qty, avail_s)
                        if qty <= 0:
                            si += 1
                            continue
                        gross = int(to_gold(qty * cp))
                        comm = int(to_gold(gross * fee_rate)) if (hub_id != buyer_id and hub_id != seller_id) else 0
                        net_seller = max(0, gross - comm)
                        if int(ws.available_cash_of(buyer_id)) < gross:
                            bi += 1
                            continue

                        effs: list[Effect] = [
                            CashTransferEffect(tx_id=next_tx(f"auc_pay_{buyer_id}_{seller_id}"), payer_id=PolisId(buyer_id), payee_id=PolisId(seller_id), amount=to_gold(net_seller), reason=f"{hub_id} 拍卖成交 {qty} 粮 @{cp}")
                        ]
                        if comm > 0:
                            effs.append(
                                CashTransferEffect(tx_id=next_tx(f"auc_fee_{hub_id}"), payer_id=PolisId(buyer_id), payee_id=PolisId(hub_id), amount=to_gold(comm), reason=f"{hub_id} 交易所佣金 {fee_rate*100:.1f}%")
                            )
                        bus.apply_effects(effs)
                        # 真实在途物流发运（卖方 -> 买方，扣运费 + 耗时 + 劫掠风险）
                        dispatch_real_grain_shipment(seller_id, buyer_id, qty, week)
                        ws.profiles[PolisId(seller_id)].facts.last_week_exports += float(gross)
                        ws.profiles[PolisId(buyer_id)].facts.last_week_imports += float(gross)
                        _adjust_trust(ws, seller_id, buyer_id, trade=+0.01)

                        batch_vol += qty
                        batch_turn += gross
                        batch_comm += comm
                        s_rem[si][1] -= qty
                        b_rem[bi][1] -= qty
                        if s_rem[si][1] <= 0:
                            si += 1
                        if b_rem[bi][1] <= 0:
                            bi += 1

                    if batch_vol > 0:
                        exchange_stats[hub_id]["cleared_batches"] += 1
                        exchange_stats[hub_id]["volume"] += batch_vol
                        exchange_stats[hub_id]["turnover"] += batch_turn
                        exchange_stats[hub_id]["commission"] += batch_comm
                        exchange_stats[hub_id]["prices"].append(cp)

        # --- 1C. 科技研发与商业许可（两家科技邦竞争 + 较高扩散衰减） ---
        for t_pid, queue in rd_queues.items():
            active = [p for p in tech_eng.projects.values() if str(p.lead_polis_id) == t_pid and str(p.status.value) == "active"]
            if active:
                continue
            for tid in queue:
                if tid in rd_started:
                    continue
                spec = tech_eng.get_spec(tid)
                tp = ws.profiles[PolisId(t_pid)]
                if tp.talent_slots.available_slots(tp.population.effective_talent) >= spec.required_talent:
                    need = int(spec.base_research_cost) + 250
                    if int(ws.available_cash_of(t_pid)) >= need:
                        proj = tech_eng.start_self_rd(t_pid, tid, auto_schedule=True)
                        rd_started.add(tid)
                        cash_flow["tech_rd_out"] += int(spec.base_research_cost)
                break

        for tid, rec in list(tech_eng.ip_records.items()):
            owner = str(rec.owner_id)
            buyers = agri_ids if ("irrigation" in tid or "hydroponics" in tid) else (trade_ids if "storage" in tid else mil_ids)
            for b in buyers:
                if (tid, b) in licensed_pairs or b == owner:
                    continue
                # 按公平价 75% 议价成交，避免科技城邦一家独大吸干现金
                price = int(to_gold(int(tech_eng.evaluate_tech_value(tid).fair_value) * 0.75))
                if int(ws.available_cash_of(b)) >= price + 600:
                    tech_eng.grant_usage_license(tid, b, price=price)
                    tech_eng.apply_tech_bonus(b, tid)
                    licensed_pairs.add((tid, b))
                    ws.profiles[PolisId(owner)].facts.last_week_exports += float(price)
                    ws.profiles[PolisId(b)].facts.last_week_imports += float(price)

        # --- 1D. 军事城邦自主算账决定是否宣战（彻底取消定时剧本！） ---
        if week >= 6:
            for att in mil_ids:
                if week - last_war_week[att] < 9:
                    continue
                att_m = compute_polis_metrics(ws, att, config=cfg)
                if att_m.war_exhaustion >= 0.42 or ws.profiles[PolisId(att)].params.troops < 220:
                    continue
                att_power = att_m.instant_combat_power

                # 自主评估全图所有非盟友候选目标的预期战争净收益
                best_target = None
                for dfn in polis_ids:
                    if dfn == att or ws.get_relation(att, dfn).military_trust >= 0.65:
                        continue
                    dfn_m = compute_polis_metrics(ws, dfn, config=cfg)
                    def_allies = [m for m in mil_ids if m not in (att, dfn) and ws.get_relation(m, dfn).military_trust >= 0.70]
                    allied_power = sum(
                        ws.profiles[PolisId(m)].params.troops * ws.profiles[PolisId(m)].params.combat_power_per_troop * 0.65
                        for m in def_allies
                    )
                    total_def_power = dfn_m.instant_combat_power + allied_power
                    power_ratio = att_power / max(1.0, total_def_power)

                    # 估计胜率与战争激励（现金赔款 25% + 25%存粮掠夺估值 + 10%农田割地估值）
                    est_win_prob = min(0.92, max(0.08, power_ratio / (power_ratio + 1.0)))
                    est_reparations = int(ws.cash_of(dfn)) * 0.25
                    est_grain_loot = ws.asset_of(dfn, "grain") * 0.25 * 16.0
                    est_land_value = ws.profiles[PolisId(dfn)].land.farmland * 0.10 * 35.0
                    est_war_cost = 280.0 + 180.0 * att_m.war_exhaustion
                    expected_net = est_win_prob * (est_reparations + est_grain_loot + est_land_value) - (1.0 - est_win_prob) * 500.0 - est_war_cost

                    if def_allies and expected_net <= 220.0 and (est_reparations + est_grain_loot > 600):
                        # 记录真实的“因盟友威慑放弃开战”！
                        if len(deterrence_log) < 20:
                            deterrence_log.append(
                                {"week": week, "attacker": att, "target": dfn, "allies": def_allies, "expected_net": round(expected_net, 1)}
                            )
                    if expected_net > 220.0 and power_ratio >= 1.15:
                        if best_target is None or expected_net > best_target[0]:
                            best_target = (expected_net, dfn, def_allies, allied_power)

                if best_target is not None:
                    exp_net, dfn, def_allies, allied_power = best_target
                    last_war_week[att] = week
                    war_seq += 1
                    war_id = f"autowar_{war_seq}_{att}_vs_{dfn}"

                    # 公开发行战争债券（fin_crown 优先承销）
                    uw = "fin_crown" if int(ws.available_cash_of("fin_crown")) >= 1500 else "fin_mercantile"
                    insurer = "fin_mercantile" if uw == "fin_crown" else "fin_crown"
                    bond_target = 1000
                    bond = finance_dom.create_war_bond_issue(
                        issuer_id=att, underwriter_id=uw, war_target_id=dfn,
                        target_amount=bond_target, coupon_rate=0.13, defeat_recovery_ratio=0.35,
                        underwriting_mode=UnderwritingMode.BACKSTOP, underwriting_fee_rate=0.02,
                        under_subscription_rule=UnderSubscriptionRule.SCALE_DOWN, term_weeks=4.0,
                    )
                    finance_stats[uw]["bonds"] += 1
                    inv = next((t for t in trade_ids if t != dfn and ws.get_relation(t, dfn).military_trust < 0.70 and int(ws.available_cash_of(t)) >= 800), None)
                    if inv:
                        finance_dom.subscribe_war_bond(bond.bond_id, inv, 500, tx_id=next_tx(f"wbsub_{war_id}"))
                    finance_dom.close_war_bond_issue(bond.bond_id, tx_prefix=next_tx(f"wbcls_{war_id}"))

                    if int(ws.available_cash_of(dfn)) >= 200:
                        finance_dom.underwrite_property_war_policy(
                            war_id=war_id, insurer_id=insurer, policyholder_id=dfn,
                            policy=PropertyWarPolicy(premium=150, coverage_ratio=0.70, cap=600),
                            tx_id=next_tx(f"pwp_{war_id}"),
                        )
                        finance_stats[insurer]["policies"] += 1
                    if inv and int(ws.available_cash_of(inv)) >= 180:
                        finance_dom.underwrite_bond_credit_policy(
                            war_id=war_id, insurer_id=insurer, policyholder_id=inv,
                            policy=BondCreditPolicy(premium=100, guaranteed_floor=520, cap=520),
                            tx_id=next_tx(f"bcp_{war_id}"),
                        )
                        finance_stats[insurer]["policies"] += 1

                    # 战事结算（赔款 18% + 25% 掠粮 + 10% 割地）
                    w_rep = military_svc.resolve_war(
                        attacker_id=att, defender_id=dfn,
                        duration_weeks=2.5, intensity=1.05,
                        defender_allied_power=allied_power,
                        war_bond_due=float(int(bond.raised_amount) * 1.13),
                        defender_insured_asset_base=750.0,
                        reparation_rate_on_victory=0.18,
                        war_id=war_id, tx_prefix=next_tx(war_id),
                    )
                    cash_flow["war_cost_out"] += int(w_rep.attacker_war_cost) + int(w_rep.defender_war_cost)

                    # 真实战争激励：若进攻方获胜，额外掠夺 25% 存粮 + 吞并 10% 农田（永久扩大土地与税基！）
                    looted_grain = 0
                    annexed_land = 0.0
                    if w_rep.outcome in (WarOutcome.VICTORY, WarOutcome.PYRRHIC_VICTORY):
                        looted_grain = int(ws.available_asset_of(dfn, "grain") * 0.25)
                        if looted_grain > 0:
                            bus.apply_effects(
                                [
                                    AssetTransferEffect(
                                        tx_id=next_tx(f"loot_{war_id}"),
                                        sender_id=PolisId(dfn),
                                        receiver_id=PolisId(att),
                                        asset_id=AssetId("grain"),
                                        qty=float(looted_grain),
                                        reason=f"战胜利品掠夺粮食（{war_id}）",
                                    )
                                ]
                            )
                        d_land = ws.profiles[PolisId(dfn)].land
                        a_land = ws.profiles[PolisId(att)].land
                        annexed_land = round(d_land.farmland * 0.10, 2)
                        if annexed_land >= 1.0:
                            d_land.farmland = round(d_land.farmland - annexed_land, 2)
                            d_land.total_land = round(d_land.total_land - annexed_land, 2)
                            a_land.total_land = round(a_land.total_land + annexed_land, 2)
                            a_land.farmland = round(a_land.farmland + annexed_land, 2)

                    _adjust_trust(ws, att, dfn, mil=-0.35, trade=-0.15)
                    for ally in def_allies:
                        _adjust_trust(ws, ally, dfn, mil=+0.08)
                        _adjust_trust(ws, ally, att, mil=-0.18)

                    if bond.status == "active":
                        ws.clock.schedule(
                            float(bond.maturity_at),
                            f"bond_due:{bond.bond_id}",
                            lambda bid=bond.bond_id: finance_dom.settle_war_bond_maturity(bid, tx_prefix=next_tx(f"wbd_{bid}")),
                        )
                    war_log.append(
                        {
                            "week": week,
                            "war_id": war_id,
                            "attacker": att,
                            "defender": dfn,
                            "expected_net_before_war": round(exp_net, 1),
                            "defender_allies": def_allies,
                            "outcome": w_rep.outcome.value,
                            "reparations": int(w_rep.reparations_paid),
                            "looted_grain": looted_grain,
                            "annexed_farmland": annexed_land,
                            "att_casualties": w_rep.attacker_casualties,
                            "def_casualties": w_rep.defender_casualties,
                        }
                    )
                    actions.append(
                        ActionRecord(ws.clock.now, week, att, dfn, "military", "autonomous_war", "executed", f"自主算账开战（预期净利 {exp_net:.0f}，战果 {w_rep.outcome.value}，赔款 {int(w_rep.reparations_paid)}，掠粮 {looted_grain}，割地 {annexed_land}）", amount=str(int(w_rep.reparations_paid)), ref_id=war_id)
                    )

        # --- 1E. 军事城邦补充兵员 / 农业城邦升阶 ---
        if week % 8 == 0:
            for mid in mil_ids:
                if ws.profiles[PolisId(mid)].params.troops < 320 and int(ws.available_cash_of(mid)) >= 700:
                    c0 = int(ws.cash_of(mid))
                    military_svc.recruit_troops(mid, count=20, tier=5, tx_id=next_tx(f"rec_{mid}_w{week}"))
                    cash_flow["arms_and_upgrades_out"] += max(0, c0 - int(ws.cash_of(mid)))
        if week % 12 == 0:
            for aid in agri_ids:
                ct = get_crop_tier(ws, aid)
                if ct < 4:
                    uc = int(estimate_crop_tier_cost(ct, ct + 1))
                    if int(ws.available_cash_of(aid)) >= uc + 1200:
                        unlock_crop_tier(ws, bus, aid, ct + 1, tx_id=next_tx(f"ct_{aid}_{ct+1}"))
                        cash_flow["arms_and_upgrades_out"] += uc

        # --- 2. 推进时钟（自动触发在途粮食到货、研发完成、贷款与战争债到期） ---
        ws.clock.advance_to(week * SECONDS_PER_WEEK)

        # --- 3. 周末结算：混合流转税 + 农业产耗维护 + 军费 ---
        for pid in polis_ids:
            tr = collect_weekly_domestic_tax(ws, bus, pid, config=cfg, week_index=week, turnover_tax_share=0.45)
            cash_flow["domestic_tax_in"] += int(tr.tax_collected)
            cash_flow["base_tax_in"] += int(tr.base_tax)
            cash_flow["turnover_tax_in"] += int(tr.turnover_tax)

            m = compute_polis_metrics(ws, pid, config=cfg)
            maint_inv = int(round(m.macro.depreciation_delta_k)) if int(ws.available_cash_of(pid)) >= 600 else 0
            repair_r = 0.08 if ws.profiles[PolisId(pid)].params.facility_integrity < 0.96 and int(ws.available_cash_of(pid)) >= 600 else 0.0

            c0 = int(ws.cash_of(pid))
            ar = run_weekly_agriculture_cycle(ws, bus, pid, config=cfg, week_index=week, investment_gold=maint_inv, repair_ratio=repair_r)
            spent = max(0, c0 - int(ws.cash_of(pid)))
            m_spent = int(ar.capital.investment_gold)
            cash_flow["capital_maint_out"] += m_spent
            cash_flow["grain_prod_cost_out"] += max(0, spent - m_spent)
            grain_flow["produced"] += ar.harvest.produced_grain
            grain_flow["consumed"] += ar.harvest.consumed_grain
            grain_flow["spoiled"] += ar.harvest.spoiled_grain

            if ws.profiles[PolisId(pid)].params.troops > 0:
                ur = military_svc.pay_weekly_upkeep(pid, weeks=1.0, tx_id=next_tx(f"upk_w{week}_{pid}"))
                cash_flow["military_upkeep_out"] += int(ur.paid_gold)

        ok_cons, msg_cons = ws.verify_all_conservation()
        ok_tal, msg_tal = verify_talent_exclusivity(ws)
        if not ok_cons or not ok_tal:
            raise RuntimeError(f"第 {week} 周守恒失败: {msg_cons} | {msg_tal}")

        weekly_rows.extend(snapshot(week))
        snap = compute_world_telemetry(ws, config=cfg)
        telemetry_log.append(
            {"week": week, "money_velocity": snap.money_velocity, "peace_index": snap.peace_index, "grain_sd_ratio": snap.grain_supply_demand_ratio}
        )
        for pid in polis_ids:
            ws.profiles[PolisId(pid)].facts.last_week_exports = 0.0
            ws.profiles[PolisId(pid)].facts.last_week_imports = 0.0

    elapsed = time.perf_counter() - t0_wall

    with (OUTPUT_DIR / "master_ledger.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(bus.master_entries[0].keys()))
        w.writeheader()
        w.writerows(bus.master_entries)
    with (OUTPUT_DIR / "weekly.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(weekly_rows[0].keys()))
        w.writeheader()
        w.writerows(weekly_rows)
    with (OUTPUT_DIR / "actions.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["time", "week", "actor", "counterparty", "domain", "trigger", "outcome", "reason", "qty", "amount", "ref_id"])
        w.writeheader()
        for a in actions:
            w.writerow(a.__dict__)

    init_cash = sum(r["total_cash"] for r in weekly_rows if r["week"] == 0)
    end_cash = sum(r["total_cash"] for r in weekly_rows if r["week"] == TOTAL_WEEKS)
    summary = {
        "completed_weeks": TOTAL_WEEKS,
        "wall_seconds": round(elapsed, 4),
        "map_summary": map_summary,
        "master_ledger_entries": len(bus.master_entries),
        "init_cash": init_cash,
        "end_cash": end_cash,
        "cash_delta": end_cash - init_cash,
        "inflation_pct": round((end_cash - init_cash) / init_cash * 100.0, 2),
        "cash_flow": cash_flow,
        "grain_flow": grain_flow,
        "conservation": ws.verify_all_conservation(),
        "exchange_competition": {
            k: {
                "batches": v["cleared_batches"],
                "volume": v["volume"],
                "turnover": v["turnover"],
                "commission": v["commission"],
                "avg_price": round(sum(v["prices"]) / len(v["prices"]), 2) if v["prices"] else None,
                "min_price": min(v["prices"]) if v["prices"] else None,
                "max_price": max(v["prices"]) if v["prices"] else None,
            }
            for k, v in exchange_stats.items()
        },
        "logistics": logistics_stats,
        "finance_competition": finance_stats,
        "tech_rd_completed": len(tech_eng.ip_records),
        "tech_licenses_sold": len(licensed_pairs),
        "autonomous_wars_count": len(war_log),
        "autonomous_wars": war_log,
        "allied_deterrence_events": len(deterrence_log),
        "deterrence_samples": deterrence_log[:5],
        "min_peace_index": min(t["peace_index"] for t in telemetry_log),
        "final_polises": {
            r["polis"]: {
                "cash": r["total_cash"],
                "grain": r["grain"],
                "farmland": r["farmland"],
                "troops": r["troops"],
                "debt": r["debt_outstanding"],
                "stability": r["stability"],
                "war_exhaustion": r["war_exhaustion"],
            }
            for r in weekly_rows
            if r["week"] == TOTAL_WEEKS
        },
    }
    (OUTPUT_DIR / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    print(json.dumps(run_simulation(), ensure_ascii=False, indent=2))
