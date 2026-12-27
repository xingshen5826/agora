"""市场撮合（统一价双向拍卖）与空间价格均衡模块（T02 与 Hexchange 思路）。

说明：
- PyMarket 0.7.6 在 pandas 3.x Copy-on-Write 下存在只读视图赋值报错，按规范第 1 节原则，
  此处以纯 Python/NumPy 清晰实现多单位统一价双向拍卖，原生支持同价按比例分配、空盘/不交叉、锁货校验。
- 空间均衡模块参考 Hexchange（MIT）的跨节点套利与容量约束思路，只输出参考均衡价与流向，不替玩家强制自动发货。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Order:
    order_id: str
    trader_id: str
    side: str          # "buy" | "sell"
    price: float
    qty: float
    locked: bool = False  # True 表示该笔货/资金已被锁定，不可成交


@dataclass(frozen=True)
class Fill:
    order_id: str
    trader_id: str
    side: str
    qty: float
    price: float


@dataclass
class AuctionClearingResult:
    cleared: bool
    clearing_price: float | None
    price_low: float | None
    price_high: float | None
    total_volume: float
    total_turnover: float
    fills: list[Fill] = field(default_factory=list)
    note: str = ""


def clear_uniform_double_auction(orders: list[Order], midpoint: bool = True) -> AuctionClearingResult:
    """多单位统一价双向拍卖（成交量最大化，支持部分成交与同价按比例分配，严格对齐 T02）。"""
    active = [o for o in orders if not o.locked and o.qty > 0]
    buys = sorted([o for o in active if o.side == "buy"], key=lambda o: -o.price)
    sells = sorted([o for o in active if o.side == "sell"], key=lambda o: o.price)

    if not buys or not sells:
        return AuctionClearingResult(False, None, None, None, 0.0, 0.0, [], "买盘或卖盘为空，无成交")

    if buys[0].price < sells[0].price:
        return AuctionClearingResult(
            False,
            None,
            None,
            None,
            0.0,
            0.0,
            [],
            f"最高买价 {buys[0].price} 低于最低卖价 {sells[0].price}，价格不交叉",
        )

    # 1) 在所有候选价格点寻找最大成交量及合法出清价区间
    candidate_prices = sorted({o.price for o in active})

    def demand_at(p: float) -> float:
        return sum(o.qty for o in buys if o.price >= p)

    def supply_at(p: float) -> float:
        return sum(o.qty for o in sells if o.price <= p)

    vol_by_price = [(p, min(demand_at(p), supply_at(p))) for p in candidate_prices]
    max_vol = max(v for _, v in vol_by_price)
    if max_vol <= 0:
        return AuctionClearingResult(False, None, None, None, 0.0, 0.0, [], "最大成交量为 0")

    best_prices = [p for p, v in vol_by_price if abs(v - max_vol) < 1e-9]
    price_low = min(best_prices)
    price_high = max(best_prices)
    clearing_price = (price_low + price_high) / 2.0 if midpoint else price_low

    # 2) 按价格优先、同价按比例分配成交量（保证对称性）
    def allocate_side(side_orders: list[Order], target_vol: float, is_buy: bool) -> list[Fill]:
        fills: list[Fill] = []
        remaining = target_vol
        # 按价格档位分组
        price_levels = sorted({o.price for o in side_orders}, reverse=is_buy)
        for lvl in price_levels:
            if remaining <= 1e-9:
                break
            if is_buy and lvl < clearing_price - 1e-9:
                break
            if not is_buy and lvl > clearing_price + 1e-9:
                break
            group = [o for o in side_orders if abs(o.price - lvl) < 1e-9]
            group_qty = sum(o.qty for o in group)
            if group_qty <= remaining + 1e-9:
                for o in group:
                    fills.append(Fill(o.order_id, o.trader_id, o.side, o.qty, clearing_price))
                remaining -= group_qty
            else:
                ratio = remaining / group_qty
                for o in group:
                    fills.append(Fill(o.order_id, o.trader_id, o.side, round(o.qty * ratio, 6), clearing_price))
                remaining = 0.0
        return fills

    buy_fills = allocate_side(buys, max_vol, is_buy=True)
    sell_fills = allocate_side(sells, max_vol, is_buy=False)

    return AuctionClearingResult(
        cleared=True,
        clearing_price=clearing_price,
        price_low=price_low,
        price_high=price_high,
        total_volume=max_vol,
        total_turnover=max_vol * clearing_price,
        fills=buy_fills + sell_fills,
        note=f"统一价区间 [{price_low}, {price_high}]，出清价 {clearing_price}，成交量 {max_vol}",
    )


@dataclass(frozen=True)
class SpatialRoute:
    origin: str
    destination: str
    unit_transport_cost: float  # 含运费、通行费与风险溢价
    capacity: float             # 单期最大运力（0 表示禁运）
    embargoed: bool = False


def solve_spatial_equilibrium(
    local_prices: dict[str, float],
    routes: list[SpatialRoute],
) -> list[dict[str, float | str]]:
    """空间价差与套利参考求解（参考 Hexchange 思路，只输出套利机会与运力上限，不替玩家自动发货）。"""
    opportunities: list[dict[str, float | str]] = []
    for r in routes:
        if r.embargoed or r.capacity <= 0:
            opportunities.append(
                {
                    "route": f"{r.origin}->{r.destination}",
                    "status": "blocked_or_embargoed",
                    "unit_arbitrage_margin": 0.0,
                    "max_profitable_qty": 0.0,
                }
            )
            continue
        p_orig = local_prices[r.origin]
        p_dest = local_prices[r.destination]
        margin = p_dest - p_orig - r.unit_transport_cost
        opportunities.append(
            {
                "route": f"{r.origin}->{r.destination}",
                "status": "profitable" if margin > 0 else "no_arbitrage",
                "origin_price": p_orig,
                "dest_price": p_dest,
                "transport_cost": r.unit_transport_cost,
                "unit_arbitrage_margin": round(margin, 4),
                "max_profitable_qty": r.capacity if margin > 0 else 0.0,
            }
        )
    return opportunities
