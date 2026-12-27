"""世界天气、定向机遇任务与阵营分野机制（纯逻辑模块，所有财务变更均由调用方经 SettlementBus 入总账）。"""

from __future__ import annotations

from dataclasses import dataclass
import random
from typing import Any


@dataclass(frozen=True)
class WeatherState:
    code: str
    name: str
    description: str
    agri_role_tfp_mult: float
    other_role_tfp_mult: float
    freight_mult: float
    raid_mult: float
    military_upkeep_mult: float
    tech_fin_impact_note: str


WEATHER_CATALOG: list[tuple[WeatherState, float]] = [
    (
        WeatherState(
            code="bountiful",
            name="风调雨顺",
            description="降水充沛气候温和，各邦农业增产，商路畅通。",
            agri_role_tfp_mult=1.14,
            other_role_tfp_mult=1.08,
            freight_mult=0.95,
            raid_mult=0.90,
            military_upkeep_mult=0.98,
            tech_fin_impact_note="科技与金融环境稳定利好",
        ),
        0.34,
    ),
    (
        WeatherState(
            code="normal",
            name="气候平稳",
            description="常规季节气候，各项产出与物流成本处于基准水平。",
            agri_role_tfp_mult=1.00,
            other_role_tfp_mult=1.00,
            freight_mult=1.00,
            raid_mult=1.00,
            military_upkeep_mult=1.00,
            tech_fin_impact_note="科技与金融无额外波动",
        ),
        0.24,
    ),
    (
        WeatherState(
            code="drought",
            name="大旱之季",
            description="持续干旱重创农业收成，行军与商队补给成本上升；科技与金融受冲击极小。",
            agri_role_tfp_mult=0.72,
            other_role_tfp_mult=0.86,
            freight_mult=1.20,
            raid_mult=1.20,
            military_upkeep_mult=1.10,
            tech_fin_impact_note="科技与金融几乎不受影响，抗旱科技与信贷需求上升",
        ),
        0.24,
    ),
    (
        WeatherState(
            code="blizzard",
            name="寒潮风暴",
            description="严寒与暴风雪削弱农产并显著推高商路运费、劫掠风险与军费维持；科技与金融受冲击极小。",
            agri_role_tfp_mult=0.78,
            other_role_tfp_mult=0.88,
            freight_mult=1.35,
            raid_mult=1.30,
            military_upkeep_mult=1.15,
            tech_fin_impact_note="科技与金融受冲击微弱，避险资金流入金融邦",
        ),
        0.18,
    ),
]


def roll_weather(rng: random.Random) -> WeatherState:
    states = [item[0] for item in WEATHER_CATALOG]
    weights = [item[1] for item in WEATHER_CATALOG]
    return rng.choices(states, weights=weights, k=1)[0]


@dataclass(frozen=True)
class OpportunitySpec:
    opp_id: str
    role: str
    title: str
    cost_cash: int
    reward_summary: str
    effects: dict[str, float]


OPPORTUNITY_POOL: dict[str, list[OpportunitySpec]] = {
    "agriculture": [
        OpportunitySpec(
            opp_id="agr_elite_seeds",
            role="agriculture",
            title="引种高产良种",
            cost_cash=480,
            reward_summary="永久提升农业全要素效率 +0.08",
            effects={"farm_tfp": 0.08},
        ),
        OpportunitySpec(
            opp_id="agr_reclaim_land",
            role="agriculture",
            title="河谷垦荒扩田",
            cost_cash=620,
            reward_summary="永久增加肥沃耕地 +10 单位，但需投入大笔资金",
            effects={"farmland": 10.0},
        ),
    ],
    "tech": [
        OpportunitySpec(
            opp_id="tech_symposium",
            role="tech",
            title="跨邦学术博览会",
            cost_cash=520,
            reward_summary="永久提升科研效率 +0.12 且吸引高端人才 +6",
            effects={"research_efficiency": 0.12, "talent": 6.0},
        ),
        OpportunitySpec(
            opp_id="tech_lab_upgrade",
            role="tech",
            title="精密工坊扩建",
            cost_cash=640,
            reward_summary="永久增加资本存量 +200 并修复设施完整度至 1.0",
            effects={"capital_stock": 200.0, "repair_full": 1.0},
        ),
    ],
    "finance": [
        OpportunitySpec(
            opp_id="fin_sovereign_underwrite",
            role="finance",
            title="主权票据承销专营",
            cost_cash=750,
            reward_summary="立即回收承销佣金 1,050（净赚 300）且永久提升承保上限 +1,500",
            effects={"cash_bonus": 1050.0, "underwriting_limit": 1500.0},
        ),
        OpportunitySpec(
            opp_id="fin_clearing_hub",
            role="finance",
            title="离岸清算中心牌照",
            cost_cash=580,
            reward_summary="永久增加资本存量 +220 且市场情报等级 +0.08",
            effects={"capital_stock": 220.0, "market_info_level": 0.08},
        ),
    ],
    "trade": [
        OpportunitySpec(
            opp_id="trade_new_route",
            role="trade",
            title="开辟新商道特许权",
            cost_cash=600,
            reward_summary="立即获贸易红利 900（净赚 300）且永久扩容仓库 +600",
            effects={"cash_bonus": 900.0, "warehouse_capacity": 600.0},
        ),
        OpportunitySpec(
            opp_id="trade_fleet_expand",
            role="trade",
            title="商队运力升级",
            cost_cash=480,
            reward_summary="永久增加资本存量 +180 且提升农业补给效率 +0.05",
            effects={"capital_stock": 180.0, "farm_tfp": 0.05},
        ),
    ],
    "military": [
        OpportunitySpec(
            opp_id="mil_elite_levy",
            role="military",
            title="精锐雇佣军整编",
            cost_cash=520,
            reward_summary="立即扩充精锐兵力 +45 且永久提升单兵战力 +0.06",
            effects={"troops": 45.0, "combat_power_per_troop": 0.06},
        ),
        OpportunitySpec(
            opp_id="mil_arsenal_reform",
            role="military",
            title="重装军工革新",
            cost_cash=620,
            reward_summary="永久提升单兵战力 +0.08 且降低军备制造成本 -0.05",
            effects={"combat_power_per_troop": 0.08, "arms_cost_multiplier": -0.05},
        ),
    ],
}


def sample_opportunity_for_role(role: str, rng: random.Random) -> OpportunitySpec | None:
    candidates = OPPORTUNITY_POOL.get(role)
    if not candidates:
        return None
    return rng.choice(candidates)

