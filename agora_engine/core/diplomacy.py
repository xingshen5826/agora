"""Agora v1.4 多维定向外交账本与不对称贸易依赖度计算（构想 §3.1）。

核心原则：
- 关系按方向（A -> B 与 B -> A 可不对称）且分四个独立维度记录：
  1. military_trust（军事互信）
  2. commercial_reliability（商业履约）
  3. financial_credit（金融信用）
  4. tech_confidentiality（技术保密）
- 一次扣货、劫掠或单次违约只精准扣减对应维度，不自动清空其他领域的既有合作；
- 实时统计近 8 周双边贸易流，计算出口依赖度、进口依赖度、储备周数与替代周期（substitution_weeks）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .schema import PolisId
from .world_state import WorldState

VALID_DOMAINS: tuple[str, ...] = (
    "military_trust",
    "commercial_reliability",
    "financial_credit",
    "tech_confidentiality",
)


def _clamp01(v: float) -> float:
    return round(max(0.0, min(1.0, v)), 4)


@dataclass
class DirectionalRelation:
    """A 对 B 的四维定向关系账。"""

    military_trust: float = 0.50
    commercial_reliability: float = 0.55
    financial_credit: float = 0.55
    tech_confidentiality: float = 0.50

    def get(self, domain: str) -> float:
        return float(getattr(self, domain, 0.50))

    def adjust(self, domain: str, delta: float) -> float:
        if domain not in VALID_DOMAINS:
            return self.composite()
        new_val = _clamp01(self.get(domain) + delta)
        setattr(self, domain, new_val)
        return new_val

    def composite(self) -> float:
        return round(
            0.30 * self.military_trust
            + 0.25 * self.commercial_reliability
            + 0.25 * self.financial_credit
            + 0.20 * self.tech_confidentiality,
            4,
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "mil": round(self.military_trust, 2),
            "com": round(self.commercial_reliability, 2),
            "fin": round(self.financial_credit, 2),
            "tech": round(self.tech_confidentiality, 2),
            "overall": round(self.composite(), 2),
        }


@dataclass
class TradeFlowEntry:
    week: int
    exporter: str
    importer: str
    asset_id: str
    value_gold: float


class MultilateralDiplomacyLedger:
    """全城邦多维定向外交账本与不对称依赖度监测器。"""

    def __init__(self, polis_ids: list[str]) -> None:
        self.polis_ids = list(polis_ids)
        self.relations: dict[str, dict[str, DirectionalRelation]] = {
            a: {b: DirectionalRelation() for b in polis_ids if b != a}
            for a in polis_ids
        }
        self.trade_flows: list[TradeFlowEntry] = []
        self.event_log: list[dict[str, Any]] = []

    def get_relation(self, observer_id: str, target_id: str) -> DirectionalRelation:
        if observer_id not in self.relations:
            self.relations[observer_id] = {}
        if target_id not in self.relations[observer_id]:
            self.relations[observer_id][target_id] = DirectionalRelation()
        return self.relations[observer_id][target_id]

    def record_event(
        self,
        *,
        week: int,
        observer_id: str,
        target_id: str,
        domain: str,
        delta: float,
        reason: str,
        symmetric: bool = False,
        ws: WorldState | None = None,
    ) -> None:
        """定向记录外交/履约事件，仅修改指定维度（绝不清空无关维度），并可选同步至 WorldState。"""
        if observer_id == target_id or domain not in VALID_DOMAINS:
            return
        new_val = self.get_relation(observer_id, target_id).adjust(domain, delta)
        self.event_log.append(
            {
                "week": week,
                "observer": observer_id,
                "target": target_id,
                "domain": domain,
                "delta": round(delta, 3),
                "new_val": round(new_val, 3),
                "reason": reason,
            }
        )
        if ws is not None:
            self._sync_to_ws(ws, observer_id, target_id)
        if symmetric:
            self.get_relation(target_id, observer_id).adjust(domain, delta)
            if ws is not None:
                self._sync_to_ws(ws, target_id, observer_id)

    def _sync_to_ws(self, ws: WorldState, a: str, b: str) -> None:
        try:
            r = self.get_relation(a, b)
            ws_rel = ws.get_relation(PolisId(a), PolisId(b))
            ws_rel.military_trust = r.military_trust
            ws_rel.trade_fulfillment = r.commercial_reliability
            ws_rel.financial_credit = r.financial_credit
            ws_rel.tech_secrecy = r.tech_confidentiality
        except Exception:
            pass

    def sync_faction_bonus(self, members: list[str], week: int) -> None:
        """同阵营成员每周温和深化军事互信与商业履约。"""
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                self.get_relation(a, b).adjust("military_trust", 0.008)
                self.get_relation(b, a).adjust("military_trust", 0.008)
                self.get_relation(a, b).adjust("commercial_reliability", 0.004)
                self.get_relation(b, a).adjust("commercial_reliability", 0.004)

    def record_trade_flow(
        self,
        *,
        week: int,
        exporter: str,
        importer: str,
        asset_id: str,
        value_gold: float,
    ) -> None:
        if exporter == importer or value_gold <= 0:
            return
        self.trade_flows.append(TradeFlowEntry(week, exporter, importer, asset_id, float(value_gold)))
        # 保留最近 16 周窗口以控制内存
        if len(self.trade_flows) > 2000:
            cutoff = week - 16
            self.trade_flows = [e for e in self.trade_flows if e.week >= cutoff]

    def compute_asymmetric_dependency(
        self,
        *,
        observer_id: str,
        partner_id: str,
        week: int,
        ws: WorldState,
        window_weeks: int = 8,
    ) -> dict[str, float]:
        """计算 observer 对 partner 的不对称贸易依赖度、口粮储备周数与断供替代周期。"""
        cutoff = max(1, week - window_weeks)
        recent = [e for e in self.trade_flows if e.week >= cutoff]

        obs_exports_total = sum(e.value_gold for e in recent if e.exporter == observer_id)
        obs_exports_to_p = sum(e.value_gold for e in recent if e.exporter == observer_id and e.importer == partner_id)
        obs_imports_total = sum(e.value_gold for e in recent if e.importer == observer_id)
        obs_imports_from_p = sum(e.value_gold for e in recent if e.importer == observer_id and e.exporter == partner_id)

        export_share = obs_exports_to_p / obs_exports_total if obs_exports_total > 0 else 0.0
        import_share = obs_imports_from_p / obs_imports_total if obs_imports_total > 0 else 0.0

        # 口粮储备周数
        prof = ws.profiles[PolisId(observer_id)]
        weekly_food_need = max(1.0, (prof.population.population / 100.0) * prof.params.grain_consumption_per_100_pop)
        grain_stock = float(ws.available_asset_of(PolisId(observer_id), "grain")) + float(
            ws.available_asset_of(PolisId(observer_id), "grain_t4")
        )
        reserve_weeks = min(52.0, grain_stock / weekly_food_need)

        # 统计近期活跃替代供应商数量，估算断供替代周期（周）
        alt_suppliers = len({e.exporter for e in recent if e.importer == observer_id and e.exporter != partner_id})
        substitution_weeks = round(max(2.0, 14.0 * import_share / max(1.0, 1.0 + 0.6 * alt_suppliers)), 1)

        vulnerability = round(
            max(0.0, min(1.0, import_share * 0.65 + export_share * 0.25 + max(0.0, (12.0 - reserve_weeks) / 12.0) * 0.25)),
            3,
        )
        return {
            "export_share": round(export_share, 3),
            "import_share": round(import_share, 3),
            "reserve_weeks": round(reserve_weeks, 1),
            "substitution_weeks": substitution_weeks,
            "vulnerability": vulnerability,
        }

    def view_for(self, observer_id: str, *, week: int, ws: WorldState, compact: bool = True) -> dict[str, Any]:
        """向玩家或 AI 提供简洁可读的四维外交关系与前三大依赖告警（compact=True 时省略未偏离默认值的关系以省 Token）。"""
        rels = self.relations.get(observer_id, {})
        summary: dict[str, dict[str, float]] = {}
        dep_alerts: list[dict[str, Any]] = []
        for pid, rel in rels.items():
            is_changed = (
                abs(rel.military_trust - 0.50) >= 0.03
                or abs(rel.commercial_reliability - 0.55) >= 0.03
                or abs(rel.financial_credit - 0.55) >= 0.03
                or abs(rel.tech_confidentiality - 0.50) >= 0.03
            )
            if (not compact) or is_changed:
                summary[pid] = rel.to_dict()
            dep = self.compute_asymmetric_dependency(observer_id=observer_id, partner_id=pid, week=week, ws=ws)
            if dep["import_share"] >= 0.20 or dep["export_share"] >= 0.25:
                dep_alerts.append({"partner": pid, **dep})
        dep_alerts.sort(key=lambda x: -x["vulnerability"])
        out: dict[str, Any] = {}
        if summary:
            out["relations"] = summary
        if dep_alerts:
            out["dep_alerts"] = dep_alerts[:3]
        return out
