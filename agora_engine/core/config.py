"""集中化世界参数配置（WorldConfig）。

将全引擎所有待模拟校准的数字收口于一处，支持 JSON 读写与多预设切换（第 1.4 节）：
1. ProductionConfig：生产函数弹性（α, β, γ）、耗粮率、住房密度、自然人口增长率
2. InterestRateConfig：贷款/战争债基础利率区间与风险加点/折扣系数
3. EmpiricalRatesConfig：税率、MPC、资本折旧率 δ、仓储损耗率、人才自然产出率
4. TradeAndWarConfig：佣金区间、护航减损率、战损与伤亡基准率
5. DerivedWeightsConfig：厌战度、稳定度、迁移吸引力权重
6. TelemetryThresholdsConfig：后台监测与世界公告触发阈值
7. initial_polises：五类城邦临时初始开局模板（钱、人、地、粮、兵）
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .world_state import WorldState


@dataclass
class ProductionConfig:
    """生产函数与人口/住房基础率（待校准）。"""

    cobb_douglas_alpha: float = 0.40             # 土地产出弹性 α
    cobb_douglas_beta: float = 0.40              # 劳动产出弹性 β
    cobb_douglas_gamma: float = 0.20             # 资本产出弹性 γ
    grain_output_scale: float = 1.0              # 全局农业产出量纲缩放系数（校准版可设 ~0.08）
    allocate_farm_factors_by_land_share: bool = False  # True 时按农田占已用土地比例分摊农业劳动与资本
    grain_production_cost_per_unit: float = 0.0  # 单位产粮变动成本（金币/单位，0 表示免成本）
    grain_consumption_per_100_pop: float = 1.0   # 每 100 人口每周耗粮
    housing_density_per_land: float = 50.0       # 每单位住房用地承载人口
    natural_pop_growth_rate_week: float = 0.005  # 每周人口自然增长率（0.5%）


@dataclass
class InterestRateConfig:
    """信贷与战争债券利率基础档位与风险修正系数（第 3.3 节）。"""

    normal_min_rate: float = 0.04                # 普通建设/贸易融资下限
    normal_max_rate: float = 0.07                # 普通建设/贸易融资上限
    war_min_rate: float = 0.12                   # 战争/扩军融资下限
    war_max_rate: float = 0.15                   # 战争/扩军融资上限
    negative_cashflow_add: float = 0.03          # 周净现金流为负加点
    high_debt_ratio_threshold: float = 0.60      # 高负债触发阈值
    high_debt_add: float = 0.02                  # 高负债加点
    prior_default_add_per_time: float = 0.04     # 每次历史违约加点
    prior_default_cap: float = 0.10              # 历史违约加点封顶
    full_collateral_discount: float = 0.015      # 足额抵押折扣
    high_trust_threshold: float = 0.80           # 高双边金融互信阈值
    high_trust_discount: float = 0.01            # 高互信折扣
    low_trust_threshold: float = 0.20            # 低双边金融互信阈值
    low_trust_add: float = 0.02                  # 低互信加点
    min_floor_rate: float = 0.01                 # 利率硬下限
    min_band_width: float = 0.02                 # 报价区间最小谈判宽度


@dataclass
class EmpiricalRatesConfig:
    """宏观经济与仓储经验率（预设待校准）。"""

    default_tax_rate: float = 0.15
    domestic_tax_cash_scale: float = 0.0         # >0 时将四部门估算税收按此比例实际入账国库（缓解单向通缩）
    default_mpc: float = 0.70
    default_depreciation_rate: float = 0.02      # 周资本折旧率 δ（维护费率）
    default_spoilage_rate: float = 0.02          # 易腐品基础周损耗率
    default_excess_spoilage_rate: float = 0.10   # 超仓储上限部分额外损耗率
    default_talent_birth_rate: float = 0.02      # 每 100 自然新增人口产出 2 名人才


@dataclass
class TradeAndWarConfig:
    """贸易物流与战事损耗经验率（待校准）。"""

    default_broker_fee_min: float = 0.01
    default_broker_fee_max: float = 0.05
    default_freight_per_unit: float = 15.0
    escort_risk_reduction: float = 0.80          # 护航降低劫掠风险的比例
    war_facility_damage_per_week: float = 0.03   # 交战每周对设施完好度的平均损耗
    war_casualty_rate_per_week: float = 0.02     # 交战每周兵员基础伤亡率


@dataclass
class DerivedWeightsConfig:
    """用于推导厌战度、稳定度、迁移吸引力的权重系数。"""

    we_war_weeks_per_week: float = 0.025
    we_war_weeks_cap: float = 0.35
    we_casualty_mult: float = 3.5
    we_casualty_cap: float = 0.30
    we_troop_ratio_threshold: float = 0.10
    we_troop_ratio_mult: float = 1.2
    we_troop_ratio_cap: float = 0.15
    we_military_spending_threshold: float = 0.15
    we_military_spending_mult: float = 1.5
    we_military_spending_cap: float = 0.25

    stab_grain_shortage_weight: float = 0.45
    stab_war_exhaustion_weight: float = 0.35
    stab_crowding_mult: float = 0.30
    stab_crowding_cap: float = 0.25
    stab_tax_threshold: float = 0.20
    stab_tax_mult: float = 0.80
    stab_tax_cap: float = 0.25

    mig_stability_weight: float = 0.40
    mig_food_weight: float = 0.25
    mig_housing_weight: float = 0.20
    mig_tax_weight: float = 0.15


@dataclass
class TelemetryThresholdsConfig:
    """系统后台监测阈值（触发世界公告与动态调节任务）。"""

    low_liquidity_velocity: float = 0.10
    high_conflict_peace_index: float = 0.35
    stagnant_peace_index: float = 0.92
    low_production_index: float = 0.75
    grain_shortage_sd_ratio: float = 0.90
    grain_glut_sd_ratio: float = 1.40


@dataclass
class InitialPolisTemplate:
    """城邦开局非对称专精初始值模板（含强项、短板、等级上限与专营资质）。"""

    role: str
    display_name: str
    initial_cash: int
    initial_grain: int
    population: int
    talent: int
    total_land: float
    farmland: float
    housing_land: float
    commercial_land: float
    research_land: float
    military_land: float
    soil_fertility: float = 1.0
    capital_stock: float = 1000.0
    troops: int = 30
    farm_tfp: float = 1.0
    spoilage_rate: float = 0.02
    base_talent_birth_rate: float = 0.02
    research_efficiency: float = 1.0
    market_info_level: float = 0.5
    warehouse_capacity: float = 1000.0
    underwriting_limit: float = 2000.0
    combat_power_per_troop: float = 1.0
    military_training_efficiency: float = 1.0
    arms_cost_multiplier: float = 1.0
    troop_attrition_multiplier: float = 1.0
    max_agri_tier: int = 4
    max_tech_tier: int = 4
    max_military_tier: int = 5
    can_operate_global_exchange: bool = False
    can_provide_financial_services: bool = False
    tax_rate: float | None = None                # 可为每个城邦设定独立国内税率（None 时回退到 default_tax_rate）


def default_initial_polises() -> dict[str, InitialPolisTemplate]:
    return {
        "agriculture": InitialPolisTemplate(
            role="agriculture",
            display_name="农业城邦",
            initial_cash=1200,
            initial_grain=350,
            population=1500,
            talent=30,
            total_land=220.0,
            farmland=130.0,
            housing_land=35.0,
            commercial_land=15.0,
            research_land=10.0,
            military_land=10.0,
            soil_fertility=1.35,
            capital_stock=900.0,
            troops=50,
            farm_tfp=1.50,
            spoilage_rate=0.010,
            research_efficiency=0.65,
            market_info_level=0.35,
            combat_power_per_troop=0.75,
            military_training_efficiency=0.75,
            arms_cost_multiplier=1.25,
            max_agri_tier=10,
            max_tech_tier=4,
            max_military_tier=4,
        ),
        "tech": InitialPolisTemplate(
            role="tech",
            display_name="教育科技城邦",
            initial_cash=2200,
            initial_grain=100,
            population=800,
            talent=70,
            total_land=80.0,
            farmland=15.0,
            housing_land=20.0,
            commercial_land=10.0,
            research_land=30.0,
            military_land=5.0,
            soil_fertility=0.75,
            capital_stock=1200.0,
            troops=30,
            farm_tfp=0.65,
            base_talent_birth_rate=0.035,
            research_efficiency=1.70,
            market_info_level=0.55,
            combat_power_per_troop=0.80,
            military_training_efficiency=0.70,
            max_agri_tier=4,
            max_tech_tier=10,
            max_military_tier=5,
        ),
        "trade": InitialPolisTemplate(
            role="trade",
            display_name="贸易城邦",
            initial_cash=7000,
            initial_grain=120,
            population=1000,
            talent=35,
            total_land=70.0,
            farmland=10.0,
            housing_land=20.0,
            commercial_land=35.0,
            research_land=2.0,
            military_land=3.0,
            soil_fertility=0.75,
            capital_stock=1300.0,
            troops=40,
            farm_tfp=0.55,
            spoilage_rate=0.012,
            research_efficiency=0.75,
            market_info_level=0.95,
            warehouse_capacity=4000.0,
            combat_power_per_troop=0.75,
            military_training_efficiency=0.70,
            max_agri_tier=3,
            max_tech_tier=4,
            max_military_tier=4,
            can_operate_global_exchange=True,
        ),
        "finance": InitialPolisTemplate(
            role="finance",
            display_name="金融城邦",
            initial_cash=12000,
            initial_grain=100,
            population=900,
            talent=50,
            total_land=60.0,
            farmland=5.0,
            housing_land=20.0,
            commercial_land=25.0,
            research_land=5.0,
            military_land=5.0,
            soil_fertility=0.70,
            capital_stock=1500.0,
            troops=20,
            farm_tfp=0.50,
            research_efficiency=0.90,
            underwriting_limit=6000.0,
            combat_power_per_troop=0.65,
            military_training_efficiency=0.60,
            max_agri_tier=3,
            max_tech_tier=4,
            max_military_tier=3,
            can_provide_financial_services=True,
        ),
        "military": InitialPolisTemplate(
            role="military",
            display_name="军事城邦",
            initial_cash=1800,
            initial_grain=150,
            population=1200,
            talent=25,
            total_land=110.0,
            farmland=30.0,
            housing_land=25.0,
            commercial_land=10.0,
            research_land=10.0,
            military_land=35.0,
            soil_fertility=0.80,
            capital_stock=1000.0,
            troops=300,
            farm_tfp=0.70,
            spoilage_rate=0.035,
            research_efficiency=0.65,
            market_info_level=0.40,
            combat_power_per_troop=1.40,
            military_training_efficiency=1.60,
            arms_cost_multiplier=0.65,
            troop_attrition_multiplier=0.55,
            max_agri_tier=3,
            max_tech_tier=4,
            max_military_tier=10,
        ),
    }


@dataclass
class WorldConfig:
    preset_name: str = "balanced"
    description: str = "均衡世界基准配置：集中管理生产率、利率、宏观经验率、开局模板与监测阈值"
    production: ProductionConfig = field(default_factory=ProductionConfig)
    interest_rates: InterestRateConfig = field(default_factory=InterestRateConfig)
    rates: EmpiricalRatesConfig = field(default_factory=EmpiricalRatesConfig)
    trade_and_war: TradeAndWarConfig = field(default_factory=TradeAndWarConfig)
    weights: DerivedWeightsConfig = field(default_factory=DerivedWeightsConfig)
    telemetry: TelemetryThresholdsConfig = field(default_factory=TelemetryThresholdsConfig)
    initial_polises: dict[str, InitialPolisTemplate] = field(default_factory=default_initial_polises)

    def to_dict(self) -> dict:
        return asdict(self)

    def save_json(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def from_dict(cls, data: dict) -> WorldConfig:
        raw_polises = data.get("initial_polises")
        polises = (
            {k: InitialPolisTemplate(**v) for k, v in raw_polises.items()}
            if raw_polises
            else default_initial_polises()
        )
        return cls(
            preset_name=data.get("preset_name", "custom"),
            description=data.get("description", ""),
            production=ProductionConfig(**data.get("production", {})),
            interest_rates=InterestRateConfig(**data.get("interest_rates", {})),
            rates=EmpiricalRatesConfig(**data.get("rates", {})),
            trade_and_war=TradeAndWarConfig(**data.get("trade_and_war", {})),
            weights=DerivedWeightsConfig(**data.get("weights", {})),
            telemetry=TelemetryThresholdsConfig(**data.get("telemetry", {})),
            initial_polises=polises,
        )

    @classmethod
    def load_json(cls, path: str | Path) -> WorldConfig:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)


def preset_balanced() -> WorldConfig:
    return WorldConfig()


def preset_belligerent() -> WorldConfig:
    cfg = WorldConfig(
        preset_name="belligerent",
        description="好战但不易灭国：战争融资更活跃、军费厌战门槛更高",
    )
    cfg.interest_rates.war_min_rate = 0.10
    cfg.interest_rates.war_max_rate = 0.14
    cfg.weights.we_military_spending_threshold = 0.25
    cfg.telemetry.high_conflict_peace_index = 0.25
    return cfg


def preset_commercial() -> WorldConfig:
    cfg = WorldConfig(
        preset_name="commercial",
        description="商业繁荣：更低贸易融资利率与仓储损耗，更高流动性监测门槛",
    )
    cfg.interest_rates.normal_min_rate = 0.03
    cfg.interest_rates.normal_max_rate = 0.06
    cfg.rates.default_spoilage_rate = 0.01
    cfg.telemetry.low_liquidity_velocity = 0.20
    return cfg


def preset_resource_crisis() -> WorldConfig:
    cfg = WorldConfig(
        preset_name="resource_crisis",
        description="资源危机：高折旧、高损耗、粮食与资本更稀缺",
    )
    cfg.rates.default_depreciation_rate = 0.04
    cfg.rates.default_spoilage_rate = 0.05
    cfg.production.grain_consumption_per_100_pop = 1.25
    cfg.telemetry.grain_shortage_sd_ratio = 0.95
    return cfg


def build_world_from_config(config: WorldConfig, speed: float = 1.0) -> WorldState:
    """根据 WorldConfig 完整实例化 WorldState，并按各城邦非对称专精模板注册 5 类城邦。"""
    from .world_state import DomainParams, LandAllocation, WorldState

    ws = WorldState(speed=speed)
    for polis_key, tpl in config.initial_polises.items():
        land = LandAllocation(
            total_land=tpl.total_land,
            farmland=tpl.farmland,
            housing_land=tpl.housing_land,
            commercial_land=tpl.commercial_land,
            research_land=tpl.research_land,
            military_land=tpl.military_land,
            soil_fertility=tpl.soil_fertility,
            housing_density_per_land=config.production.housing_density_per_land,
        )
        params = DomainParams(
            tax_rate=tpl.tax_rate if tpl.tax_rate is not None else config.rates.default_tax_rate,
            mpc=config.rates.default_mpc,
            capital_stock=tpl.capital_stock,
            depreciation_rate=config.rates.default_depreciation_rate,
            farm_tfp=tpl.farm_tfp,
            grain_consumption_per_100_pop=config.production.grain_consumption_per_100_pop,
            warehouse_capacity=tpl.warehouse_capacity,
            spoilage_rate=tpl.spoilage_rate,
            excess_spoilage_rate=config.rates.default_excess_spoilage_rate,
            max_agri_tier=tpl.max_agri_tier,
            base_talent_birth_rate=tpl.base_talent_birth_rate,
            research_efficiency=tpl.research_efficiency,
            max_tech_tier=tpl.max_tech_tier,
            market_info_level=tpl.market_info_level,
            broker_fee_min=config.trade_and_war.default_broker_fee_min,
            broker_fee_max=config.trade_and_war.default_broker_fee_max,
            underwriting_limit=tpl.underwriting_limit,
            can_operate_global_exchange=tpl.can_operate_global_exchange,
            can_provide_financial_services=tpl.can_provide_financial_services,
            troops=tpl.troops,
            combat_power_per_troop=tpl.combat_power_per_troop,
            military_training_efficiency=tpl.military_training_efficiency,
            arms_cost_multiplier=tpl.arms_cost_multiplier,
            troop_attrition_multiplier=tpl.troop_attrition_multiplier,
            max_military_tier=tpl.max_military_tier,
        )
        ws.register_polis(
            polis_id=polis_key,
            display_name=tpl.display_name,
            role=tpl.role,
            initial_cash=tpl.initial_cash,
            initial_assets={"grain": tpl.initial_grain},
            population=tpl.population,
            talent=tpl.talent,
            land=land,
            params=params,
        )
    return ws
