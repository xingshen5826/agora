"""农业城邦领域模块（Agriculture Polis Domain）。

实现发起人定案中的农业城邦核心机制：
1. 五类土地配比调整（农田 / 住房 / 商业 / 科研 / 军事，严格遵守 total_land 上限）
2. 周农业生产（Cobb-Douglas，结合 WorldConfig.production、soil_fertility、facility_integrity、stability 与 effective_farm_labor）、
   粮食消费与真实缺粮率记录（严禁假归零）、仓储损耗（基础损耗 + 超仓储上限额外损耗）
3. 人口自然增长（natural_pop_growth_rate_week，受住房承载力上限/拥挤度惩罚与缺粮约束）
   与人才自然产出（严格按自然新增人口的 base_talent_birth_rate 比例生成，保留小数累计，无留学/培养）
4. 人才永久买断（buyout）与人才租借外派/归还登记（leased_out_talent / leased_in_talent），
   确保同一名人才绝不同时在两个城邦在岗
5. 粮食供应合同（最低采购量 / 排他性供应条款）、粮食出口杠杆评估辅助器、以及资本折旧与维护投资（δK）

所有现金与实物存货变动均严格经由 SettlementBus 执行。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from ..clock import SECONDS_PER_WEEK
from ..core.bus import (
    AssetTransferEffect,
    CashTransferEffect,
    Effect,
    ProduceOrConsumeEffect,
    SettlementBus,
    SystemCashEffect,
    WorldEvent,
)
from ..core.config import WorldConfig
from ..core.metrics import compute_polis_metrics
from ..core.schema import AssetId, ContractId, Gold, PolisId, SimTime, Visibility, to_gold
from ..core.world_state import WorldState
from ..models.production import advance_population_talent, cobb_douglas

GRAIN_ASSET = AssetId("grain")


# --- 结构化返回报告 ---

@dataclass(frozen=True)
class LandReallocationReport:
    polis_id: PolisId
    farmland: float
    housing_land: float
    commercial_land: float
    research_land: float
    military_land: float
    used_land: float
    idle_land: float
    housing_capacity: float


@dataclass(frozen=True)
class WeeklyAgricultureReport:
    polis_id: PolisId
    effective_farm_labor: float
    stability_used: float
    raw_output: float
    produced_grain: int
    required_grain: int
    consumed_grain: int
    shortage_qty: int
    shortage_ratio: float
    spoiled_grain: int
    excess_over_warehouse: float
    ending_grain_stock: int


@dataclass(frozen=True)
class PopulationGrowthReport:
    polis_id: PolisId
    natural_births: int
    housing_capacity: float
    housing_occupancy_before: float
    housing_factor: float
    food_factor: float
    new_population: int
    new_talent: int
    whole_talent_added: int
    fractional_carry: float


@dataclass(frozen=True)
class TalentBuyoutReport:
    seller_id: PolisId
    buyer_id: PolisId
    count: int
    price: Gold
    seller_remaining_talent: int
    buyer_new_talent: int


@dataclass(frozen=True)
class TalentLeaseReport:
    contract_id: ContractId
    lessor_id: PolisId
    lessee_id: PolisId
    count: int
    upfront_fee: Gold
    fee_per_week: Gold
    duration_weeks: int
    lessor_effective_talent: int
    lessee_effective_talent: int


@dataclass(frozen=True)
class TalentReturnReport:
    contract_id: ContractId
    lessor_id: PolisId
    lessee_id: PolisId
    returned_count: int
    remaining_leased: int
    status: str
    lessor_effective_talent: int
    lessee_effective_talent: int


@dataclass(frozen=True)
class SupplyContractOffer:
    supplier_id: PolisId
    buyer_id: PolisId
    min_weekly_qty: int
    unit_price: Gold
    duration_weeks: int = 4
    asset_id: AssetId = GRAIN_ASSET
    exclusive: bool = False
    penalty_rate: float = 0.25
    visibility: Visibility = Visibility.BILATERAL


@dataclass(frozen=True)
class SupplyDeliveryReport:
    contract_id: ContractId
    supplier_id: PolisId
    buyer_id: PolisId
    asset_id: AssetId
    delivered_qty: int
    total_payment: Gold
    weeks_fulfilled: int
    status: str


@dataclass(frozen=True)
class FoodExportLeverageReport:
    supplier_id: PolisId
    target_polis_id: PolisId
    target_self_sufficiency: float
    target_grain_security_weeks: float
    target_weekly_deficit: float
    supplier_weekly_surplus: float
    supplier_available_grain: float
    deficit_coverage_ratio: float
    has_exclusive_contract: bool
    leverage_score: float
    recommended_min_weekly_qty: int
    recommended_exclusive: bool
    price_premium_multiplier: float
    strategic_summary: str


@dataclass(frozen=True)
class CapitalMaintenanceReport:
    polis_id: PolisId
    depreciation_delta_k: float
    investment_gold: Gold
    repair_spend: float
    capital_spend: float
    net_capital_change: float
    new_capital_stock: float
    new_facility_integrity: float


@dataclass(frozen=True)
class FullWeeklyAgricultureReport:
    harvest: WeeklyAgricultureReport
    population: PopulationGrowthReport
    capital: CapitalMaintenanceReport


@dataclass(frozen=True)
class CropTierUnlockReport:
    polis_id: PolisId
    previous_tier: int
    new_tier: int
    max_agri_tier: int
    cost_gold: Gold
    yield_multiplier: float
    new_farm_tfp: float


@dataclass(frozen=True)
class AgriStorageTierUnlockReport:
    polis_id: PolisId
    previous_tier: int
    new_tier: int
    max_agri_tier: int
    cost_gold: Gold
    capacity_multiplier: float
    spoilage_multiplier: float
    new_warehouse_capacity: float
    new_spoilage_rate: float
    new_excess_spoilage_rate: float


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _require_polis(state: WorldState, polis_id: str | PolisId) -> PolisId:
    pid = PolisId(str(polis_id))
    if pid not in state.profiles:
        raise KeyError(f"未注册的城邦: {pid}")
    return pid


# --- 1. 土地配比调整 ---

def reallocate_land(
    state: WorldState,
    polis_id: str | PolisId,
    *,
    farmland: float | None = None,
    housing_land: float | None = None,
    commercial_land: float | None = None,
    research_land: float | None = None,
    military_land: float | None = None,
    bus: SettlementBus | None = None,
) -> LandReallocationReport:
    """调整五类土地配比，严格校验非负与 total_land 上限（校验失败时不修改状态）。"""
    pid = _require_polis(state, polis_id)
    land = state.profiles[pid].land

    new_farm = land.farmland if farmland is None else float(farmland)
    new_house = land.housing_land if housing_land is None else float(housing_land)
    new_comm = land.commercial_land if commercial_land is None else float(commercial_land)
    new_res = land.research_land if research_land is None else float(research_land)
    new_mil = land.military_land if military_land is None else float(military_land)

    for label, val in (
        ("farmland", new_farm),
        ("housing_land", new_house),
        ("commercial_land", new_comm),
        ("research_land", new_res),
        ("military_land", new_mil),
    ):
        if val < 0.0:
            raise ValueError(f"土地类别 {label} 不能为负: {val}")

    used = new_farm + new_house + new_comm + new_res + new_mil
    if used > land.total_land + 1e-6:
        raise ValueError(f"已分配土地 {used:.4f} 超过总土地上限 {land.total_land:.4f}")

    land.farmland = new_farm
    land.housing_land = new_house
    land.commercial_land = new_comm
    land.research_land = new_res
    land.military_land = new_mil
    land.validate()

    housing_cap = land.housing_land * land.housing_density_per_land
    if bus is not None:
        bus.publish(
            WorldEvent(
                event_type="agriculture.land_reallocated",
                time=SimTime(state.clock.now),
                payload={
                    "polis_id": str(pid),
                    "farmland": land.farmland,
                    "housing_land": land.housing_land,
                    "commercial_land": land.commercial_land,
                    "research_land": land.research_land,
                    "military_land": land.military_land,
                    "idle_land": land.idle_land,
                },
            )
        )

    return LandReallocationReport(
        polis_id=pid,
        farmland=land.farmland,
        housing_land=land.housing_land,
        commercial_land=land.commercial_land,
        research_land=land.research_land,
        military_land=land.military_land,
        used_land=round(land.used_land, 4),
        idle_land=round(land.idle_land, 4),
        housing_capacity=round(housing_cap, 2),
    )


# --- 2. 周农业产出、粮食消费（真实缺粮率）与仓储损耗 ---

def run_weekly_harvest_and_storage(
    state: WorldState,
    bus: SettlementBus,
    polis_id: str | PolisId,
    *,
    config: WorldConfig | None = None,
    week_index: int | None = None,
) -> WeeklyAgricultureReport:
    """执行一周的农业产出、人口耗粮（记录真实缺粮率，绝不假归零）与仓储损耗。"""
    cfg = config or WorldConfig()
    pid = _require_polis(state, polis_id)
    prof = state.profiles[pid]
    land = prof.land
    p = prof.params
    pop = prof.population

    metrics = compute_polis_metrics(state, pid, config=cfg)
    stability = metrics.stability
    eff_labor = max(0.0, float(pop.ordinary_population - p.troops))
    prod_cfg = cfg.production

    # 1) Cobb-Douglas 农业周产出（支持按农田占比分摊要素、全局量纲缩放与单位产粮成本）
    if prod_cfg.allocate_farm_factors_by_land_share and land.used_land > 0:
        farm_share = land.farmland / land.used_land
        farm_labor = eff_labor * farm_share
        farm_capital = p.capital_stock * farm_share
    else:
        farm_labor = eff_labor
        farm_capital = p.capital_stock

    effective_tfp = (
        prod_cfg.grain_output_scale
        * p.farm_tfp
        * land.soil_fertility
        * p.facility_integrity
        * (0.5 + 0.5 * stability)
    )
    raw_output = cobb_douglas(
        effective_tfp,
        land.farmland,
        farm_labor,
        farm_capital,
        alpha=prod_cfg.cobb_douglas_alpha,
        beta=prod_cfg.cobb_douglas_beta,
        gamma=prod_cfg.cobb_douglas_gamma,
    )
    produced_grain = max(0, int(round(raw_output)))
    production_cost_gold = 0
    unit_cost = max(0.0, prod_cfg.grain_production_cost_per_unit)
    if produced_grain > 0 and unit_cost > 0.0:
        avail_cash = int(state.available_cash_of(pid))
        affordable = int(avail_cash // unit_cost)
        produced_grain = min(produced_grain, max(0, affordable))
        production_cost_gold = int(to_gold(produced_grain * unit_cost))

    # 2) 人口耗粮与真实缺粮率（严禁假归零）
    raw_demand = (pop.population / 100.0) * p.grain_consumption_per_100_pop
    if pop.population > 0 and raw_demand > 0.0:
        required_grain = max(1, int(round(raw_demand)))
    else:
        required_grain = 0

    current_stock = int(round(state.asset_of(pid, GRAIN_ASSET)))
    available_after_harvest = current_stock + produced_grain
    consumed_grain = min(available_after_harvest, required_grain)
    shortage_qty = max(0, required_grain - consumed_grain)
    shortage_ratio = (shortage_qty / required_grain) if required_grain > 0 else 0.0
    prof.facts.recent_grain_shortage_ratio = round(_clamp01(shortage_ratio), 6)

    # 3) 仓储损耗（库容内按 spoilage_rate，超出库容部分叠加 excess_spoilage_rate）
    post_cons_stock = available_after_harvest - consumed_grain
    cap = max(0.0, p.warehouse_capacity)
    in_cap = min(float(post_cons_stock), cap)
    excess = max(0.0, float(post_cons_stock) - cap)
    base_rate = max(0.0, p.spoilage_rate)
    excess_total_rate = min(1.0, base_rate + max(0.0, p.excess_spoilage_rate))
    raw_spoilage = in_cap * base_rate + excess * excess_total_rate
    spoiled_grain = min(post_cons_stock, max(0, int(round(raw_spoilage))))

    tx_prefix = f"agri:w{week_index}:{pid}" if week_index is not None else None
    effects: list[Effect] = []
    if production_cost_gold > 0:
        effects.append(
            SystemCashEffect(
                tx_id=f"{tx_prefix}:harvest_cost" if tx_prefix else None,
                polis_id=pid,
                delta=-production_cost_gold,
                reason=f"周农业生产变动成本（{produced_grain} 单位 × {unit_cost:g}）",
            )
        )
    if produced_grain > 0:
        effects.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:harvest" if tx_prefix else None,
                polis_id=pid,
                asset_id=GRAIN_ASSET,
                delta=float(produced_grain),
                reason="周农业粮食产出",
            )
        )
    if consumed_grain > 0:
        effects.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:consume" if tx_prefix else None,
                polis_id=pid,
                asset_id=GRAIN_ASSET,
                delta=-float(consumed_grain),
                reason="周人口粮食消费",
            )
        )
    if spoiled_grain > 0:
        effects.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:spoilage" if tx_prefix else None,
                polis_id=pid,
                asset_id=GRAIN_ASSET,
                delta=-float(spoiled_grain),
                reason="周仓储粮食损耗",
            )
        )

    if effects:
        bus.apply_effects(effects)

    ending_stock = int(round(state.asset_of(pid, GRAIN_ASSET)))
    bus.publish(
        WorldEvent(
            event_type="agriculture.weekly_harvest",
            time=SimTime(state.clock.now),
            payload={
                "polis_id": str(pid),
                "produced_grain": produced_grain,
                "required_grain": required_grain,
                "consumed_grain": consumed_grain,
                "shortage_ratio": prof.facts.recent_grain_shortage_ratio,
                "spoiled_grain": spoiled_grain,
                "ending_grain_stock": ending_stock,
            },
        )
    )

    return WeeklyAgricultureReport(
        polis_id=pid,
        effective_farm_labor=round(eff_labor, 2),
        stability_used=round(stability, 4),
        raw_output=round(raw_output, 4),
        produced_grain=produced_grain,
        required_grain=required_grain,
        consumed_grain=consumed_grain,
        shortage_qty=shortage_qty,
        shortage_ratio=prof.facts.recent_grain_shortage_ratio,
        spoiled_grain=spoiled_grain,
        excess_over_warehouse=round(excess, 2),
        ending_grain_stock=ending_stock,
    )


# --- 3. 人口自然增长与自然比例人才产出（无留学/教育培养） ---

def advance_natural_population_and_talent(
    state: WorldState,
    polis_id: str | PolisId,
    *,
    config: WorldConfig | None = None,
    bus: SettlementBus | None = None,
) -> PopulationGrowthReport:
    """推进一周自然人口增长与人才产出：
    - 人口按 WorldConfig.production.natural_pop_growth_rate_week 自然增长，
      受住房承载力上限封顶与拥挤度惩罚（以及缺粮惩罚）。
    - 人才严格按自然新增人口的 base_talent_birth_rate 比例产生（保留小数累计），无留学/培养。
    """
    cfg = config or WorldConfig()
    pid = _require_polis(state, polis_id)
    prof = state.profiles[pid]
    land = prof.land
    p = prof.params
    pop = prof.population

    housing_cap = land.housing_land * land.housing_density_per_land
    housing_occ = pop.population / housing_cap if housing_cap > 0 else float("inf")
    food_factor = _clamp01(1.0 - _clamp01(prof.facts.recent_grain_shortage_ratio))

    if housing_cap <= 0 or pop.population >= housing_cap:
        housing_factor = 0.0
        births = 0
    else:
        # 住房占用率 <= 80% 满额增长；80%~100% 线性递减；>= 100% 停止增长并严格受房容封顶
        if housing_occ <= 0.8:
            housing_factor = 1.0
        else:
            housing_factor = _clamp01((1.0 - housing_occ) / 0.2)

        raw_births = pop.population * max(0.0, cfg.production.natural_pop_growth_rate_week) * housing_factor * food_factor
        headroom = max(0, int(math.floor(housing_cap)) - pop.population)
        births = min(headroom, max(0, int(round(raw_births))))

    res = advance_population_talent(
        pop,
        natural_births=births,
        base_talent_rate=p.base_talent_birth_rate,
    )

    if bus is not None:
        bus.publish(
            WorldEvent(
                event_type="agriculture.population_updated",
                time=SimTime(state.clock.now),
                payload={
                    "polis_id": str(pid),
                    "natural_births": births,
                    "new_population": int(res["new_population"]),
                    "new_talent": int(res["new_talent"]),
                    "whole_talent_added": int(res["whole_talent_added"]),
                },
            )
        )

    return PopulationGrowthReport(
        polis_id=pid,
        natural_births=births,
        housing_capacity=round(housing_cap, 2),
        housing_occupancy_before=round(housing_occ, 4) if housing_occ != float("inf") else housing_occ,
        housing_factor=round(housing_factor, 4),
        food_factor=round(food_factor, 4),
        new_population=int(res["new_population"]),
        new_talent=int(res["new_talent"]),
        whole_talent_added=int(res["whole_talent_added"]),
        fractional_carry=float(res["fractional_carry"]),
    )


# --- 4. 人才永久买断 & 人才租借外派/归还登记 ---

def buyout_talent(
    state: WorldState,
    bus: SettlementBus,
    seller_id: str | PolisId,
    buyer_id: str | PolisId,
    count: int,
    price: int | float,
    *,
    tx_id: str | None = None,
) -> TalentBuyoutReport:
    """人才永久买断（跨城邦永久迁移）：
    - 严禁卖出已外派或仍在岗占位的自有人才。
    - 价款通过 SettlementBus 的 CashTransferEffect 结算。
    - 人口与自有人才同步转移，保证全图人口与人才总量严格守恒。
    """
    sid = _require_polis(state, seller_id)
    bid = _require_polis(state, buyer_id)
    if sid == bid:
        raise ValueError("买方与卖方不能为同一城邦")
    if count <= 0:
        raise ValueError(f"买断人才数量必须为正整数: {count}")

    gold_price = to_gold(price)
    if int(gold_price) < 0:
        raise ValueError(f"买断价格不能为负: {price}")

    seller_prof = state.profiles[sid]
    buyer_prof = state.profiles[bid]
    seller_pop = seller_prof.population
    buyer_pop = buyer_prof.population

    unleased_own = seller_pop.talent - seller_pop.leased_out_talent
    if unleased_own < count:
        raise ValueError(f"{sid} 未外派的自有人才不足：可卖 {unleased_own}，请求 {count}")

    free_slots = seller_prof.talent_slots.available_slots(seller_pop.effective_talent)
    if free_slots < count:
        raise ValueError(f"{sid} 空闲在岗人才不足（请先释放岗位）：空闲 {free_slots}，请求 {count}")

    if int(gold_price) > 0 and int(state.available_cash_of(bid)) < int(gold_price):
        raise ValueError(f"{bid} 可用现金不足：需要 {int(gold_price)}，现有 {int(state.available_cash_of(bid))}")

    if int(gold_price) > 0:
        bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=tx_id,
                    payer_id=bid,
                    payee_id=sid,
                    amount=gold_price,
                    reason=f"人才永久买断 ({count} 名)",
                )
            ]
        )

    seller_pop.talent -= count
    seller_pop.population -= count
    buyer_pop.population += count
    buyer_pop.talent += count

    bus.publish(
        WorldEvent(
            event_type="agriculture.talent_buyout",
            time=SimTime(state.clock.now),
            payload={
                "seller_id": str(sid),
                "buyer_id": str(bid),
                "count": count,
                "price": int(gold_price),
            },
        )
    )

    return TalentBuyoutReport(
        seller_id=sid,
        buyer_id=bid,
        count=count,
        price=gold_price,
        seller_remaining_talent=seller_pop.talent,
        buyer_new_talent=buyer_pop.talent,
    )


def lease_out_talent(
    state: WorldState,
    bus: SettlementBus,
    lessor_id: str | PolisId,
    lessee_id: str | PolisId,
    count: int,
    *,
    upfront_fee: int | float = 0,
    fee_per_week: int | float = 0,
    duration_weeks: int = 4,
    contract_id: str | ContractId | None = None,
    tx_id: str | None = None,
) -> TalentLeaseReport:
    """人才临时租借外派登记：
    - 同步增加出租方 leased_out_talent 与承租方 leased_in_talent，
      保证一名人才绝不会同时在两座城邦计入 effective_talent。
    - 合同登记在 state.contracts（默认 BILATERAL 可见性）。
    """
    lid = _require_polis(state, lessor_id)
    rid = _require_polis(state, lessee_id)
    if lid == rid:
        raise ValueError("出租方与承租方不能为同一城邦")
    if count <= 0:
        raise ValueError(f"租借人才数量必须为正整数: {count}")
    if duration_weeks <= 0:
        raise ValueError(f"租期周数必须为正整数: {duration_weeks}")

    upfront_gold = to_gold(upfront_fee)
    weekly_gold = to_gold(fee_per_week)
    if int(upfront_gold) < 0 or int(weekly_gold) < 0:
        raise ValueError("租借费用不能为负")

    cid = ContractId(
        str(contract_id)
        if contract_id is not None
        else f"talent_lease:{lid}:{rid}:{len(state.contracts) + 1}"
    )
    if cid in state.contracts:
        raise ValueError(f"合同编号已存在: {cid}")

    lessor_prof = state.profiles[lid]
    lessee_prof = state.profiles[rid]
    lessor_pop = lessor_prof.population
    lessee_pop = lessee_prof.population

    unleased_own = lessor_pop.talent - lessor_pop.leased_out_talent
    if unleased_own < count:
        raise ValueError(f"{lid} 可外派的自有人才不足：可用 {unleased_own}，请求 {count}")

    free_slots = lessor_prof.talent_slots.available_slots(lessor_pop.effective_talent)
    if free_slots < count:
        raise ValueError(f"{lid} 空闲在岗人才不足（请先释放岗位）：空闲 {free_slots}，请求 {count}")

    if int(upfront_gold) > 0 and int(state.available_cash_of(rid)) < int(upfront_gold):
        raise ValueError(f"{rid} 可用现金不足以支付预付租金：需要 {int(upfront_gold)}，现有 {int(state.available_cash_of(rid))}")

    if int(upfront_gold) > 0:
        bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=tx_id or f"{cid}:upfront",
                    payer_id=rid,
                    payee_id=lid,
                    amount=upfront_gold,
                    reason=f"人才租借预付款 ({count} 名，{duration_weeks} 周)",
                )
            ]
        )

    lessor_pop.leased_out_talent += count
    lessee_pop.leased_in_talent += count

    now = state.clock.now
    state.contracts[cid] = {
        "type": "talent_lease",
        "contract_id": str(cid),
        "lessor_id": str(lid),
        "lessee_id": str(rid),
        "count": count,
        "returned_count": 0,
        "upfront_fee": int(upfront_gold),
        "fee_per_week": int(weekly_gold),
        "duration_weeks": duration_weeks,
        "start_time": now,
        "due_time": now + duration_weeks * SECONDS_PER_WEEK,
        "status": "active",
    }
    state.contract_visibility[cid] = Visibility.BILATERAL

    bus.publish(
        WorldEvent(
            event_type="agriculture.talent_leased",
            time=SimTime(now),
            payload={
                "contract_id": str(cid),
                "lessor_id": str(lid),
                "lessee_id": str(rid),
                "count": count,
                "duration_weeks": duration_weeks,
            },
        )
    )

    return TalentLeaseReport(
        contract_id=cid,
        lessor_id=lid,
        lessee_id=rid,
        count=count,
        upfront_fee=upfront_gold,
        fee_per_week=weekly_gold,
        duration_weeks=duration_weeks,
        lessor_effective_talent=lessor_pop.effective_talent,
        lessee_effective_talent=lessee_pop.effective_talent,
    )


def return_leased_talent(
    state: WorldState,
    bus: SettlementBus,
    contract_id: str | ContractId,
    *,
    count: int | None = None,
) -> TalentReturnReport:
    """归还已租借外派的人才（支持部分归还或全部归还），恢复出租方在岗配额。"""
    cid = ContractId(str(contract_id))
    if cid not in state.contracts:
        raise KeyError(f"未找到合同: {cid}")
    rec = state.contracts[cid]
    if rec.get("type") != "talent_lease":
        raise ValueError(f"合同 {cid} 不是人才租借合同")
    if rec.get("status") != "active":
        raise ValueError(f"合同 {cid} 当前状态为 {rec.get('status')}，无法归还")

    remaining = int(rec["count"]) - int(rec["returned_count"])
    ret_count = remaining if count is None else int(count)
    if ret_count <= 0 or ret_count > remaining:
        raise ValueError(f"归还人数非法：请求 {ret_count}，剩余在租 {remaining}")

    lid = _require_polis(state, rec["lessor_id"])
    rid = _require_polis(state, rec["lessee_id"])
    lessor_pop = state.profiles[lid].population
    lessee_prof = state.profiles[rid]
    lessee_pop = lessee_prof.population

    if lessor_pop.leased_out_talent < ret_count or lessee_pop.leased_in_talent < ret_count:
        raise ValueError("租借登记数量异常，无法完成归还")

    if lessee_prof.talent_slots.used_slots > lessee_pop.effective_talent - ret_count:
        raise ValueError(
            f"{rid} 仍有 {lessee_prof.talent_slots.used_slots} 个岗位占用，归还 {ret_count} 名后在岗人才不足，请先释放岗位"
        )

    lessor_pop.leased_out_talent -= ret_count
    lessee_pop.leased_in_talent -= ret_count
    rec["returned_count"] = int(rec["returned_count"]) + ret_count
    new_remaining = int(rec["count"]) - int(rec["returned_count"])
    if new_remaining == 0:
        rec["status"] = "completed"

    bus.publish(
        WorldEvent(
            event_type="agriculture.talent_returned",
            time=SimTime(state.clock.now),
            payload={
                "contract_id": str(cid),
                "lessor_id": str(lid),
                "lessee_id": str(rid),
                "returned_count": ret_count,
                "remaining_leased": new_remaining,
                "status": rec["status"],
            },
        )
    )

    return TalentReturnReport(
        contract_id=cid,
        lessor_id=lid,
        lessee_id=rid,
        returned_count=ret_count,
        remaining_leased=new_remaining,
        status=str(rec["status"]),
        lessor_effective_talent=lessor_pop.effective_talent,
        lessee_effective_talent=lessee_pop.effective_talent,
    )


def verify_talent_exclusivity(state: WorldState) -> tuple[bool, str]:
    """校验全图人才排他性：总租出 == 总租入，且总在岗有效人才 == 总自有人才。"""
    total_owned = 0
    total_effective = 0
    total_out = 0
    total_in = 0
    for pid, prof in state.profiles.items():
        pop = prof.population
        if pop.leased_out_talent > pop.talent:
            return False, f"{pid} 外派人才 {pop.leased_out_talent} 超过自有总数 {pop.talent}"
        if prof.talent_slots.used_slots > pop.effective_talent:
            return False, f"{pid} 已占岗位 {prof.talent_slots.used_slots} 超过有效在岗人才 {pop.effective_talent}"
        total_owned += pop.talent
        total_effective += pop.effective_talent
        total_out += pop.leased_out_talent
        total_in += pop.leased_in_talent

    if total_out != total_in:
        return False, f"全图租出人才 ({total_out}) 与租入人才 ({total_in}) 不相等"
    if total_effective != total_owned:
        return False, f"全图有效在岗人才 ({total_effective}) 与自有人才 ({total_owned}) 不守恒"
    return True, f"人才排他性校验通过（自有={total_owned}，外派在租={total_out}）"


# --- 5. 粮食供应合同、出口杠杆评估与资本折旧/维护投资（δK） ---

def create_supply_contract(
    state: WorldState,
    bus: SettlementBus,
    offer: SupplyContractOffer,
    *,
    contract_id: str | ContractId | None = None,
) -> ContractId:
    """登记长期粮食/农产品供应合同（支持最低采购量与排他性条款）。"""
    sid = _require_polis(state, offer.supplier_id)
    bid = _require_polis(state, offer.buyer_id)
    if sid == bid:
        raise ValueError("供应方与采购方不能为同一城邦")
    if offer.min_weekly_qty <= 0:
        raise ValueError(f"最低周采购量必须为正整数: {offer.min_weekly_qty}")
    if int(offer.unit_price) < 0:
        raise ValueError(f"单价不能为负: {offer.unit_price}")
    if offer.duration_weeks <= 0:
        raise ValueError(f"合同期周数必须为正整数: {offer.duration_weeks}")
    if not (0.0 <= offer.penalty_rate <= 1.0):
        raise ValueError(f"违约金比例必须在 [0, 1] 内: {offer.penalty_rate}")

    # 校验资产已注册且数量合法
    norm_min_qty = int(state.assets.normalize_qty(offer.asset_id, offer.min_weekly_qty))

    # 若买方已有生效中的同资产排他供应合同且供应方不同，则拒绝新排他冲突
    for existing in state.contracts.values():
        if (
            existing.get("type") == "supply_contract"
            and existing.get("status") == "active"
            and existing.get("buyer_id") == str(bid)
            and existing.get("asset_id") == str(offer.asset_id)
            and existing.get("exclusive")
            and existing.get("supplier_id") != str(sid)
        ):
            raise ValueError(f"买方 {bid} 已与 {existing['supplier_id']} 签有 {offer.asset_id} 排他供应合同")

    cid = ContractId(
        str(contract_id)
        if contract_id is not None
        else f"supply:{sid}:{bid}:{offer.asset_id}:{len(state.contracts) + 1}"
    )
    if cid in state.contracts:
        raise ValueError(f"合同编号已存在: {cid}")

    now = state.clock.now
    state.contracts[cid] = {
        "type": "supply_contract",
        "contract_id": str(cid),
        "supplier_id": str(sid),
        "buyer_id": str(bid),
        "asset_id": str(offer.asset_id),
        "min_weekly_qty": norm_min_qty,
        "unit_price": int(offer.unit_price),
        "duration_weeks": offer.duration_weeks,
        "exclusive": offer.exclusive,
        "penalty_rate": offer.penalty_rate,
        "weeks_fulfilled": 0,
        "total_delivered": 0,
        "start_time": now,
        "due_time": now + offer.duration_weeks * SECONDS_PER_WEEK,
        "status": "active",
    }
    state.contract_visibility[cid] = offer.visibility

    bus.publish(
        WorldEvent(
            event_type="agriculture.supply_contract_created",
            time=SimTime(now),
            payload={
                "contract_id": str(cid),
                "supplier_id": str(sid),
                "buyer_id": str(bid),
                "asset_id": str(offer.asset_id),
                "min_weekly_qty": norm_min_qty,
                "unit_price": int(offer.unit_price),
                "exclusive": offer.exclusive,
            },
        )
    )
    return cid


def execute_supply_delivery(
    state: WorldState,
    bus: SettlementBus,
    contract_id: str | ContractId,
    *,
    qty: int | None = None,
    tx_id: str | None = None,
) -> SupplyDeliveryReport:
    """执行一期供应合同交割：经由 SettlementBus 原子完成实物交割与货款结算，并更新宏观进出口流量。"""
    cid = ContractId(str(contract_id))
    if cid not in state.contracts:
        raise KeyError(f"未找到合同: {cid}")
    rec = state.contracts[cid]
    if rec.get("type") != "supply_contract":
        raise ValueError(f"合同 {cid} 不是供应合同")
    if rec.get("status") != "active":
        raise ValueError(f"合同 {cid} 当前状态为 {rec.get('status')}，无法交割")

    sid = _require_polis(state, rec["supplier_id"])
    bid = _require_polis(state, rec["buyer_id"])
    aid = AssetId(str(rec["asset_id"]))
    min_qty = int(rec["min_weekly_qty"])
    deliver_qty = min_qty if qty is None else int(state.assets.normalize_qty(aid, qty))
    if deliver_qty < min_qty:
        raise ValueError(f"交割数量 {deliver_qty} 低于合同最低采购量 {min_qty}")

    avail_stock = state.available_asset_of(sid, aid)
    if avail_stock + 1e-9 < deliver_qty:
        raise ValueError(f"供应方 {sid} 可用 {aid} 不足：需要 {deliver_qty}，可用 {avail_stock}")

    total_payment = to_gold(deliver_qty * int(rec["unit_price"]))
    if int(total_payment) > 0 and int(state.available_cash_of(bid)) < int(total_payment):
        raise ValueError(f"买方 {bid} 可用现金不足：需要 {int(total_payment)}，可用 {int(state.available_cash_of(bid))}")

    next_week = int(rec["weeks_fulfilled"]) + 1
    tx_base = tx_id or f"{cid}:delivery:w{next_week}"
    effects: list[Effect] = [
        AssetTransferEffect(
            tx_id=f"{tx_base}:asset",
            sender_id=sid,
            receiver_id=bid,
            asset_id=aid,
            qty=float(deliver_qty),
            reason=f"供应合同交割 ({cid})",
        )
    ]
    if int(total_payment) > 0:
        effects.append(
            CashTransferEffect(
                tx_id=f"{tx_base}:cash",
                payer_id=bid,
                payee_id=sid,
                amount=total_payment,
                reason=f"供应合同货款 ({cid})",
            )
        )
    bus.apply_effects(effects)

    # 更新四部门宏观进出口流水
    state.profiles[sid].facts.last_week_exports += float(int(total_payment))
    state.profiles[bid].facts.last_week_imports += float(int(total_payment))

    rec["weeks_fulfilled"] = next_week
    rec["total_delivered"] = int(rec["total_delivered"]) + deliver_qty
    if next_week >= int(rec["duration_weeks"]):
        rec["status"] = "completed"

    bus.publish(
        WorldEvent(
            event_type="agriculture.supply_delivered",
            time=SimTime(state.clock.now),
            payload={
                "contract_id": str(cid),
                "supplier_id": str(sid),
                "buyer_id": str(bid),
                "delivered_qty": deliver_qty,
                "total_payment": int(total_payment),
                "status": rec["status"],
            },
        )
    )

    return SupplyDeliveryReport(
        contract_id=cid,
        supplier_id=sid,
        buyer_id=bid,
        asset_id=aid,
        delivered_qty=deliver_qty,
        total_payment=total_payment,
        weeks_fulfilled=next_week,
        status=str(rec["status"]),
    )


def evaluate_food_export_leverage(
    state: WorldState,
    supplier_id: str | PolisId,
    target_polis_id: str | PolisId,
    *,
    config: WorldConfig | None = None,
) -> FoodExportLeverageReport:
    """评估农业城邦对目标城邦的粮食出口筹码（纯只读分析，不修改世界状态）。"""
    cfg = config or WorldConfig()
    sid = _require_polis(state, supplier_id)
    tid = _require_polis(state, target_polis_id)

    sup_m = compute_polis_metrics(state, sid, config=cfg)
    tgt_m = compute_polis_metrics(state, tid, config=cfg)

    target_deficit = max(0.0, tgt_m.weekly_grain_consumption - tgt_m.estimated_weekly_grain_output)
    supplier_surplus = max(0.0, sup_m.estimated_weekly_grain_output - sup_m.weekly_grain_consumption)
    supplier_avail_grain = state.available_asset_of(sid, GRAIN_ASSET)

    # 目标缺粮紧迫度 + 安全库存紧迫度 + 供应方覆盖能力
    self_suff_vulnerability = _clamp01(1.0 - min(1.0, tgt_m.grain_self_sufficiency_rate))
    if tgt_m.grain_security_weeks == float("inf"):
        stock_urgency = 0.0
    else:
        stock_urgency = _clamp01(1.0 - tgt_m.grain_security_weeks / 12.0)

    if target_deficit <= 1e-6:
        coverage_ratio = 0.0
    else:
        effective_capacity = supplier_surplus + supplier_avail_grain / 4.0
        coverage_ratio = _clamp01(effective_capacity / target_deficit)

    has_exclusive = any(
        c.get("type") == "supply_contract"
        and c.get("status") == "active"
        and c.get("supplier_id") == str(sid)
        and c.get("buyer_id") == str(tid)
        and c.get("asset_id") == str(GRAIN_ASSET)
        and bool(c.get("exclusive"))
        for c in state.contracts.values()
    )

    raw_leverage = (
        0.45 * self_suff_vulnerability
        + 0.30 * stock_urgency
        + 0.25 * coverage_ratio
        + (0.10 if has_exclusive else 0.0)
    )
    leverage_score = round(_clamp01(raw_leverage), 4)

    recommended_qty = max(0, int(math.ceil(min(target_deficit, supplier_surplus + supplier_avail_grain / 4.0))))
    recommended_exclusive = leverage_score >= 0.55 and recommended_qty > 0
    premium_mult = round(1.0 + 0.35 * leverage_score, 4)

    if leverage_score >= 0.65:
        summary = "高粮食筹码：目标城邦粮食缺口明显且库存偏紧，可要求排他供应与溢价最低采购条款。"
    elif leverage_score >= 0.35:
        summary = "中等粮食筹码：目标城邦存在结构性缺口，适合签订中期最低采购量保供合同。"
    else:
        summary = "低粮食筹码：目标城邦粮食自给或库存充裕，宜以价格竞争力争取现货/非排他订单。"

    return FoodExportLeverageReport(
        supplier_id=sid,
        target_polis_id=tid,
        target_self_sufficiency=tgt_m.grain_self_sufficiency_rate,
        target_grain_security_weeks=tgt_m.grain_security_weeks,
        target_weekly_deficit=round(target_deficit, 4),
        supplier_weekly_surplus=round(supplier_surplus, 4),
        supplier_available_grain=round(supplier_avail_grain, 2),
        deficit_coverage_ratio=round(coverage_ratio, 4),
        has_exclusive_contract=has_exclusive,
        leverage_score=leverage_score,
        recommended_min_weekly_qty=recommended_qty,
        recommended_exclusive=recommended_exclusive,
        price_premium_multiplier=premium_mult,
        strategic_summary=summary,
    )


def apply_capital_maintenance_and_depreciation(
    state: WorldState,
    bus: SettlementBus,
    polis_id: str | PolisId,
    *,
    investment_gold: int | float = 0,
    repair_ratio: float = 0.0,
    tx_id: str | None = None,
) -> CapitalMaintenanceReport:
    """结算一周的资本折旧（δK）与维护/重建投资（I）：
    - 投资款通过 SettlementBus 的 SystemCashEffect 扣减，确保全图货币守恒。
    - repair_ratio 比例的资金优先用于修复 facility_integrity（上限 1.0），剩余资金补入 capital_stock。
    - 同步更新 facts.last_week_investment，支撑四部门宏观核算（net_capital_change = I - δK）。
    """
    pid = _require_polis(state, polis_id)
    if not (0.0 <= repair_ratio <= 1.0):
        raise ValueError(f"repair_ratio 必须在 [0, 1] 内: {repair_ratio}")

    invest_gold = to_gold(investment_gold)
    if int(invest_gold) < 0:
        raise ValueError(f"投资额不能为负: {investment_gold}")

    prof = state.profiles[pid]
    p = prof.params

    if int(invest_gold) > 0:
        if int(state.available_cash_of(pid)) < int(invest_gold):
            raise ValueError(
                f"{pid} 可用现金不足以完成维护投资：需要 {int(invest_gold)}，可用 {int(state.available_cash_of(pid))}"
            )
        bus.apply_effects(
            [
                SystemCashEffect(
                    tx_id=tx_id,
                    polis_id=pid,
                    delta=-int(invest_gold),
                    reason="周资本维护与设施重建投资",
                )
            ]
        )

    delta_k = p.capital_stock * max(0.0, p.depreciation_rate)

    # 分配修复投资与资本存量投资
    repair_budget = float(int(invest_gold)) * repair_ratio
    missing_integrity = max(0.0, 1.0 - p.facility_integrity)
    max_repair_needed = missing_integrity * max(1.0, p.capital_stock)
    actual_repair_spend = min(repair_budget, max_repair_needed)
    integrity_gain = actual_repair_spend / max(1.0, p.capital_stock) if actual_repair_spend > 0 else 0.0

    capital_spend = float(int(invest_gold)) - actual_repair_spend
    new_k = max(0.0, p.capital_stock - delta_k + capital_spend)
    new_integrity = _clamp01(p.facility_integrity + integrity_gain)

    p.capital_stock = round(new_k, 4)
    p.facility_integrity = round(new_integrity, 6)
    prof.facts.last_week_investment = float(int(invest_gold))

    bus.publish(
        WorldEvent(
            event_type="agriculture.capital_updated",
            time=SimTime(state.clock.now),
            payload={
                "polis_id": str(pid),
                "depreciation_delta_k": round(delta_k, 4),
                "investment_gold": int(invest_gold),
                "new_capital_stock": p.capital_stock,
                "new_facility_integrity": p.facility_integrity,
            },
        )
    )

    return CapitalMaintenanceReport(
        polis_id=pid,
        depreciation_delta_k=round(delta_k, 4),
        investment_gold=invest_gold,
        repair_spend=round(actual_repair_spend, 4),
        capital_spend=round(capital_spend, 4),
        net_capital_change=round(capital_spend - delta_k, 4),
        new_capital_stock=p.capital_stock,
        new_facility_integrity=p.facility_integrity,
    )


def run_weekly_agriculture_cycle(
    state: WorldState,
    bus: SettlementBus,
    polis_id: str | PolisId,
    *,
    config: WorldConfig | None = None,
    week_index: int | None = None,
    investment_gold: int | float = 0,
    repair_ratio: float = 0.0,
) -> FullWeeklyAgricultureReport:
    """一键运行农业城邦完整周结算：产粮耗粮损耗 -> 人口与自然人才增长 -> 资本折旧与维护投资。"""
    harvest = run_weekly_harvest_and_storage(
        state,
        bus,
        polis_id,
        config=config,
        week_index=week_index,
    )
    population = advance_natural_population_and_talent(
        state,
        polis_id,
        config=config,
        bus=bus,
    )
    cap_tx = f"agri:w{week_index}:{polis_id}:capital" if week_index is not None else None
    capital = apply_capital_maintenance_and_depreciation(
        state,
        bus,
        polis_id,
        investment_gold=investment_gold,
        repair_ratio=repair_ratio,
        tx_id=cap_tx,
    )
    return FullWeeklyAgricultureReport(harvest=harvest, population=population, capital=capital)


# --- 6. 分级高产作物技术与分级农储技术（受 max_agri_tier 上限约束，全城邦通用） ---

_CROP_TIER_PREFIX = "agri:crop_tier:"
_STORAGE_TIER_PREFIX = "agri:storage_tier:"


def crop_yield_multiplier(tier: int) -> float:
    """高产作物技术等级对应的单产乘数（Tier 1 = 1.00x，逐级平滑提升至 Tier 10 = 2.08x）。"""
    if tier < 1:
        raise ValueError(f"作物技术等级必须 >= 1: {tier}")
    return round(1.0 + 0.12 * (tier - 1), 6)


def agri_storage_capacity_multiplier(tier: int) -> float:
    """农储技术等级对应的有效仓储容量乘数（Tier 1 = 1.00x，逐级提升至 Tier 10 = 3.25x）。"""
    if tier < 1:
        raise ValueError(f"农储技术等级必须 >= 1: {tier}")
    return round(1.0 + 0.25 * (tier - 1), 6)


def agri_storage_spoilage_multiplier(tier: int) -> float:
    """农储技术等级对应的仓储损耗缩减乘数（Tier 1 = 1.00x，逐级大幅压低损耗率）。"""
    if tier < 1:
        raise ValueError(f"农储技术等级必须 >= 1: {tier}")
    return round(max(0.15, 0.85 ** (tier - 1)), 6)


def get_crop_tier(state: WorldState, polis_id: str | PolisId) -> int:
    """读取城邦当前已解锁的最高作物单产技术等级（默认 1）。"""
    pid = _require_polis(state, polis_id)
    highest = 1
    for tag in state.profiles[pid].params.owned_techs:
        if tag.startswith(_CROP_TIER_PREFIX):
            try:
                highest = max(highest, int(tag[len(_CROP_TIER_PREFIX):]))
            except ValueError:
                continue
    return highest


def get_agri_storage_tier(state: WorldState, polis_id: str | PolisId) -> int:
    """读取城邦当前已解锁的最高农储保鲜技术等级（默认 1）。"""
    pid = _require_polis(state, polis_id)
    highest = 1
    for tag in state.profiles[pid].params.owned_techs:
        if tag.startswith(_STORAGE_TIER_PREFIX):
            try:
                highest = max(highest, int(tag[len(_STORAGE_TIER_PREFIX):]))
            except ValueError:
                continue
    return highest


def estimate_crop_tier_cost(current_tier: int, target_tier: int, base_cost: float = 50.0) -> Gold:
    """估算从 current_tier 升级到 target_tier 的作物技术研发投入（金币）。"""
    if target_tier <= current_tier:
        return Gold(0)
    total = sum(base_cost * (1.2 ** (t - 2)) for t in range(current_tier + 1, target_tier + 1))
    return to_gold(total)


def estimate_agri_storage_tier_cost(current_tier: int, target_tier: int, base_cost: float = 45.0) -> Gold:
    """估算从 current_tier 升级到 target_tier 的农储技术研发投入（金币）。"""
    if target_tier <= current_tier:
        return Gold(0)
    total = sum(base_cost * (1.2 ** (t - 2)) for t in range(current_tier + 1, target_tier + 1))
    return to_gold(total)


def unlock_crop_tier(
    state: WorldState,
    bus: SettlementBus,
    polis_id: str | PolisId,
    target_tier: int,
    *,
    cost_gold: int | float | None = None,
    tx_id: str | None = None,
) -> CropTierUnlockReport:
    """解锁分级高产作物技术：
    - 任何城邦皆可使用，但严格受限于自身 params.max_agri_tier（农业城邦可达 10 级，其余城邦 3~4 级）。
    - 研发成本通过 SettlementBus 的 SystemCashEffect 扣减。
    - 平滑提升 params.farm_tfp，直接联动周农业产出与派生指标。
    """
    pid = _require_polis(state, polis_id)
    prof = state.profiles[pid]
    p = prof.params

    if target_tier < 1:
        raise ValueError(f"目标作物技术等级必须 >= 1: {target_tier}")
    if target_tier > p.max_agri_tier:
        raise ValueError(
            f"{pid} 无法解锁作物技术 Tier {target_tier}：超过农业技术等级上限 max_agri_tier={p.max_agri_tier}"
        )

    current_tier = get_crop_tier(state, pid)
    if target_tier <= current_tier:
        raise ValueError(f"{pid} 当前作物技术已达 Tier {current_tier}，无法重复解锁 Tier {target_tier}")

    cost = estimate_crop_tier_cost(current_tier, target_tier) if cost_gold is None else to_gold(cost_gold)
    if int(cost) < 0:
        raise ValueError(f"作物技术升级费用不能为负: {cost_gold}")
    if int(cost) > 0 and int(state.available_cash_of(pid)) < int(cost):
        raise ValueError(f"{pid} 可用现金不足以解锁作物技术 Tier {target_tier}：需要 {int(cost)}，可用 {int(state.available_cash_of(pid))}")

    if int(cost) > 0:
        bus.apply_effects(
            [
                SystemCashEffect(
                    tx_id=tx_id or f"agri:crop_tier:{pid}:t{target_tier}",
                    polis_id=pid,
                    delta=-int(cost),
                    reason=f"解锁高产作物技术 Tier {target_tier}",
                )
            ]
        )

    old_mult = crop_yield_multiplier(current_tier)
    new_mult = crop_yield_multiplier(target_tier)
    p.farm_tfp = round(p.farm_tfp * (new_mult / old_mult), 6)
    for t in range(current_tier + 1, target_tier + 1):
        p.owned_techs.add(f"{_CROP_TIER_PREFIX}{t}")

    bus.publish(
        WorldEvent(
            event_type="agriculture.crop_tier_unlocked",
            time=SimTime(state.clock.now),
            payload={
                "polis_id": str(pid),
                "previous_tier": current_tier,
                "new_tier": target_tier,
                "cost_gold": int(cost),
                "yield_multiplier": new_mult,
                "new_farm_tfp": p.farm_tfp,
            },
        )
    )

    return CropTierUnlockReport(
        polis_id=pid,
        previous_tier=current_tier,
        new_tier=target_tier,
        max_agri_tier=p.max_agri_tier,
        cost_gold=cost,
        yield_multiplier=new_mult,
        new_farm_tfp=p.farm_tfp,
    )


def unlock_agri_storage_tier(
    state: WorldState,
    bus: SettlementBus,
    polis_id: str | PolisId,
    target_tier: int,
    *,
    cost_gold: int | float | None = None,
    tx_id: str | None = None,
) -> AgriStorageTierUnlockReport:
    """解锁分级农储保鲜技术：
    - 任何城邦皆可使用，但严格受限于自身 params.max_agri_tier。
    - 研发成本通过 SettlementBus 的 SystemCashEffect 扣减。
    - 同步扩大 warehouse_capacity 并大幅压低 spoilage_rate 与 excess_spoilage_rate。
    """
    pid = _require_polis(state, polis_id)
    prof = state.profiles[pid]
    p = prof.params

    if target_tier < 1:
        raise ValueError(f"目标农储技术等级必须 >= 1: {target_tier}")
    if target_tier > p.max_agri_tier:
        raise ValueError(
            f"{pid} 无法解锁农储技术 Tier {target_tier}：超过农业技术等级上限 max_agri_tier={p.max_agri_tier}"
        )

    current_tier = get_agri_storage_tier(state, pid)
    if target_tier <= current_tier:
        raise ValueError(f"{pid} 当前农储技术已达 Tier {current_tier}，无法重复解锁 Tier {target_tier}")

    cost = estimate_agri_storage_tier_cost(current_tier, target_tier) if cost_gold is None else to_gold(cost_gold)
    if int(cost) < 0:
        raise ValueError(f"农储技术升级费用不能为负: {cost_gold}")
    if int(cost) > 0 and int(state.available_cash_of(pid)) < int(cost):
        raise ValueError(f"{pid} 可用现金不足以解锁农储技术 Tier {target_tier}：需要 {int(cost)}，可用 {int(state.available_cash_of(pid))}")

    if int(cost) > 0:
        bus.apply_effects(
            [
                SystemCashEffect(
                    tx_id=tx_id or f"agri:storage_tier:{pid}:t{target_tier}",
                    polis_id=pid,
                    delta=-int(cost),
                    reason=f"解锁农储保鲜技术 Tier {target_tier}",
                )
            ]
        )

    old_cap_mult = agri_storage_capacity_multiplier(current_tier)
    new_cap_mult = agri_storage_capacity_multiplier(target_tier)
    old_spoil_mult = agri_storage_spoilage_multiplier(current_tier)
    new_spoil_mult = agri_storage_spoilage_multiplier(target_tier)

    p.warehouse_capacity = round(p.warehouse_capacity * (new_cap_mult / old_cap_mult), 2)
    p.spoilage_rate = round(p.spoilage_rate * (new_spoil_mult / old_spoil_mult), 6)
    p.excess_spoilage_rate = round(p.excess_spoilage_rate * (new_spoil_mult / old_spoil_mult), 6)
    for t in range(current_tier + 1, target_tier + 1):
        p.owned_techs.add(f"{_STORAGE_TIER_PREFIX}{t}")

    bus.publish(
        WorldEvent(
            event_type="agriculture.storage_tier_unlocked",
            time=SimTime(state.clock.now),
            payload={
                "polis_id": str(pid),
                "previous_tier": current_tier,
                "new_tier": target_tier,
                "cost_gold": int(cost),
                "new_warehouse_capacity": p.warehouse_capacity,
                "new_spoilage_rate": p.spoilage_rate,
                "new_excess_spoilage_rate": p.excess_spoilage_rate,
            },
        )
    )

    return AgriStorageTierUnlockReport(
        polis_id=pid,
        previous_tier=current_tier,
        new_tier=target_tier,
        max_agri_tier=p.max_agri_tier,
        cost_gold=cost,
        capacity_multiplier=new_cap_mult,
        spoilage_multiplier=new_spoil_mult,
        new_warehouse_capacity=p.warehouse_capacity,
        new_spoilage_rate=p.spoilage_rate,
        new_excess_spoilage_rate=p.excess_spoilage_rate,
    )
