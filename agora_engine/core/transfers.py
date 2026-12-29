"""Agora Engine 转移支付与多层级政体纳贡/拨款模块（零第三方依赖 · 100% 复式守恒）。

适配场景：
- 单一城邦制之外的多层级政体（例如：公国都城 + 下属城镇、中央政府 + 地方省份、宗主国 + 藩属国）；
- 全部非税收、非借贷、非贸易类的单向资金或实物转移支付：
  1) 自下而上定期纳贡 / 财税上缴（tribute / remittance）：支持固定额、按可用现金比例、或按实物数量；
  2) 自上而下财政拨款 / 边疆军饷 / 灾荒救济（fiscal_grant / defense_subsidy / disaster_relief）；
  3) 同盟分摊 / 外交援助 / 单向赠与（alliance_levy / foreign_aid / transfer）。

核心铁律：
- 100% 严格通过 SettlementBus 的 CashTransferEffect / AssetTransferEffect 执行，绝不凭空印钞或凭空扣钱；
- 支持设置发送方保命现金底线（min_sender_cash_reserve）：余额不足时不扣成负值，按可付额度部分履约，
  未付差额记入拖欠账本（arrears），供外层游戏触发抗税/叛乱/宗主施压等政治事件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .bus import AssetTransferEffect, CashTransferEffect, Effect, SettlementBus
from .schema import AssetId, PolisId, to_gold
from .world_state import WorldState


class TransferKind(str, Enum):
    TRIBUTE = "tribute"                  # 下属城镇向都城/宗主纳贡上缴
    FISCAL_GRANT = "fiscal_grant"        # 都城/中央向地方财政转移支付/一般性拨款
    DEFENSE_SUBSIDY = "defense_subsidy"  # 边疆军镇专项军饷拨款
    DISASTER_RELIEF = "disaster_relief"  # 灾荒/战后紧急救济转移支付
    ALLIANCE_LEVY = "alliance_levy"      # 联盟/公国共同防务分摊
    GENERAL = "general"                  # 其他协议类单向转移支付


@dataclass
class StandingTransferRule:
    """周期性转移支付/纳贡协议（每周自动结算）。"""

    rule_id: str
    kind: TransferKind
    from_id: str
    to_id: str
    fixed_cash_per_week: float = 0.0
    cash_share_of_available: float = 0.0   # 按发送方当前可用现金的比例上缴（0.0 ~ 0.85）
    asset_transfers: Dict[str, float] = field(default_factory=dict)  # 每周固定实物纳贡/拨付 {asset_id: qty}
    asset_share_of_available: Dict[str, float] = field(default_factory=dict)  # 分成制实物纳贡 {asset_id: ratio 0~0.85}
    min_sender_cash_reserve: float = 0.0   # 发送方最低留存保命现金（绝不扣穿此底线）
    start_week: int = 1
    end_week: Optional[int] = None         # None 表示长期有效直至主动取消
    active: bool = True
    memo: str = ""
    # 累计履约与拖欠台账
    total_cash_paid: float = 0.0
    total_cash_arrears: float = 0.0
    total_assets_paid: Dict[str, float] = field(default_factory=dict)
    total_assets_arrears: Dict[str, float] = field(default_factory=dict)
    weeks_settled: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "kind": self.kind.value,
            "from_id": self.from_id,
            "to_id": self.to_id,
            "fixed_cash_per_week": self.fixed_cash_per_week,
            "cash_share_of_available": self.cash_share_of_available,
            "asset_transfers": dict(self.asset_transfers),
            "asset_share_of_available": dict(self.asset_share_of_available),
            "min_sender_cash_reserve": self.min_sender_cash_reserve,
            "start_week": self.start_week,
            "end_week": self.end_week,
            "active": self.active,
            "memo": self.memo,
            "total_cash_paid": round(self.total_cash_paid, 2),
            "total_cash_arrears": round(self.total_cash_arrears, 2),
            "total_assets_paid": dict(self.total_assets_paid),
            "total_assets_arrears": dict(self.total_assets_arrears),
            "weeks_settled": self.weeks_settled,
        }


@dataclass(frozen=True)
class TransferExecutionRecord:
    """单笔转移支付（一次性或周期性单周）的结算回执。"""

    week: int
    rule_id: Optional[str]
    kind: str
    from_id: str
    to_id: str
    cash_due: float
    cash_paid: float
    cash_shortfall: float
    assets_paid: Dict[str, float]
    assets_shortfall: Dict[str, float]
    memo: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "week": self.week,
            "rule_id": self.rule_id,
            "kind": self.kind,
            "from_id": self.from_id,
            "to_id": self.to_id,
            "cash_due": round(self.cash_due, 2),
            "cash_paid": round(self.cash_paid, 2),
            "cash_shortfall": round(self.cash_shortfall, 2),
            "assets_paid": dict(self.assets_paid),
            "assets_shortfall": dict(self.assets_shortfall),
            "memo": self.memo,
        }


class TransferPaymentBook:
    """统一转移支付与多层级政体隶属账本（100% 复式守恒）。"""

    def __init__(self, ws: WorldState, bus: SettlementBus) -> None:
        self.ws = ws
        self.bus = bus
        self.rules: Dict[str, StandingTransferRule] = {}
        self.records: List[TransferExecutionRecord] = []
        # 可选多层级政体隶属表：{child_town_id: parent_capital_id}
        self.hierarchy: Dict[str, str] = {}
        self._seq = 0

    def _next_tx(self, tag: str) -> str:
        self._seq += 1
        return f"xfr:{tag}:{self._seq}"

    # ------------------------------------------------------------------
    # 1. 多层级政体隶属关系（如：公国都城 -> 下属城镇）
    # ------------------------------------------------------------------

    def set_parent(self, child_id: str, parent_id: Optional[str]) -> None:
        """声明某城镇隶属于某都城/公国（传 None 表示解除隶属）。"""
        cid = str(child_id)
        if parent_id is None:
            self.hierarchy.pop(cid, None)
            return
        pid = str(parent_id)
        if cid == pid:
            raise ValueError("实体不能隶属于自己")
        self.hierarchy[cid] = pid

    def children_of(self, parent_id: str) -> List[str]:
        pid = str(parent_id)
        return sorted(c for c, p in self.hierarchy.items() if p == pid)

    def realm_members(self, capital_id: str) -> List[str]:
        """返回以 capital_id 为核心的整个政体成员列表（递归包含所有下属城镇）。"""
        root = str(capital_id)
        visited: List[str] = [root]
        queue: List[str] = [root]
        while queue:
            cur = queue.pop(0)
            for ch in self.children_of(cur):
                if ch not in visited:
                    visited.append(ch)
                    queue.append(ch)
        return visited

    def realm_consolidated_summary(self, capital_id: str) -> Dict[str, Any]:
        """一键汇总某公国/联邦（都城 + 全部下属城镇）的合并现金、人口、兵力与内部净转移流向。"""
        members = self.realm_members(capital_id)
        member_set = set(members)
        total_cash = 0
        total_pop = 0
        total_troops = 0
        for mid in members:
            pid = PolisId(mid)
            if pid not in self.ws.profiles:
                continue
            total_cash += int(self.ws.cash_of(pid))
            total_pop += int(self.ws.profiles[pid].population.population)
            total_troops += int(self.ws.profiles[pid].params.troops)

        net_flow: Dict[str, float] = {m: 0.0 for m in members}
        internal_volume = 0.0
        for rec in self.records:
            if rec.from_id in member_set and rec.to_id in member_set:
                internal_volume += rec.cash_paid
                net_flow[rec.from_id] -= rec.cash_paid
                net_flow[rec.to_id] += rec.cash_paid

        return {
            "capital_id": str(capital_id),
            "members": members,
            "consolidated_cash": total_cash,
            "consolidated_population": total_pop,
            "consolidated_troops": total_troops,
            "internal_transfer_volume_cash": round(internal_volume, 2),
            "net_cash_transfer_by_member": {k: round(v, 2) for k, v in net_flow.items()},
        }

    # ------------------------------------------------------------------
    # 2. 一次性即时转移支付（拨款 / 救灾 / 临时纳贡）
    # ------------------------------------------------------------------

    def execute_transfer(
        self,
        *,
        from_id: str,
        to_id: str,
        cash_amount: float = 0.0,
        assets: Optional[Dict[str, float]] = None,
        kind: TransferKind | str = TransferKind.GENERAL,
        week: int = 0,
        min_sender_cash_reserve: float = 0.0,
        allow_partial: bool = True,
        rule_id: Optional[str] = None,
        memo: str = "",
        tx_prefix: Optional[str] = None,
    ) -> TransferExecutionRecord:
        """执行一笔 100% 复式守恒的单向现金/实物转移支付（零印钞、零凭空扣减）。"""
        f_pid = PolisId(str(from_id))
        t_pid = PolisId(str(to_id))
        if f_pid == t_pid:
            raise ValueError("转移支付的发送方与接收方不能相同")
        if f_pid not in self.ws.profiles or t_pid not in self.ws.profiles:
            raise KeyError(f"未知的城邦/城镇 ID: {from_id} -> {to_id}")

        kind_val = kind.value if isinstance(kind, TransferKind) else str(kind)
        req_cash = max(0.0, float(cash_amount))
        avail_cash = max(0.0, float(self.ws.available_cash_of(f_pid)) - max(0.0, float(min_sender_cash_reserve)))
        payable_cash = float(int(to_gold(min(req_cash, avail_cash)))) if req_cash > 0 else 0.0
        cash_due_int = float(int(to_gold(req_cash))) if req_cash > 0 else 0.0
        cash_shortfall = max(0.0, cash_due_int - payable_cash)

        req_assets = {str(k): max(0.0, float(v)) for k, v in (assets or {}).items() if float(v) > 0}
        payable_assets: Dict[str, float] = {}
        shortfall_assets: Dict[str, float] = {}
        for aid, qty in req_assets.items():
            avail_q = max(0.0, float(self.ws.available_asset_of(f_pid, aid)))
            pay_q = round(min(qty, avail_q), 4)
            sf_q = round(max(0.0, qty - pay_q), 4)
            if pay_q > 0:
                payable_assets[aid] = pay_q
            if sf_q > 0:
                shortfall_assets[aid] = sf_q

        # 严格全额模式下，只要现金或任一实物不足，直接整笔拦截、零划转
        if not allow_partial and (cash_shortfall > 0 or shortfall_assets):
            rec = TransferExecutionRecord(
                week=int(week),
                rule_id=rule_id,
                kind=kind_val,
                from_id=str(from_id),
                to_id=str(to_id),
                cash_due=cash_due_int,
                cash_paid=0.0,
                cash_shortfall=cash_due_int,
                assets_paid={},
                assets_shortfall=dict(req_assets),
                memo=memo or "余额不足，严格全额转移支付已拦截",
            )
            self.records.append(rec)
            return rec

        base_tx = tx_prefix or self._next_tx(f"w{week}:{from_id}:{to_id}")
        effs: List[Effect] = []
        if payable_cash > 0:
            effs.append(
                CashTransferEffect(
                    tx_id=f"{base_tx}:cash",
                    payer_id=f_pid,
                    payee_id=t_pid,
                    amount=to_gold(payable_cash),
                    reason=f"转移支付[{kind_val}] {from_id}->{to_id} {memo}".strip(),
                )
            )
        for aid, pay_q in payable_assets.items():
            effs.append(
                AssetTransferEffect(
                    tx_id=f"{base_tx}:asset:{aid}",
                    sender_id=f_pid,
                    receiver_id=t_pid,
                    asset_id=AssetId(aid),
                    qty=pay_q,
                    reason=f"实物转移支付[{kind_val}] {from_id}->{to_id} {aid}x{pay_q}",
                )
            )
        if effs:
            self.bus.apply_effects(effs)

        rec = TransferExecutionRecord(
            week=int(week),
            rule_id=rule_id,
            kind=kind_val,
            from_id=str(from_id),
            to_id=str(to_id),
            cash_due=cash_due_int,
            cash_paid=payable_cash,
            cash_shortfall=cash_shortfall,
            assets_paid=payable_assets,
            assets_shortfall=shortfall_assets,
            memo=memo,
        )
        self.records.append(rec)
        return rec

    # ------------------------------------------------------------------
    # 3. 周期性纳贡 / 定期拨款协议管理与周度结算
    # ------------------------------------------------------------------

    def add_standing_rule(self, rule: StandingTransferRule) -> StandingTransferRule:
        if rule.from_id == rule.to_id:
            raise ValueError("周期性转移支付的发送方与接收方不能相同")
        if not (0.0 <= rule.cash_share_of_available <= 0.85):
            raise ValueError("cash_share_of_available 必须位于 [0.0, 0.85]")
        self.rules[rule.rule_id] = rule
        return rule

    def cancel_rule(self, rule_id: str) -> bool:
        r = self.rules.get(rule_id)
        if r is None:
            return False
        r.active = False
        return True

    def settle_weekly(self, *, week: int, tx_prefix: Optional[str] = None) -> List[TransferExecutionRecord]:
        """按周结算全部生效中的纳贡与定期转移支付协议（自动累加履约与拖欠账本）。"""
        settled: List[TransferExecutionRecord] = []
        for rule in list(self.rules.values()):
            if not rule.active:
                continue
            if week < rule.start_week:
                continue
            if rule.end_week is not None and week > rule.end_week:
                rule.active = False
                continue

            f_pid = PolisId(rule.from_id)
            avail_now = max(0.0, float(self.ws.available_cash_of(f_pid)))
            due_cash = rule.fixed_cash_per_week + avail_now * rule.cash_share_of_available

            due_assets: Dict[str, float] = dict(rule.asset_transfers)
            for aid, share in rule.asset_share_of_available.items():
                if share > 0:
                    avail_a = max(0.0, float(self.ws.available_asset_of(f_pid, aid)))
                    due_assets[aid] = round(due_assets.get(aid, 0.0) + avail_a * min(0.85, float(share)), 4)

            rec = self.execute_transfer(
                from_id=rule.from_id,
                to_id=rule.to_id,
                cash_amount=due_cash,
                assets=due_assets,
                kind=rule.kind,
                week=week,
                min_sender_cash_reserve=rule.min_sender_cash_reserve,
                allow_partial=True,
                rule_id=rule.rule_id,
                memo=rule.memo,
                tx_prefix=f"{tx_prefix}:{rule.rule_id}" if tx_prefix else None,
            )
            rule.weeks_settled += 1
            rule.total_cash_paid += rec.cash_paid
            rule.total_cash_arrears += rec.cash_shortfall
            for aid, q in rec.assets_paid.items():
                rule.total_assets_paid[aid] = round(rule.total_assets_paid.get(aid, 0.0) + q, 4)
            for aid, q in rec.assets_shortfall.items():
                rule.total_assets_arrears[aid] = round(rule.total_assets_arrears.get(aid, 0.0) + q, 4)
            settled.append(rec)
        return settled

    def snapshot(self) -> Dict[str, Any]:
        return {
            "hierarchy": dict(self.hierarchy),
            "standing_rules": [r.to_dict() for r in self.rules.values()],
            "recent_transfers": [rec.to_dict() for rec in self.records[-20:]],
            "total_records": len(self.records),
        }
