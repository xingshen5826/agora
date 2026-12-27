"""科技与知识产权城邦模块（Tech & IP Polis Domain）。

遵循发起人定案设计（第 2.1、2.2、3.3、4.5、4.7 节）：
- 取消教育/留学培养系统：人才仅由自然新增人口按比例产出，或通过永久买断/临时租借跨国流转。
- 研发项目引擎：支持自研（SELF）、联合研发（JOINT）、受托/外包研发（COMMISSIONED）与研发排他买断（ExclusivityBuyout）。
- 人才岗位占用（TalentSlotManager + effective_talent）：研发项目进行中占用人才岗位，释放岗位仅释放产能，绝不抹除已有 IP 合同或已解锁技术。
- 细粒度知识产权模型：拆分 owner_id（所有权）、UsageLicense（使用许可）、SublicenseRight（再许可权，含 max_grants / expires_at / excluded_recipients / can_transfer_sublicense=False）、ImprovementRight（改进权）与 RevenueShareAgreement（收益分成）。
- 技术估值与扩散衰减：持证国越多或下一代技术出现，技术估值相应下降；已解锁技术通过统一接口无重复地写入 WorldState 加成。
- 全流程资金与技术许可流转均通过 SettlementBus 原子清算，严格满足资金与实物资产守恒。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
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
from ..core.schema import (
    AssetCategory,
    AssetId,
    AssetSpec,
    ContractId,
    Gold,
    PolisId,
    SimTime,
    Visibility,
    to_gold,
)
from ..core.world_state import WorldState
from .agriculture import (
    TalentBuyoutReport,
    TalentLeaseReport,
    TalentReturnReport,
    advance_natural_population_and_talent,
    buyout_talent,
    lease_out_talent,
    return_leased_talent,
    verify_talent_exclusivity,
)


class TechCategory(str, Enum):
    AGRICULTURE = "agriculture"
    MILITARY = "military"
    INDUSTRY = "industry"
    RESEARCH = "research"
    TRADE = "trade"
    FINANCE = "finance"


class RDMode(str, Enum):
    SELF = "self"
    JOINT = "joint"
    COMMISSIONED = "commissioned"


class RDStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class TechBonus:
    """解锁技术后对城邦 DomainParams 的乘数加成。"""

    farm_tfp_mult: float = 1.0
    combat_power_mult: float = 1.0
    research_efficiency_mult: float = 1.0
    military_training_mult: float = 1.0
    warehouse_capacity_mult: float = 1.0
    spoilage_rate_mult: float = 1.0


@dataclass(frozen=True)
class TechSpec:
    """技术规格定义（单一词典项）。"""

    tech_id: str
    display_name: str
    category: TechCategory
    tech_tier: int = 1
    generation: int = 1
    predecessor_id: str | None = None
    base_research_cost: Gold = Gold(500)
    base_duration_seconds: float = 3.0 * SECONDS_PER_WEEK
    required_talent: int = 10
    base_market_value: Gold = Gold(1000)
    bonus: TechBonus = field(default_factory=TechBonus)

    def __post_init__(self) -> None:
        if not (1 <= self.tech_tier <= 10):
            raise ValueError(f"技术等级 tech_tier 必须在 1..10 之间: {self.tech_tier}")

    @property
    def asset_id(self) -> AssetId:
        return AssetId(f"tech:{self.tech_id}")


def default_tech_specs() -> list[TechSpec]:
    """内置默认技术谱系（含 Tier 1..4 通用技术与 Tier 8..10 前沿尖端技术）。"""
    return [
        TechSpec(
            tech_id="irrigation_v1",
            display_name="高效灌溉技术",
            category=TechCategory.AGRICULTURE,
            tech_tier=1,
            generation=1,
            predecessor_id=None,
            base_research_cost=to_gold(600),
            base_duration_seconds=3.0 * SECONDS_PER_WEEK,
            required_talent=10,
            base_market_value=to_gold(1200),
            bonus=TechBonus(farm_tfp_mult=1.25),
        ),
        TechSpec(
            tech_id="irrigation_v2",
            display_name="精密水利工程",
            category=TechCategory.AGRICULTURE,
            tech_tier=2,
            generation=2,
            predecessor_id="irrigation_v1",
            base_research_cost=to_gold(1200),
            base_duration_seconds=5.0 * SECONDS_PER_WEEK,
            required_talent=16,
            base_market_value=to_gold(2400),
            bonus=TechBonus(farm_tfp_mult=1.30),
        ),
        TechSpec(
            tech_id="composite_armor_v1",
            display_name="复合甲胄与军工锻造",
            category=TechCategory.MILITARY,
            tech_tier=2,
            generation=1,
            predecessor_id=None,
            base_research_cost=to_gold(800),
            base_duration_seconds=4.0 * SECONDS_PER_WEEK,
            required_talent=12,
            base_market_value=to_gold(1500),
            bonus=TechBonus(combat_power_mult=1.20),
        ),
        TechSpec(
            tech_id="cold_storage_v1",
            display_name="恒温仓储保鲜术",
            category=TechCategory.TRADE,
            tech_tier=1,
            generation=1,
            predecessor_id=None,
            base_research_cost=to_gold(500),
            base_duration_seconds=2.5 * SECONDS_PER_WEEK,
            required_talent=8,
            base_market_value=to_gold(900),
            bonus=TechBonus(warehouse_capacity_mult=1.25, spoilage_rate_mult=0.75),
        ),
        TechSpec(
            tech_id="research_methods_v1",
            display_name="系统化实验方法",
            category=TechCategory.RESEARCH,
            tech_tier=3,
            generation=1,
            predecessor_id=None,
            base_research_cost=to_gold(700),
            base_duration_seconds=3.0 * SECONDS_PER_WEEK,
            required_talent=10,
            base_market_value=to_gold(1100),
            bonus=TechBonus(research_efficiency_mult=1.20),
        ),
        TechSpec(
            tech_id="industrial_automation_v4",
            display_name="标准化机械工坊",
            category=TechCategory.INDUSTRY,
            tech_tier=4,
            generation=1,
            predecessor_id=None,
            base_research_cost=to_gold(900),
            base_duration_seconds=4.0 * SECONDS_PER_WEEK,
            required_talent=12,
            base_market_value=to_gold(1600),
            bonus=TechBonus(farm_tfp_mult=1.10, warehouse_capacity_mult=1.15),
        ),
        TechSpec(
            tech_id="precision_hydroponics_v8",
            display_name="前沿精密无土农业",
            category=TechCategory.AGRICULTURE,
            tech_tier=8,
            generation=3,
            predecessor_id=None,
            base_research_cost=to_gold(1400),
            base_duration_seconds=6.0 * SECONDS_PER_WEEK,
            required_talent=16,
            base_market_value=to_gold(3200),
            bonus=TechBonus(farm_tfp_mult=1.40, spoilage_rate_mult=0.80),
        ),
        TechSpec(
            tech_id="alloy_ballistics_v9",
            display_name="前沿特种合金弹道学",
            category=TechCategory.MILITARY,
            tech_tier=9,
            generation=2,
            predecessor_id=None,
            base_research_cost=to_gold(1600),
            base_duration_seconds=7.0 * SECONDS_PER_WEEK,
            required_talent=18,
            base_market_value=to_gold(3800),
            bonus=TechBonus(combat_power_mult=1.35, military_training_mult=1.15),
        ),
        TechSpec(
            tech_id="deep_mining_v2",
            display_name="深层矿井开采术",
            category=TechCategory.RESEARCH,
            tech_tier=2,
            generation=1,
            predecessor_id=None,
            base_research_cost=to_gold(650),
            base_duration_seconds=3.5 * SECONDS_PER_WEEK,
            required_talent=10,
            base_market_value=to_gold(1300),
            bonus=TechBonus(warehouse_capacity_mult=1.10),
        ),
        TechSpec(
            tech_id="precision_extraction_v6",
            display_name="六阶精密勘探与深层提炼",
            category=TechCategory.RESEARCH,
            tech_tier=6,
            generation=2,
            predecessor_id="deep_mining_v2",
            base_research_cost=to_gold(1250),
            base_duration_seconds=5.5 * SECONDS_PER_WEEK,
            required_talent=16,
            base_market_value=to_gold(2800),
            bonus=TechBonus(research_efficiency_mult=1.10, warehouse_capacity_mult=1.15),
        ),
        TechSpec(
            tech_id="frontier_synthesis_v10",
            display_name="十阶前沿综合科学体系",
            category=TechCategory.RESEARCH,
            tech_tier=10,
            generation=3,
            predecessor_id=None,
            base_research_cost=to_gold(2000),
            base_duration_seconds=8.0 * SECONDS_PER_WEEK,
            required_talent=22,
            base_market_value=to_gold(5000),
            bonus=TechBonus(research_efficiency_mult=1.35, farm_tfp_mult=1.15, combat_power_mult=1.15),
        ),
    ]


# --- 细粒度知识产权模型（第 2.2、4.5 节）---

@dataclass
class UsageLicense:
    license_id: str
    tech_id: str
    licensor_id: PolisId
    licensee_id: PolisId
    granted_at: SimTime
    expires_at: SimTime | None = None
    via_sublicense_id: str | None = None
    terminates_with_sublicense: bool = False
    active: bool = True

    def is_valid_at(self, now: float) -> bool:
        if not self.active:
            return False
        if self.expires_at is not None and now >= float(self.expires_at):
            return False
        return True


@dataclass
class SublicenseRight:
    """再许可权（严格对齐第 4.5 节：限次、限时、可排他受让方、默认禁止转卖与改进）。"""

    right_id: str
    tech_id: str
    grantor_id: PolisId
    holder_id: PolisId
    max_grants: int
    granted_at: SimTime
    expires_at: SimTime
    excluded_recipients: frozenset[PolisId] = field(default_factory=frozenset)
    can_transfer_sublicense: bool = False
    can_improve: bool = False
    issued_licenses_survive_expiry: bool = True
    grants_used: int = 0
    active: bool = True

    @property
    def remaining_grants(self) -> int:
        return max(0, self.max_grants - self.grants_used)

    def is_active_at(self, now: float) -> bool:
        return self.active and now < float(self.expires_at) and self.remaining_grants > 0


@dataclass
class ImprovementRight:
    """后续技术改进/衍生研发权。"""

    tech_id: str
    holder_id: PolisId
    granted_at: SimTime
    expires_at: SimTime | None = None
    exclusive: bool = False

    def is_valid_at(self, now: float) -> bool:
        return self.expires_at is None or now < float(self.expires_at)


@dataclass
class RevenueShareAgreement:
    """技术许可/再许可收入分成协议。"""

    agreement_id: str
    tech_id: str
    payer_id: PolisId
    beneficiary_id: PolisId
    share_ratio: float
    expires_at: SimTime | None = None

    def __post_init__(self) -> None:
        if not (0.0 <= self.share_ratio <= 1.0):
            raise ValueError(f"分成比例必须在 [0, 1] 内: {self.share_ratio}")

    def is_valid_at(self, now: float) -> bool:
        return self.expires_at is None or now < float(self.expires_at)


@dataclass
class IPRecord:
    """某项已解锁技术的完整知识产权权属表。"""

    tech_id: str
    owner_id: PolisId
    unlocked_at: SimTime
    usage_licenses: dict[PolisId, UsageLicense] = field(default_factory=dict)
    sublicense_rights: dict[str, SublicenseRight] = field(default_factory=dict)
    improvement_rights: dict[PolisId, ImprovementRight] = field(default_factory=dict)
    revenue_shares: list[RevenueShareAgreement] = field(default_factory=list)

    def active_usage_holders(self, now: float) -> set[PolisId]:
        holders: set[PolisId] = {self.owner_id}
        for pid, lic in self.usage_licenses.items():
            if lic.is_valid_at(now):
                holders.add(pid)
        return holders

    def has_improvement_right(self, polis_id: PolisId, now: float) -> bool:
        if polis_id == self.owner_id:
            return True
        imp = self.improvement_rights.get(polis_id)
        if imp is not None and imp.is_valid_at(now):
            return True
        for sub in self.sublicense_rights.values():
            if sub.holder_id == polis_id and sub.can_improve and sub.active and now < float(sub.expires_at):
                return True
        return False


# --- 研发项目与排他买断 ---

@dataclass
class JointParticipant:
    polis_id: PolisId
    talent_slots: int
    funding: Gold
    grant_improvement_right: bool = False
    revenue_share_ratio: float = 0.0


@dataclass
class RDProject:
    project_id: str
    tech_id: str
    mode: RDMode
    lead_polis_id: PolisId
    owner_on_completion: PolisId
    started_at: SimTime
    completes_at: SimTime
    status: RDStatus = RDStatus.ACTIVE
    slot_allocations: dict[PolisId, int] = field(default_factory=dict)
    joint_participants: list[JointParticipant] = field(default_factory=list)
    client_id: PolisId | None = None
    researcher_id: PolisId | None = None
    commission_fee: Gold = Gold(0)
    client_gets_improvement_right: bool = True

    @property
    def slot_key(self) -> str:
        return f"rd:{self.project_id}"


@dataclass
class ExclusivityBuyout:
    """研发排他买断合同（第 4.7 节：付费使科技国在窗口期内不得为指定竞争对手研发）。"""

    contract_id: ContractId
    buyer_id: PolisId
    tech_polis_id: PolisId
    excluded_rivals: frozenset[PolisId]
    fee: Gold
    breach_penalty: Gold
    started_at: SimTime
    expires_at: SimTime
    categories: frozenset[TechCategory] | None = None  # None 表示覆盖全部领域
    block_licensing: bool = False
    breached: bool = False

    def blocks(self, rival_id: PolisId, category: TechCategory, now: float) -> bool:
        if self.breached:
            return False
        if not (float(self.started_at) <= now < float(self.expires_at)):
            return False
        if rival_id not in self.excluded_rivals:
            return False
        if self.categories is not None and category not in self.categories:
            return False
        return True


# --- 技术估值结果 ---

@dataclass(frozen=True)
class TechValuation:
    tech_id: str
    base_value: Gold
    active_holder_count: int
    unlocked_successor_count: int
    diffusion_factor: float
    obsolescence_factor: float
    fair_value: Gold
    min_quote: Gold
    max_quote: Gold
    explanation: str


class TechEngine:
    """科技与知识产权城邦核心引擎。"""

    def __init__(
        self,
        state: WorldState,
        bus: SettlementBus,
        specs: list[TechSpec] | None = None,
        diffusion_decay_rate: float = 0.25,
        next_gen_decay_factor: float = 0.45,
    ) -> None:
        self.state = state
        self.bus = bus
        self.diffusion_decay_rate = diffusion_decay_rate
        self.next_gen_decay_factor = next_gen_decay_factor

        self.specs: dict[str, TechSpec] = {}
        self.projects: dict[str, RDProject] = {}
        self.ip_records: dict[str, IPRecord] = {}
        self.exclusivity_buyouts: dict[ContractId, ExclusivityBuyout] = {}

        self._applied_bonuses: dict[tuple[PolisId, str], TechBonus] = {}
        self._seq: int = 0

        for spec in (specs if specs is not None else default_tech_specs()):
            self.register_tech_spec(spec)

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _pid(self, polis_id: str | PolisId) -> PolisId:
        pid = PolisId(str(polis_id))
        if pid not in self.state.profiles:
            raise KeyError(f"未注册的城邦: {pid}")
        return pid

    def register_tech_spec(self, spec: TechSpec) -> TechSpec:
        """注册技术规格，并自动在 AssetRegistry 中登记对应 LICENSE 资产。"""
        self.specs[spec.tech_id] = spec
        try:
            self.state.assets.get(spec.asset_id)
        except KeyError:
            self.state.assets.register(
                AssetSpec(
                    asset_id=spec.asset_id,
                    display_name=f"{spec.display_name}许可",
                    category=AssetCategory.LICENSE,
                    unit="份",
                    indivisible=True,
                )
            )
        return spec

    def get_spec(self, tech_id: str) -> TechSpec:
        if tech_id not in self.specs:
            raise KeyError(f"未注册的技术: {tech_id}")
        return self.specs[tech_id]

    # =========================================================================
    # 1. 人才岗位占用管理（人口增长与人才买卖/租借统一复用 agriculture.py 单一真相源）
    # =========================================================================

    def occupy_talent_slots(self, polis_id: str | PolisId, business_line: str, required_talent: int) -> tuple[bool, str]:
        pid = self._pid(polis_id)
        prof = self.state.profiles[pid]
        return prof.talent_slots.assign(business_line, required_talent, prof.population.effective_talent)

    def release_talent_slots(self, polis_id: str | PolisId, business_line: str) -> tuple[bool, str]:
        """释放指定业务线占用的人才岗位，仅恢复可用名额，不撤销任何存量 IP 合同或已解锁技术。"""
        pid = self._pid(polis_id)
        prof = self.state.profiles[pid]
        return prof.talent_slots.assign(business_line, 0, prof.population.effective_talent)

    # =========================================================================
    # 2. 研发排他买断与研发项目引擎（自研 / 联合 / 受托外包 / 排他）
    # =========================================================================

    def sign_exclusivity_buyout(
        self,
        buyer_id: str | PolisId,
        tech_polis_id: str | PolisId,
        excluded_rivals: list[str | PolisId],
        duration_seconds: float,
        fee: int | float | Gold,
        breach_penalty: int | float | Gold,
        categories: list[TechCategory] | None = None,
        block_licensing: bool = False,
        contract_id: str | None = None,
        visibility: Visibility = Visibility.BILATERAL,
    ) -> ExclusivityBuyout:
        """签署研发排他买断合同（第 4.7 节）：付费换取科技城邦在窗口期内不为竞争对手研发。"""
        buyer = self._pid(buyer_id)
        tech_polis = self._pid(tech_polis_id)
        if buyer == tech_polis:
            raise ValueError("买断方与科技城邦不能相同")
        if duration_seconds <= 0:
            raise ValueError("排他窗口期必须为正")
        rivals = frozenset(self._pid(r) for r in excluded_rivals)
        if not rivals:
            raise ValueError("至少需要指定一名被排除的竞争对手")

        cid = ContractId(contract_id or self._next_id("rd-excl"))
        gold_fee = to_gold(fee)
        gold_penalty = to_gold(breach_penalty)

        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{cid}:fee",
                    payer_id=buyer,
                    payee_id=tech_polis,
                    amount=gold_fee,
                    reason=f"研发排他买断费（排除 {','.join(sorted(rivals))}）",
                )
            ]
        )

        now = SimTime(self.state.clock.now)
        buyout = ExclusivityBuyout(
            contract_id=cid,
            buyer_id=buyer,
            tech_polis_id=tech_polis,
            excluded_rivals=rivals,
            fee=gold_fee,
            breach_penalty=gold_penalty,
            started_at=now,
            expires_at=SimTime(float(now) + float(duration_seconds)),
            categories=frozenset(categories) if categories is not None else None,
            block_licensing=block_licensing,
        )
        self.exclusivity_buyouts[cid] = buyout
        self.state.contracts[cid] = {
            "type": "rd_exclusivity_buyout",
            "buyer_id": str(buyer),
            "tech_polis_id": str(tech_polis),
            "excluded_rivals": sorted(str(r) for r in rivals),
            "fee": int(gold_fee),
            "breach_penalty": int(gold_penalty),
            "expires_at": float(buyout.expires_at),
            "block_licensing": block_licensing,
        }
        self.state.contract_visibility[cid] = visibility

        self.bus.publish(
            WorldEvent(
                event_type="RDExclusivitySigned",
                time=now,
                payload={"contract_id": str(cid), "buyer_id": str(buyer), "tech_polis_id": str(tech_polis)},
            )
        )
        return buyout

    def _check_exclusivity_conflict(
        self,
        tech_polis_id: PolisId,
        rival_id: PolisId,
        category: TechCategory,
        allow_breach: bool,
        for_licensing: bool = False,
    ) -> None:
        now = self.state.clock.now
        violated: list[ExclusivityBuyout] = []
        for b in self.exclusivity_buyouts.values():
            if b.tech_polis_id != tech_polis_id:
                continue
            if for_licensing and not b.block_licensing:
                continue
            if b.blocks(rival_id, category, now):
                violated.append(b)

        if not violated:
            return
        if not allow_breach:
            cids = ", ".join(str(b.contract_id) for b in violated)
            raise PermissionError(f"{tech_polis_id} 受研发排他买断合同 ({cids}) 约束，不得在窗口期内服务 {rival_id}")

        # 允许违约：执行违约金清算并扣减双边技术保密信誉
        for b in violated:
            b.breached = True
            payable = min(int(b.breach_penalty), int(self.state.cash_of(tech_polis_id)))
            if payable > 0:
                self.bus.apply_effects(
                    [
                        CashTransferEffect(
                            tx_id=f"{b.contract_id}:breach:{self._next_id('pen')}",
                            payer_id=tech_polis_id,
                            payee_id=b.buyer_id,
                            amount=to_gold(payable),
                            reason=f"违反研发排他买断合同 {b.contract_id} 违约金",
                        )
                    ]
                )
            rel = self.state.get_relation(b.buyer_id, tech_polis_id)
            rel.tech_secrecy = max(0.0, round(rel.tech_secrecy - 0.25, 4))
            self.bus.publish(
                WorldEvent(
                    event_type="RDExclusivityBreached",
                    time=SimTime(now),
                    payload={
                        "contract_id": str(b.contract_id),
                        "tech_polis_id": str(tech_polis_id),
                        "buyer_id": str(b.buyer_id),
                        "rival_id": str(rival_id),
                        "penalty_paid": payable,
                    },
                )
            )

    def _check_predecessor_improvement_right(self, spec: TechSpec, authorized_polises: list[PolisId]) -> None:
        """若研发的是下一代改进技术，参与研发的所有权方/主导方必须拥有前代技术的改进权。"""
        if spec.predecessor_id is None:
            return
        pred_ip = self.ip_records.get(spec.predecessor_id)
        if pred_ip is None:
            raise ValueError(f"前置技术 {spec.predecessor_id} 尚未解锁，无法研发后续技术 {spec.tech_id}")
        now = self.state.clock.now
        if not any(pred_ip.has_improvement_right(pid, now) for pid in authorized_polises):
            raise PermissionError(
                f"缺少前置技术 {spec.predecessor_id} 的改进权（improvement_right），禁止研发后续技术 {spec.tech_id}"
            )

    def effective_research_tier(self, polis_id: str | PolisId) -> int:
        """计算城邦当前有效科技树深度上限：
        - 基础上限为 params.max_tech_tier（如科技城邦 10，其余城邦 4）。
        - 若存在来自更高 max_tech_tier 城邦的在租人才合同，每租入 1 名高阶人才可将有效科研上限抬升 +1，
          封顶不超过出租方的 max_tech_tier。
        """
        pid = self._pid(polis_id)
        base_tier = self.state.profiles[pid].params.max_tech_tier
        effective = base_tier

        leased_by_lessor: dict[PolisId, int] = {}
        for rec in self.state.contracts.values():
            if rec.get("type") != "talent_lease" or rec.get("status") != "active":
                continue
            if str(rec.get("lessee_id")) != str(pid):
                continue
            active_count = int(rec.get("count", 0)) - int(rec.get("returned_count", 0))
            if active_count <= 0:
                continue
            lessor_pid = PolisId(str(rec["lessor_id"]))
            if lessor_pid in self.state.profiles:
                leased_by_lessor[lessor_pid] = leased_by_lessor.get(lessor_pid, 0) + active_count

        for lessor_pid, count in leased_by_lessor.items():
            lessor_tier = self.state.profiles[lessor_pid].params.max_tech_tier
            if lessor_tier > base_tier:
                boosted = min(lessor_tier, base_tier + count)
                if boosted > effective:
                    effective = boosted
        return effective

    def _compute_rd_duration(self, spec: TechSpec, weighted_efficiency: float) -> float:
        eff = max(0.25, weighted_efficiency)
        return round(spec.base_duration_seconds / eff, 4)

    def start_self_rd(
        self,
        polis_id: str | PolisId,
        tech_id: str,
        project_id: str | None = None,
        auto_schedule: bool = False,
    ) -> RDProject:
        """启动自研项目：本国出资并占用本国人才岗位；受有效科技上限（max_tech_tier + 租入高阶人才加成）约束。"""
        pid = self._pid(polis_id)
        spec = self.get_spec(tech_id)
        eff_tier = self.effective_research_tier(pid)
        if spec.tech_tier > eff_tier:
            raise PermissionError(
                f"{pid} 科技上限不足：技术 {tech_id} 为 Tier {spec.tech_tier}，"
                f"当前有效上限仅 Tier {eff_tier}（基础 max_tech_tier={self.state.profiles[pid].params.max_tech_tier}；"
                f"可通过购买许可、委托高阶城邦研发、联合研发或租借高阶人才突破）"
            )
        self._check_predecessor_improvement_right(spec, [pid])

        prof = self.state.profiles[pid]
        proj_id = project_id or self._next_id("rd-self")
        slot_key = f"rd:{proj_id}"

        # 先检查人才与现金，确保失败时不污染任何状态
        if prof.talent_slots.available_slots(prof.population.effective_talent) < spec.required_talent:
            raise ValueError(
                f"{pid} 可用人才不足：需要 {spec.required_talent}，"
                f"当前空闲 {prof.talent_slots.available_slots(prof.population.effective_talent)}"
            )
        if int(self.state.available_cash_of(pid)) < int(spec.base_research_cost):
            raise ValueError(f"{pid} 可用现金不足：需要 {int(spec.base_research_cost)}")

        self.bus.apply_effects(
            [
                SystemCashEffect(
                    tx_id=f"{proj_id}:cost",
                    polis_id=pid,
                    delta=-int(spec.base_research_cost),
                    reason=f"自研项目 {tech_id} 研发投入",
                )
            ]
        )

        ok, msg = prof.talent_slots.assign(slot_key, spec.required_talent, prof.population.effective_talent)
        if not ok:
            raise RuntimeError(msg)

        now = self.state.clock.now
        duration = self._compute_rd_duration(spec, prof.params.research_efficiency)
        project = RDProject(
            project_id=proj_id,
            tech_id=tech_id,
            mode=RDMode.SELF,
            lead_polis_id=pid,
            owner_on_completion=pid,
            started_at=SimTime(now),
            completes_at=SimTime(now + duration),
            slot_allocations={pid: spec.required_talent},
        )
        self.projects[proj_id] = project

        if auto_schedule:
            self.state.clock.schedule(float(project.completes_at), f"rd_complete:{proj_id}", lambda: self.complete_rd_project(proj_id))

        self.bus.publish(
            WorldEvent(
                event_type="RDProjectStarted",
                time=SimTime(now),
                payload={"project_id": proj_id, "tech_id": tech_id, "mode": RDMode.SELF.value, "lead": str(pid)},
            )
        )
        return project

    def start_joint_rd(
        self,
        tech_id: str,
        participants: list[JointParticipant],
        owner_polis_id: str | PolisId,
        project_id: str | None = None,
        allow_breach: bool = False,
        auto_schedule: bool = False,
    ) -> RDProject:
        """启动联合研发：多方分摊资金与人才岗位，完成后由 owner 持所有权，各参与方获许可与约定分成/改进权。"""
        spec = self.get_spec(tech_id)
        if len(participants) < 2:
            raise ValueError("联合研发至少需要 2 个参与城邦")
        owner = self._pid(owner_polis_id)
        pids = [self._pid(p.polis_id) for p in participants]
        if owner not in pids:
            raise ValueError("联合研发所有权归属方必须在参与城邦列表中")

        self._check_predecessor_improvement_right(spec, pids)

        # 联合研发上限取实际投入人才的参与方中最高的有效科技上限
        active_talent_pids = [self._pid(p.polis_id) for p in participants if p.talent_slots > 0]
        joint_max_tier = max((self.effective_research_tier(pid) for pid in active_talent_pids), default=0)
        if spec.tech_tier > joint_max_tier:
            raise PermissionError(
                f"联合研发团队有效科技上限不足：技术 {tech_id} 为 Tier {spec.tech_tier}，"
                f"投入人才的参与方最高有效上限仅 Tier {joint_max_tier}"
            )

        # 检查参与方之间是否存在研发排他冲突
        for p_a in pids:
            for p_b in pids:
                if p_a != p_b:
                    self._check_exclusivity_conflict(p_a, p_b, spec.category, allow_breach=allow_breach)

        total_talent = sum(p.talent_slots for p in participants)
        total_funding = sum(int(p.funding) for p in participants)
        if total_talent < spec.required_talent:
            raise ValueError(f"联合研发投入总人才不足：需 {spec.required_talent}，实投 {total_talent}")
        if total_funding < int(spec.base_research_cost):
            raise ValueError(f"联合研发总出资不足：需 {int(spec.base_research_cost)}，实投 {total_funding}")

        # 预校验各方人才与现金
        for p in participants:
            pid = self._pid(p.polis_id)
            prof = self.state.profiles[pid]
            if p.talent_slots < 0 or int(p.funding) < 0:
                raise ValueError("参与方人才与出资不能为负")
            if prof.talent_slots.available_slots(prof.population.effective_talent) < p.talent_slots:
                raise ValueError(f"{pid} 可用人才不足：需 {p.talent_slots}")
            if int(self.state.available_cash_of(pid)) < int(p.funding):
                raise ValueError(f"{pid} 可用现金不足：需 {int(p.funding)}")

        proj_id = project_id or self._next_id("rd-joint")
        slot_key = f"rd:{proj_id}"

        effects: list[Effect] = []
        for p in participants:
            if int(p.funding) > 0:
                effects.append(
                    SystemCashEffect(
                        tx_id=f"{proj_id}:fund:{p.polis_id}",
                        polis_id=self._pid(p.polis_id),
                        delta=-int(p.funding),
                        reason=f"联合研发 {tech_id} 出资",
                    )
                )
        self.bus.apply_effects(effects)

        allocs: dict[PolisId, int] = {}
        weighted_eff_num = 0.0
        for p in participants:
            pid = self._pid(p.polis_id)
            prof = self.state.profiles[pid]
            if p.talent_slots > 0:
                ok, msg = prof.talent_slots.assign(slot_key, p.talent_slots, prof.population.effective_talent)
                if not ok:
                    raise RuntimeError(msg)
                allocs[pid] = p.talent_slots
                weighted_eff_num += p.talent_slots * prof.params.research_efficiency

        weighted_eff = weighted_eff_num / max(1, total_talent)
        now = self.state.clock.now
        duration = self._compute_rd_duration(spec, weighted_eff)
        project = RDProject(
            project_id=proj_id,
            tech_id=tech_id,
            mode=RDMode.JOINT,
            lead_polis_id=owner,
            owner_on_completion=owner,
            started_at=SimTime(now),
            completes_at=SimTime(now + duration),
            slot_allocations=allocs,
            joint_participants=list(participants),
        )
        self.projects[proj_id] = project

        if auto_schedule:
            self.state.clock.schedule(float(project.completes_at), f"rd_complete:{proj_id}", lambda: self.complete_rd_project(proj_id))

        self.bus.publish(
            WorldEvent(
                event_type="RDProjectStarted",
                time=SimTime(now),
                payload={
                    "project_id": proj_id,
                    "tech_id": tech_id,
                    "mode": RDMode.JOINT.value,
                    "participants": [str(p.polis_id) for p in participants],
                },
            )
        )
        return project

    def start_commissioned_rd(
        self,
        client_id: str | PolisId,
        researcher_id: str | PolisId,
        tech_id: str,
        commission_fee: int | float | Gold,
        client_owns_ip: bool = True,
        client_gets_improvement_right: bool = True,
        allow_breach: bool = False,
        project_id: str | None = None,
        auto_schedule: bool = False,
    ) -> RDProject:
        """启动受托/外包研发：委托方支付委托费（不占委托方人才），受托科技国承担人才占用与内部研发支出。"""
        client = self._pid(client_id)
        researcher = self._pid(researcher_id)
        if client == researcher:
            raise ValueError("委托方与受托方不能相同")
        spec = self.get_spec(tech_id)
        researcher_tier = self.effective_research_tier(researcher)
        if spec.tech_tier > researcher_tier:
            raise PermissionError(
                f"受托方 {researcher} 科技上限不足：技术 {tech_id} 为 Tier {spec.tech_tier}，"
                f"受托方有效上限仅 Tier {researcher_tier}"
            )
        self._check_predecessor_improvement_right(spec, [client, researcher])
        self._check_exclusivity_conflict(researcher, client, spec.category, allow_breach=allow_breach)

        res_prof = self.state.profiles[researcher]
        fee = to_gold(commission_fee)

        if res_prof.talent_slots.available_slots(res_prof.population.effective_talent) < spec.required_talent:
            raise ValueError(f"受托方 {researcher} 可用人才不足：需 {spec.required_talent}")
        if int(self.state.available_cash_of(client)) < int(fee):
            raise ValueError(f"委托方 {client} 可用现金不足：需 {int(fee)}")
        # 受托方收到委托费后需能覆盖内部研发成本
        if int(self.state.cash_of(researcher)) + int(fee) < int(spec.base_research_cost):
            raise ValueError(f"受托方 {researcher} 资金不足以承担研发成本 {int(spec.base_research_cost)}")

        proj_id = project_id or self._next_id("rd-comm")
        slot_key = f"rd:{proj_id}"

        self.bus.apply_effects(
            [
                CashTransferEffect(
                    tx_id=f"{proj_id}:fee",
                    payer_id=client,
                    payee_id=researcher,
                    amount=fee,
                    reason=f"受托研发 {tech_id} 委托费",
                ),
                SystemCashEffect(
                    tx_id=f"{proj_id}:rd_cost",
                    polis_id=researcher,
                    delta=-int(spec.base_research_cost),
                    reason=f"受托研发 {tech_id} 内部研发支出",
                ),
            ]
        )

        ok, msg = res_prof.talent_slots.assign(slot_key, spec.required_talent, res_prof.population.effective_talent)
        if not ok:
            raise RuntimeError(msg)

        now = self.state.clock.now
        duration = self._compute_rd_duration(spec, res_prof.params.research_efficiency)
        owner = client if client_owns_ip else researcher

        project = RDProject(
            project_id=proj_id,
            tech_id=tech_id,
            mode=RDMode.COMMISSIONED,
            lead_polis_id=researcher,
            owner_on_completion=owner,
            started_at=SimTime(now),
            completes_at=SimTime(now + duration),
            slot_allocations={researcher: spec.required_talent},
            client_id=client,
            researcher_id=researcher,
            commission_fee=fee,
            client_gets_improvement_right=client_gets_improvement_right,
        )
        self.projects[proj_id] = project

        if auto_schedule:
            self.state.clock.schedule(float(project.completes_at), f"rd_complete:{proj_id}", lambda: self.complete_rd_project(proj_id))

        self.bus.publish(
            WorldEvent(
                event_type="RDProjectStarted",
                time=SimTime(now),
                payload={
                    "project_id": proj_id,
                    "tech_id": tech_id,
                    "mode": RDMode.COMMISSIONED.value,
                    "client_id": str(client),
                    "researcher_id": str(researcher),
                },
            )
        )
        return project

    def cancel_rd_project(self, project_id: str) -> RDProject:
        """中止在研项目并释放全部占用人才岗位（已沉没成本不退，不影响存量 IP 合同）。"""
        proj = self.projects[project_id]
        if proj.status != RDStatus.ACTIVE:
            return proj
        for pid in list(proj.slot_allocations.keys()):
            self.release_talent_slots(pid, proj.slot_key)
        proj.status = RDStatus.CANCELLED
        self.bus.publish(
            WorldEvent(
                event_type="RDProjectCancelled",
                time=SimTime(self.state.clock.now),
                payload={"project_id": project_id, "tech_id": proj.tech_id},
            )
        )
        return proj

    def complete_rd_project(self, project_id: str, force: bool = False) -> IPRecord:
        """验收并完成研发项目：释放人才岗位、建立/更新 IP 权属、通过 SettlementBus 发放许可并写入城邦加成。"""
        proj = self.projects[project_id]
        if proj.status != RDStatus.ACTIVE:
            raise ValueError(f"研发项目 {project_id} 当前状态为 {proj.status.value}，无法完成")

        now = self.state.clock.now
        if not force and now + 1e-9 < float(proj.completes_at):
            raise ValueError(f"研发项目 {project_id} 尚未到期（当前 {now} < 到期 {proj.completes_at}）")

        spec = self.get_spec(proj.tech_id)
        # 1) 释放所有占用的人才岗位
        for pid in list(proj.slot_allocations.keys()):
            self.release_talent_slots(pid, proj.slot_key)
        proj.status = RDStatus.COMPLETED

        # 2) 建立或获取 IP 记录，并为所有权人铸造自用许可资产
        owner = proj.owner_on_completion
        effects: list[Effect] = []

        if proj.tech_id not in self.ip_records:
            ip = IPRecord(tech_id=proj.tech_id, owner_id=owner, unlocked_at=SimTime(now))
            ip.improvement_rights[owner] = ImprovementRight(
                tech_id=proj.tech_id, holder_id=owner, granted_at=SimTime(now)
            )
            self.ip_records[proj.tech_id] = ip
        else:
            ip = self.ip_records[proj.tech_id]

        # 给所有权人发放自用许可资产（若尚未持有）
        if self.state.asset_of(owner, spec.asset_id) < 1.0:
            effects.append(
                ProduceOrConsumeEffect(
                    tx_id=f"{project_id}:mint:{owner}",
                    polis_id=owner,
                    asset_id=spec.asset_id,
                    delta=1.0,
                    reason=f"研发完成获得 {spec.display_name} 许可",
                )
            )

        recipients_for_bonus: list[PolisId] = [owner]

        # 3) 按研发模式分发共同成果/委托成果许可
        if proj.mode == RDMode.JOINT:
            for jp in proj.joint_participants:
                pid = self._pid(jp.polis_id)
                if pid == owner:
                    continue
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=f"{project_id}:mint_joint:{pid}",
                        polis_id=owner,
                        asset_id=spec.asset_id,
                        delta=1.0,
                        reason=f"联合研发签发许可给 {pid}",
                    )
                )
                effects.append(
                    AssetTransferEffect(
                        tx_id=f"{project_id}:xfer_joint:{pid}",
                        sender_id=owner,
                        receiver_id=pid,
                        asset_id=spec.asset_id,
                        qty=1.0,
                        reason=f"联合研发 {spec.display_name} 许可交付",
                    )
                )
                ip.usage_licenses[pid] = UsageLicense(
                    license_id=self._next_id("lic"),
                    tech_id=proj.tech_id,
                    licensor_id=owner,
                    licensee_id=pid,
                    granted_at=SimTime(now),
                )
                if jp.grant_improvement_right:
                    ip.improvement_rights[pid] = ImprovementRight(
                        tech_id=proj.tech_id, holder_id=pid, granted_at=SimTime(now)
                    )
                if jp.revenue_share_ratio > 0.0:
                    ip.revenue_shares.append(
                        RevenueShareAgreement(
                            agreement_id=self._next_id("rev"),
                            tech_id=proj.tech_id,
                            payer_id=owner,
                            beneficiary_id=pid,
                            share_ratio=jp.revenue_share_ratio,
                        )
                    )
                recipients_for_bonus.append(pid)

        elif proj.mode == RDMode.COMMISSIONED and proj.client_id is not None:
            if owner != proj.client_id:
                # 受托方保留所有权，向委托方发放使用许可（及可选改进权）
                effects.append(
                    ProduceOrConsumeEffect(
                        tx_id=f"{project_id}:mint_comm:{proj.client_id}",
                        polis_id=owner,
                        asset_id=spec.asset_id,
                        delta=1.0,
                        reason=f"受托研发签发许可给 {proj.client_id}",
                    )
                )
                effects.append(
                    AssetTransferEffect(
                        tx_id=f"{project_id}:xfer_comm:{proj.client_id}",
                        sender_id=owner,
                        receiver_id=proj.client_id,
                        asset_id=spec.asset_id,
                        qty=1.0,
                        reason=f"受托研发 {spec.display_name} 许可交付",
                    )
                )
                ip.usage_licenses[proj.client_id] = UsageLicense(
                    license_id=self._next_id("lic"),
                    tech_id=proj.tech_id,
                    licensor_id=owner,
                    licensee_id=proj.client_id,
                    granted_at=SimTime(now),
                )
                if proj.client_gets_improvement_right:
                    ip.improvement_rights[proj.client_id] = ImprovementRight(
                        tech_id=proj.tech_id, holder_id=proj.client_id, granted_at=SimTime(now)
                    )
                recipients_for_bonus.append(proj.client_id)

        if effects:
            self.bus.apply_effects(effects)

        for r_pid in recipients_for_bonus:
            self.apply_tech_bonus(r_pid, proj.tech_id)

        self.bus.publish(
            WorldEvent(
                event_type="TechUnlocked",
                time=SimTime(now),
                payload={
                    "project_id": project_id,
                    "tech_id": proj.tech_id,
                    "owner_id": str(owner),
                    "mode": proj.mode.value,
                    "recipients": [str(p) for p in recipients_for_bonus],
                },
            )
        )
        return ip

    # =========================================================================
    # 3. 细粒度知识产权流转（使用许可 / 再许可权 / 改进权 / 收益分成）
    # =========================================================================

    def register_existing_ip(self, tech_id: str, owner_id: str | PolisId) -> IPRecord:
        """为开局已拥有某项技术的城邦建立初始 IP 记录并应用加成。"""
        owner = self._pid(owner_id)
        spec = self.get_spec(tech_id)
        now = SimTime(self.state.clock.now)
        ip = IPRecord(tech_id=tech_id, owner_id=owner, unlocked_at=now)
        ip.improvement_rights[owner] = ImprovementRight(tech_id=tech_id, holder_id=owner, granted_at=now)
        self.ip_records[tech_id] = ip

        if self.state.asset_of(owner, spec.asset_id) < 1.0:
            self.bus.apply_effects(
                [
                    ProduceOrConsumeEffect(
                        tx_id=f"init-ip:{tech_id}:{owner}",
                        polis_id=owner,
                        asset_id=spec.asset_id,
                        delta=1.0,
                        reason=f"初始拥有 {spec.display_name} 许可",
                    )
                ]
            )
        self.apply_tech_bonus(owner, tech_id)
        return ip

    def add_revenue_share(
        self,
        tech_id: str,
        payer_id: str | PolisId,
        beneficiary_id: str | PolisId,
        share_ratio: float,
        duration_seconds: float | None = None,
        agreement_id: str | None = None,
    ) -> RevenueShareAgreement:
        """登记技术许可收入分成协议。"""
        ip = self.ip_records[tech_id]
        payer = self._pid(payer_id)
        beneficiary = self._pid(beneficiary_id)
        now = self.state.clock.now
        ag = RevenueShareAgreement(
            agreement_id=agreement_id or self._next_id("rev"),
            tech_id=tech_id,
            payer_id=payer,
            beneficiary_id=beneficiary,
            share_ratio=share_ratio,
            expires_at=SimTime(now + duration_seconds) if duration_seconds is not None else None,
        )
        ip.revenue_shares.append(ag)
        return ag

    def grant_improvement_right(
        self,
        tech_id: str,
        recipient_id: str | PolisId,
        fee: int | float | Gold = Gold(0),
        duration_seconds: float | None = None,
        exclusive: bool = False,
    ) -> ImprovementRight:
        """由所有权人单独授予改进权（可与使用许可、再许可权分离）。"""
        ip = self.ip_records[tech_id]
        recipient = self._pid(recipient_id)
        gold_fee = to_gold(fee)
        if int(gold_fee) > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=f"imp:{tech_id}:{recipient}:{self._next_id('fee')}",
                        payer_id=recipient,
                        payee_id=ip.owner_id,
                        amount=gold_fee,
                        reason=f"授予 {tech_id} 后续改进权",
                    )
                ]
            )
        now = self.state.clock.now
        imp = ImprovementRight(
            tech_id=tech_id,
            holder_id=recipient,
            granted_at=SimTime(now),
            expires_at=SimTime(now + duration_seconds) if duration_seconds is not None else None,
            exclusive=exclusive,
        )
        ip.improvement_rights[recipient] = imp
        return imp

    def _build_revenue_split_effects(
        self,
        ip: IPRecord,
        buyer: PolisId,
        seller: PolisId,
        gross_price: Gold,
        tx_prefix: str,
        reason: str,
    ) -> list[Effect]:
        """按有效收益分成协议拆分许可收入，确保全部经 SettlementBus 结算。"""
        total = int(gross_price)
        if total <= 0:
            return []

        now = self.state.clock.now
        active_shares = [rs for rs in ip.revenue_shares if rs.payer_id == seller and rs.is_valid_at(now)]
        effects: list[Effect] = []
        distributed = 0

        for idx, rs in enumerate(active_shares):
            cut = int(to_gold(total * rs.share_ratio))
            cut = min(cut, total - distributed)
            if cut > 0 and rs.beneficiary_id != buyer:
                effects.append(
                    CashTransferEffect(
                        tx_id=f"{tx_prefix}:rev:{idx}:{rs.beneficiary_id}",
                        payer_id=buyer,
                        payee_id=rs.beneficiary_id,
                        amount=to_gold(cut),
                        reason=f"{reason}（收益分成 {rs.share_ratio:.0%}）",
                    )
                )
                distributed += cut

        net_to_seller = total - distributed
        if net_to_seller > 0:
            effects.append(
                CashTransferEffect(
                    tx_id=f"{tx_prefix}:seller",
                    payer_id=buyer,
                    payee_id=seller,
                    amount=to_gold(net_to_seller),
                    reason=reason,
                )
            )
        return effects

    def grant_usage_license(
        self,
        tech_id: str,
        recipient_id: str | PolisId,
        price: int | float | Gold,
        duration_seconds: float | None = None,
        allow_breach: bool = False,
        license_id: str | None = None,
    ) -> UsageLicense:
        """所有权人直接签发使用许可：原持有者仍保留使用权与所有权。"""
        ip = self.ip_records[tech_id]
        spec = self.get_spec(tech_id)
        recipient = self._pid(recipient_id)
        if recipient == ip.owner_id:
            raise ValueError("所有权人已拥有使用权，无需向自己签发许可")

        self._check_exclusivity_conflict(ip.owner_id, recipient, spec.category, allow_breach=allow_breach, for_licensing=True)

        lic_id = license_id or self._next_id("lic")
        gross = to_gold(price)
        now = self.state.clock.now

        effects = self._build_revenue_split_effects(
            ip,
            buyer=recipient,
            seller=ip.owner_id,
            gross_price=gross,
            tx_prefix=lic_id,
            reason=f"{spec.display_name} 使用许可费",
        )
        effects.extend(
            [
                ProduceOrConsumeEffect(
                    tx_id=f"{lic_id}:mint",
                    polis_id=ip.owner_id,
                    asset_id=spec.asset_id,
                    delta=1.0,
                    reason=f"签发 {spec.display_name} 许可副本",
                ),
                AssetTransferEffect(
                    tx_id=f"{lic_id}:xfer",
                    sender_id=ip.owner_id,
                    receiver_id=recipient,
                    asset_id=spec.asset_id,
                    qty=1.0,
                    reason=f"交付 {spec.display_name} 使用许可",
                ),
            ]
        )
        self.bus.apply_effects(effects)

        lic = UsageLicense(
            license_id=lic_id,
            tech_id=tech_id,
            licensor_id=ip.owner_id,
            licensee_id=recipient,
            granted_at=SimTime(now),
            expires_at=SimTime(now + duration_seconds) if duration_seconds is not None else None,
        )
        ip.usage_licenses[recipient] = lic
        self.apply_tech_bonus(recipient, tech_id)

        self.bus.publish(
            WorldEvent(
                event_type="TechLicensed",
                time=SimTime(now),
                payload={
                    "license_id": lic_id,
                    "tech_id": tech_id,
                    "licensor_id": str(ip.owner_id),
                    "licensee_id": str(recipient),
                    "price": int(gross),
                },
            )
        )
        return lic

    def grant_sublicense_right(
        self,
        tech_id: str,
        holder_id: str | PolisId,
        max_grants: int,
        duration_seconds: float,
        upfront_fee: int | float | Gold = Gold(0),
        excluded_recipients: list[str | PolisId] | None = None,
        can_transfer_sublicense: bool = False,
        can_improve: bool = False,
        issued_licenses_survive_expiry: bool = True,
        right_id: str | None = None,
    ) -> SublicenseRight:
        """授予再许可权（第 4.5 节：可作为战后重建贷款的对价，默认不可转卖再许可权、不可自行改进）。"""
        ip = self.ip_records[tech_id]
        holder = self._pid(holder_id)
        if max_grants <= 0 or duration_seconds <= 0:
            raise ValueError("再许可次数与有效期必须为正")

        excluded = frozenset(self._pid(r) for r in (excluded_recipients or []))
        rid = right_id or self._next_id("sublic")
        fee = to_gold(upfront_fee)
        if int(fee) > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=f"{rid}:upfront",
                        payer_id=holder,
                        payee_id=ip.owner_id,
                        amount=fee,
                        reason=f"获取 {tech_id} 再许可权（上限 {max_grants} 次）",
                    )
                ]
            )

        now = self.state.clock.now
        sub = SublicenseRight(
            right_id=rid,
            tech_id=tech_id,
            grantor_id=ip.owner_id,
            holder_id=holder,
            max_grants=max_grants,
            granted_at=SimTime(now),
            expires_at=SimTime(now + duration_seconds),
            excluded_recipients=excluded,
            can_transfer_sublicense=can_transfer_sublicense,
            can_improve=can_improve,
            issued_licenses_survive_expiry=issued_licenses_survive_expiry,
        )
        ip.sublicense_rights[rid] = sub
        cid = ContractId(rid)
        self.state.contracts[cid] = {
            "type": "sublicense_right",
            "tech_id": tech_id,
            "grantor_id": str(ip.owner_id),
            "holder_id": str(holder),
            "max_grants": max_grants,
            "expires_at": float(sub.expires_at),
            "excluded_recipients": sorted(str(x) for x in excluded),
            "can_transfer_sublicense": can_transfer_sublicense,
            "can_improve": can_improve,
        }
        self.state.contract_visibility[cid] = Visibility.BILATERAL

        self.bus.publish(
            WorldEvent(
                event_type="SublicenseRightGranted",
                time=SimTime(now),
                payload={"right_id": rid, "tech_id": tech_id, "holder_id": str(holder), "max_grants": max_grants},
            )
        )
        return sub

    def exercise_sublicense(
        self,
        tech_id: str,
        right_id: str,
        recipient_id: str | PolisId,
        price: int | float | Gold,
        license_duration_seconds: float | None = None,
        license_id: str | None = None,
    ) -> UsageLicense:
        """再许可权持有人对外销售使用许可（严格校验名额、期限、禁止受让方名单）。"""
        ip = self.ip_records[tech_id]
        spec = self.get_spec(tech_id)
        sub = ip.sublicense_rights[right_id]
        recipient = self._pid(recipient_id)
        now = self.state.clock.now

        if not sub.active or now >= float(sub.expires_at):
            raise ValueError(f"再许可权 {right_id} 已过期或失效")
        if sub.remaining_grants <= 0:
            raise ValueError(f"再许可权 {right_id} 授权次数已用尽（上限 {sub.max_grants}）")
        if recipient in sub.excluded_recipients:
            raise PermissionError(f"{recipient} 在再许可权 {right_id} 的禁止受让方名单内")
        if recipient == ip.owner_id:
            raise ValueError("无需向原始所有权人出售使用许可")

        lic_id = license_id or self._next_id("sublic-grant")
        gross = to_gold(price)

        effects = self._build_revenue_split_effects(
            ip,
            buyer=recipient,
            seller=sub.holder_id,
            gross_price=gross,
            tx_prefix=lic_id,
            reason=f"{spec.display_name} 再许可销售",
        )
        effects.extend(
            [
                ProduceOrConsumeEffect(
                    tx_id=f"{lic_id}:mint",
                    polis_id=sub.holder_id,
                    asset_id=spec.asset_id,
                    delta=1.0,
                    reason=f"依据再许可权 {right_id} 签发许可副本",
                ),
                AssetTransferEffect(
                    tx_id=f"{lic_id}:xfer",
                    sender_id=sub.holder_id,
                    receiver_id=recipient,
                    asset_id=spec.asset_id,
                    qty=1.0,
                    reason=f"再许可交付 {spec.display_name} 使用许可",
                ),
            ]
        )
        self.bus.apply_effects(effects)

        sub.grants_used += 1
        terminates_with_sub = not sub.issued_licenses_survive_expiry
        expires_at = SimTime(now + license_duration_seconds) if license_duration_seconds is not None else None
        if terminates_with_sub:
            expires_at = sub.expires_at if expires_at is None else SimTime(min(float(expires_at), float(sub.expires_at)))

        lic = UsageLicense(
            license_id=lic_id,
            tech_id=tech_id,
            licensor_id=sub.holder_id,
            licensee_id=recipient,
            granted_at=SimTime(now),
            expires_at=expires_at,
            via_sublicense_id=right_id,
            terminates_with_sublicense=terminates_with_sub,
        )
        ip.usage_licenses[recipient] = lic
        self.apply_tech_bonus(recipient, tech_id)

        self.bus.publish(
            WorldEvent(
                event_type="TechSublicensed",
                time=SimTime(now),
                payload={
                    "license_id": lic_id,
                    "right_id": right_id,
                    "tech_id": tech_id,
                    "sublicensor_id": str(sub.holder_id),
                    "licensee_id": str(recipient),
                    "price": int(gross),
                    "remaining_grants": sub.remaining_grants,
                },
            )
        )
        return lic

    def transfer_sublicense_right(
        self,
        tech_id: str,
        right_id: str,
        new_holder_id: str | PolisId,
        price: int | float | Gold = Gold(0),
    ) -> SublicenseRight:
        """转让再许可权：仅当 can_transfer_sublicense=True 时允许，否则拦截（第 4.5 节）。"""
        ip = self.ip_records[tech_id]
        sub = ip.sublicense_rights[right_id]
        if not sub.can_transfer_sublicense:
            raise PermissionError(f"再许可权 {right_id} 禁止转卖（can_transfer_sublicense=False）")
        new_holder = self._pid(new_holder_id)
        gold_price = to_gold(price)
        if int(gold_price) > 0:
            self.bus.apply_effects(
                [
                    CashTransferEffect(
                        tx_id=f"{right_id}:xfer_right:{new_holder}:{self._next_id('tx')}",
                        payer_id=new_holder,
                        payee_id=sub.holder_id,
                        amount=gold_price,
                        reason=f"转让 {tech_id} 再许可权 {right_id}",
                    )
                ]
            )
        sub.holder_id = new_holder
        return sub

    # =========================================================================
    # 4. 技术估值扩散衰减、加成写入 WorldState 与到期清理
    # =========================================================================

    def evaluate_tech_value(self, tech_id: str) -> TechValuation:
        """计算技术当前市场估值：持证国扩散衰减 + 下一代技术替代衰减。"""
        spec = self.get_spec(tech_id)
        now = self.state.clock.now

        ip = self.ip_records.get(tech_id)
        holder_count = len(ip.active_usage_holders(now)) if ip is not None else 0

        # 查找已解锁的直接或间接后代技术数量
        unlocked_successors = 0
        for other_id, other_spec in self.specs.items():
            if other_spec.predecessor_id == tech_id and other_id in self.ip_records:
                unlocked_successors += 1

        diffusion_factor = 1.0 / (1.0 + self.diffusion_decay_rate * max(0, holder_count - 1))
        obsolescence_factor = self.next_gen_decay_factor ** unlocked_successors

        raw_fair = float(spec.base_market_value) * diffusion_factor * obsolescence_factor
        fair = to_gold(max(1.0, raw_fair))
        min_q = to_gold(max(1.0, raw_fair * 0.85))
        max_q = to_gold(max(1.0, raw_fair * 1.15))

        explanation = (
            f"基准估值 {int(spec.base_market_value)} × 扩散系数 {diffusion_factor:.2f}（{holder_count} 国持有）"
            f" × 替代系数 {obsolescence_factor:.2f}（{unlocked_successors} 项后继技术已解锁）"
        )
        return TechValuation(
            tech_id=tech_id,
            base_value=spec.base_market_value,
            active_holder_count=holder_count,
            unlocked_successor_count=unlocked_successors,
            diffusion_factor=round(diffusion_factor, 4),
            obsolescence_factor=round(obsolescence_factor, 4),
            fair_value=fair,
            min_quote=min_q,
            max_quote=max_q,
            explanation=explanation,
        )

    def apply_tech_bonus(self, polis_id: str | PolisId, tech_id: str) -> bool:
        """幂等地将已解锁技术加成写入城邦 WorldState.profiles[pid].params。"""
        pid = self._pid(polis_id)
        key = (pid, tech_id)
        if key in self._applied_bonuses:
            return False

        spec = self.get_spec(tech_id)
        b = spec.bonus
        params = self.state.profiles[pid].params
        params.farm_tfp = round(params.farm_tfp * b.farm_tfp_mult, 6)
        params.combat_power_per_troop = round(params.combat_power_per_troop * b.combat_power_mult, 6)
        params.research_efficiency = round(params.research_efficiency * b.research_efficiency_mult, 6)
        params.military_training_efficiency = round(params.military_training_efficiency * b.military_training_mult, 6)
        params.warehouse_capacity = round(params.warehouse_capacity * b.warehouse_capacity_mult, 6)
        params.spoilage_rate = round(params.spoilage_rate * b.spoilage_rate_mult, 6)
        params.owned_techs.add(tech_id)
        self._applied_bonuses[key] = b
        return True

    def revoke_tech_bonus(self, polis_id: str | PolisId, tech_id: str) -> bool:
        """撤销已失效许可对应的技术加成。"""
        pid = self._pid(polis_id)
        key = (pid, tech_id)
        b = self._applied_bonuses.pop(key, None)
        if b is None:
            return False

        params = self.state.profiles[pid].params
        params.farm_tfp = round(params.farm_tfp / b.farm_tfp_mult, 6)
        params.combat_power_per_troop = round(params.combat_power_per_troop / b.combat_power_mult, 6)
        params.research_efficiency = round(params.research_efficiency / b.research_efficiency_mult, 6)
        params.military_training_efficiency = round(params.military_training_efficiency / b.military_training_mult, 6)
        params.warehouse_capacity = round(params.warehouse_capacity / b.warehouse_capacity_mult, 6)
        params.spoilage_rate = round(params.spoilage_rate / b.spoilage_rate_mult, 6)
        params.owned_techs.discard(tech_id)
        return True

    def expire_licenses(self, now: float | None = None) -> list[str]:
        """清理到期使用许可，撤销失效加成并注销对应许可资产。"""
        t = self.state.clock.now if now is None else float(now)
        expired_ids: list[str] = []
        effects: list[Effect] = []

        for tech_id, ip in self.ip_records.items():
            spec = self.get_spec(tech_id)
            for pid, lic in list(ip.usage_licenses.items()):
                if not lic.active:
                    continue
                if lic.expires_at is not None and t >= float(lic.expires_at):
                    lic.active = False
                    expired_ids.append(lic.license_id)
                    if pid != ip.owner_id:
                        self.revoke_tech_bonus(pid, tech_id)
                        if self.state.asset_of(pid, spec.asset_id) >= 1.0:
                            effects.append(
                                ProduceOrConsumeEffect(
                                    tx_id=f"{lic.license_id}:expire",
                                    polis_id=pid,
                                    asset_id=spec.asset_id,
                                    delta=-1.0,
                                    reason=f"{spec.display_name} 使用许可到期回收",
                                )
                            )
        if effects:
            self.bus.apply_effects(effects)
        return expired_ids
