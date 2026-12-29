"""派生参数、各类“率”与四部门宏观经济核算（全部由基础事实 + WorldConfig 推导）。"""

from __future__ import annotations

from dataclasses import dataclass

from ..clock import SECONDS_PER_WEEK
from ..models.production import cobb_douglas
from .config import WorldConfig
from .schema import AssetId, PolisId
from .world_state import WorldState


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


@dataclass(frozen=True)
class FourSectorMacro:
    gross_output_y: float
    tax_revenue_t: float
    disposable_income_yd: float
    consumption_c: float
    investment_i: float
    gov_spending_g: float
    net_exports_nx: float
    aggregate_demand_ad: float
    depreciation_delta_k: float
    net_capital_change: float


@dataclass(frozen=True)
class PolisDerivedMetrics:
    polis_id: PolisId
    # 土地与农业派生指标
    land_utilization_rate: float
    housing_capacity: float
    housing_occupancy_rate: float
    effective_farm_labor: float
    estimated_weekly_grain_output: float
    weekly_grain_consumption: float
    grain_self_sufficiency_rate: float
    grain_security_weeks: float

    # 人口与人才派生指标
    talent_ratio: float
    effective_talent: int
    available_talent_slots: int

    # 由客观事实推导的“度”（含军费开支占比）
    military_spending_ratio: float    # 军费开支 / 基准国内总产出
    war_exhaustion: float             # 0~1：交战周数 + 伤亡占比 + 兵员占比 + 军费开支占比
    stability: float                  # 0~1：缺粮率 + 厌战度 + 住房拥挤 + 税负
    migration_attractiveness: float   # 0~1：稳定度 + 粮食充足 + 住房余量 + 税负

    # 财政与金融派生指标
    cash: float
    available_cash: float
    overseas_cash_total: float
    net_worth: float
    debt_to_asset_ratio: float
    estimated_weekly_army_upkeep: float

    # 军事派生指标
    instant_combat_power: float
    available_free_troops: int
    war_sustainability_weeks: float

    # 四部门宏观与折旧快照
    macro: FourSectorMacro


