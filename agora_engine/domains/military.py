"""军事城邦领域模块（Military Polis Domain Module）。

实现发起人设计的四大核心机制：
1. 征兵、训练与周军费维护：从普通人口中征召，受 `military_land` 兵营容量与
   `military_training_efficiency` 训练效率约束，通过 `SettlementBus`（`SystemCashEffect`）结算周维持费。
2. 军备出口、永久军队转让与雇佣/护航/防务合同（第 2.5、4.7 节）：追踪 `committed_troops` 与
   `available_free_troops`，支持硬上限（hard_cap）与软超卖（soft_overcommit）；若多客户同时
   呼救导致兵力缺口，自动触发违约赔偿与军事互信惩罚。
3. 梯度施压与商路行动（第 2.5、4.6 节）：过境通行费征收、选择性扣押货物、劫掠、有限冲突、
   全面战争——明确保留无关双边合同，不粗暴清空全部外交与存量合约。
4. 战争结算引擎：计算战争结局（胜利 / 惨胜 / 僵局 / 战败）、伤亡（`war_casualty_rate_per_week`）、
   设施战损（`war_facility_damage_per_week`）、战费与防守方资产损失；更新双方
   `FactualHistoryCounters`（`cumulative_war_weeks`、`recent_war_casualties`），并在
   `SettlementBus` 上发布唯一权威的 `WarResolved` `WorldEvent`，供金融城邦双向战争险读取。

所有现金与实物资产变更严格通过 `SettlementBus` 执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..core.bus import (
    AssetTransferEffect,
    CashTransferEffect,
    Effect,
    ProduceOrConsumeEffect,
    SettlementBus,
    SettlementResult,
    SystemCashEffect,
    WorldEvent,
)
from ..core.config import WorldConfig
from ..core.metrics import compute_polis_metrics
from ..core.schema import AssetCategory, AssetId, AssetSpec, ContractId, Gold, PolisId, SimTime, Visibility, to_gold
from ..core.world_state import WorldState
from ..models.credit import Claim


WAR_RESOLVED_EVENT = "WarResolved"
MIN_MILITARY_TIER = 1
MAX_MILITARY_TIER = 10


def validate_military_tier(tier: int) -> int:
    if not isinstance(tier, int) or tier < MIN_MILITARY_TIER or tier > MAX_MILITARY_TIER:
        raise ValueError(f"军事等级必须为 {MIN_MILITARY_TIER}..{MAX_MILITARY_TIER} 的整数，收到: {tier}")
    return tier


def tier_combat_multiplier(tier: int) -> float:
    """按数值等级（1..10）平滑放大单兵战力（T1=1.00x, T10=2.35x）。"""
    t = validate_military_tier(tier)
    return round(1.0 + 0.15 * (t - 1), 4)


def tier_cost_multiplier(tier: int) -> float:
    """按数值等级（1..10）平滑放大制造与整训成本（T1=1.00x, T10=2.80x）。"""
    t = validate_military_tier(tier)
    return round(1.0 + 0.20 * (t - 1), 4)


def arms_asset_id_for_tier(tier: int) -> AssetId:
    """T1 复用默认 `arms`，T2..T10 对应 `arms_t{tier}`。"""
    t = validate_military_tier(tier)
    return AssetId("arms") if t == 1 else AssetId(f"arms_t{t}")


class CommitmentMode(str, Enum):
    HARD_CAP = "hard_cap"
    SOFT_OVERCOMMIT = "soft_overcommit"


class MilitaryContractKind(str, Enum):
    ESCORT = "escort"
    MERCENARY = "mercenary"
    DEFENSE_PACT = "defense_pact"


class CoercionLevel(str, Enum):
    TRANSIT_TOLL = "transit_toll"
    SELECTIVE_SEIZURE = "selective_seizure"
    RAID = "raid"
    LIMITED_CONFLICT = "limited_conflict"
    FULL_WAR = "full_war"


class WarOutcome(str, Enum):
    VICTORY = "victory"
    PYRRHIC_VICTORY = "pyrrhic_victory"
    STALEMATE = "stalemate"
    DEFEAT = "defeat"


@dataclass
class MilitaryConfig:
    """军事城邦行为与容量参数（可随模拟校准）。"""

    troops_per_military_land: float = 20.0       # 每单位军事用地承载的兵员上限
    weekly_training_per_land: float = 4.0        # 每单位军事用地每周基础训练毕业人数
    recruitment_cost_per_troop: float = 1.0      # 每名新兵的基础征召与装备费
    war_cost_multiplier: float = 2.0             # 战时军费相对平时维持费的倍率
    defender_home_bonus: float = 1.15            # 防守方本土防御加成
    arms_production_cash_cost: float = 5.0       # 每套军备的制造现金成本
    raid_loot_ratio: float = 0.08                # 劫掠可夺取目标可用现金的比例上限
    raid_facility_damage: float = 0.02           # 单次劫掠造成的设施完好度损耗
    limited_conflict_weeks: float = 1.0          # 有限冲突默认持续周数
    default_breach_penalty_per_troop: float = 4.0  # 违约每缺口 1 名承诺兵力的默认罚金


@dataclass
class MilitaryServiceContract:
    """雇佣、护航或防务保障合同（第 2.5、4.7 节）。"""

    contract_id: ContractId
    provider_id: PolisId
    client_id: PolisId
    kind: MilitaryContractKind
    troops_promised: int
    fee: Gold
    breach_penalty_per_troop: float
    created_at: SimTime
    expires_at: SimTime | None = None
    route: tuple[PolisId, PolisId] | None = None
    visibility: Visibility = Visibility.BILATERAL
    active: bool = True
    troop_tier: int = 1
    called_count: int = 0
    breached_count: int = 0


@dataclass(frozen=True)
class TierUpgradeReport:
    polis_id: PolisId
    previous_tier: int
    new_tier: int
    new_combat_power_per_troop: float
    upgrade_cost: Gold
    settlement: SettlementResult


@dataclass(frozen=True)
class RecruitmentReport:
    polis_id: PolisId
    requested: int
    recruited: int
    troops_in_training: int
    barracks_capacity: int
    recruitment_cost: Gold
    settlement: SettlementResult
    tier: int = 1


@dataclass(frozen=True)
class TrainingReport:
    polis_id: PolisId
    graduated: int
    remaining_in_training: int
    total_troops: int


@dataclass(frozen=True)
class UpkeepReport:
    polis_id: PolisId
    weeks: float
    due_gold: Gold
    paid_gold: Gold
    shortfall_gold: Gold
    settlement: SettlementResult
    breakdown: dict[str, float] = field(default_factory=dict)
    assets_due: dict[str, float] = field(default_factory=dict)
    assets_paid: dict[str, float] = field(default_factory=dict)
    assets_shortfall: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class UnitRecruitmentReport:
    polis_id: PolisId
    unit_id: str
    requested: int
    recruited: int
    cash_spent: Gold
    inputs_consumed: dict[str, float]
    limiting_factor: str  # "ok" | "barracks" | "population" | "cash" | "input:<asset>" | "unknown_unit"
    new_unit_count: int
    total_troops: int


@dataclass(frozen=True)
class AidActivationRow:
    contract_id: ContractId
    client_id: PolisId
    troops_promised: int
    troops_delivered: int
    troop_shortfall: int
    fee_paid: Gold
    breach_penalty_due: Gold
    breach_penalty_paid: Gold
    breach_penalty_unpaid: Gold


@dataclass(frozen=True)
class AidActivationReport:
    provider_id: PolisId
    total_demanded: int
    available_troops: int
    overcommitted: bool
    rows: list[AidActivationRow]
    settlement: SettlementResult


@dataclass(frozen=True)
class CoercionActionReport:
    level: CoercionLevel
    actor_id: PolisId
    target_id: PolisId
    cash_transferred: Gold
    asset_seized: tuple[AssetId, float] | None
    facility_damage: float
    preserved_contract_ids: list[ContractId]
    notes: list[str]
    war_report: WarResolutionReport | None = None


@dataclass(frozen=True)
class WarResolutionReport:
    war_id: str
    attacker_id: PolisId
    defender_id: PolisId
    duration_weeks: float
    outcome: WarOutcome
    attacker_power: float
    defender_power: float
    attacker_casualties: int
    defender_casualties: int
    facility_damage: float
    attacker_facility_damage: float
    defender_asset_loss: float
    attacker_war_cost: Gold
    defender_war_cost: Gold
    reparations_paid: Gold
    bond_actual_payout: float
    event: WorldEvent
    preserved_contract_ids: list[ContractId]
    settlement: SettlementResult


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class MilitaryService:
    """军事城邦核心服务：征兵训练、军备/佣兵合同、梯度施压与战争结算。"""

    def __init__(
        self,
        state: WorldState,
        bus: SettlementBus,
        world_config: WorldConfig | None = None,
        military_config: MilitaryConfig | None = None,
    ) -> None:
        self.state = state
        self.bus = bus
        self.world_config = world_config or WorldConfig()
        self.config = military_config or MilitaryConfig()
        self.service_contracts: dict[ContractId, MilitaryServiceContract] = {}
        self.troop_tiers: dict[PolisId, int] = {}
        self._training_tiers: dict[PolisId, int] = {}
        self._base_combat_power: dict[PolisId, float] = {}
        self._tx_seq: int = 0

    def _next_tx(self, prefix: str) -> str:
        self._tx_seq += 1
        return f"mil:{prefix}:{self._tx_seq}"

    def _ensure_arms_asset(self, tier: int) -> AssetId:
        aid = arms_asset_id_for_tier(tier)
        try:
            self.state.assets.get(aid)
        except KeyError:
            self.state.assets.register(
                AssetSpec(aid, f"T{tier}军备", AssetCategory.EQUIPMENT, "套", indivisible=True)
            )
        return aid

    def _base_power_of(self, pid: PolisId) -> float:
        if pid not in self._base_combat_power:
            self._base_combat_power[pid] = self.state.profiles[pid].params.combat_power_per_troop
        return self._base_combat_power[pid]

    def get_troop_tier(self, polis_id: PolisId | str) -> int:
        return self.troop_tiers.get(PolisId(str(polis_id)), 1)

    def upgrade_troop_tier(
        self,
        polis_id: PolisId | str,
        target_tier: int,
        tx_id: str | None = None,
    ) -> TierUpgradeReport:
        """将本国现役部队整训升级至指定数值等级（1..10），受 `max_military_tier` 与 `arms_cost_multiplier` 约束。"""
        tier = validate_military_tier(target_tier)
        pid = PolisId(str(polis_id))
        p = self.state.profiles[pid].params
        if tier > p.max_military_tier:
            raise ValueError(f"{pid} 军事等级上限为 {p.max_military_tier}，无法自行升级至 Tier {tier}")

        prev_tier = self.get_troop_tier(pid)
        base_power = self._base_power_of(pid)
        cost = (
            to_gold(
                max(1, p.troops)
                * self.config.recruitment_cost_per_troop
                * max(0.0, tier_cost_multiplier(tier) - tier_cost_multiplier(prev_tier))
                * p.arms_cost_multiplier
            )
            if tier > prev_tier
            else Gold(0)
        )
        effects: list[Effect] = []
        if int(cost) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=tx_id or self._next_tx(f"upgrade_tier:{pid}:t{tier}"),
                    polis_id=pid,
                    delta=-int(cost),
                    reason=f"部队整训升级至 Tier {tier}",
                )
            )
        res = self.bus.apply_effects(effects)
        self.troop_tiers[pid] = tier
        p.combat_power_per_troop = round(base_power * tier_combat_multiplier(tier), 4)
        return TierUpgradeReport(
            polis_id=pid,
            previous_tier=prev_tier,
            new_tier=tier,
            new_combat_power_per_troop=p.combat_power_per_troop,
            upgrade_cost=cost,
            settlement=res,
        )

    # ------------------------------------------------------------------
    # 1. 征兵、训练与周维持费
    # ------------------------------------------------------------------

    def barracks_capacity(self, polis_id: PolisId | str) -> int:
        pid = PolisId(str(polis_id))
        prof = self.state.profiles[pid]
        return int(prof.land.military_land * self.config.troops_per_military_land)

    def available_free_troops(self, polis_id: PolisId | str) -> int:
        pid = PolisId(str(polis_id))
        p = self.state.profiles[pid].params
        return max(0, p.troops - p.committed_troops)

    def recruit_troops(
        self,
        polis_id: PolisId | str,
        count: int,
        arms_per_troop: int = 0,
        tier: int = 1,
        tx_id: str | None = None,
    ) -> RecruitmentReport:
        """从普通人口征兵进入训练队列，受军事用地兵营容量、等级上限、普通人口余量与现金/军备约束。"""
        if count < 0:
            raise ValueError(f"征兵人数不能为负: {count}")
        t = validate_military_tier(tier)
        pid = PolisId(str(polis_id))
        prof = self.state.profiles[pid]
        p = prof.params
        pop = prof.population
        if t > p.max_military_tier:
            raise ValueError(f"{pid} 军事等级上限为 {p.max_military_tier}，无法自行征训 Tier {t} 部队")

        cap = self.barracks_capacity(pid)
        free_barracks = max(0, cap - (p.troops + p.troops_in_training))
        free_manpower = max(0, pop.ordinary_population - p.troops - p.troops_in_training)
        recruited = min(count, free_barracks, free_manpower)

        # 若要求配备军备，受对应等级可用军备库存约束
        arms_aid = self._ensure_arms_asset(t) if arms_per_troop > 0 else AssetId("arms")
        if arms_per_troop > 0 and recruited > 0:
            avail_arms = int(self.state.available_asset_of(pid, arms_aid))
            recruited = min(recruited, avail_arms // arms_per_troop)

        # 受可用现金约束（叠加等级成本倍率与本国 arms_cost_multiplier）
        unit_cost = self.config.recruitment_cost_per_troop * tier_cost_multiplier(t) * p.arms_cost_multiplier
        if unit_cost > 0 and recruited > 0:
            avail_cash = int(self.state.available_cash_of(pid))
            max_affordable = int(avail_cash // unit_cost)
            recruited = min(recruited, max_affordable)

        cost = to_gold(recruited * unit_cost) if recruited > 0 else Gold(0)
        effects: list[Effect] = []
        base_tx = tx_id or self._next_tx(f"recruit:{pid}")
        if int(cost) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=f"{base_tx}:cash",
                    polis_id=pid,
                    delta=-int(cost),
                    reason=f"征兵 {recruited} 人（Tier {t}）装备与动员费",
                )
            )
        if arms_per_troop > 0 and recruited > 0:
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=f"{base_tx}:arms",
                    polis_id=pid,
                    asset_id=arms_aid,
                    delta=-float(recruited * arms_per_troop),
                    reason=f"征兵 {recruited} 人配发 {arms_aid}",
                )
            )

        res = self.bus.apply_effects(effects)
        p.troops_in_training += recruited
        if recruited > 0:
            self._training_tiers[pid] = max(self._training_tiers.get(pid, 1), t)
        return RecruitmentReport(
            polis_id=pid,
            requested=count,
            recruited=recruited,
            troops_in_training=p.troops_in_training,
            barracks_capacity=cap,
            recruitment_cost=cost,
            settlement=res,
            tier=t,
        )

    def advance_training(self, polis_id: PolisId | str, weeks: float = 1.0) -> TrainingReport:
        """按军事用地规模与 `military_training_efficiency` 推进训练，将新兵转化为现役部队。"""
        if weeks < 0:
            raise ValueError("训练周数不能为负")
        pid = PolisId(str(polis_id))
        prof = self.state.profiles[pid]
        p = prof.params

        throughput = int(
            round(
                prof.land.military_land
                * self.config.weekly_training_per_land
                * max(0.0, p.military_training_efficiency)
                * weeks
            )
        )
        graduated = min(p.troops_in_training, max(0, throughput))
        if graduated > 0:
            train_tier = self._training_tiers.get(pid, self.get_troop_tier(pid))
            if train_tier != self.get_troop_tier(pid):
                base_power = self._base_power_of(pid)
                old_total = p.troops * p.combat_power_per_troop
                new_power = base_power * tier_combat_multiplier(train_tier)
                p.combat_power_per_troop = round((old_total + graduated * new_power) / max(1, p.troops + graduated), 4)
                self.troop_tiers[pid] = max(self.get_troop_tier(pid), train_tier)
        p.troops_in_training -= graduated
        p.troops += graduated
        if p.troops_in_training == 0:
            self._training_tiers.pop(pid, None)
        return TrainingReport(
            polis_id=pid,
            graduated=graduated,
            remaining_in_training=p.troops_in_training,
            total_troops=p.troops,
        )

    def pay_weekly_upkeep(
        self,
        polis_id: PolisId | str,
        weeks: float = 1.0,
        tx_id: str | None = None,
    ) -> UpkeepReport:
        """通过 `SettlementBus` (`SystemCashEffect`) 结算现役部队周维持费。"""
        if weeks < 0:
            raise ValueError("维持费周数不能为负")
        pid = PolisId(str(polis_id))
        p = self.state.profiles[pid].params
        breakdown = p.upkeep_breakdown(weeks=weeks)
        due = to_gold(sum(breakdown.values()))
        avail_cash = int(self.state.cash_of(pid))
        paid = to_gold(min(int(due), max(0, avail_cash)))
        shortfall = to_gold(max(0, int(due) - int(paid)))

        assets_due = p.upkeep_asset_breakdown(weeks=weeks)
        assets_paid: dict[str, float] = {}
        assets_shortfall: dict[str, float] = {}

        base_tx = tx_id or self._next_tx(f"upkeep:{pid}")
        effects: list[Effect] = []
        if int(paid) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=base_tx,
                    polis_id=pid,
                    delta=-int(paid),
                    reason=f"军队维持费（{p.troops} 兵，分档 {len(breakdown)} 类 × {weeks:g} 周）",
                )
            )
        for aid, req_q in assets_due.items():
            if req_q <= 0:
                continue
            avail_q = max(0.0, float(self.state.available_asset_of(pid, aid)))
            pay_q = round(min(req_q, avail_q), 4)
            sf_q = round(max(0.0, req_q - pay_q), 4)
            if pay_q > 0:
                assets_paid[aid] = pay_q
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=f"{base_tx}:asset:{aid}",
                        polis_id=pid,
                        asset_id=AssetId(aid),
                        delta=-pay_q,
                        reason=f"军队实物维护（{aid} x{pay_q}，{weeks:g} 周）",
                    )
                )
            if sf_q > 0:
                assets_shortfall[aid] = sf_q

        res = self.bus.apply_effects(effects)
        return UpkeepReport(
            polis_id=pid,
            weeks=weeks,
            due_gold=due,
            paid_gold=paid,
            shortfall_gold=shortfall,
            settlement=res,
            breakdown=breakdown,
            assets_due=assets_due,
            assets_paid=assets_paid,
            assets_shortfall=assets_shortfall,
        )

    def recruit_unit(
        self,
        polis_id: PolisId | str,
        unit_id: str,
        count: int,
        *,
        strict: bool = True,
        tx_prefix: str | None = None,
    ) -> UnitRecruitmentReport:
        """按 UnitTypeSpec 原生一键原子募兵（同时校验并扣减金饷 + 实物装备/马匹 + 人口 + 兵营容量）。

        strict=True 时任一项不足直接整笔拦截、零扣减，防止战时补员超支。
        """
        pid = PolisId(str(polis_id))
        prof = self.state.profiles[pid]
        p = prof.params
        spec = p.unit_specs.get(str(unit_id))
        if spec is None or count <= 0:
            return UnitRecruitmentReport(
                pid, str(unit_id), int(count), 0, Gold(0), {}, "unknown_unit" if spec is None else "ok",
                int(p.unit_roster.get(str(unit_id), 0)), p.troops
            )

        want = int(count)
        max_n = want
        limiting = "ok"

        # 1) 兵营容量
        free_barracks = max(0, self.barracks_capacity(pid) - (p.troops + p.troops_in_training))
        if free_barracks < max_n:
            max_n = free_barracks
            limiting = "barracks"

        # 2) 可征召普通人口
        free_pop = max(0, prof.population.ordinary_population - (p.troops + p.troops_in_training))
        if free_pop < max_n:
            max_n = free_pop
            limiting = "population"

        # 3) 现金成本（乘以本城邦 arms_cost_multiplier）
        unit_cash = max(0.0, spec.recruit_cash_cost * p.arms_cost_multiplier)
        if unit_cash > 0:
            avail_cash = max(0.0, float(self.state.available_cash_of(pid)))
            cash_cap = int(avail_cash // unit_cash)
            if cash_cap < max_n:
                max_n = cash_cap
                limiting = "cash"

        # 4) 实物装备/坐骑投入
        for aid, per_u in spec.recruit_inputs.items():
            if per_u <= 0:
                continue
            avail_q = max(0.0, float(self.state.available_asset_of(pid, aid)))
            cap = int(avail_q // per_u)
            if cap < max_n:
                max_n = cap
                limiting = f"input:{aid}"

        if max_n <= 0 or (strict and max_n < want):
            return UnitRecruitmentReport(
                pid, spec.unit_id, want, 0, Gold(0), {}, limiting,
                int(p.unit_roster.get(spec.unit_id, 0)), p.troops
            )

        base_tx = tx_prefix or self._next_tx(f"recunit:{pid}:{spec.unit_id}")
        effects: list[Effect] = []
        cash_spent = to_gold(unit_cash * max_n)
        if int(cash_spent) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=f"{base_tx}:cash",
                    polis_id=pid,
                    delta=-int(cash_spent),
                    reason=f"多兵种募兵[{spec.display_name}] x{max_n}",
                )
            )
        consumed: dict[str, float] = {}
        for aid, per_u in spec.recruit_inputs.items():
            if per_u <= 0:
                continue
            used = round(per_u * max_n, 4)
            consumed[aid] = used
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=f"{base_tx}:in:{aid}",
                    polis_id=pid,
                    asset_id=AssetId(aid),
                    delta=-used,
                    reason=f"多兵种募兵[{spec.display_name}] 消耗 {aid}x{used}",
                )
            )
        if effects:
            self.bus.apply_effects(effects)

        new_cnt = p.adjust_unit_count(spec.unit_id, max_n)
        return UnitRecruitmentReport(
            pid, spec.unit_id, want, max_n, cash_spent, consumed, limiting, new_cnt, p.troops
        )

    # ------------------------------------------------------------------
    # 2. 军备生产/出口、永久军队转让与雇佣/护航合同
    # ------------------------------------------------------------------

    def produce_arms(
        self,
        polis_id: PolisId | str,
        qty: int,
        iron_per_arm: int = 1,
        coal_per_arm: int = 1,
        tier: int = 1,
        tx_prefix: str | None = None,
    ) -> SettlementResult:
        """按等级（1..10）制造军备：受 `max_military_tier` 与 `arms_cost_multiplier` 约束，经 SettlementBus 入账。"""
        if qty <= 0:
            raise ValueError("军备生产数量必须为正整数")
        t = validate_military_tier(tier)
        pid = PolisId(str(polis_id))
        p = self.state.profiles[pid].params
        if t > p.max_military_tier:
            raise ValueError(f"{pid} 军事等级上限为 {p.max_military_tier}，无法自行制造 Tier {t} 军备")

        arms_aid = self._ensure_arms_asset(t)
        base_tx = tx_prefix or self._next_tx(f"prod_arms:{pid}:t{t}")
        cash_cost = to_gold(qty * self.config.arms_production_cash_cost * tier_cost_multiplier(t) * p.arms_cost_multiplier)
        effects: list[Effect] = []
        if int(cash_cost) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=f"{base_tx}:cash",
                    polis_id=pid,
                    delta=-int(cash_cost),
                    reason=f"制造 {qty} 套 Tier {t} 军备工费",
                )
            )
        if iron_per_arm > 0:
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=f"{base_tx}:iron",
                    polis_id=pid,
                    asset_id=AssetId("iron"),
                    delta=-float(qty * iron_per_arm),
                    reason=f"制造 {qty} 套 Tier {t} 军备耗铁",
                )
            )
        if coal_per_arm > 0:
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=f"{base_tx}:coal",
                    polis_id=pid,
                    asset_id=AssetId("coal"),
                    delta=-float(qty * coal_per_arm),
                    reason=f"制造 {qty} 套 Tier {t} 军备耗煤",
                )
            )
        effects.append(
            ProduceOrConsumeEffect(
                tx_id=f"{base_tx}:arms",
                polis_id=pid,
                asset_id=arms_aid,
                delta=float(qty),
                reason=f"产出 {qty} 套 {arms_aid}",
            )
        )
        return self.bus.apply_effects(effects)

    def export_arms(
        self,
        seller_id: PolisId | str,
        buyer_id: PolisId | str,
        qty: int,
        unit_price: float,
        tier: int = 1,
        tx_prefix: str | None = None,
    ) -> SettlementResult:
        """对外出口任意等级军备（允许低等级上限城邦向高等级城邦采购高等级军备），经 SettlementBus 原子交割。"""
        if qty <= 0 or unit_price < 0:
            raise ValueError("出口数量必须为正且单价不能为负")
        t = validate_military_tier(tier)
        arms_aid = self._ensure_arms_asset(t)
        sid = PolisId(str(seller_id))
        bid = PolisId(str(buyer_id))
        if self.state.available_asset_of(sid, arms_aid) + 1e-9 < qty:
            raise ValueError(f"{sid} 可用 {arms_aid} 不足：需要 {qty}，可用 {self.state.available_asset_of(sid, arms_aid)}")
        total_price = to_gold(qty * unit_price)
        if int(self.state.available_cash_of(bid)) < int(total_price):
            raise ValueError(f"{bid} 可用现金不足：需要 {int(total_price)}，可用 {int(self.state.available_cash_of(bid))}")

        base_tx = tx_prefix or self._next_tx(f"export_arms:{sid}:{bid}:t{t}")
        effects: list[Effect] = [
            CashTransferEffect(
                tx_id=f"{base_tx}:cash",
                payer_id=bid,
                payee_id=sid,
                amount=total_price,
                reason=f"Tier {t} 军备出口货款（{qty} 套）",
            ),
            AssetTransferEffect(
                tx_id=f"{base_tx}:arms",
                sender_id=sid,
                receiver_id=bid,
                asset_id=arms_aid,
                qty=float(qty),
                reason=f"Tier {t} 军备出口交付（{qty} 套）",
            ),
        ]
        res = self.bus.apply_effects(effects)
        self.state.profiles[sid].facts.last_week_exports += float(total_price)
        self.state.profiles[bid].facts.last_week_imports += float(total_price)
        return res

    def transfer_troops_permanently(
        self,
        seller_id: PolisId | str,
        buyer_id: PolisId | str,
        troop_count: int,
        total_fee: int | float,
        enforce_buyer_capacity: bool = True,
        tx_id: str | None = None,
    ) -> SettlementResult:
        """永久转让成建制部队（允许买方购入高于自身 `max_military_tier` 的精锐部队），并加权融合单兵战力。"""
        if troop_count <= 0:
            raise ValueError("转让兵力数量必须为正整数")
        if total_fee < 0:
            raise ValueError("转让费用不能为负")
        sid = PolisId(str(seller_id))
        bid = PolisId(str(buyer_id))
        s_prof = self.state.profiles[sid]
        b_prof = self.state.profiles[bid]

        free = self.available_free_troops(sid)
        if troop_count > free:
            raise ValueError(f"{sid} 可用自由兵力不足：需转让 {troop_count}，当前自由兵力 {free}")
        if s_prof.population.ordinary_population < troop_count:
            raise ValueError(f"{sid} 普通人口不足以支持永久转让 {troop_count} 名士兵")
        if enforce_buyer_capacity:
            b_cap = self.barracks_capacity(bid)
            if b_prof.params.troops + b_prof.params.troops_in_training + troop_count > b_cap:
                raise ValueError(f"{bid} 兵营容量不足：上限 {b_cap}")

        fee_gold = to_gold(total_fee)
        if int(self.state.available_cash_of(bid)) < int(fee_gold):
            raise ValueError(f"{bid} 可用现金不足：需要 {int(fee_gold)}")

        effects: list[Effect] = []
        if int(fee_gold) > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=tx_id or self._next_tx(f"troop_xfer:{sid}:{bid}"),
                    payer_id=bid,
                    payee_id=sid,
                    amount=fee_gold,
                    reason=f"永久军队转让（{troop_count} 兵）",
                )
            )
        res = self.bus.apply_effects(effects)
        old_b_troops = b_prof.params.troops
        old_b_power = b_prof.params.combat_power_per_troop
        s_power = s_prof.params.combat_power_per_troop

        s_prof.params.troops -= troop_count
        s_prof.population.population -= troop_count
        b_prof.params.troops += troop_count
        b_prof.population.population += troop_count
        b_prof.params.combat_power_per_troop = round(
            (old_b_troops * old_b_power + troop_count * s_power) / max(1, b_prof.params.troops),
            4,
        )
        s_prof.facts.last_week_exports += float(fee_gold)
        b_prof.facts.last_week_imports += float(fee_gold)
        return res

    def sign_service_contract(
        self,
        contract_id: str | ContractId,
        provider_id: PolisId | str,
        client_id: PolisId | str,
        kind: MilitaryContractKind,
        troops_promised: int,
        fee: int | float,
        mode: CommitmentMode = CommitmentMode.HARD_CAP,
        breach_penalty_per_troop: float | None = None,
        duration_seconds: float | None = None,
        route: tuple[PolisId | str, PolisId | str] | None = None,
        troop_tier: int | None = None,
        visibility: Visibility = Visibility.BILATERAL,
    ) -> MilitaryServiceContract:
        """签署雇佣、护航或防务保障合同（客户可雇佣高于自身等级上限的精锐佣兵/护航部队）。"""
        if troops_promised <= 0:
            raise ValueError("承诺兵力必须为正整数")
        cid = ContractId(str(contract_id))
        if cid in self.service_contracts:
            raise ValueError(f"军事服务合同 {cid} 已存在")

        pid = PolisId(str(provider_id))
        clid = PolisId(str(client_id))
        p = self.state.profiles[pid].params
        resolved_tier = validate_military_tier(troop_tier) if troop_tier is not None else self.get_troop_tier(pid)
        if resolved_tier > p.max_military_tier:
            raise ValueError(f"{pid} 军事等级上限为 {p.max_military_tier}，无法承接 Tier {resolved_tier} 军事合同")

        if mode == CommitmentMode.HARD_CAP and p.committed_troops + troops_promised > p.troops:
            raise ValueError(
                f"{pid} 处于硬上限模式，可用自由兵力不足："
                f"现役 {p.troops}，已承诺 {p.committed_troops}，本次请求 {troops_promised}"
            )

        now = SimTime(self.state.clock.now)
        expires = SimTime(self.state.clock.now + duration_seconds) if duration_seconds is not None else None
        norm_route = (PolisId(str(route[0])), PolisId(str(route[1]))) if route is not None else None
        penalty_rate = (
            self.config.default_breach_penalty_per_troop
            if breach_penalty_per_troop is None
            else float(breach_penalty_per_troop)
        )

        contract = MilitaryServiceContract(
            contract_id=cid,
            provider_id=pid,
            client_id=clid,
            kind=kind,
            troops_promised=troops_promised,
            fee=to_gold(fee),
            breach_penalty_per_troop=penalty_rate,
            created_at=now,
            expires_at=expires,
            route=norm_route,
            visibility=visibility,
            troop_tier=resolved_tier,
        )
        p.committed_troops += troops_promised
        self.service_contracts[cid] = contract
        self.state.contracts[cid] = {
            "domain": "military",
            "kind": kind.value,
            "provider_id": str(pid),
            "client_id": str(clid),
            "troops_promised": troops_promised,
            "troop_tier": resolved_tier,
            "fee": int(contract.fee),
            "mode": mode.value,
            "active": True,
        }
        self.state.contract_visibility[cid] = visibility
        return contract

    def contract_combat_power(self, contract_id: str | ContractId) -> float:
        """计算某份雇佣/护航/防务合同可提供的有效战力（受供应方单兵基数与合同部队等级加成）。"""
        c = self.service_contracts[ContractId(str(contract_id))]
        base_power = self._base_power_of(c.provider_id)
        return round(c.troops_promised * base_power * tier_combat_multiplier(c.troop_tier), 2)

    def release_service_contract(self, contract_id: str | ContractId) -> MilitaryServiceContract:
        """到期或解除军事服务合同，释放对应的 `committed_troops`。"""
        cid = ContractId(str(contract_id))
        contract = self.service_contracts[cid]
        if contract.active:
            p = self.state.profiles[contract.provider_id].params
            p.committed_troops = max(0, p.committed_troops - contract.troops_promised)
            contract.active = False
            if cid in self.state.contracts:
                self.state.contracts[cid]["active"] = False
        return contract

    def activate_service_contracts(
        self,
        provider_id: PolisId | str,
        contract_ids: list[str | ContractId],
        tx_prefix: str | None = None,
    ) -> AidActivationReport:
        """同时激活一份或多份防务/雇佣/护航合同（检验软超卖在多方同时呼救时的违约暴露）。

        - 若总需求兵力 <= 供应方现役兵力：全部履约，客户支付合同费用，提升军事互信。
        - 若总需求兵力 > 供应方现役兵力：按承诺比例对称分配现役兵力，未满足的缺口触发
          违约赔付（若现金不足自动经 `settle_claims_with_liquidation` 按比例清算），并扣减军事互信。
        """
        pid = PolisId(str(provider_id))
        contracts = [self.service_contracts[ContractId(str(cid))] for cid in contract_ids]
        for c in contracts:
            if c.provider_id != pid:
                raise ValueError(f"合同 {c.contract_id} 的供应方为 {c.provider_id}，并非 {pid}")
            if not c.active:
                raise ValueError(f"合同 {c.contract_id} 已失效")

        avail_troops = self.state.profiles[pid].params.troops
        total_demanded = sum(c.troops_promised for c in contracts)
        overcommitted = total_demanded > avail_troops
        base_tx = tx_prefix or self._next_tx(f"aid:{pid}")

        # 1) 计算每份合同实际交付兵力（对称按比例分配）
        delivered_map: dict[ContractId, int] = {}
        if not overcommitted:
            for c in contracts:
                delivered_map[c.contract_id] = c.troops_promised
        else:
            for c in contracts:
                delivered_map[c.contract_id] = int(avail_troops * c.troops_promised / max(1, total_demanded))

        # 2) 先结算履约部分的客户付费，再统一清算违约赔付
        fee_effects: list[Effect] = []
        penalty_claims: list[Claim] = []
        fee_paid_map: dict[ContractId, Gold] = {}
        penalty_due_map: dict[ContractId, Gold] = {}

        for c in contracts:
            c.called_count += 1
            delivered = delivered_map[c.contract_id]
            shortfall = c.troops_promised - delivered

            if shortfall == 0:
                client_cash = int(self.state.cash_of(c.client_id))
                payable = to_gold(min(int(c.fee), max(0, client_cash)))
                fee_paid_map[c.contract_id] = payable
                penalty_due_map[c.contract_id] = Gold(0)
                if int(payable) > 0:
                    fee_effects.append(
                        CashTransferEffect(
                            tx_id=f"{base_tx}:fee:{c.contract_id}",
                            payer_id=c.client_id,
                            payee_id=pid,
                            amount=payable,
                            reason=f"军事合同履约付费 ({c.contract_id})",
                        )
                    )
                rel = self.state.get_relation(c.client_id, pid)
                rel.military_trust = _clamp(rel.military_trust + 0.05, 0.0, 1.0)
            else:
                c.breached_count += 1
                fee_paid_map[c.contract_id] = Gold(0)
                pen = to_gold(shortfall * c.breach_penalty_per_troop)
                penalty_due_map[c.contract_id] = pen
                if int(pen) > 0:
                    penalty_claims.append(
                        Claim(
                            claim_id=str(c.contract_id),
                            creditor_id=str(c.client_id),
                            amount=int(pen),
                            priority=1,
                        )
                    )
                rel = self.state.get_relation(c.client_id, pid)
                breach_ratio = shortfall / max(1, c.troops_promised)
                rel.military_trust = _clamp(rel.military_trust - 0.25 * breach_ratio, 0.0, 1.0)

        fee_res = self.bus.apply_effects(fee_effects)
        alloc: dict[str, dict[str, int]] = {}
        pen_res = SettlementResult(applied_count=0, skipped_idempotent=0)
        if penalty_claims:
            alloc, pen_res = self.bus.settle_claims_with_liquidation(
                payer_id=pid,
                claims=penalty_claims,
                tx_prefix=f"{base_tx}:breach",
                reason="军事软超卖违约赔偿",
            )

        rows: list[AidActivationRow] = []
        for c in contracts:
            delivered = delivered_map[c.contract_id]
            shortfall = c.troops_promised - delivered
            cid_str = str(c.contract_id)
            paid_pen = to_gold(alloc[cid_str]["paid"]) if cid_str in alloc else Gold(0)
            unpaid_pen = to_gold(alloc[cid_str]["unpaid"]) if cid_str in alloc else Gold(0)
            rows.append(
                AidActivationRow(
                    contract_id=c.contract_id,
                    client_id=c.client_id,
                    troops_promised=c.troops_promised,
                    troops_delivered=delivered,
                    troop_shortfall=shortfall,
                    fee_paid=fee_paid_map[c.contract_id],
                    breach_penalty_due=penalty_due_map[c.contract_id],
                    breach_penalty_paid=paid_pen,
                    breach_penalty_unpaid=unpaid_pen,
                )
            )

        combined = SettlementResult(
            applied_count=fee_res.applied_count + pen_res.applied_count,
            skipped_idempotent=fee_res.skipped_idempotent + pen_res.skipped_idempotent,
            notes=fee_res.notes + pen_res.notes,
        )
        return AidActivationReport(
            provider_id=pid,
            total_demanded=total_demanded,
            available_troops=avail_troops,
            overcommitted=overcommitted,
            rows=rows,
            settlement=combined,
        )

    # ------------------------------------------------------------------
    # 3. 梯度施压与商路行动（保留无关双边合同）
    # ------------------------------------------------------------------

    def _preserved_bilateral_contracts(self, a: PolisId, b: PolisId) -> list[ContractId]:
        """列出双方之间及外部仍然存续、未被本次军事/施压行动抹除的合同。"""
        preserved: list[ContractId] = []
        for cid, meta in self.state.contracts.items():
            if meta.get("active", True):
                preserved.append(cid)
        return preserved

    def set_route_control_policy(
        self,
        controller_id: PolisId | str,
        origin: PolisId | str,
        destination: PolisId | str,
        toll_per_unit: float | None = None,
        embargoed: bool | None = None,
        bidirectional: bool = False,
    ) -> None:
        """商路控制方调整通行费或禁运状态，仅影响目标商路，不清空其他双边合同。"""
        ctrl = PolisId(str(controller_id))
        edge = self.state.world_map.get_route(origin, destination)
        if edge.controller_id != ctrl:
            raise PermissionError(f"{ctrl} 并非商路 {origin}->{destination} 的控制方（当前控制方: {edge.controller_id}）")
        if toll_per_unit is not None:
            if toll_per_unit < 0:
                raise ValueError("通行费不能为负")
            edge.toll_per_unit = float(toll_per_unit)
        if embargoed is not None:
            edge.embargoed = bool(embargoed)
        if bidirectional:
            rev = self.state.world_map.get_route(destination, origin)
            if rev.controller_id == ctrl:
                if toll_per_unit is not None:
                    rev.toll_per_unit = float(toll_per_unit)
                if embargoed is not None:
                    rev.embargoed = bool(embargoed)

    def execute_coercion_action(
        self,
        level: CoercionLevel,
        actor_id: PolisId | str,
        target_id: PolisId | str,
        *,
        route: tuple[PolisId | str, PolisId | str] | None = None,
        asset_id: AssetId | str | None = None,
        qty: float = 0.0,
        duration_weeks: float | None = None,
        war_bond_due: float = 0.0,
        tx_prefix: str | None = None,
    ) -> CoercionActionReport:
        """执行梯度施压与商路行动（过境收费 / 选择性扣押 / 劫掠 / 有限冲突 / 全面战争）。

        核心规则（第 4.6 节）：除明确触发的战时/商路行动外，绝不清空双边存量金融、科技或贸易合同。
        """
        aid = PolisId(str(actor_id))
        tid = PolisId(str(target_id))
        base_tx = tx_prefix or self._next_tx(f"coerce:{level.value}:{aid}:{tid}")
        notes: list[str] = []

        if level == CoercionLevel.TRANSIT_TOLL:
            if route is None:
                raise ValueError("过境收费行动必须指定 route")
            edge = self.state.world_map.get_route(route[0], route[1])
            if edge.controller_id != aid:
                raise PermissionError(f"{aid} 不是商路 {edge.origin}->{edge.destination} 的控制方")
            toll_due = to_gold(edge.toll_per_unit * max(0.0, qty))
            payable = to_gold(min(int(toll_due), int(self.state.cash_of(tid))))
            if int(payable) > 0:
                self.bus.apply_effects(
                    [
                        CashTransferEffect(
                            tx_id=f"{base_tx}:toll",
                            payer_id=tid,
                            payee_id=aid,
                            amount=payable,
                            reason=f"商路 {edge.origin}->{edge.destination} 过境通行费",
                        )
                    ]
                )
            notes.append(f"征收过境通行费 {int(payable)} 金币（商路 {edge.origin}->{edge.destination}）")
            return CoercionActionReport(
                level=level,
                actor_id=aid,
                target_id=tid,
                cash_transferred=payable,
                asset_seized=None,
                facility_damage=0.0,
                preserved_contract_ids=self._preserved_bilateral_contracts(aid, tid),
                notes=notes,
            )

        if level == CoercionLevel.SELECTIVE_SEIZURE:
            if asset_id is None or qty <= 0:
                raise ValueError("选择性扣押必须指定 asset_id 与正数 qty")
            target_asset = AssetId(str(asset_id))
            avail = self.state.asset_of(tid, target_asset)
            seized = min(avail, float(self.state.assets.normalize_qty(target_asset, qty)))
            if seized > 0:
                self.bus.apply_effects(
                    [
                        AssetTransferEffect(
                            tx_id=f"{base_tx}:seize",
                            sender_id=tid,
                            receiver_id=aid,
                            asset_id=target_asset,
                            qty=seized,
                            reason=f"选择性扣押 {target_asset}",
                        )
                    ]
                )
            rel = self.state.get_relation(tid, aid)
            rel.trade_fulfillment = _clamp(rel.trade_fulfillment - 0.12, 0.0, 1.0)
            rel.military_trust = _clamp(rel.military_trust - 0.08, 0.0, 1.0)
            notes.append(f"选择性扣押 {tid} 的 {seized:g} 单位 {target_asset}，其余双边合同继续有效")
            return CoercionActionReport(
                level=level,
                actor_id=aid,
                target_id=tid,
                cash_transferred=Gold(0),
                asset_seized=(target_asset, seized),
                facility_damage=0.0,
                preserved_contract_ids=self._preserved_bilateral_contracts(aid, tid),
                notes=notes,
            )

        if level == CoercionLevel.RAID:
            loot_cash = to_gold(int(self.state.available_cash_of(tid)) * self.config.raid_loot_ratio)
            effects: list[Effect] = []
            if int(loot_cash) > 0:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{base_tx}:raid_cash",
                        payer_id=tid,
                        payee_id=aid,
                        amount=loot_cash,
                        reason="武装劫掠战利品",
                    )
                )
            seized_tuple: tuple[AssetId, float] | None = None
            if asset_id is not None and qty > 0:
                raid_asset = AssetId(str(asset_id))
                seized = min(self.state.asset_of(tid, raid_asset), float(self.state.assets.normalize_qty(raid_asset, qty)))
                if seized > 0:
                    effects.append(
                        AssetTransferEffect(
                            tx_id=f"{base_tx}:raid_asset",
                            sender_id=tid,
                            receiver_id=aid,
                            asset_id=raid_asset,
                            qty=seized,
                            reason=f"武装劫掠物资 {raid_asset}",
                        )
                    )
                    seized_tuple = (raid_asset, seized)
            self.bus.apply_effects(effects)

            t_prof = self.state.profiles[tid]
            dmg = min(t_prof.params.facility_integrity, self.config.raid_facility_damage)
            t_prof.params.facility_integrity = _clamp(t_prof.params.facility_integrity - dmg, 0.0, 1.0)
            rel = self.state.get_relation(tid, aid)
            rel.military_trust = _clamp(rel.military_trust - 0.18, 0.0, 1.0)
            notes.append(f"劫掠 {tid}：夺取现金 {int(loot_cash)}，设施完好度下降 {dmg:.3f}，无关双边合同保留")
            return CoercionActionReport(
                level=level,
                actor_id=aid,
                target_id=tid,
                cash_transferred=loot_cash,
                asset_seized=seized_tuple,
                facility_damage=round(dmg, 4),
                preserved_contract_ids=self._preserved_bilateral_contracts(aid, tid),
                notes=notes,
            )

        if level == CoercionLevel.LIMITED_CONFLICT:
            weeks = duration_weeks if duration_weeks is not None else self.config.limited_conflict_weeks
            war_report = self.resolve_war(
                attacker_id=aid,
                defender_id=tid,
                duration_weeks=weeks,
                intensity=0.5,
                war_bond_due=war_bond_due,
                tx_prefix=base_tx,
            )
            notes.append(f"有限冲突结算完成：{war_report.outcome.value}（无关双边合同保留）")
            return CoercionActionReport(
                level=level,
                actor_id=aid,
                target_id=tid,
                cash_transferred=war_report.reparations_paid,
                asset_seized=None,
                facility_damage=war_report.facility_damage,
                preserved_contract_ids=war_report.preserved_contract_ids,
                notes=notes,
                war_report=war_report,
            )

        if level == CoercionLevel.FULL_WAR:
            weeks = duration_weeks if duration_weeks is not None else 4.0
            war_report = self.resolve_war(
                attacker_id=aid,
                defender_id=tid,
                duration_weeks=weeks,
                intensity=1.0,
                war_bond_due=war_bond_due,
                tx_prefix=base_tx,
            )
            notes.append(f"全面战争结算完成：{war_report.outcome.value}（无关双边合同保留）")
            return CoercionActionReport(
                level=level,
                actor_id=aid,
                target_id=tid,
                cash_transferred=war_report.reparations_paid,
                asset_seized=None,
                facility_damage=war_report.facility_damage,
                preserved_contract_ids=war_report.preserved_contract_ids,
                notes=notes,
                war_report=war_report,
            )

        raise ValueError(f"不支持的施压级别: {level}")

    # ------------------------------------------------------------------
    # 4. 战争结算引擎与唯一权威 WarResolved 事件发布
    # ------------------------------------------------------------------

    def resolve_war(
        self,
        attacker_id: PolisId | str,
        defender_id: PolisId | str,
        *,
        duration_weeks: float = 4.0,
        intensity: float = 1.0,
        attacker_allied_power: float = 0.0,
        defender_allied_power: float = 0.0,
        war_bond_due: float = 0.0,
        defeat_bond_recovery_ratio: float = 0.20,
        defender_insured_asset_base: float | None = None,
        reparation_rate_on_victory: float = 0.15,
        luck_multiplier: float = 1.0,
        war_id: str | None = None,
        tx_prefix: str | None = None,
    ) -> WarResolutionReport:
        """结算一场战争并发布全引擎唯一的 `WarResolved` `WorldEvent`。

        - 按双方实时战力（受厌战度修正）、本土防御加成与援军战力计算结局；
        - 按 `WorldConfig.trade_and_war.war_casualty_rate_per_week` 与
          `war_facility_damage_per_week` 计算伤亡与设施战损；
        - 更新双方 `FactualHistoryCounters`（`cumulative_war_weeks`、`recent_war_casualties`）；
        - 通过 `SettlementBus` 结算战费与赔款，并广播唯一的 `WarResolved` 事件，
          payload 包含 `attacker_id`, `defender_id`, `outcome`, `defender_asset_loss`,
          `attacker_war_cost`, `bond_actual_payout`, `facility_damage`。
        """
        if duration_weeks <= 0:
            raise ValueError("交战周数必须为正")
        if intensity <= 0:
            raise ValueError("交战烈度必须为正")

        aid = PolisId(str(attacker_id))
        did = PolisId(str(defender_id))
        a_prof = self.state.profiles[aid]
        d_prof = self.state.profiles[did]
        tw = self.world_config.trade_and_war

        a_metrics = compute_polis_metrics(self.state, aid, self.world_config)
        d_metrics = compute_polis_metrics(self.state, did, self.world_config)

        # 有效战力：兵力 * 单兵战力 * (1 - 0.35 * 厌战度) + 援军战力
        a_morale = 1.0 - 0.35 * a_metrics.war_exhaustion
        d_morale = 1.0 - 0.35 * d_metrics.war_exhaustion
        attacker_power = (a_metrics.instant_combat_power * a_morale + max(0.0, attacker_allied_power)) * luck_multiplier
        defender_power = (
            d_metrics.instant_combat_power * d_morale * self.config.defender_home_bonus
            + max(0.0, defender_allied_power)
        )

        power_ratio = attacker_power / max(1.0, defender_power)

        # 伤亡计算（基于 war_casualty_rate_per_week，强弱比与双方 troop_attrition_multiplier 调节伤亡率）
        base_cas_rate = tw.war_casualty_rate_per_week * duration_weeks * intensity
        a_cas_rate = _clamp(
            (base_cas_rate / _clamp(power_ratio, 0.4, 2.5)) * max(0.0, a_prof.params.troop_attrition_multiplier),
            0.0,
            0.85,
        )
        d_cas_rate = _clamp(
            (base_cas_rate * _clamp(power_ratio, 0.4, 2.5)) * max(0.0, d_prof.params.troop_attrition_multiplier),
            0.0,
            0.85,
        )

        a_casualties = min(a_prof.params.troops, int(round(a_prof.params.troops * a_cas_rate)))
        d_casualties = min(d_prof.params.troops, int(round(d_prof.params.troops * d_cas_rate)))

        a_cas_share = a_casualties / max(1, a_prof.params.troops) if a_prof.params.troops > 0 else 0.0

        # 战争结局判定
        if power_ratio >= 1.35 and a_cas_share < 0.35:
            outcome = WarOutcome.VICTORY
        elif power_ratio >= 1.10:
            outcome = WarOutcome.PYRRHIC_VICTORY
        elif power_ratio >= 0.85:
            outcome = WarOutcome.STALEMATE
        else:
            outcome = WarOutcome.DEFEAT

        # 设施完好度战损（基于 war_facility_damage_per_week）
        base_fac_dmg = tw.war_facility_damage_per_week * duration_weeks * intensity
        if outcome == WarOutcome.VICTORY:
            d_fac_mult, a_fac_mult = 1.35, 0.25
        elif outcome == WarOutcome.PYRRHIC_VICTORY:
            d_fac_mult, a_fac_mult = 1.15, 0.70
        elif outcome == WarOutcome.STALEMATE:
            d_fac_mult, a_fac_mult = 0.90, 0.80
        else:
            d_fac_mult, a_fac_mult = 0.50, 1.25

        d_fac_dmg = min(d_prof.params.facility_integrity, round(base_fac_dmg * d_fac_mult, 4))
        a_fac_dmg = min(a_prof.params.facility_integrity, round(base_fac_dmg * a_fac_mult, 4))

        # 防守方资产损失（供财产险按同一事件理赔）
        asset_base = (
            float(defender_insured_asset_base)
            if defender_insured_asset_base is not None
            else float(d_prof.params.capital_stock)
        )
        defender_asset_loss = round(asset_base * d_fac_dmg, 2)

        # 双方战费结算（通过 SettlementBus SystemCashEffect，自动兼容单标量与多兵种分档维持费）
        a_war_cost_raw = to_gold(
            a_prof.params.total_weekly_upkeep(weeks=duration_weeks) * self.config.war_cost_multiplier * intensity
        )
        d_war_cost_raw = to_gold(
            d_prof.params.total_weekly_upkeep(weeks=duration_weeks) * self.config.war_cost_multiplier * intensity
        )
        a_war_cost = to_gold(min(int(a_war_cost_raw), max(0, int(self.state.cash_of(aid)))))
        d_war_cost = to_gold(min(int(d_war_cost_raw), max(0, int(self.state.cash_of(did)))))

        wid = war_id or self._next_tx(f"war:{aid}:{did}")
        base_tx = tx_prefix or wid
        effects: list[Effect] = []
        if int(a_war_cost) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=f"{base_tx}:att_cost",
                    polis_id=aid,
                    delta=-int(a_war_cost),
                    reason=f"战争军费开支 ({wid})",
                )
            )
        if int(d_war_cost) > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=f"{base_tx}:def_cost",
                    polis_id=did,
                    delta=-int(d_war_cost),
                    reason=f"防御战费开支 ({wid})",
                )
            )

        # 战胜赔款（从防守方扣除战费后的剩余可用现金中按比例支付）
        reparations = Gold(0)
        if outcome in (WarOutcome.VICTORY, WarOutcome.PYRRHIC_VICTORY) and reparation_rate_on_victory > 0:
            rep_mult = 1.0 if outcome == WarOutcome.VICTORY else 0.5
            d_cash_after_cost = max(0, int(self.state.available_cash_of(did)) - int(d_war_cost))
            reparations = to_gold(d_cash_after_cost * reparation_rate_on_victory * rep_mult)
            if int(reparations) > 0:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{base_tx}:reparations",
                        payer_id=did,
                        payee_id=aid,
                        amount=reparations,
                        reason=f"战争赔款 ({wid})",
                    )
                )

        war_settlement = self.bus.apply_effects(effects)

        # 更新双方兵力（多兵种自动按 attrition_mult 同步扣减 unit_roster）、人口、设施完好度与 FactualHistoryCounters
        a_prof.params.apply_casualties(a_casualties)
        d_prof.params.apply_casualties(d_casualties)
        a_prof.population.population = max(a_prof.population.talent, a_prof.population.population - a_casualties)
        d_prof.population.population = max(d_prof.population.talent, d_prof.population.population - d_casualties)

        d_prof.params.facility_integrity = _clamp(d_prof.params.facility_integrity - d_fac_dmg, 0.0, 1.0)
        a_prof.params.facility_integrity = _clamp(a_prof.params.facility_integrity - a_fac_dmg, 0.0, 1.0)

        a_prof.facts.cumulative_war_weeks += duration_weeks
        d_prof.facts.cumulative_war_weeks += duration_weeks
        a_prof.facts.recent_war_casualties += a_casualties
        d_prof.facts.recent_war_casualties += d_casualties

        # 仅降低军事互信，保留所有无关双边合同
        rel_ad = self.state.get_relation(aid, did)
        rel_da = self.state.get_relation(did, aid)
        rel_ad.military_trust = _clamp(rel_ad.military_trust - 0.30 * intensity, 0.0, 1.0)
        rel_da.military_trust = _clamp(rel_da.military_trust - 0.35 * intensity, 0.0, 1.0)

        # 计算进攻方战争债券实际兑付额（供债券信用险读取同一事件）
        if war_bond_due <= 0:
            bond_actual_payout = 0.0
        elif outcome == WarOutcome.VICTORY:
            bond_actual_payout = float(war_bond_due)
        elif outcome == WarOutcome.PYRRHIC_VICTORY:
            bond_actual_payout = round(min(float(war_bond_due), max(float(self.state.cash_of(aid)), war_bond_due * 0.75)), 2)
        elif outcome == WarOutcome.STALEMATE:
            bond_actual_payout = round(min(float(war_bond_due), max(0.0, war_bond_due * 0.50)), 2)
        else:
            bond_actual_payout = round(min(float(war_bond_due), max(0.0, war_bond_due * defeat_bond_recovery_ratio)), 2)

        # 发布唯一权威 WarResolved WorldEvent，通知所有订阅者（如金融城邦财产险 + 债券信用险）
        event = WorldEvent(
            event_type=WAR_RESOLVED_EVENT,
            time=SimTime(self.state.clock.now),
            payload={
                "war_id": wid,
                "attacker_id": str(aid),
                "defender_id": str(did),
                "outcome": outcome.value,
                "duration_weeks": duration_weeks,
                "attacker_casualties": a_casualties,
                "defender_casualties": d_casualties,
                "defender_asset_loss": defender_asset_loss,
                "attacker_war_cost": int(a_war_cost),
                "defender_war_cost": int(d_war_cost),
                "reparations_paid": int(reparations),
                "bond_actual_payout": bond_actual_payout,
                "facility_damage": d_fac_dmg,
                "attacker_facility_damage": a_fac_dmg,
            },
        )
        event_settlement = self.bus.publish(event)
        combined = SettlementResult(
            applied_count=war_settlement.applied_count + event_settlement.applied_count,
            skipped_idempotent=war_settlement.skipped_idempotent + event_settlement.skipped_idempotent,
            notes=war_settlement.notes + event_settlement.notes,
        )

        return WarResolutionReport(
            war_id=wid,
            attacker_id=aid,
            defender_id=did,
            duration_weeks=duration_weeks,
            outcome=outcome,
            attacker_power=round(attacker_power, 2),
            defender_power=round(defender_power, 2),
            attacker_casualties=a_casualties,
            defender_casualties=d_casualties,
            facility_damage=d_fac_dmg,
            attacker_facility_damage=a_fac_dmg,
            defender_asset_loss=defender_asset_loss,
            attacker_war_cost=a_war_cost,
            defender_war_cost=d_war_cost,
            reparations_paid=reparations,
            bond_actual_payout=bond_actual_payout,
            event=event,
            preserved_contract_ids=self._preserved_bilateral_contracts(aid, did),
            settlement=combined,
        )
