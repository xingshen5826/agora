"""外部开源库适配层（abcFinance 复式总账、市场撮合与空间均衡、aggregate 精算定价）。"""

from .accounting import MultiPolisAccounting, PolisBook
from .actuarial import DiscreteLossDistribution, LayerPricingResult, price_compound_with_aggregate, price_discrete_layer
from .market import (
    AuctionClearingResult,
    Order,
    SpatialRoute,
    clear_uniform_double_auction,
    solve_spatial_equilibrium,
)

__all__ = [
    "PolisBook",
    "MultiPolisAccounting",
    "Order",
    "AuctionClearingResult",
    "SpatialRoute",
    "clear_uniform_double_auction",
    "solve_spatial_equilibrium",
    "DiscreteLossDistribution",
    "LayerPricingResult",
    "price_discrete_layer",
    "price_compound_with_aggregate",
]
