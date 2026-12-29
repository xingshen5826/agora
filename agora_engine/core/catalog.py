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

from .bus import Effect, ProduceOrConsumeEffect, SettlementBus, SystemCashEffect
from .schema import AssetCategory, AssetId, AssetSpec, PolisId, to_gold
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
    """Leontief 固定投入产出配方（原生支持实物 + 现金 + 人力 + 副产物 + 指定用地类型原子结算）。"""

    inputs: dict[str, float] = field(default_factory=dict)          # {input_asset_id: qty_per_batch}
    cash_input: float = 0.0                                         # 每批次现金成本（如募兵/建房同时扣钱+实物）
    cash_output: float = 0.0                                        # 可选：每批次现金产出
    output_qty: float = 1.0                                         # 每批次主成品产出数量
    extra_outputs: dict[str, float] = field(default_factory=dict)   # 可选：每批次副产物 {asset_id: qty}
    labor_per_batch: float = 0.0                                    # 每批次需占用的非消耗人口基数
    population_cost: int = 0                                        # 可选：每批次真实消耗人口（如募兵/殖民）
    land_required: float = 0.0                                      # 最低用地要求
    land_type: str = "farmland"                                     # 用地类型：farmland/housing_land/military_land/commercial_land/research_land/idle_land/custom_land.<k>
    required_tech: str | None = None                                # 可选前置科技 ID
    max_batches_per_week: int = 5                                   # 单城邦每周最大生产批次数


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
            cash_input=float(r_raw.get("cash_input", 0.0)),
            cash_output=float(r_raw.get("cash_output", 0.0)),
            output_qty=float(r_raw.get("output_qty", 1.0)),
            extra_outputs={str(k): float(v) for k, v in (r_raw.get("extra_outputs") or {}).items()},
            labor_per_batch=float(r_raw.get("labor_per_batch", 0.0)),
            population_cost=int(r_raw.get("population_cost", 0)),
            land_required=float(r_raw.get("land_required", 0.0)),
            land_type=str(r_raw.get("land_type", "farmland")),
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
        if p.recipe.land_required > 0 and prof.land.land_of(p.recipe.land_type) < p.recipe.land_required:
            return False, f"insufficient_land:{p.recipe.land_type}"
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
    limiting_factor: str  # "max_batches" | "labor" | "population" | "cash" | "input:<asset>" | "restricted:<reason>"
    cash_spent: float = 0.0
    cash_earned: float = 0.0
    population_spent: int = 0
    extra_outputs_produced: dict[str, float] = field(default_factory=dict)


