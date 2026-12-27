"""Agora 核心数学模型层（生产/人口人才、信贷/债券、战争与双向承保、隐含评价）。"""

from .credit import (
    Claim,
    LoanDistribution,
    QuoteBand,
    liquidate_cash,
    loan_breakeven_rate,
    loan_expected_return,
    quote_loan_band,
    war_bond_breakeven_win_prob,
    war_bond_expected_return,
)
from .evaluation import (
    BilateralFacts,
    CountryEvaluation,
    PolisFacts,
    evaluate_bilateral_dependency,
    evaluate_country,
)
from .production import (
    PopulationState,
    TalentSlotManager,
    advance_population_talent,
    cobb_douglas,
    leontief,
)
from .war_insurance import (
    BondCreditPolicy,
    DualUnderwritingReport,
    PropertyWarPolicy,
    WarScenarioOutcome,
    evaluate_dual_underwriting,
)

__all__ = [
    "cobb_douglas",
    "leontief",
    "PopulationState",
    "TalentSlotManager",
    "advance_population_talent",
    "LoanDistribution",
    "QuoteBand",
    "Claim",
    "loan_expected_return",
    "loan_breakeven_rate",
    "war_bond_expected_return",
    "war_bond_breakeven_win_prob",
    "quote_loan_band",
    "liquidate_cash",
    "WarScenarioOutcome",
    "PropertyWarPolicy",
    "BondCreditPolicy",
    "DualUnderwritingReport",
    "evaluate_dual_underwriting",
    "PolisFacts",
    "BilateralFacts",
    "CountryEvaluation",
    "evaluate_country",
    "evaluate_bilateral_dependency",
]
