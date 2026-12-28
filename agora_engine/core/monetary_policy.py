"""零印钞主动货币政策模块：基准利率偏移（加息/降息）与法定存款准备金率（升准/降准）。

核心铁律：
- 绝不凭空向任何城邦注入现金，也绝不凭空扣除任何城邦现金（100% 复式守恒）；
- 所有调控仅作用于“率”与流动性约束：
  1) 基准政策利率偏移（policy_rate_bps，-300 ~ +800 bps）：
     - 同步传导至银行存款利率、对外放贷利率与发债票息；
     - 同步传导至外汇引擎（IRP 利率平价）：加息支撑本币升值、降息引发本币贬值；
  2) 法定存款准备金率（reserve_ratio，5% ~ 60%，默认 20%）：
     - 约束银行可贷额度：max_lendable = max(0, available_cash - deposit_liabilities * reserve_ratio)；
     - 降准释放存量信贷乘数缓解钱荒（零印钞，仅提高货币流速），升准收紧银根并增强抗挤兑缓冲。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional


MIN_POLICY_RATE_BPS = -300   # 最低 -3.00%
MAX_POLICY_RATE_BPS = 800    # 最高 +8.00%
MIN_RESERVE_RATIO = 0.05     # 最低 5%
MAX_RESERVE_RATIO = 0.60     # 最高 60%
DEFAULT_RESERVE_RATIO = 0.20


@dataclass
class MonetaryPolicyStance:
    polis_id: str
    policy_rate_bps: int = 0
    reserve_ratio: float = DEFAULT_RESERVE_RATIO
    last_changed_week: int = 0

    @property
    def policy_rate_offset(self) -> float:
        """返回小数形式的年化政策利率偏移（例如 +100 bps -> +0.01）。"""
        return round(self.policy_rate_bps / 10000.0, 6)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "polis_id": self.polis_id,
            "policy_rate_bps": self.policy_rate_bps,
            "policy_rate_offset_pct": round(self.policy_rate_bps / 100.0, 2),
            "reserve_ratio": round(self.reserve_ratio, 4),
            "reserve_ratio_pct": round(self.reserve_ratio * 100.0, 1),
            "last_changed_week": self.last_changed_week,
        }


@dataclass
class PolicyDecisionEvent:
    week: int
    polis_id: str
    kind: str  # "policy_rate" | "reserve_ratio"
    old_value: float
    new_value: float
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "week": self.week,
            "polis_id": self.polis_id,
            "kind": self.kind,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "reason": self.reason,
        }


class MonetaryPolicyBoard:
    """管理各金融城邦/主权货币当局的利率与准备金率政策立场。"""

    def __init__(self, polis_ids: Iterable[str] = ()) -> None:
        self.stances: Dict[str, MonetaryPolicyStance] = {
            str(pid): MonetaryPolicyStance(polis_id=str(pid)) for pid in polis_ids
        }
        self.history: List[PolicyDecisionEvent] = []

    def stance_of(self, polis_id: str) -> MonetaryPolicyStance:
        pid = str(polis_id)
        if pid not in self.stances:
            self.stances[pid] = MonetaryPolicyStance(polis_id=pid)
        return self.stances[pid]

    def set_policy_rate(
        self,
        polis_id: str,
        *,
        delta_bps: Optional[int] = None,
        target_bps: Optional[int] = None,
        week: int = 0,
        reason: str = "",
    ) -> PolicyDecisionEvent:
        """主动加息或降息（仅调整基准利率偏移，零资金创设）。"""
        st = self.stance_of(polis_id)
        old_bps = st.policy_rate_bps
        if target_bps is not None:
            new_bps = int(target_bps)
        elif delta_bps is not None:
            new_bps = old_bps + int(delta_bps)
        else:
            raise ValueError("必须提供 delta_bps 或 target_bps 之一")
        new_bps = max(MIN_POLICY_RATE_BPS, min(MAX_POLICY_RATE_BPS, new_bps))
        st.policy_rate_bps = new_bps
        st.last_changed_week = int(week)
        evt = PolicyDecisionEvent(
            week=int(week),
            polis_id=str(polis_id),
            kind="policy_rate",
            old_value=float(old_bps),
            new_value=float(new_bps),
            reason=reason,
        )
        self.history.append(evt)
        return evt

    def set_reserve_ratio(
        self,
        polis_id: str,
        *,
        target_ratio: float,
        week: int = 0,
        reason: str = "",
    ) -> PolicyDecisionEvent:
        """主动升准或降准（仅调整法定存款准备金率，零资金创设）。"""
        st = self.stance_of(polis_id)
        old_r = st.reserve_ratio
        new_r = round(max(MIN_RESERVE_RATIO, min(MAX_RESERVE_RATIO, float(target_ratio))), 4)
        st.reserve_ratio = new_r
        st.last_changed_week = int(week)
        evt = PolicyDecisionEvent(
            week=int(week),
            polis_id=str(polis_id),
            kind="reserve_ratio",
            old_value=old_r,
            new_value=new_r,
            reason=reason,
        )
        self.history.append(evt)
        return evt

    def required_reserve(self, polis_id: str, deposit_liabilities: float) -> float:
        """计算法定存款准备金锁定额（银行必须留在账上、不得贷出的现金底线）。"""
        st = self.stance_of(polis_id)
        return round(max(0.0, float(deposit_liabilities)) * st.reserve_ratio, 2)

    def max_lendable_cash(
        self,
        polis_id: str,
        *,
        available_cash: float,
        deposit_liabilities: float,
    ) -> float:
        """在满足法定准备金约束下，当前真正可对外放贷/认购债券的最大现金额度。"""
        req = self.required_reserve(polis_id, deposit_liabilities)
        return round(max(0.0, float(available_cash) - req), 2)

    def effective_lending_rate(self, polis_id: str, base_market_rate: float) -> float:
        """政策利率传导至对外放贷/发债利率（加息推高融资成本，降息压低融资成本）。"""
        st = self.stance_of(polis_id)
        return round(max(0.01, min(0.45, float(base_market_rate) + st.policy_rate_offset)), 4)

    def effective_fx_interest_rate(self, polis_id: str, base_rate: float = 0.04) -> float:
        """政策利率传导至外汇引擎（IRP 利率平价：加息支撑本币升值，降息促本币贬值）。"""
        st = self.stance_of(polis_id)
        return round(max(0.002, min(0.35, float(base_rate) + st.policy_rate_offset)), 4)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "stances": {pid: st.to_dict() for pid, st in sorted(self.stances.items())},
            "recent_decisions": [e.to_dict() for e in self.history[-15:]],
            "total_decisions": len(self.history),
        }