def compute_polis_metrics(
    state: WorldState,
    polis_id: str | PolisId,
    config: WorldConfig | None = None,
) -> PolisDerivedMetrics:
    cfg = config or WorldConfig()
    w = cfg.weights
    prod = cfg.production

    pid = PolisId(str(polis_id))
    prof = state.profiles[pid]
    book = state.accounting.books[str(pid)]
    land = prof.land
    p = prof.params
    pop = prof.population
    f = prof.facts

    # 1) 土地与住房
    land_util = land.used_land / land.total_land if land.total_land > 0 else 0.0
    housing_cap = land.housing_land * land.housing_density_per_land
    housing_occ = pop.population / housing_cap if housing_cap > 0 else float("inf")

    # 2) 基准产出与军费开支占比（先算不含稳定度反馈的基准产出，用于衡量军费财政负担）
    eff_labor = max(0.0, float(pop.ordinary_population - p.troops))
    army_upkeep = p.total_weekly_upkeep(weeks=1.0)
    baseline_output = cobb_douglas(
        p.facility_integrity,
        max(1.0, land.used_land),
        max(1.0, eff_labor),
        max(1.0, p.capital_stock),
        alpha=prod.cobb_douglas_alpha,
        beta=prod.cobb_douglas_beta,
        gamma=prod.cobb_douglas_gamma,
    )
    military_spending_ratio = army_upkeep / max(1.0, baseline_output)

    # 3) 厌战度（交战周数 + 伤亡率 + 兵员占比 + 军费开支占比）
    casualty_ratio = f.recent_war_casualties / max(1, pop.population)
    troop_ratio = p.troops / max(1, pop.population)
    war_exhaustion = _clamp01(
        min(w.we_war_weeks_cap, f.cumulative_war_weeks * w.we_war_weeks_per_week)
        + min(w.we_casualty_cap, casualty_ratio * w.we_casualty_mult)
        + min(w.we_troop_ratio_cap, max(0.0, troop_ratio - w.we_troop_ratio_threshold) * w.we_troop_ratio_mult)
        + min(
            w.we_military_spending_cap,
            max(0.0, military_spending_ratio - w.we_military_spending_threshold) * w.we_military_spending_mult,
        )
    )

    # 4) 国内稳定度（缺粮率 + 厌战度 + 住房拥挤 + 税负）
    crowding_penalty = max(0.0, housing_occ - 1.0) * w.stab_crowding_mult if housing_occ != float("inf") else w.stab_crowding_cap
    tax_penalty = max(0.0, p.tax_rate - w.stab_tax_threshold) * w.stab_tax_mult
    stability = _clamp01(
        1.0
        - w.stab_grain_shortage_weight * _clamp01(f.recent_grain_shortage_ratio)
        - w.stab_war_exhaustion_weight * war_exhaustion
        - min(w.stab_crowding_cap, crowding_penalty)
        - min(w.stab_tax_cap, tax_penalty)
    )

    # 5) 农业生产率与粮食自给率（支持按农田占比分摊劳动与资本 + 全局量纲缩放）
    if prod.allocate_farm_factors_by_land_share and land.used_land > 0:
        farm_share = land.farmland / land.used_land
        farm_labor = eff_labor * farm_share
        farm_capital = p.capital_stock * farm_share
    else:
        farm_labor = eff_labor
        farm_capital = p.capital_stock
    effective_tfp = prod.grain_output_scale * p.farm_tfp * land.soil_fertility * p.facility_integrity * (0.5 + 0.5 * stability)
    est_grain_out = cobb_douglas(
        effective_tfp,
        land.farmland,
        farm_labor,
        farm_capital,
        alpha=prod.cobb_douglas_alpha,
        beta=prod.cobb_douglas_beta,
        gamma=prod.cobb_douglas_gamma,
    )
    weekly_cons = (pop.population / 100.0) * p.grain_consumption_per_100_pop
    self_suff = est_grain_out / weekly_cons if weekly_cons > 0 else float("inf")

    grain_stock = state.asset_of(pid, AssetId("grain"))
    net_drain = weekly_cons - est_grain_out
    grain_weeks = float("inf") if net_drain <= 0 else grain_stock / net_drain

    # 6) 迁移吸引力
    food_score = 1.0 if self_suff >= 1.0 else _clamp01(self_suff)
    housing_score = _clamp01(1.2 - housing_occ) if housing_occ != float("inf") else 0.0
    tax_score = _clamp01(1.0 - p.tax_rate * 1.5)
    migration_attr = _clamp01(
        w.mig_stability_weight * stability
        + w.mig_food_weight * food_score
        + w.mig_housing_weight * housing_score
        + w.mig_tax_weight * tax_score
    )

    # 7) 人口与人才
    talent_ratio = pop.talent / pop.population if pop.population > 0 else 0.0
    eff_talent = pop.effective_talent
    free_slots = prof.talent_slots.available_slots(eff_talent)

    # 8) 财政、锁定现金、海外存款与四部门宏观核算
    cash = book.cash()
    avail_cash = float(state.available_cash_of(pid))
    overseas_total = float(sum(int(v) for v in prof.overseas_deposits.values()))
    total_assets = max(0.0, cash + overseas_total + book.loans_receivable() - book.impairment_allowance())
    liabilities = book.loans_payable()
    debt_ratio = liabilities / total_assets if total_assets > 0 else (float("inf") if liabilities > 0 else 0.0)

    gross_y = baseline_output * (0.5 + 0.5 * stability)
    tax_t = gross_y * p.tax_rate
    yd = max(0.0, gross_y - tax_t)
    cons_c = yd * p.mpc
    inv_i = f.last_week_investment
    gov_g = f.last_week_gov_spending + army_upkeep
    nx = f.last_week_exports - f.last_week_imports
    dep_dk = p.capital_stock * p.depreciation_rate
    macro = FourSectorMacro(
        gross_output_y=round(gross_y, 2),
        tax_revenue_t=round(tax_t, 2),
        disposable_income_yd=round(yd, 2),
        consumption_c=round(cons_c, 2),
        investment_i=round(inv_i, 2),
        gov_spending_g=round(gov_g, 2),
        net_exports_nx=round(nx, 2),
        aggregate_demand_ad=round(cons_c + inv_i + gov_g + nx, 2),
        depreciation_delta_k=round(dep_dk, 2),
        net_capital_change=round(inv_i - dep_dk, 2),
    )

    # 9) 军事与持续力（自动兼容单标量与多兵种分档编成）
    combat_power = p.total_combat_power()
    free_troops = max(0, p.troops - p.committed_troops)
    fiscal_war_weeks = float("inf") if army_upkeep <= 0 else cash / army_upkeep
    war_sustain = min(grain_weeks, fiscal_war_weeks)

    return PolisDerivedMetrics(
        polis_id=pid,
        land_utilization_rate=round(land_util, 4),
        housing_capacity=round(housing_cap, 2),
        housing_occupancy_rate=round(housing_occ, 4),
        effective_farm_labor=round(eff_labor, 2),
        estimated_weekly_grain_output=round(est_grain_out, 4),
        weekly_grain_consumption=round(weekly_cons, 4),
        grain_self_sufficiency_rate=round(self_suff, 4) if self_suff != float("inf") else self_suff,
        grain_security_weeks=round(grain_weeks, 2) if grain_weeks != float("inf") else grain_weeks,
        talent_ratio=round(talent_ratio, 4),
        effective_talent=eff_talent,
        available_talent_slots=free_slots,
        military_spending_ratio=round(military_spending_ratio, 4),
        war_exhaustion=round(war_exhaustion, 4),
        stability=round(stability, 4),
        migration_attractiveness=round(migration_attr, 4),
        cash=cash,
        available_cash=avail_cash,
        overseas_cash_total=overseas_total,
        net_worth=book.net_worth(),
        debt_to_asset_ratio=round(debt_ratio, 4) if debt_ratio != float("inf") else debt_ratio,
        estimated_weekly_army_upkeep=round(army_upkeep, 2),
        instant_combat_power=round(combat_power, 2),
        available_free_troops=free_troops,
        war_sustainability_weeks=round(war_sustain, 2) if war_sustain != float("inf") else war_sustain,
        macro=macro,
    )


def compute_route_metrics(
    state: WorldState,
    origin: str | PolisId,
    destination: str | PolisId,
    escorted: bool = False,
    config: WorldConfig | None = None,
) -> dict[str, float | bool | str]:
    cfg = config or WorldConfig()
    edge = state.world_map.get_route(origin, destination)
    rel = state.get_relation(origin, destination)
    usable = (not edge.embargoed) and rel.transit_permitted and edge.capacity_per_week > 0
    eff_risk = edge.base_raid_risk * (1.0 - cfg.trade_and_war.escort_risk_reduction) if escorted else edge.base_raid_risk
    return {
        "route": f"{edge.origin}->{edge.destination}",
        "usable": usable,
        "transit_weeks": round(edge.distance_seconds / SECONDS_PER_WEEK, 4),
        "total_unit_cost": round(edge.base_freight_per_unit + edge.toll_per_unit, 4),
        "effective_raid_risk": round(max(0.0, min(1.0, eff_risk)), 4),
        "capacity_per_week": edge.capacity_per_week,
    }
