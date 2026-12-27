"""连续世界时钟（第 5.4 节：固定时间映射与全局调速）。

规则：
- 1x 下现实 1 秒 = 1 标准秒，600 标准秒 = 1 游戏周。
- 所有事件按模拟时刻（标准秒）保存和触发，全局调速只改变现实等待时间，不改到期日。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Callable

SECONDS_PER_WEEK: float = 600.0
SECONDS_PER_DAY: float = SECONDS_PER_WEEK / 7.0


@dataclass(order=True)
class ScheduledEvent:
    due_time: float
    seq: int
    label: str = field(compare=False)
    action: Callable[[], None] = field(compare=False)


class WorldClock:
    def __init__(self, speed: float = 1.0) -> None:
        if speed < 0:
            raise ValueError("倍率不能为负数")
        self._now: float = 0.0
        self._speed: float = float(speed)
        self._seq: int = 0
        self._events: list[ScheduledEvent] = []

    @property
    def now(self) -> float:
        return self._now

    @property
    def speed(self) -> float:
        return self._speed

    def set_speed(self, speed: float) -> None:
        if speed < 0:
            raise ValueError("倍率不能为负数")
        self._speed = float(speed)

    def schedule(self, due_time: float, label: str, action: Callable[[], None]) -> ScheduledEvent:
        if due_time < self._now:
            raise ValueError(f"不能在过去时刻调度事件: due={due_time}, now={self._now}")
        self._seq += 1
        event = ScheduledEvent(due_time=float(due_time), seq=self._seq, label=label, action=action)
        heapq.heappush(self._events, event)
        return event

    def next_event_time(self) -> float | None:
        return self._events[0].due_time if self._events else None

    def pending_events(self) -> list[ScheduledEvent]:
        return sorted(self._events)

    def advance_real_seconds(self, real_seconds: float) -> list[str]:
        """按当前倍率推进现实秒数，依次结算区间内到期事件。"""
        if real_seconds < 0:
            raise ValueError("推进时间不能为负数")
        if self._speed == 0.0 or real_seconds == 0.0:
            return []
        return self.advance_to(self._now + real_seconds * self._speed)

    def advance_to(self, target_sim_time: float) -> list[str]:
        """无等待推进到指定模拟时刻，严格按到期顺序触发事件。"""
        if target_sim_time < self._now:
            raise ValueError(f"目标时刻不能早于当前时刻: target={target_sim_time}, now={self._now}")
        fired: list[str] = []
        while self._events and self._events[0].due_time <= target_sim_time + 1e-9:
            ev = heapq.heappop(self._events)
            self._now = ev.due_time
            ev.action()
            fired.append(ev.label)
        self._now = float(target_sim_time)
        return fired

    def real_wait_seconds(self, target_sim_time: float) -> float | None:
        """在当前倍率下，距目标时刻还需等待多少现实秒；暂停时返回 None。"""
        remaining = max(0.0, target_sim_time - self._now)
        if remaining == 0.0:
            return 0.0
        if self._speed == 0.0:
            return None
        return remaining / self._speed

    def format_real_wait(self, target_sim_time: float) -> str:
        wait = self.real_wait_seconds(target_sim_time)
        if wait is None:
            return "已暂停"
        return format_duration(wait)

    def format_now(self) -> str:
        week = int(self._now // SECONDS_PER_WEEK) + 1
        rem = self._now % SECONDS_PER_WEEK
        day = int(rem // SECONDS_PER_DAY) + 1
        return f"第 {week} 周 第 {day} 天（t={self._now:.0f} 标准秒）"


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours} 小时 {mins} 分 {secs} 秒"
    if mins > 0:
        return f"{mins} 分 {secs} 秒"
    return f"{secs} 秒"
