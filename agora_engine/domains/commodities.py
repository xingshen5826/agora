"""v1.1 多品类分级大宗商品、边境跨界矿脉、居民幸福指数与黄金抵押引擎。

设计原则：
- 低阶商品（T1）保障各城邦独立存活，高阶商品（T4+）与矿产（bullion/fuel）强制经贸易城邦交易所撮合；
- 边境跨界矿脉由相邻两国共享同一储量池，需要人力、基建建材与采矿科技（高阶需向科技邦求助），天然催生资源争夺；
- 居民幸福指数（happiness）严格由口粮、文化消费、住房宽裕度、税负与厌战度计算，高幸福度正向转化为生产力加成；
- 所有实物产出、消耗与抵押流转全部经 SettlementBus 记入统一总账，保持 100% 实物与资金守恒。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.bus import AssetTransferEffect, Effect, ProduceOrConsumeEffect, SettlementBus
from ..core.config import WorldConfig
from ..core.metrics import compute_polis_metrics
from ..core.schema import AssetId, PolisId
from ..core.world_state import WorldState

EXCHANGE_TRADED_ASSETS: tuple[str, ...] = (
    "grain",
    "grain_t4",
    "infra_t4",
    "arms_t4",
    "culture_t4",
    "bullion",
    "fuel",
)

DEFAULT_REFERENCE_PRICES: dict[str, float] = {
    "grain": 14.5,
    "grain_t4": 26.0,
    "infra_t4": 32.0,
    "arms_t4": 48.0,
    "culture_t4": 34.0,
    "bullion": 85.0,
    "fuel": 24.0,
}

BULLION_COLLATERAL_VALUE_PER_UNIT = 80.0


@dataclass
class SharedBorderVein:
    """横跨两国边境的共享矿脉（储量池共享，谁采得多，邻居可采的就少）。"""

    vein_id: str
    name: str
    asset_id: str  # "bullion" | "fuel"
    owners: tuple[str, str]
    remaining_reserves: float
    initial_reserves: float
    base_weekly_rate: float
    last_week_extracted: dict[str, int] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "vein_id": self.vein_id,
            "name": self.name,
            "asset": self.asset_id,
            "shared_between": list(self.owners),
            "remaining_reserves": int(round(self.remaining_reserves)),
            "depletion_pct": round((1.0 - self.remaining_reserves / max(1.0, self.initial_reserves)) * 100.0, 1),
            "last_week_extracted": dict(self.last_week_extracted),
        }


def default_border_veins(polis_ids: list[str]) -> list[SharedBorderVein]:
    """根据当前城邦列表初始化 5 条边境跨界矿脉（2 条金矿脉 + 3 条油煤燃料带）。"""
    pset = set(polis_ids)
    candidates = [
        SharedBorderVein("vein_east_gold", "东境金矿脉", "bullion", ("agr_north", "mil_iron"), 340.0, 340.0, 2.2),
        SharedBorderVein("vein_west_gold", "西境赤金脉", "bullion", ("mil_vanguard", "agr_south"), 340.0, 340.0, 2.2),
        SharedBorderVein("vein_central_fuel", "河口煤油田", "fuel", ("tech_guild", "mil_guard"), 520.0, 520.0, 4.5),
        SharedBorderVein("vein_west_fuel", "西岭大油田", "fuel", ("tech_forge", "trade_west"), 500.0, 500.0, 4.2),
        SharedBorderVein("vein_east_fuel", "东港油气带", "fuel", ("trade_east", "tech_academy"), 480.0, 480.0, 4.0),
    ]
    return [v for v in candidates if v.owners[0] in pset and v.owners[1] in pset]


def is_exchange_mandatory(ws: WorldState, asset_id: str) -> bool:
    try:
        spec = ws.registry.get(AssetId(asset_id))
        return bool(spec.exchange_mandatory or spec.tier >= 4)
    except KeyError:
        return False


def mining_tech_multiplier(ws: WorldState, polis_id: str) -> float:
    owned = ws.profiles[PolisId(polis_id)].params.owned_techs
    mult = 1.0
    if "deep_mining_v2" in owned:
        mult *= 1.45
    if "precision_extraction_v6" in owned:
        mult *= 1.50
    if "industrial_automation_v4" in owned:
        mult *= 1.15
    return round(mult, 3)


@dataclass(frozen=True)
class HappinessSnapshot:
    happiness: float          # 0.0 ~ 1.0
    productivity_mult: float  # 0.90 ~ 1.18（高幸福度转化为生产力加成）
    culture_consumed: int
    fine_grain_consumed: int


def compute_happiness_and_productivity(
    ws: WorldState,
    polis_id: str,
    *,
    config: WorldConfig,
    culture_consumed_this_week: int = 0,
    fine_grain_consumed_this_week: int = 0,
) -> HappinessSnapshot:
    """由真实基本面计算居民幸福指数，并将高幸福度正向转化为生产力加成。"""
    pid = PolisId(polis_id)
    prof = ws.profiles[pid]
    m = compute_polis_metrics(ws, pid, config=config)

    grain_cover = (ws.asset_of(pid, "grain") + ws.asset_of(pid, "grain_t4") * 1.5) / max(1.0, m.weekly_grain_consumption)
    food_score = min(1.0, grain_cover / 3.0)
    housing_cap = max(1.0, prof.land.housing_land * config.production.housing_density_per_land)
    housing_score = min(1.0, housing_cap / max(1.0, float(prof.population.population)))
    culture_bonus = min(0.28, culture_consumed_this_week * 0.08 + fine_grain_consumed_this_week * 0.04)
    tax_penalty = max(0.0, (prof.params.tax_rate - 0.14) * 1.2)
    war_penalty = m.war_exhaustion * 0.45

    raw = 0.38 * food_score + 0.27 * housing_score + 0.15 * m.stability + culture_bonus - tax_penalty - war_penalty
    happiness = round(max(0.10, min(1.0, raw)), 4)

    # 幸福度 > 0.60 时正向反哺生产力（最高 +18%）；< 0.40 时轻微拖累（最低 -10%）
    if happiness >= 0.60:
        prod_mult = 1.0 + (happiness - 0.60) * 0.45
    elif happiness < 0.40:
        prod_mult = 1.0 - (0.40 - happiness) * 0.33
    else:
        prod_mult = 1.0
    return HappinessSnapshot(
        happiness=happiness,
        productivity_mult=round(prod_mult, 4),
        culture_consumed=culture_consumed_this_week,
        fine_grain_consumed=fine_grain_consumed_this_week,
    )


def run_weekly_commodities_and_mining(
    ws: WorldState,
    bus: SettlementBus,
    veins: list[SharedBorderVein],
    *,
    config: WorldConfig,
    week: int,
    weather_code: str,
    tx_prefix: str,
) -> dict[str, HappinessSnapshot]:
    """执行每周跨界矿脉开采、分级大宗商品制造、高阶消费与幸福指数结算（100% 走统一总账）。"""
    effects: list[Effect] = []
    seq = 0

    def _tx(tag: str) -> str:
        nonlocal seq
        seq += 1
        return f"{tx_prefix}:{tag}:{seq}"

    # 1) 各城邦每周基础建材、高阶商品（精粮/精密建材/精锐军备/高阶文化品）制造
    for pid_obj, prof in sorted(ws.profiles.items(), key=lambda x: str(x[0])):
        pid = str(pid_obj)
        if prof.sovereignty.value != "independent":
            continue
        has_fuel = int(ws.available_asset_of(pid_obj, "fuel")) >= 2
        fuel_boost = 1.35 if has_fuel else 1.0
        fuel_used = 0

        # 1A) 基础建材（每城邦均可自产少量保底，科技邦产量更高）
        base_infra = 3 if prof.role == "tech" else 1
        effects.append(
            ProduceOrConsumeEffect(
                tx_id=_tx(f"pinfra_{pid}"),
                polis_id=pid_obj,
                asset_id=AssetId("infra"),
                delta=float(base_infra),
                reason=f"W{week} 基础建材产出",
            )
        )

        # 1B) 科技/工坊邦：主产 T4+ 精密基建材料 (infra_t4)
        if prof.role == "tech":
            qty_it4 = int(round(4.0 * (prof.params.research_efficiency / 1.5) * fuel_boost))
            if qty_it4 > 0:
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"pinfra4_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("infra_t4"),
                        delta=float(qty_it4),
                        reason=f"W{week} 精密基建材料(T4+)制造",
                    )
                )
                if has_fuel:
                    fuel_used += 2

        # 1C) 军事邦：主产 T4+ 精锐制式军备 (arms_t4)
        if prof.role == "military":
            qty_at4 = int(round(3.0 * (prof.params.military_training_efficiency / 1.4) * fuel_boost))
            if qty_at4 > 0:
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"parms4_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("arms_t4"),
                        delta=float(qty_at4),
                        reason=f"W{week} 精锐制式军备(T4+)制造",
                    )
                )
                if has_fuel:
                    fuel_used += 2

        # 1D) 农业邦：产 T4+ 高阶精粮 (grain_t4)，受天气影响
        if prof.role == "agriculture":
            w_mult = 1.15 if weather_code == "bountiful" else (0.75 if weather_code in ("drought", "blizzard") else 1.0)
            qty_gt4 = int(round(5.0 * (prof.params.farm_tfp / 1.25) * w_mult * (1.20 if has_fuel else 1.0)))
            if qty_gt4 > 0:
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"pgrain4_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("grain_t4"),
                        delta=float(qty_gt4),
                        reason=f"W{week} 高阶精粮(T4+)产出",
                    )
                )
                if has_fuel:
                    fuel_used += 1

        # 1E) 贸易/金融/科技邦商业区自然产出高阶文化娱乐品 (culture_t4)，不单设文化城邦
        if prof.role in ("trade", "finance", "tech"):
            base_c = 4.0 if prof.role == "trade" else (3.0 if prof.role == "finance" else 2.0)
            qty_ct4 = int(round(base_c * max(0.8, prof.params.market_info_level + 0.3)))
            if qty_ct4 > 0:
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"pcult4_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("culture_t4"),
                        delta=float(qty_ct4),
                        reason=f"W{week} 高阶文化娱乐品(T4+)产出",
                    )
                )

        if fuel_used > 0:
            actual_fuel = min(fuel_used, int(ws.available_asset_of(pid_obj, "fuel")))
            if actual_fuel > 0:
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"cfuel_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("fuel"),
                        delta=-float(actual_fuel),
                        reason=f"W{week} 工业/农机燃料消耗",
                    )
                )

    if effects:
        bus.apply_effects(effects)
        effects.clear()

    # 2) 边境跨界矿脉开采（消耗人力与基建建材，高阶采矿科技可加速抽干共享矿脉）
    for vein in veins:
        vein.last_week_extracted = {}
        if vein.remaining_reserves <= 0.5:
            continue
        for pid in vein.owners:
            pid_obj = PolisId(pid)
            prof = ws.profiles[pid_obj]
            if prof.sovereignty.value != "independent" or vein.remaining_reserves <= 0.5:
                continue
            # 采矿需消耗基础建材或高阶建材（每采一次耗 1 单位建材）
            infra_asset = "infra_t4" if int(ws.available_asset_of(pid_obj, "infra_t4")) >= 1 else ("infra" if int(ws.available_asset_of(pid_obj, "infra")) >= 1 else None)
            if infra_asset is None:
                vein.last_week_extracted[pid] = 0
                continue
            infra_mult = 1.35 if infra_asset == "infra_t4" else 1.0
            pop_factor = max(0.7, min(1.4, prof.population.population / 1100.0))
            tech_mult = mining_tech_multiplier(ws, pid)
            want = int(round(vein.base_weekly_rate * pop_factor * tech_mult * infra_mult))
            extracted = min(max(1, want), int(vein.remaining_reserves))
            if extracted <= 0:
                vein.last_week_extracted[pid] = 0
                continue
            vein.remaining_reserves = max(0.0, vein.remaining_reserves - extracted)
            vein.last_week_extracted[pid] = extracted
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=_tx(f"minfra_{vein.vein_id}_{pid}"),
                    polis_id=pid_obj,
                    asset_id=AssetId(infra_asset),
                    delta=-1.0,
                    reason=f"W{week} 开采{vein.name}耗材",
                )
            )
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=_tx(f"mine_{vein.vein_id}_{pid}"),
                    polis_id=pid_obj,
                    asset_id=AssetId(vein.asset_id),
                    delta=float(extracted),
                    reason=f"W{week} 开采{vein.name}获得{vein.asset_id}",
                )
            )

    if effects:
        bus.apply_effects(effects)
        effects.clear()

    # 3) 高阶消费转化（精密建材扩住房、精锐军备提战力、文化品/精粮提幸福度）
    happiness_map: dict[str, HappinessSnapshot] = {}
    for pid_obj, prof in sorted(ws.profiles.items(), key=lambda x: str(x[0])):
        pid = str(pid_obj)
        cult_used = 0
        fgrain_used = 0
        if prof.sovereignty.value == "independent":
            # 消费文化品提升幸福度（每周最多 2 份）
            avail_c = int(ws.available_asset_of(pid_obj, "culture_t4"))
            if avail_c >= 1:
                cult_used = min(2, avail_c)
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"use_cult_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("culture_t4"),
                        delta=-float(cult_used),
                        reason=f"W{week} 居民文化娱乐消费提升幸福度",
                    )
                )
            # 消费高阶精粮提升幸福度（每周最多 2 份）
            avail_fg = int(ws.available_asset_of(pid_obj, "grain_t4"))
            if avail_fg >= 1:
                fgrain_used = min(2, avail_fg)
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"use_fg_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("grain_t4"),
                        delta=-float(fgrain_used),
                        reason=f"W{week} 居民消费高阶精粮",
                    )
                )
            # 精密建材用于扩建住房与维护设施（每 2 单位 -> 住房用地等效扩容 +0.5 & 完整度修复）
            if int(ws.available_asset_of(pid_obj, "infra_t4")) >= 2 and (
                prof.params.facility_integrity < 0.99 or prof.population.population > prof.land.housing_land * config.production.housing_density_per_land * 0.85
            ):
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"use_it4_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("infra_t4"),
                        delta=-2.0,
                        reason=f"W{week} 精密基建材料扩建住房与修复设施",
                    )
                )
                prof.land.housing_land = round(prof.land.housing_land + 0.5, 2)
                prof.land.total_land = round(prof.land.total_land + 0.5, 2)
                prof.params.facility_integrity = min(1.0, round(prof.params.facility_integrity + 0.04, 3))
            # 精锐军备换装提升单兵战力（每 2 套 -> combat_power +0.02，上限 2.2）
            if int(ws.available_asset_of(pid_obj, "arms_t4")) >= 2 and prof.params.combat_power_per_troop < 2.2:
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=_tx(f"use_at4_{pid}"),
                        polis_id=pid_obj,
                        asset_id=AssetId("arms_t4"),
                        delta=-2.0,
                        reason=f"W{week} 列装精锐制式军备(T4+)",
                    )
                )
                prof.params.combat_power_per_troop = min(2.2, round(prof.params.combat_power_per_troop + 0.02, 3))

        happiness_map[pid] = compute_happiness_and_productivity(
            ws,
            pid,
            config=config,
            culture_consumed_this_week=cult_used,
            fine_grain_consumed_this_week=fgrain_used,
        )

    if effects:
        bus.apply_effects(effects)

    return happiness_map


def pledge_bullion_to_bank(
    ws: WorldState,
    bus: SettlementBus,
    owner_id: str,
    bank_id: str,
    qty: int,
    pledge_book: dict[tuple[str, str], int],
    tx_id: str,
) -> int:
    """将标准黄金质押给金融城邦作为贷款硬通货抵押品（严格经 AssetTransferEffect 守恒划转）。"""
    actual = min(int(qty), int(ws.available_asset_of(PolisId(owner_id), "bullion")))
    if actual <= 0:
        return 0
    bus.apply_effects(
        [
            AssetTransferEffect(
                tx_id=tx_id,
                sender_id=PolisId(owner_id),
                receiver_id=PolisId(bank_id),
                asset_id=AssetId("bullion"),
                qty=float(actual),
                reason=f"黄金抵押入库 {owner_id}->{bank_id}",
            )
        ]
    )
    pledge_book[(owner_id, bank_id)] = pledge_book.get((owner_id, bank_id), 0) + actual
    return actual
