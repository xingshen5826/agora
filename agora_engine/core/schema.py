"""统一口径词典与游戏参数注册表（Canonical Schema & Asset Registry）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import NewType

PolisId = NewType("PolisId", str)
AssetId = NewType("AssetId", str)
ContractId = NewType("ContractId", str)
SimTime = NewType("SimTime", float)
Gold = NewType("Gold", int)


def to_gold(value: int | float | Decimal) -> Gold:
    """将任意数值按统一的四舍五入规则转为最小货币单位（整数金币）。"""
    d = Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return Gold(int(d))


class SovereigntyStatus(str, Enum):
    INDEPENDENT = "independent"  # 独立城邦
    VASSAL = "vassal"            # 依附/保护国
    EXILE = "exile"              # 失地流亡（保留海外存款、债权、部分人才与技术）
    COLLAPSED = "collapsed"      # 彻底出局


class Visibility(str, Enum):
    PUBLIC = "public"            # 全图公开（如公开发行的战争债券）
    BILATERAL = "bilateral"      # 仅当事双方可见
    SECRET = "secret"            # 仅本国可见（报价器绝不可泄露）


class AssetCategory(str, Enum):
    COMMODITY = "commodity"      # 可互换大宗商品（如粮食、铁矿、煤炭）
    EQUIPMENT = "equipment"      # 军备/工业制成品
    LICENSE = "license"          # 知识产权/技术使用许可
    SERVICE = "service"          # 运输/护航等服务配额


@dataclass(frozen=True)
class AssetSpec:
    asset_id: AssetId
    display_name: str
    category: AssetCategory
    unit: str                    # 物理单位名称（如 "单位" / "吨" / "份"）
    indivisible: bool = True     # True 表示必须按整数单位流转
    perishable: bool = False     # 是否受仓储损耗率影响
    tier: int = 1                # 商品阶位（1..10；T4+ 及贵金属/燃料强制经交易所交易）
    exchange_mandatory: bool = False  # True 表示必须通过贸易城邦交易所撮合


class AssetRegistry:
    """全引擎唯一的资产/参数词典。任何模块引用资产都必须先在此注册。"""

    def __init__(self) -> None:
        self._specs: dict[AssetId, AssetSpec] = {}

    def register(self, spec: AssetSpec) -> AssetSpec:
        if spec.asset_id in self._specs:
            raise ValueError(f"资产 {spec.asset_id} 已注册，禁止重复定义")
        self._specs[spec.asset_id] = spec
        return spec

    def get(self, asset_id: AssetId) -> AssetSpec:
        if asset_id not in self._specs:
            raise KeyError(f"未注册的资产标识: {asset_id}（请先在 AssetRegistry 中声明）")
        return self._specs[asset_id]

    def normalize_qty(self, asset_id: AssetId, qty: float | int) -> float | int:
        spec = self.get(asset_id)
        if qty < 0:
            raise ValueError(f"资产 {asset_id} 数量不能为负: {qty}")
        if spec.indivisible:
            rounded = round(qty)
            if abs(qty - rounded) > 1e-6:
                raise ValueError(f"资产 {asset_id} 为不可分整数单位，非法数量: {qty}")
            return int(rounded)
        return float(qty)

    def all_assets(self) -> list[AssetSpec]:
        return list(self._specs.values())


def default_asset_registry() -> AssetRegistry:
    reg = AssetRegistry()
    # 基础商品（T1：各国可自产保底或双边私交）
    reg.register(AssetSpec(AssetId("grain"), "基础粮食", AssetCategory.COMMODITY, "单位", indivisible=True, perishable=True, tier=1, exchange_mandatory=False))
    reg.register(AssetSpec(AssetId("infra"), "基础建材", AssetCategory.COMMODITY, "单位", indivisible=True, tier=1, exchange_mandatory=False))
    reg.register(AssetSpec(AssetId("arms"), "基础军备", AssetCategory.EQUIPMENT, "套", indivisible=True, tier=1, exchange_mandatory=False))
    reg.register(AssetSpec(AssetId("culture"), "市井文化品", AssetCategory.COMMODITY, "份", indivisible=True, tier=1, exchange_mandatory=False))
    reg.register(AssetSpec(AssetId("iron"), "铁矿", AssetCategory.COMMODITY, "单位", indivisible=True, tier=1, exchange_mandatory=False))
    reg.register(AssetSpec(AssetId("coal"), "煤炭", AssetCategory.COMMODITY, "单位", indivisible=True, tier=1, exchange_mandatory=False))

    # v1.1 高阶大宗商品与战略矿产（T4+：强制通过贸易城邦交易所撮合）
    reg.register(AssetSpec(AssetId("grain_t4"), "高阶精粮(T4+)", AssetCategory.COMMODITY, "单位", indivisible=True, perishable=True, tier=4, exchange_mandatory=True))
    reg.register(AssetSpec(AssetId("infra_t4"), "精密基建材料(T4+)", AssetCategory.COMMODITY, "单位", indivisible=True, tier=4, exchange_mandatory=True))
    reg.register(AssetSpec(AssetId("arms_t4"), "精锐制式军备(T4+)", AssetCategory.EQUIPMENT, "套", indivisible=True, tier=4, exchange_mandatory=True))
    reg.register(AssetSpec(AssetId("culture_t4"), "高阶文化艺术品(T4+)", AssetCategory.COMMODITY, "份", indivisible=True, tier=4, exchange_mandatory=True))
    reg.register(AssetSpec(AssetId("bullion"), "标准黄金(矿产)", AssetCategory.COMMODITY, "盎司", indivisible=True, tier=5, exchange_mandatory=True))
    reg.register(AssetSpec(AssetId("fuel"), "石油与精煤燃料(矿产)", AssetCategory.COMMODITY, "桶", indivisible=True, tier=4, exchange_mandatory=True))

    reg.register(AssetSpec(AssetId("tech:irrigation_v1"), "高效灌溉技术许可", AssetCategory.LICENSE, "份", indivisible=True))
    return reg