def execute_recipe_production(
    ws: WorldState,
    bus: SettlementBus,
    catalog: ProductCatalog,
    *,
    polis_id: str,
    asset_id: str,
    desired_batches: int,
    tx_prefix: str = "rcp",
    strict_batch_count: bool = False,
) -> RecipeBatchResult:
    """按 Leontief 最短板原则执行一次配方生产，经 SettlementBus 原子扣实物+现金并入库成品（100% 守恒）。

    当 `strict_batch_count=True` 时采用“全有或全无”原子拦截：若现金、实物、人口或劳动力任一项不足
    `desired_batches`，直接拦截返回 `batches_executed=0` 且零扣减，防止战时补员/建房超支。
    """
    ok, reason = catalog.can_polis_produce(ws, polis_id, asset_id)
    if not ok or desired_batches <= 0:
        return RecipeBatchResult(polis_id, asset_id, 0, 0.0, {}, f"restricted:{reason}")

    catalog.sync_to_world(ws)
    p = catalog.get(asset_id)
    r = p.recipe
    pid = PolisId(polis_id)
    prof = ws.profiles[pid]

    want = int(desired_batches)
    max_b = min(want, r.max_batches_per_week)
    limiting = "max_batches"

    # 1) 非消耗劳动力基数约束
    if r.labor_per_batch > 0:
        labor_cap = int(prof.population.population // r.labor_per_batch)
        if labor_cap < max_b:
            max_b = labor_cap
            limiting = "labor"

    # 2) 真实人口消耗约束（如募兵/殖民）
    if r.population_cost > 0:
        pop_cap = int(prof.population.population // r.population_cost)
        if pop_cap < max_b:
            max_b = pop_cap
            limiting = "population"

    # 3) 现金投入约束（防止现金超支，原子拦截）
    if r.cash_input > 0:
        avail_cash = float(ws.available_cash_of(pid))
        cash_cap = int(avail_cash // r.cash_input)
        if cash_cap < max_b:
            max_b = cash_cap
            limiting = "cash"

    # 4) Leontief 固定配方实物投入最短板约束
    for in_asset, per_batch_qty in r.inputs.items():
        if per_batch_qty <= 0:
            continue
        avail = float(ws.available_asset_of(pid, in_asset))
        cap = int(avail // per_batch_qty)
        if cap < max_b:
            max_b = cap
            limiting = f"input:{in_asset}"

    if max_b <= 0 or (strict_batch_count and max_b < want):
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
                polis_id=pid,
                asset_id=AssetId(in_asset),
                delta=-used,
                reason=f"配方投料 {p.display_name} 消耗 {in_asset}x{used}",
            )
        )

    cash_spent = 0.0
    if r.cash_input > 0:
        cash_spent_gold = to_gold(r.cash_input * max_b)
        if int(cash_spent_gold) > 0:
            cash_spent = float(int(cash_spent_gold))
            effs.append(
                SystemCashEffect(
                    tx_id=f"{tx_prefix}:cash_in:{polis_id}:{asset_id}",
                    polis_id=pid,
                    delta=-int(cash_spent_gold),
                    reason=f"配方现金成本 {p.display_name} x{max_b} 批",
                )
            )

    cash_earned = 0.0
    if r.cash_output > 0:
        cash_earned_gold = to_gold(r.cash_output * max_b)
        if int(cash_earned_gold) > 0:
            cash_earned = float(int(cash_earned_gold))
            effs.append(
                SystemCashEffect(
                    tx_id=f"{tx_prefix}:cash_out:{polis_id}:{asset_id}",
                    polis_id=pid,
                    delta=int(cash_earned_gold),
                    reason=f"配方现金产出 {p.display_name} x{max_b} 批",
                )
            )

    out_qty = round(r.output_qty * max_b, 4)
    if out_qty > 0:
        effs.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:out:{polis_id}:{asset_id}",
                polis_id=pid,
                asset_id=AssetId(asset_id),
                delta=out_qty,
                reason=f"配方产出 {p.display_name} ({p.archetype.value}) x{out_qty}",
            )
        )

    extra_produced: dict[str, float] = {}
    for ex_asset, ex_per_batch in r.extra_outputs.items():
        if ex_per_batch <= 0:
            continue
        ex_qty = round(ex_per_batch * max_b, 4)
        extra_produced[ex_asset] = ex_qty
        effs.append(
            ProduceOrConsumeEffect(
                tx_id=f"{tx_prefix}:exout:{polis_id}:{asset_id}:{ex_asset}",
                polis_id=pid,
                asset_id=AssetId(ex_asset),
                delta=ex_qty,
                reason=f"配方副产物 {p.display_name} -> {ex_asset}x{ex_qty}",
            )
        )

    # 单一原子批次提交：任一项违约则整体回滚
    bus.apply_effects(effs)

    pop_spent = 0
    if r.population_cost > 0:
        pop_spent = r.population_cost * max_b
        prof.population.population = max(0, prof.population.population - pop_spent)

    return RecipeBatchResult(
        polis_id=polis_id,
        asset_id=asset_id,
        batches_executed=max_b,
        output_produced=out_qty,
        inputs_consumed=consumed,
        limiting_factor=limiting,
        cash_spent=cash_spent,
        cash_earned=cash_earned,
        population_spent=pop_spent,
        extra_outputs_produced=extra_produced,
    )
