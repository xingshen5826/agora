"""纯数值地图与商路网络（第 6.1 节：无需图形地图，完全用参数表达空间关系）。

记录内容：
- 节点：城邦 PolisId
- 有向/无向商路边：距离（标准秒）、单周运力、基础单位运费、过境通行费、控制方、基础劫掠风险、禁运标记
- 在途移动对象：货物或部队的起点、终点、出发时刻、预计到达时刻与护航状态
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .schema import AssetId, PolisId, SimTime


@dataclass
class RouteEdge:
    origin: PolisId
    destination: PolisId
    distance_seconds: float        # 运输/行军耗时（标准秒，600s = 1 周）
    capacity_per_week: float       # 单周最大运力
    base_freight_per_unit: float   # 单位基础运费
    toll_per_unit: float = 0.0     # 沿途控制方收取的通行费
    controller_id: PolisId | None = None
    base_raid_risk: float = 0.0    # 基础劫掠风险概率（0~1）
    embargoed: bool = False        # 是否封锁/禁运


@dataclass
class InTransitMovement:
    movement_id: str
    kind: str                      # "cargo" | "troops"
    owner_id: PolisId
    origin: PolisId
    destination: PolisId
    depart_time: SimTime
    arrival_time: SimTime
    asset_id: AssetId | None = None
    qty: float = 0.0
    escorted: bool = False
    completed: bool = False


class NumericMap:
    """全数值逻辑地图（支持任意城邦对之间的路径参数查询与在途记录）。"""

    def __init__(self) -> None:
        self.edges: dict[tuple[PolisId, PolisId], RouteEdge] = {}
        self.movements: list[InTransitMovement] = []

    def add_route(
        self,
        origin: str | PolisId,
        destination: str | PolisId,
        distance_seconds: float,
        capacity_per_week: float,
        base_freight_per_unit: float,
        toll_per_unit: float = 0.0,
        controller_id: str | PolisId | None = None,
        base_raid_risk: float = 0.0,
        bidirectional: bool = True,
    ) -> RouteEdge:
        o, d = PolisId(str(origin)), PolisId(str(destination))
        ctrl = PolisId(str(controller_id)) if controller_id is not None else None
        edge = RouteEdge(
            origin=o,
            destination=d,
            distance_seconds=float(distance_seconds),
            capacity_per_week=float(capacity_per_week),
            base_freight_per_unit=float(base_freight_per_unit),
            toll_per_unit=float(toll_per_unit),
            controller_id=ctrl,
            base_raid_risk=float(base_raid_risk),
        )
        self.edges[(o, d)] = edge
        if bidirectional:
            self.edges[(d, o)] = RouteEdge(
                origin=d,
                destination=o,
                distance_seconds=float(distance_seconds),
                capacity_per_week=float(capacity_per_week),
                base_freight_per_unit=float(base_freight_per_unit),
                toll_per_unit=float(toll_per_unit),
                controller_id=ctrl,
                base_raid_risk=float(base_raid_risk),
            )
        return edge

    def get_route(self, origin: str | PolisId, destination: str | PolisId) -> RouteEdge:
        key = (PolisId(str(origin)), PolisId(str(destination)))
        if key not in self.edges:
            raise KeyError(f"未定义商路: {key[0]} -> {key[1]}")
        return self.edges[key]

    def outgoing_routes(self, origin: str | PolisId) -> list[RouteEdge]:
        o = PolisId(str(origin))
        return [e for (src, _), e in self.edges.items() if src == o]
