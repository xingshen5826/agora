"""Agora v2.0 双时间模式统一适配器（core/time_adapter.py）。

解决连续时钟（原 Agora：1周 = 600标准秒，支持倍率调速）与回合制点击下一周
（外部浏览器游戏：所有人点击“下一周”就绪后统一推进 1 整周）之间的经济/金融时间语义对齐问题。

核心数学不变量：
1. 内部所有生产率、折旧率、军费与合同期限仍以【标准周 = 600 标准秒】为唯一计价基准；
2. 连续模式下按 `pro_rata_factor = dt_sim / 600.0` 连续积分；回合制下每次推进精确等于 `1.0` 整周；
3. 回合制下对短于整周的运输/合同期限采用 `ceil(weeks)` 量化为整数周，避免出现 0 周瞬移套利；
4. 回合制下所有玩家在本周提交的动作先入队列，全员点“下一周”时按确定性 5 阶段统一清算，
   彻底消除“谁先点按钮谁先抢到货/先收钱”的先后手不公平。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any

from ..clock import SECONDS_PER_WEEK, WorldClock


class TimeMode(str, Enum):
    CONTINUOUS = "continuous"  # 连续时钟（600标准秒=1周，全局倍率）
    TURN_BASED = "turn_based"  # 回合制（所有真人玩家点击“下一周”后统一推进 1 整周）


# 回合制点击“下一周”时的确定性五阶段清算顺序
TURN_SETTLEMENT_PHASES: tuple[str, ...] = (
    "1_arrivals_and_maturities",   # 在途物资到货 + 到期贷款/债券/存款利息统一按顺位或同级比例清算
    "2_markets_and_fx",            # 交易所统一双向拍卖撮合 + 多币种外汇兑换与汇率更新
    "3_diplomacy_war_and_claims",  # 外交协议、战争结算与双险/常设险联动理赔
    "4_production_and_upkeep",     # 配方化生产、刚性消费、折旧与军费扣除
    "5_snapshot_and_next_week",    # 守恒校验、生成新一周 JSON 快照并重置就绪屏障
)


@dataclass
class TimeStepReport:
    mode: str
    advanced: bool
    previous_week: int
    current_week: int
    sim_seconds_delta: float
    pro_rata_weeks: float
    phases_executed: list[str] = field(default_factory=list)
    waiting_for_players: list[str] = field(default_factory=list)


class DualTimeController:
    """统一管理连续时钟与回合制“全员点击下一周”就绪屏障。"""

    def __init__(
        self,
        clock: WorldClock,
        *,
        mode: TimeMode = TimeMode.TURN_BASED,
        human_players: list[str] | None = None,
    ) -> None:
        self.clock = clock
        self.mode = mode
        self.human_players: set[str] = set(human_players or [])
        self.ready_players: set[str] = set()
        self.current_week: int = int(clock.now // SECONDS_PER_WEEK)

    def set_human_players(self, player_ids: list[str]) -> None:
        self.human_players = set(player_ids)
        self.ready_players &= self.human_players

    def quantize_duration_seconds(self, duration_weeks: float) -> float:
        """统一换算合同/运输时长：连续模式精确到秒；回合制向上取整为整数周，防 0 周漏洞。"""
        w = max(0.0, float(duration_weeks))
        if self.mode == TimeMode.TURN_BASED:
            return float(max(1, math.ceil(w))) * SECONDS_PER_WEEK
        return w * SECONDS_PER_WEEK

    def due_week_from_now(self, duration_weeks: float) -> int:
        if self.mode == TimeMode.TURN_BASED:
            return self.current_week + max(1, math.ceil(max(0.0, float(duration_weeks))))
        return int((self.clock.now + max(0.0, float(duration_weeks)) * SECONDS_PER_WEEK) // SECONDS_PER_WEEK)

    def mark_player_ready(self, polis_id: str) -> dict[str, Any]:
        """回合制：某位真人玩家点击“下一周”按钮。返回是否已全员就绪及剩余等待名单。"""
        if polis_id in self.human_players:
            self.ready_players.add(polis_id)
        waiting = sorted(self.human_players - self.ready_players)
        return {
            "all_ready": len(waiting) == 0,
            "ready_players": sorted(self.ready_players),
            "waiting_for_players": waiting,
        }

    def unmark_player_ready(self, polis_id: str) -> None:
        self.ready_players.discard(polis_id)

    def advance_turn(self, *, force: bool = False, weeks: int = 1) -> TimeStepReport:
        """回合制推进：所有真人玩家均已点击“下一周”（或房主 force=True）时推进整周。"""
        waiting = sorted(self.human_players - self.ready_players)
        if not force and waiting:
            return TimeStepReport(
                mode=self.mode.value,
                advanced=False,
                previous_week=self.current_week,
                current_week=self.current_week,
                sim_seconds_delta=0.0,
                pro_rata_weeks=0.0,
                waiting_for_players=waiting,
            )
        prev_w = self.current_week
        step_w = max(1, int(weeks))
        dt_sim = step_w * SECONDS_PER_WEEK
        self.clock.advance_to(self.clock.now + dt_sim)
        self.current_week = int(round(self.clock.now / SECONDS_PER_WEEK))
        self.ready_players.clear()
        return TimeStepReport(
            mode=self.mode.value,
            advanced=True,
            previous_week=prev_w,
            current_week=self.current_week,
            sim_seconds_delta=dt_sim,
            pro_rata_weeks=float(step_w),
            phases_executed=list(TURN_SETTLEMENT_PHASES),
            waiting_for_players=[],
        )

    def advance_continuous(self, real_seconds: float) -> TimeStepReport:
        """连续时钟模式：按当前全局倍率推进模拟时间，返回按周折算的 pro_rata 积分系数。"""
        prev_w = self.current_week
        before = self.clock.now
        speed = float(getattr(self.clock, "speed", 1.0))
        dt_sim = max(0.0, float(real_seconds)) * max(0.0, speed)
        self.clock.advance_to(before + dt_sim)
        self.current_week = int(self.clock.now // SECONDS_PER_WEEK)
        return TimeStepReport(
            mode=self.mode.value,
            advanced=dt_sim > 0,
            previous_week=prev_w,
            current_week=self.current_week,
            sim_seconds_delta=round(dt_sim, 4),
            pro_rata_weeks=round(dt_sim / SECONDS_PER_WEEK, 6),
        )

    def status_dict(self) -> dict[str, Any]:
        return {
            "time_mode": self.mode.value,
            "current_week": self.current_week,
            "sim_time_seconds": round(float(self.clock.now), 2),
            "speed_multiplier": getattr(self.clock, "speed", 1.0),
            "human_players": sorted(self.human_players),
            "ready_players": sorted(self.ready_players),
            "waiting_for_players": sorted(self.human_players - self.ready_players),
            "settlement_phases": list(TURN_SETTLEMENT_PHASES),
        }
