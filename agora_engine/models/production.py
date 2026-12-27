"""生产、人口与人才模型（第 2.1、4.2、5.3 节与 T03）。

已按发起人定案简化人才规则：
- 人才严格按自然新增人口的固定比例产出（保留小数累计），不设教育培养/留学系统。
- 人才可以永久买卖（迁移）或临时租借（外派），严禁一人同时在两地计入可用岗位。
"""

from __future__ import annotations

from dataclasses import dataclass, field


def cobb_douglas(
    tfp: float,
    land: float,
    labor: float,
    capital: float,
    alpha: float = 0.4,
    beta: float = 0.4,
    gamma: float = 0.2,
    subsistence_floor: float = 0.0,
) -> float:
    """柯布—道格拉斯生产函数 Y = A * T^alpha * L^beta * K^gamma。"""
    if tfp <= 0 or land <= 0 or labor <= 0 or capital <= 0:
        return max(0.0, subsistence_floor)
    output = tfp * (land ** alpha) * (labor ** beta) * (capital ** gamma)
    return output + max(0.0, subsistence_floor)


def leontief(inputs: dict[str, float], recipe: dict[str, float]) -> float:
    """Leontief 固定配方最短板产出：缺关键原料时多投金币无法绕过物理限制。"""
    if not recipe:
        return 0.0
    ratios: list[float] = []
    for item, req in recipe.items():
        if req <= 0:
            continue
        avail = max(0.0, inputs.get(item, 0.0))
        ratios.append(avail / req)
    return min(ratios) if ratios else 0.0


@dataclass
class PopulationState:
    population: int                 # 本国户籍总人口（包含本国人才）
    talent: int                     # 本国自有产权人才（talent <= population）
    talent_fractional: float = 0.0  # 小数累计，避免小增量被截断
    leased_out_talent: int = 0      # 已租借/外派给别国的人才（本国暂不可用）
    leased_in_talent: int = 0       # 从别国租入的人才（本国暂可用，不计入本国总人口）

    def __post_init__(self) -> None:
        if self.population < 0 or self.talent < 0:
            raise ValueError("人口与人才不能为负")
        if self.talent > self.population:
            raise ValueError("自有人才数量不能超过总人口")
        if self.leased_out_talent < 0 or self.leased_in_talent < 0:
            raise ValueError("租借人才数不能为负")
        if self.leased_out_talent > self.talent:
            raise ValueError("外派租出的人才不能超过本国自有总数")

    @property
    def ordinary_population(self) -> int:
        return self.population - self.talent

    @property
    def effective_talent(self) -> int:
        """当前真正在本国在岗可用的人才总数 = 自有 - 租出 + 租入。"""
        return self.talent - self.leased_out_talent + self.leased_in_talent


def advance_population_talent(
    state: PopulationState,
    natural_births: int,
    base_talent_rate: float = 0.02,
) -> dict[str, float | int]:
    """推进一期人口与人才自然演化：
    - 仅由自然新增人口按 base_talent_rate 产生新人才（默认每 100 新增产生 2 名），保留小数累计。
    - 不再包含复杂的留学/教育转化。
    """
    births = max(0, natural_births)
    state.population += births

    total_gain = state.talent_fractional + births * max(0.0, base_talent_rate)
    whole_new_talent = min(int(total_gain), state.population - state.talent)
    state.talent += whole_new_talent
    state.talent_fractional = max(0.0, total_gain - whole_new_talent)

    return {
        "new_population": state.population,
        "new_talent": state.talent,
        "effective_talent": state.effective_talent,
        "whole_talent_added": whole_new_talent,
        "fractional_carry": round(state.talent_fractional, 4),
    }


@dataclass
class TalentSlotManager:
    """人才岗位占用管理（第 2.1 节混合规则）。"""

    allocations: dict[str, int] = field(default_factory=dict)

    @property
    def used_slots(self) -> int:
        return sum(self.allocations.values())

    def available_slots(self, effective_talent: int) -> int:
        return max(0, effective_talent - self.used_slots)

    def assign(self, business_line: str, required_talent: int, effective_talent: int) -> tuple[bool, str]:
        if required_talent < 0:
            raise ValueError("岗位需求不能为负")
        current = self.allocations.get(business_line, 0)
        delta = required_talent - current
        if delta > self.available_slots(effective_talent):
            return (
                False,
                f"人才不足：业务 {business_line} 需额外 {delta} 名人才，当前仅剩 {self.available_slots(effective_talent)} 名可用。",
            )
        if required_talent == 0:
            self.allocations.pop(business_line, None)
        else:
            self.allocations[business_line] = required_talent
        return (True, f"业务 {business_line} 岗位已设为 {required_talent} 名（已用 {self.used_slots}/{effective_talent}）。")
