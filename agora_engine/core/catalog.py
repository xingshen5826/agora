"""Agora v2.0 通用配方化资源与产品引擎（core/catalog.py）。

设计目标：
- 让任何游戏项目（包括外部联动项目）无需改动一行 Python 代码，只需在 JSON/YAML 配置表中
  新增商品、等级、基础参考价、Leontief 固定投入配方与专属城邦限制，即可自动注册进统一总账、
  自动上架交易所并按经济学大类自动路由数学公式。

五大商品原型（ProductArchetype）及其自动公式路由：
1. survival         ：生存必需品（如粮食/淡水）—— 土地/劳力产出 + 刚性人均消费 + 较高损耗 + 灾年高便利收益(Backwardation)
2. industrial       ：工业/基建/军工品（如建材/武器/机械）—— Leontief 固定配方(最短板限产) + 资本修复/战力增益 + 低损耗
3. luxury           ：文化/娱乐/奢侈品 —— 弹性消费 + 驱动居民幸福度 -> 全要素生产力正反馈
4. precious_mineral ：贵金属/能源矿产（如黄金/石油/秘银）—— 矿脉储量开采 + 采矿科技加成 + 可作抵押品 + 高劫掠诱因
5. city_special     ：城市特色专属商品 —— 限定特定城邦或角色产出 + 自定义增益挂钩 + 高阶交易所拍卖
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from pathlib import Path
from typing import Any

from .bus import Effect, ProduceOrConsumeEffect, SettlementBus
from .schema import AssetCategory, AssetId, AssetSpec, PolisId
from .world_state import WorldState


class ProductArchetype(str, Enum):
    SURVIVAL = "survival"
    INDUSTRIAL = "industrial"
    LUXURY = "luxury"
    PRECIOUS_MINERAL = "precious_mineral"
    CITY_SPECIAL = "city_special"


_ARCHETYPE_TO_CATEGORY: dict[ProductArchetype, AssetCategory] = {
    ProductArchetype.SURVIVAL: AssetCategory.COMMODITY,
    ProductArchetype.INDUSTRIAL: AssetCategory.EQUIPMENT,
    ProductArchetype.LUXURY: AssetCategory.COMMODITY,
    ProductArchetype.PRECIOUS_MINERAL: AssetCategory.COMMODITY,
    ProductArchetype.CITY_SPECIAL: AssetCategory.EQUIPMENT,
}


@dataclass(frozen=True)
class ProductRecipe:
    """Leontief 固定投入产出配方（inputs 为空表示自然采集/直接制造）。"""

    inputs: dict[str, float] = field(default_factory=dict)  # {input_asset_id: qty_per_batch}
    output_qty: float = 1.0                                 # 每批次产出数量
    labor_per_batch: float = 0.0                            # 每批次需占用/消耗的人口劳动基数
    land_required: float = 0.0                              # 最低耕地/用地要求
    required_tech: str | None = None                        # 可选前置科技 ID
    max_batches_per_week: int = 5                           # 单城邦每周最大生产批次数


@dataclass(frozen=True)
class ProductDefinition:
    """单一商品的完整数据驱动定义（可直接由 JSON/YAML 反序列化）。"""

    asset_id: str
    display_name: str
    archetype: ProductArchetype
    tier: int = 1                                           # 1..10
    base_price: float = 20.0
    exchange_mandatory: bool = False                        # T4+ / 矿产 / 城市特产可强制走交易所
    perishable: bool = False
    spoilage_rate: float = 0.0
    collateral_ratio: float = 0.0                           # >0 表示可作为银行抵押品（如黄金 0.70）
    raid_risk_mult: float = 1.0                             # 运输劫掠诱因乘数（如黄金 2.2）
    happiness_per_unit: float = 0.0                         # 奢侈品/文化消费带来的幸福度增益
    combat_bonus_per_unit: float = 0.0                      # 工业/军工品带来的战力辅助增益
    integrity_repair_per_unit: float = 0.0                  # 基建品带来的设施修复增益
    exclusive_to_roles: tuple[str, ...] = ()                # 限定可生产的角色（空表示不限）
    exclusive_to_polises: tuple[str, ...] = ()              # 限定可生产的特定城邦 ID（空表示不限）
    recipe: ProductRecipe = field(default_factory=ProductRecipe)

    def to_asset_spec(self) -> AssetSpec:
        return AssetSpec(
            asset_id=AssetId(self.asset_id),
            display_name=self.display_name,
            category=_ARCHETYPE_TO_CATEGORY[self.archetype],
            unit="unit",
            perishable=self.perishable,
            indivisible=False,
            tier=self.tier,
            exchange_mandatory=self.exchange_mandatory,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProductDefinition":
        r_raw = data.get("recipe") or {}
        recipe = ProductRecipe(
            inputs={str(k): float(v) for k, v in (r_raw.get("inputs") or {}).items()},
            output_qty=float(r_raw.get("output_qty", 1.0)),
            labor_per_batch=float(r_raw.get("labor_per_batch", 0.0)),
            land_required=float(r_raw.get("land_required", 0.0)),
            required_tech=r_raw.get("required_tech"),
            max_batches_per_week=int(r_raw.get("max_batches_per_week", 5)),
        )
        return cls(
            asset_id=str(data["asset_id"]),
            display_name=str(data.get("display_name", data["asset_id"])),
            archetype=ProductArchetype(str(data["archetype"])),
            tier=int(data.get("tier", 1)),
            base_price=float(data.get("base_price", 20.0)),
            exchange_mandatory=bool(data.get("exchange_mandatory", False)),
            perishable=bool(data.get("perishable", False)),
            spoilage_rate=float(data.get("spoilage_rate", 0.0)),
            collateral_ratio=float(data.get("collateral_ratio", 0.0)),
            raid_risk_mult=float(data.get("raid_risk_mult", 1.0)),
            happiness_per_unit=float(data.get("happiness_per_unit", 0.0)),
            combat_bonus_per_unit=float(data.get("combat_bonus_per_unit", 0.0)),
            integrity_repair_per_unit=float(data.get("integrity_repair_per_unit", 0.0)),
            exclusive_to_roles=tuple(data.get("exclusive_to_roles") or ()),
            exclusive_to_polises=tuple(data.get("exclusive_to_polises") or ()),
            recipe=recipe,
        )


class ProductCatalog:
    """可热扩展的通用商品与配方目录：一键注册进 WorldState，按大类自动路由定价与生产公式。"""

    def __init__(self, products: list[ProductDefinition] | None = None) -> None:
        self.products: dict[str, ProductDefinition] = {}
        for p in products or []:
            self.register(p)

    def register(self, product: ProductDefinition) -> None:
        self.products[product.asset_id] = product

    def get(self, asset_id: str) -> ProductDefinition:
        return self.products[asset_id]

    def by_archetype(self, archetype: ProductArchetype) -> list[ProductDefinition]:
        return [p for p in self.products.values() if p.archetype == archetype]

    def reference_prices(self) -> dict[str, float]:
        return {aid: p.base_price for aid, p in self.products.items()}

    def sync_to_world(self, ws: WorldState) -> None:
        """将目录中所有自定义商品自动注册进 WorldState.assets（幂等，不覆盖已存在内置规格）。"""
        existing = {a.asset_id for a in ws.assets.all_assets()}
        for p in self.products.values():
            aid = AssetId(p.asset_id)
            if aid not in existing:
                ws.assets.register(p.to_asset_spec())
                existing.add(aid)

    def can_polis_produce(self, ws: WorldState, polis_id: str, asset_id: str) -> tuple[bool, str]:
        if asset_id not in self.products:
            return False, "unknown_product"
        p = self.products[asset_id]
        prof = ws.profiles[PolisId(polis_id)]
        if p.exclusive_to_polises and polis_id not in p.exclusive_to_polises:
            return False, "exclusive_polis_restricted"
        if p.exclusive_to_roles and prof.role not in p.exclusive_to_roles:
            return False, "exclusive_role_restricted"
        if p.recipe.required_tech and p.recipe.required_tech not in prof.params.owned_techs:
            return False, f"missing_tech:{p.recipe.required_tech}"
        if p.recipe.land_required > 0 and prof.land.farmland < p.recipe.land_required:
            return False, "insufficient_land"
        return True, "ok"

    def compute_convenience_yield(self, asset_id: str, *, weather_code: str) -> float:
        """按商品大类自动路由期货持有成本模型中的非负便利收益 y >= 0（符合标准金融学）。"""
        p = self.products.get(asset_id)
        if p is None:
            return 0.002
        if p.archetype == ProductArchetype.SURVIVAL:
            if weather_code in ("drought", "blizzard"):
                return 0.028  # 灾年生存品紧缺 -> 高便利收益 -> Backwardation (F < S)
            if weather_code == "bountiful":
                return 0.000  # 丰年充裕 -> Contango (F > S)
            return 0.004
        if p.archetype == ProductArchetype.PRECIOUS_MINERAL:
            # 贵金属（可作高抵押）为金融储备品 y=0；能源矿产在寒潮紧缺时 y 飙升
            if p.collateral_ratio >= 0.50:
                return 0.000
            return 0.022 if weather_code == "blizzard" else 0.002
        if p.archetype == ProductArchetype.INDUSTRIAL:
            return 0.003
        if p.archetype == ProductArchetype.CITY_SPECIAL:
            return 0.005
        return 0.001  # LUXURY

    def compute_collateral_value(self, asset_id: str, qty: float, *, market_price: float | None = None) -> float:
        """按商品配置计算可抵押价值（只有 collateral_ratio > 0 的商品可直接质押）。"""
        p = self.products.get(asset_id)
        if p is None or p.collateral_ratio <= 0 or qty <= 0:
            return 0.0
        px = float(market_price) if market_price is not None else p.base_price
        return round(qty * px * p.collateral_ratio, 2)

    @classmethod
    def load_file(cls, path: str | Path) -> "ProductCatalog":
        fpath = Path(path)
        raw_text = fpath.read_text(encoding="utf-8")
        if fpath.suffix.lower() in (".yaml", ".yml"):
            import yaml

            payload = yaml.safe_load(raw_text)
        else:
            payload = json.loads(raw_text)
        items = payload.get("products", payload) if isinstance(payload, dict) else payload
        return cls([ProductDefinition.from_dict(x) for x in items])


@dataclass
class RecipeBatchResult:
    polis_id: str
    asset_id: str
    batches_executed: int
    output_produced: float
    inputs_consumed: dict[str, float]
    limiting_factor: str  # "max_batches" | "labor" | "input:<asset>" | "restricted:<reason>"


def execute_recipe_production(
    ws: WorldState,
    bus: SettlementBus,
    catalog: ProductCatalog,
    *,
    polis_id: str,
    asset_id: str,
    desired_batches: int,
    tx_prefix: str = "rcp",
) -> RecipeBatchResult:
    """按 Leontief 最短板原则执行一次配方生产，经 SettlementBus 原子扣原料并入库成品（100% 物理守恒）。"""
    ok, reason = catalog.can_polis_produce(ws, polis_id, asset_id)
    if not ok or desired_batches <= 0:
        return RecipeBatchResult(polis_id, asset_id, 0, 0.0, {}, f"restricted:{reason}")

    catalog.sync_to_world(ws)
    p = catalog.get(asset_id)
    r = p.recipe
    prof = ws.profiles[PolisId(polis_id)]

    max_b = min(int(desired_batches), r.max_batches_per_week)
    limiting = "max_batches"

    # 1) 劳动力约束
    if r.labor_per_batch > 0:
        labor_cap = int(prof.population.population // r.labor_per_batch)
        if labor_cap < max_b:
            max_b = labor_cap
            limiting = "labor"

    # 2) Leontief 固定配方投入最短板约束
    for in_asset, per_batch_qty in r.inputs.items():
        if per_batch_qty <= 0:
            continue
        avail = float(ws.available_asset_of(PolisId(polis_id), in_asset))
        cap = int(avail // per_batch_qty)
        if cap < max_b:
            max_b = cap
            limiting = f"input:{in_asset}"

    if max_b <= 0:
        return RecipeBatchResult(polis_id, asset_id, 0, 0.0, {}, limiting)

    effs: list[Effect] = []
    consumed: dict[str, float] = {}
    for in_asset, per_batch_qty in r.inputs.items():
        if per_batch_qty <= 0:
            continue
        used = round(per_batch_qty * max_b, 4)
        consumed[in_asset] = used
        effs.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:in:{polis_id}:{asset_id}:{in_asset}",
                polis_id=PolisId(polis_id),
                asset_id=AssetId(in_asset),
                delta=-used,
                reason=f"配方投料 {p.display_name} 消耗 {in_asset}x{used}",
            )
        )

    out_qty = round(r.output_qty * max_b, 4)
    effs.append(
        ProduceOrConsumeEffect(
            tx_id=f"{tx_prefix}:out:{polis_id}:{asset_id}",
            polis_id=PolisId(polis_id),
            asset_id=AssetId(asset_id),
            delta=out_qty,
            reason=f"配方产出 {p.display_name} ({p.archetype.value}) x{out_qty}",
        )
    )
    bus.apply_effects(effs)
    return RecipeBatchResult(polis_id, asset_id, max_b, out_qty, consumed, limiting)
