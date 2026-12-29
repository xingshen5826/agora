"""单一真相源（Single Source of Truth: WorldState）。

已纳入全体城邦通用参数（封板版，供五类城邦并行开发共用）：
- 资金与债权债务（abcFinance） + 锁定/托管现金 + 海外存款表
- 实物存货 + 锁定/抵押存货
- 土地与五类用地竞争 + 设施完好度与折旧率（宏观经济 δK）
- 人口、人才（仅自然新增比例产出）与租借外派登记（无留学/培养）
- 凯恩斯四部门宏观流水统计（税率 t、边际消费倾向 MPC、投资 I、政府支出 G、进出口 X/M）
- 主权状态（独立/依附/流亡/出局）、纯数值地图、四维双边关系与可见性标签
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..adapters.accounting import MultiPolisAccounting
from ..clock import WorldClock
from ..models.production import PopulationState, TalentSlotManager
from .schema import (
    AssetId,
    AssetRegistry,
    ContractId,
    Gold,
    PolisId,
    SovereigntyStatus,
    Visibility,
    default_asset_registry,
    to_gold,
)
from .world_map import NumericMap


@dataclass
class LandAllocation:
    total_land: float = 100.0
    farmland: float = 40.0
    housing_land: float = 20.0
    commercial_land: float = 15.0
    research_land: float = 10.0
    military_land: float = 10.0
    soil_fertility: float = 1.0
    housing_density_per_land: float = 50.0
    custom_land: dict[str, float] = field(default_factory=dict)  # 外部游戏可扩展用地（如 port_land / mine_land）

    @property
    def used_land(self) -> float:
        return (
            self.farmland
            + self.housing_land
            + self.commercial_land
            + self.research_land
            + self.military_land
            + sum(max(0.0, float(v)) for v in self.custom_land.values())
        )

    @property
    def idle_land(self) -> float:
        return max(0.0, self.total_land - self.used_land)

    def land_of(self, land_type: str) -> float:
        """按名称读取任意标准或自定义用地面积（支持 idle_land / custom_land.<key>）。"""
        key = (land_type or "farmland").strip()
        if key == "idle_land":
            return self.idle_land
        if key in ("farmland", "housing_land", "commercial_land", "research_land", "military_land", "total_land"):
            return float(getattr(self, key))
        if key.startswith("custom_land."):
            return float(self.custom_land.get(key.split(".", 1)[1], 0.0))
        return float(self.custom_land.get(key, 0.0))

    def validate(self) -> None:
        if self.used_land > self.total_land + 1e-6:
            raise ValueError(f"已分配土地 {self.used_land} 超过总土地 {self.total_land}")


@dataclass(frozen=True)
class UnitTypeSpec:
    """多兵种数据驱动规格（例如弓/盾/骑/砲四档，或任意外部游戏自定义兵种）。"""

    unit_id: str
    display_name: str
    upkeep_per_week: float = 0.1
    upkeep_inputs: dict[str, float] = field(default_factory=dict)  # 每兵每周实物维护（如 {"grain": 0.05, "forage": 0.02}）
    combat_power: float = 1.0
    recruit_cash_cost: float = 0.0
    recruit_inputs: dict[str, float] = field(default_factory=dict)
    attrition_mult: float = 1.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UnitTypeSpec":
        return cls(
            unit_id=str(data["unit_id"]),
            display_name=str(data.get("display_name", data["unit_id"])),
            upkeep_per_week=float(data.get("upkeep_per_week", 0.1)),
            upkeep_inputs={str(k): float(v) for k, v in (data.get("upkeep_inputs") or {}).items()},
            combat_power=float(data.get("combat_power", 1.0)),
            recruit_cash_cost=float(data.get("recruit_cash_cost", 0.0)),
            recruit_inputs={str(k): float(v) for k, v in (data.get("recruit_inputs") or {}).items()},
            attrition_mult=float(data.get("attrition_mult", 1.0)),
        )


@dataclass
class DomainParams:
    """城邦基础参数与待校准的经验率（后续通过模拟验证调优）。"""

    # 宏观经济与资本折旧（凯恩斯四部门基础参数）
    tax_rate: float = 0.15                  # 国内基础税率 t（0~1）
    mpc: float = 0.70                       # 边际消费倾向 MPC（0~1）
    capital_stock: float = 1000.0           # 生产/基础设施资本存量 K
    depreciation_rate: float = 0.02         # 每周资本折旧率 δ（即维护费率，待模拟校准）
    facility_integrity: float = 1.0         # 设施完好度（0~1，战损会压低产出，重建投资可修复）

    # 农业、消费与仓储损耗（预设待校准）
    farm_tfp: float = 1.0
    grain_consumption_per_100_pop: float = 1.0
    warehouse_capacity: float = 1000.0
    spoilage_rate: float = 0.02             # 易腐品周损耗率（预设待校准）
    excess_spoilage_rate: float = 0.10      # 超仓储上限部分的额外损耗率（预设待校准）
    max_agri_tier: int = 4                  # 作物单产与农储技术等级上限

    # 人才与科技（人才仅按自然新增人口比例产出，可买卖/租借，无留学培养）
    base_talent_birth_rate: float = 0.02
    research_efficiency: float = 1.0
    max_tech_tier: int = 4                  # 科技树深度上限
    owned_techs: set[str] = field(default_factory=set)

    # 贸易与金融基础参数
    market_info_level: float = 0.5
    broker_fee_min: float = 0.01
    broker_fee_max: float = 0.05
    min_reserve_ratio: float = 0.20
    underwriting_limit: float = 2000.0
    prior_defaults: int = 0
    can_operate_global_exchange: bool = False     # 仅贸易城邦可开设全图集中交易所
    can_provide_financial_services: bool = False  # 仅金融城邦可提供商业金融服务

    # 军事基础参数（同时兼容单一标量模式与多兵种分档编成模式）
    troops: int = 0
    troops_in_training: int = 0
    committed_troops: int = 0
    combat_power_per_troop: float = 1.0
    military_training_efficiency: float = 1.0
    arms_cost_multiplier: float = 1.0       # 武器/募兵制造成本系数（越低越便宜）
    troop_attrition_multiplier: float = 1.0 # 战损/减员系数（越低伤亡越少）
    max_military_tier: int = 5              # 兵种与武器等级上限（1..10）
    upkeep_per_troop_week: float = 0.1
    # 多兵种扩展（如 archer / shield / cavalry / artillery 四档；为空时 100% 回退单一标量）
    unit_specs: dict[str, UnitTypeSpec] = field(default_factory=dict)
    unit_roster: dict[str, int] = field(default_factory=dict)
    # 按商品细分的易腐损耗覆盖表（未指定的商品回退 spoilage_rate）
    asset_spoilage_overrides: dict[str, float] = field(default_factory=dict)

    def register_unit_spec(self, spec: UnitTypeSpec) -> None:
        self.unit_specs[spec.unit_id] = spec

    def set_unit_count(self, unit_id: str, count: int) -> None:
        cnt = max(0, int(count))
        if cnt == 0:
            self.unit_roster.pop(unit_id, None)
        else:
            self.unit_roster[unit_id] = cnt
        self.troops = sum(self.unit_roster.values())

    def adjust_unit_count(self, unit_id: str, delta: int) -> int:
        cur = int(self.unit_roster.get(unit_id, 0))
        new_cnt = max(0, cur + int(delta))
        self.set_unit_count(unit_id, new_cnt)
        return new_cnt

    def upkeep_breakdown(self, weeks: float = 1.0) -> dict[str, float]:
        """返回各兵种维护费分账明细；未启用多兵种时返回单一 `default` 分项。"""
        if not self.unit_roster:
            return {"default": round(self.troops * self.upkeep_per_troop_week * weeks, 4)}
        out: dict[str, float] = {}
        for uid, cnt in self.unit_roster.items():
            if cnt <= 0:
                continue
            spec = self.unit_specs.get(uid)
            rate = spec.upkeep_per_week if spec is not None else self.upkeep_per_troop_week
            out[uid] = round(cnt * rate * weeks, 4)
        return out

    def total_weekly_upkeep(self, weeks: float = 1.0) -> float:
        """统一周维持费计算：多兵种编成自动按分档加总，单兵种自动回退 troops * upkeep_per_troop_week。"""
        return round(sum(self.upkeep_breakdown(weeks=weeks).values()), 4)

    def upkeep_asset_breakdown(self, weeks: float = 1.0) -> dict[str, float]:
        """汇总全军每周实物维护消耗（例如军粮/饲草/弹药）；未配置 upkeep_inputs 时返回空字典。"""
        if not self.unit_roster or weeks <= 0:
            return {}
        totals: dict[str, float] = {}
        for uid, cnt in self.unit_roster.items():
            if cnt <= 0:
                continue
            spec = self.unit_specs.get(uid)
            if spec is None or not spec.upkeep_inputs:
                continue
            for aid, per_unit in spec.upkeep_inputs.items():
                if per_unit > 0:
                    totals[aid] = round(totals.get(aid, 0.0) + cnt * per_unit * weeks, 4)
        return totals

    def apply_casualties(self, total_casualties: int) -> dict[str, int]:
        """按各兵种人数 × attrition_mult 加权分摊战损到 unit_roster 并同步更新 troops，防止多兵种脱节。"""
        loss_req = max(0, min(self.troops, int(total_casualties)))
        if loss_req <= 0:
            return {}
        if not self.unit_roster:
            self.troops = max(0, self.troops - loss_req)
            return {"default": loss_req}

        weights: dict[str, float] = {}
        for uid, cnt in self.unit_roster.items():
            if cnt <= 0:
                continue
            spec = self.unit_specs.get(uid)
            mult = max(0.05, spec.attrition_mult) if spec is not None else 1.0
            weights[uid] = cnt * mult
        total_w = sum(weights.values())
        if total_w <= 0:
            self.troops = max(0, self.troops - loss_req)
            return {}

        losses: dict[str, int] = {}
        assigned = 0
        ordered = sorted(weights.keys(), key=lambda u: weights[u], reverse=True)
        for uid in ordered:
            share = int(round(loss_req * (weights[uid] / total_w)))
            take = min(self.unit_roster[uid], max(0, share), loss_req - assigned)
            if take > 0:
                losses[uid] = take
                assigned += take
        # 补齐四舍五入残差
        rem = loss_req - assigned
        for uid in ordered:
            if rem <= 0:
                break
            left = self.unit_roster[uid] - losses.get(uid, 0)
            if left > 0:
                add = min(left, rem)
                losses[uid] = losses.get(uid, 0) + add
                rem -= add

        for uid, lost in losses.items():
            new_cnt = self.unit_roster[uid] - lost
            if new_cnt <= 0:
                self.unit_roster.pop(uid, None)
            else:
                self.unit_roster[uid] = new_cnt
        self.troops = sum(self.unit_roster.values())
        return losses

    def total_combat_power(self) -> float:
        """统一总战力计算：多兵种编成自动按各兵种 combat_power 加总，单兵种回退标量。"""
        if not self.unit_roster:
            return round(self.troops * self.combat_power_per_troop, 4)
        total = 0.0
        for uid, cnt in self.unit_roster.items():
            if cnt <= 0:
                continue
            spec = self.unit_specs.get(uid)
            pwr = spec.combat_power if spec is not None else self.combat_power_per_troop
            total += cnt * pwr
        return round(total, 4)

    def spoilage_rate_for(self, asset_id: str) -> float:
        """按商品 ID 返回对应损耗率（优先使用分商品覆盖表，未配置则回退全局 spoilage_rate）。"""
        return float(self.asset_spoilage_overrides.get(str(asset_id), self.spoilage_rate))


@dataclass
class FactualHistoryCounters:
    """客观历史事实计数器（专门用来推导稳定度、厌战度、迁移吸引力与四部门宏观核算）。"""

    cumulative_war_weeks: float = 0.0       # 近期/累计交战周数
    recent_war_casualties: int = 0          # 近期战争伤亡人数
    recent_grain_shortage_ratio: float = 0.0  # 最近一期缺粮比例（0~1）
    # 最近一周四部门流量记录（Y = C + I + G + X - M）
    last_week_investment: float = 0.0       # I：资本/设施维护与新建投资
    last_week_gov_spending: float = 0.0     # G：政府行政与军费支出
    last_week_exports: float = 0.0          # X：对外出口额
    last_week_imports: float = 0.0          # M：对外进口额


@dataclass
class BilateralRelation:
    from_polis: PolisId
    to_polis: PolisId
    military_trust: float = 0.5
    trade_fulfillment: float = 0.5
    financial_credit: float = 0.5
    tech_secrecy: float = 0.5
    tariff_rate: float = 0.0
    transit_permitted: bool = True


@dataclass
class PolisProfile:
    polis_id: PolisId
    display_name: str
    role: str = "generic"
    sovereignty: SovereigntyStatus = SovereigntyStatus.INDEPENDENT
    host_polis_id: PolisId | None = None    # 流亡寄居国或宗主国
    land: LandAllocation = field(default_factory=LandAllocation)
    params: DomainParams = field(default_factory=DomainParams)
    population: PopulationState = field(default_factory=lambda: PopulationState(population=1000, talent=20))
    talent_slots: TalentSlotManager = field(default_factory=TalentSlotManager)
    facts: FactualHistoryCounters = field(default_factory=FactualHistoryCounters)
    # 资产/现金锁定与海外存款（防止重复承诺 & 支持失地流亡）
    locked_cash: Gold = Gold(0)
    overseas_deposits: dict[PolisId, Gold] = field(default_factory=dict)
    locked_assets: dict[AssetId, float] = field(default_factory=dict)


class WorldState:
    def __init__(
        self,
        speed: float = 1.0,
        assets: AssetRegistry | None = None,
    ) -> None:
        self.clock = WorldClock(speed=speed)
        self.assets = assets or default_asset_registry()
        self.accounting = MultiPolisAccounting()
        self.world_map = NumericMap()
        self.profiles: dict[PolisId, PolisProfile] = {}
        self.relations: dict[tuple[PolisId, PolisId], BilateralRelation] = {}

        self._inventory: dict[tuple[PolisId, AssetId], float] = {}
        self._initial_asset_totals: dict[AssetId, float] = {}
        self._system_asset_deltas: dict[AssetId, float] = {}

        # 合同登记表及可见性标签
        self.contracts: dict[ContractId, dict[str, Any]] = {}
        self.contract_visibility: dict[ContractId, Visibility] = {}

    def register_polis(
        self,
        polis_id: str,
        display_name: str,
        role: str = "generic",
        initial_cash: int | float = 0,
        initial_assets: dict[str, int | float] | None = None,
        population: int = 1000,
        talent: int = 20,
        land: LandAllocation | None = None,
        params: DomainParams | None = None,
    ) -> PolisProfile:
        pid = PolisId(polis_id)
        if pid in self.profiles:
            raise ValueError(f"城邦 {pid} 已注册")
        land_obj = land or LandAllocation()
        land_obj.validate()

        gold = to_gold(initial_cash)
        self.accounting.register_polis(str(pid), display_name, initial_cash=float(gold))

        pop_state = PopulationState(population=population, talent=talent)
        profile = PolisProfile(
            polis_id=pid,
            display_name=display_name,
            role=role,
            land=land_obj,
            params=params or DomainParams(),
            population=pop_state,
        )
        self.profiles[pid] = profile

        if initial_assets:
            for raw_aid, raw_qty in initial_assets.items():
                aid = AssetId(raw_aid)
                qty = self.assets.normalize_qty(aid, raw_qty)
                self._inventory[(pid, aid)] = float(qty)
                self._initial_asset_totals[aid] = self._initial_asset_totals.get(aid, 0.0) + float(qty)
        return profile

    def get_relation(self, from_polis: str | PolisId, to_polis: str | PolisId) -> BilateralRelation:
        key = (PolisId(str(from_polis)), PolisId(str(to_polis)))
        if key not in self.relations:
            self.relations[key] = BilateralRelation(from_polis=key[0], to_polis=key[1])
        return self.relations[key]

    def cash_of(self, polis_id: PolisId | str) -> Gold:
        return to_gold(self.accounting.books[str(polis_id)].cash())

    def available_cash_of(self, polis_id: PolisId | str) -> Gold:
        pid = PolisId(str(polis_id))
        return to_gold(max(0, int(self.cash_of(pid)) - int(self.profiles[pid].locked_cash)))

    def asset_of(self, polis_id: PolisId | str, asset_id: AssetId | str) -> float:
        aid = AssetId(str(asset_id))
        self.assets.get(aid)
        return self._inventory.get((PolisId(str(polis_id)), aid), 0.0)

    def available_asset_of(self, polis_id: PolisId | str, asset_id: AssetId | str) -> float:
        pid = PolisId(str(polis_id))
        aid = AssetId(str(asset_id))
        total = self.asset_of(pid, aid)
        locked = self.profiles[pid].locked_assets.get(aid, 0.0)
        return max(0.0, total - locked)

    def _set_asset(self, polis_id: PolisId, asset_id: AssetId, new_qty: float) -> None:
        self._inventory[(polis_id, asset_id)] = float(self.assets.normalize_qty(asset_id, new_qty))

    def _add_system_asset_delta(self, asset_id: AssetId, delta: float) -> None:
        self._system_asset_deltas[asset_id] = self._system_asset_deltas.get(asset_id, 0.0) + float(delta)

    def verify_all_conservation(self) -> tuple[bool, str]:
        acc_ok, acc_msg = self.accounting.verify_world_balance()
        if not acc_ok:
            return False, acc_msg

        asset_issues: list[str] = []
        all_tracked = set(self._initial_asset_totals.keys()) | set(self._system_asset_deltas.keys()) | {
            aid for _, aid in self._inventory.keys()
        }
        for aid in sorted(all_tracked):
            current = sum(qty for (_, a), qty in self._inventory.items() if a == aid)
            expected = self._initial_asset_totals.get(aid, 0.0) + self._system_asset_deltas.get(aid, 0.0)
            if abs(current - expected) > 1e-6:
                asset_issues.append(f"{aid}: 实有 {current} vs 预期 {expected}")

        if asset_issues:
            return False, "实物资产守恒异常: " + "; ".join(asset_issues)
        return True, f"{acc_msg}；实物资产守恒通过（已校验 {len(all_tracked)} 种资产）"
