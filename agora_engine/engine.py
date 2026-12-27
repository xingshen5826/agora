"""AgoraEngine 统一引擎入口：串联连续时钟、复式总账、市场撮合、精算与核心数学模型。"""

from __future__ import annotations

from .adapters.accounting import MultiPolisAccounting
from .adapters.actuarial import (
    DiscreteLossDistribution,
    price_compound_with_aggregate,
    price_discrete_layer,
)
from .adapters.market import (
    Order,
    SpatialRoute,
    clear_uniform_double_auction,
    solve_spatial_equilibrium,
)
from .clock import WorldClock
from .models import (
    BilateralFacts,
    BondCreditPolicy,
    Claim,
    LoanDistribution,
    PolisFacts,
    PopulationState,
    PropertyWarPolicy,
    TalentSlotManager,
    WarScenarioOutcome,
    advance_population_talent,
    cobb_douglas,
    evaluate_bilateral_dependency,
    evaluate_country,
    evaluate_dual_underwriting,
    leontief,
    liquidate_cash,
    loan_breakeven_rate,
    loan_expected_return,
    quote_loan_band,
    war_bond_breakeven_win_prob,
    war_bond_expected_return,
)


class AgoraEngine:
    """无界面可独立运行的 Agora 政经引擎统一门面。"""

    def __init__(self, speed: float = 1.0) -> None:
        self.clock = WorldClock(speed=speed)
        self.accounting = MultiPolisAccounting()

    # 快捷暴露核心能力（调用方既可直接用子模块，也可通过统一引擎访问）
    clear_auction = staticmethod(clear_uniform_double_auction)
    solve_spatial_trade = staticmethod(solve_spatial_equilibrium)
    price_insurance_layer = staticmethod(price_discrete_layer)
    price_compound_portfolio = staticmethod(price_compound_with_aggregate)

    cobb_douglas = staticmethod(cobb_douglas)
    leontief = staticmethod(leontief)
    advance_population_talent = staticmethod(advance_population_talent)

    loan_expected_return = staticmethod(loan_expected_return)
    loan_breakeven_rate = staticmethod(loan_breakeven_rate)
    war_bond_expected_return = staticmethod(war_bond_expected_return)
    war_bond_breakeven_win_prob = staticmethod(war_bond_breakeven_win_prob)
    quote_loan_band = staticmethod(quote_loan_band)
    liquidate_cash = staticmethod(liquidate_cash)

    evaluate_dual_underwriting = staticmethod(evaluate_dual_underwriting)
    evaluate_country = staticmethod(evaluate_country)
    evaluate_bilateral_dependency = staticmethod(evaluate_bilateral_dependency)


__all__ = [
    "AgoraEngine",
    "Order",
    "SpatialRoute",
    "DiscreteLossDistribution",
    "PopulationState",
    "TalentSlotManager",
    "LoanDistribution",
    "Claim",
    "WarScenarioOutcome",
    "PropertyWarPolicy",
    "BondCreditPolicy",
    "PolisFacts",
    "BilateralFacts",
]
