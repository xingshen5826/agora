"""Agora v2.0 浏览器友好全 JSON 协议与跨端导出适配器（core/browser_json.py）。

设计目标：
- 将 Python 引擎内核的全部配置、世界状态、配方目录、多货币汇率与三层功能开关
  一键序列化为纯 JSON（Browser Bundle），供浏览器前端（JS/TS/React/Vue/Canvas/Pyodide）直接渲染；
- 提供标准浏览器 JSON 动作校验器（按 Layer 1/2/3 功能开关自动过滤未启用的进阶/DLC 动作）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .catalog import ProductCatalog
from .features import FeatureFlags
from .fx import MultiCurrencyFXDesk
from .schema import PolisId
from .world_state import WorldState


def serialize_world_state_json(ws: WorldState) -> dict[str, Any]:
    """将 WorldState 完整导出为前端可直接消费的纯 JSON 字典。"""
    polises: dict[str, Any] = {}
    asset_ids = [str(a.asset_id) for a in ws.assets.all_assets()]
    for pid, prof in sorted(ws.profiles.items(), key=lambda kv: str(kv[0])):
        pid_s = str(pid)
        inv = {a: round(float(ws.asset_of(pid, a)), 4) for a in asset_ids if float(ws.asset_of(pid, a)) != 0.0}
        polises[pid_s] = {
            "id": pid_s,
            "display_name": prof.display_name,
            "role": prof.role,
            "sovereignty": prof.sovereignty.value,
            "cash": float(ws.cash_of(pid)),
            "available_cash": float(ws.available_cash_of(pid)),
            "population": int(prof.population.population),
            "talent": int(prof.population.talent),
            "troops": int(prof.params.troops),
            "farmland": round(float(prof.land.farmland), 2),
            "total_land": round(float(prof.land.total_land), 2),
            "facility_integrity": round(float(prof.params.facility_integrity), 3),
            "tax_rate": round(float(prof.params.tax_rate), 4),
            "owned_techs": sorted(prof.params.owned_techs),
            "inventory": inv,
        }

    routes: list[dict[str, Any]] = []
    if hasattr(ws, "world_map") and hasattr(ws.world_map, "routes"):
        for r in ws.world_map.routes.values():
            routes.append(
                {
                    "from": str(r.from_polis),
                    "to": str(r.to_polis),
                    "distance_weeks": round(float(r.distance_weeks), 2),
                    "freight_per_unit": round(float(r.base_freight_per_unit), 2),
                    "raid_risk": round(float(r.base_raid_risk), 4),
                }
            )

    return {
        "sim_time_seconds": round(float(ws.clock.now), 2),
        "polises": polises,
        "routes": routes,
    }


def export_browser_bundle(
    *,
    ws: WorldState,
    features: FeatureFlags,
    catalog: ProductCatalog | None = None,
    fx_desk: MultiCurrencyFXDesk | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """导出完整的浏览器前端纯 JSON 数据包（含规则开关、配方目录、多货币汇率、世界状态与动作协议）。"""
    catalog_json: list[dict[str, Any]] = []
    if catalog is not None:
        for p in catalog.products.values():
            # 未开启 Layer 2 时隐藏 luxury 与 city_special（但仍保留在配置源文件里）
            if p.archetype.value in ("luxury", "city_special") and not features.is_enabled("luxury_happiness_and_city_specials"):
                continue
            catalog_json.append(
                {
                    "asset_id": p.asset_id,
                    "display_name": p.display_name,
                    "archetype": p.archetype.value,
                    "tier": p.tier,
                    "base_price": p.base_price,
                    "exchange_mandatory": p.exchange_mandatory,
                    "collateral_ratio": p.collateral_ratio,
                    "exclusive_to_roles": list(p.exclusive_to_roles),
                    "exclusive_to_polises": list(p.exclusive_to_polises),
                    "recipe": {
                        "inputs": dict(p.recipe.inputs),
                        "output_qty": p.recipe.output_qty,
                        "labor_per_batch": p.recipe.labor_per_batch,
                        "land_required": p.recipe.land_required,
                        "required_tech": p.recipe.required_tech,
                        "max_batches_per_week": p.recipe.max_batches_per_week,
                    },
                }
            )

    fx_json: dict[str, Any] | None = None
    if fx_desk is not None and features.is_enabled("multi_currency_fx_engine"):
        fx_json = {
            "base_currency": fx_desk.base_currency,
            "dealer_id": fx_desk.dealer_id,
            "rates": fx_desk.rate_table(),
        }

    bundle: dict[str, Any] = {
        "protocol": "agora-browser-json",
        "schema_version": "2.0",
        "feature_flags": features.to_dict(),
        "catalog": catalog_json,
        "fx": fx_json,
        "world_state": serialize_world_state_json(ws),
        "action_protocol": {
            "endpoint_hint": "POST /api/v2/action (or Pyodide direct call)",
            "allowed_actions": features.allowed_actions(),
            "envelope": {"polis_id": "string", "action": "string", "params": {}},
        },
    }

    if out_path is not None:
        fpath = Path(out_path)
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    return bundle


def validate_browser_action(payload: dict[str, Any], features: FeatureFlags) -> tuple[bool, str]:
    """校验浏览器前端提交的 JSON 动作指令是否合法且被当前难度/DLC 开关允许。"""
    if not isinstance(payload, dict):
        return False, "invalid_payload_type"
    polis_id = str(payload.get("polis_id") or "").strip()
    action = str(payload.get("action") or "").strip()
    if not polis_id or not action:
        return False, "missing_polis_id_or_action"
    if not features.is_action_allowed(action):
        return False, f"action_disabled_by_feature_flags:{action}"
    return True, "ok"


class AgoraEmbeddedSession:
    """面向外部游戏/浏览器前端的双向实时 JSON 接入会话（Inbound + Outbound）。

    - Inbound (外部游戏 -> Agora):
      1. ingest_external_state(patch_json): 实时同步外部城市产出、人口、战损、资源增减（走总账守恒）；
      2. submit_action(action_json): 接收前端 JSON 动作指令（按 1/2/3 层开关校验；回合制先入队、连续制可即刻执行）；
      3. mark_player_ready(polis_id) / tick_step(...): 兼容“全员点击下一周”回合制与连续时钟模式。
    - Outbound (Agora -> 外部游戏):
      1. export_snapshot(): 输出完整纯 JSON 快照（含时间/就绪状态、三层开关、配方目录、汇率与城邦账本）；
      2. pop_events(): 拉取并清空增量 JSON 事件流，供浏览器前端实时弹窗/动画渲染。
    """

    def __init__(
        self,
        *,
        ws: WorldState,
        bus: Any,
        features: FeatureFlags,
        catalog: ProductCatalog | None = None,
        fx_desk: MultiCurrencyFXDesk | None = None,
        time_mode: str = "turn_based",
        human_players: list[str] | None = None,
    ) -> None:
        from .comms import DiplomaticCommsHub
        from .crisis_advisor import CrisisAdvisor
        from .monetary_policy import MonetaryPolicyBoard
        from .time_adapter import DualTimeController, TimeMode
        from .transfers import TransferPaymentBook

        self.ws = ws
        self.bus = bus
        self.features = features
        self.catalog = catalog
        self.fx_desk = fx_desk
        if self.catalog is not None:
            self.catalog.sync_to_world(self.ws)
        self.comms_hub = DiplomaticCommsHub([str(p) for p in self.ws.profiles.keys()])
        self.policy_board = MonetaryPolicyBoard([str(p) for p in self.ws.profiles.keys()])
        self.crisis_advisor = CrisisAdvisor()
        self.transfer_book = TransferPaymentBook(self.ws, self.bus)
        self.time_ctrl = DualTimeController(
            ws.clock,
            mode=TimeMode(time_mode),
            human_players=human_players,
        )
        self.queued_actions: list[dict[str, Any]] = []
        self.event_buffer: list[dict[str, Any]] = []
        self._tx_seq = 0

    def _next_tx(self, tag: str) -> str:
        self._tx_seq += 1
        return f"emb:{tag}:{self._tx_seq}"

    def ingest_external_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        """接收外部浏览器项目发来的实时状态同步（如城建产出、外部战斗伤亡、现金/物资变更）。"""
        from .bus import Effect, ProduceOrConsumeEffect, SystemCashEffect
        from .schema import AssetId, to_gold

        applied: list[str] = []
        effs: list[Effect] = []
        for pid_s, upd in (patch.get("polises") or {}).items():
            if pid_s not in self.ws.profiles or not isinstance(upd, dict):
                continue
            pid = PolisId(pid_s)
            prof = self.ws.profiles[pid]
            if "population_delta" in upd:
                prof.population.population = max(0, int(prof.population.population + int(upd["population_delta"])))
                applied.append(f"{pid_s}:pop")
            if "troops_delta" in upd:
                prof.params.troops = max(0, int(prof.params.troops + int(upd["troops_delta"])))
                applied.append(f"{pid_s}:troops")
            if "facility_integrity" in upd:
                prof.params.facility_integrity = max(0.0, min(1.0, float(upd["facility_integrity"])))
                applied.append(f"{pid_s}:integrity")
            if "cash_delta" in upd and float(upd["cash_delta"]) != 0.0:
                effs.append(
                    SystemCashEffect(
                        tx_id=self._next_tx(f"extcash_{pid_s}"),
                        polis_id=pid,
                        delta=to_gold(float(upd["cash_delta"])),
                        reason=str(upd.get("reason", "外部游戏实时现金同步")),
                    )
                )
                applied.append(f"{pid_s}:cash")
            for asset_id, qty_delta in (upd.get("inventory_deltas") or {}).items():
                qd = float(qty_delta)
                if qd == 0.0:
                    continue
                if self.catalog is not None:
                    self.catalog.sync_to_world(self.ws)
                effs.append(
                    ProduceOrConsumeEffect(
                        tx_id=self._next_tx(f"extinv_{pid_s}_{asset_id}"),
                        polis_id=pid,
                        asset_id=AssetId(str(asset_id)),
                        delta=qd,
                        reason=str(upd.get("reason", f"外部游戏同步物资 {asset_id}")),
                    )
                )
                applied.append(f"{pid_s}:{asset_id}")
        if effs:
            self.bus.apply_effects(effs)
        ev = {"type": "external_state_ingested", "week": self.time_ctrl.current_week, "applied": applied}
        self.event_buffer.append(ev)
        ok, msg = self.ws.verify_all_conservation()
        return {"ok": ok, "applied": applied, "conservation_msg": msg}

    def submit_action(self, action_payload: dict[str, Any]) -> dict[str, Any]:
        """接收前端玩家/AI 提交的 JSON 动作指令：按三层功能开关校验并入队或即刻执行。"""
        ok, reason = validate_browser_action(action_payload, self.features)
        if not ok:
            return {"ok": False, "reason": reason}
        if self.time_ctrl.mode.value == "turn_based":
            self.queued_actions.append(dict(action_payload))
            return {
                "ok": True,
                "status": "queued_for_next_turn",
                "queue_length": len(self.queued_actions),
            }
        return self._execute_single_action(action_payload)

    def _execute_single_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .catalog import execute_recipe_production

        polis_id = str(payload["polis_id"])
        action = str(payload["action"])
        params = payload.get("params") or {}

        if action == "produce_recipe" and self.catalog is not None:
            res = execute_recipe_production(
                self.ws,
                self.bus,
                self.catalog,
                polis_id=polis_id,
                asset_id=str(params.get("asset_id", "")),
                desired_batches=int(params.get("batches", 1)),
                tx_prefix=self._next_tx("rcp"),
            )
            ev = {"type": "recipe_produced", "polis_id": polis_id, "asset_id": res.asset_id, "output": res.output_produced, "limiting": res.limiting_factor}
            self.event_buffer.append(ev)
            return {"ok": res.batches_executed > 0, "result": ev}

        if action == "fx_convert" and self.fx_desk is not None:
            rec = self.fx_desk.convert(
                trader_id=polis_id,
                sell_currency=str(params.get("sell_currency", "GLD")),
                buy_currency=str(params.get("buy_currency", "CRN")),
                sell_amount=float(params.get("amount", 0.0)),
                week=self.time_ctrl.current_week,
            )
            if rec is None:
                return {"ok": False, "reason": "fx_conversion_rejected"}
            ev = {"type": "fx_converted", "tx_id": rec.tx_id, "trader": polis_id, "sold": f"{rec.sell_amount} {rec.sell_currency}", "bought": f"{rec.buy_amount} {rec.buy_currency}", "rate": rec.effective_rate}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "send_message":
            ch = str(params.get("channel") or "private").lower()
            text = str(params.get("message") or "").strip()
            intent = str(params.get("intent") or "neutral")
            wk = self.time_ctrl.current_week
            msg_obj = None
            if ch == "public":
                msg_obj = self.comms_hub.post_public(week=wk, sender_id=polis_id, content=text, intent=intent)
            elif ch == "group":
                gid = str(params.get("group_id") or "").strip()
                if not gid or gid not in self.comms_hub.groups:
                    grp = self.comms_hub.create_group(
                        week=wk,
                        creator_id=polis_id,
                        name=str(params.get("group_name") or "多边群聊"),
                        members=[str(x) for x in (params.get("members") or [])],
                    )
                    gid = grp.group_id if grp else ""
                if gid:
                    msg_obj = self.comms_hub.post_group(week=wk, sender_id=polis_id, group_id=gid, content=text, intent=intent)
            elif ch == "faction":
                msg_obj = self.comms_hub.post_faction(
                    week=wk,
                    sender_id=polis_id,
                    faction_name=str(params.get("faction_name") or ""),
                    faction_members=[str(x) for x in (params.get("faction_members") or [])],
                    content=text,
                    intent=intent,
                )
            else:
                msg_obj = self.comms_hub.post_private(
                    week=wk, sender_id=polis_id, to_id=str(params.get("to") or ""), content=text, intent=intent
                )
            if msg_obj is None:
                return {"ok": False, "reason": "message_rejected"}
            ev = {"type": "comms_message", **msg_obj.to_dict()}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "set_tax_rate":
            pid = PolisId(polis_id)
            if pid not in self.ws.profiles:
                return {"ok": False, "reason": "unknown_polis"}
            old_r = float(self.ws.profiles[pid].params.tax_rate)
            new_r = round(max(0.01, min(0.60, float(params.get("target_rate", old_r)))), 4)
            self.ws.profiles[pid].params.tax_rate = new_r
            ev = {
                "type": "tax_rate_changed",
                "polis_id": polis_id,
                "old_rate": old_r,
                "new_rate": new_r,
                "reason": str(params.get("reason") or ""),
            }
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "set_policy_rate":
            evt = self.policy_board.set_policy_rate(
                polis_id,
                delta_bps=params.get("delta_bps"),
                target_bps=params.get("target_bps"),
                week=self.time_ctrl.current_week,
                reason=str(params.get("reason") or ""),
            )
            ev = {"type": "monetary_policy_changed", **evt.to_dict()}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "set_reserve_ratio":
            evt = self.policy_board.set_reserve_ratio(
                polis_id,
                target_ratio=float(params.get("target_ratio", 0.20)),
                week=self.time_ctrl.current_week,
                reason=str(params.get("reason") or ""),
            )
            ev = {"type": "monetary_policy_changed", **evt.to_dict()}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "set_realm_parent":
            parent_id = params.get("parent_id")
            self.transfer_book.set_parent(polis_id, str(parent_id) if parent_id else None)
            ev = {"type": "realm_hierarchy_changed", "child_id": polis_id, "parent_id": parent_id}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "transfer_payment":
            rec = self.transfer_book.execute_transfer(
                from_id=polis_id,
                to_id=str(params.get("to_id") or ""),
                cash_amount=float(params.get("cash_amount", 0.0)),
                assets=params.get("assets"),
                kind=str(params.get("kind") or "general"),
                week=self.time_ctrl.current_week,
                min_sender_cash_reserve=float(params.get("min_sender_cash_reserve", 0.0)),
                allow_partial=bool(params.get("allow_partial", True)),
                memo=str(params.get("memo") or ""),
            )
            ev = {"type": "transfer_payment", **rec.to_dict()}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        if action == "create_standing_transfer":
            from .transfers import StandingTransferRule, TransferKind

            rid = str(params.get("rule_id") or self._next_tx("rule"))
            rule = StandingTransferRule(
                rule_id=rid,
                kind=TransferKind(str(params.get("kind") or "tribute")),
                from_id=polis_id,
                to_id=str(params.get("to_id") or ""),
                fixed_cash_per_week=float(params.get("fixed_cash_per_week", 0.0)),
                cash_share_of_available=float(params.get("cash_share_of_available", 0.0)),
                asset_transfers={str(k): float(v) for k, v in (params.get("asset_transfers") or {}).items()},
                asset_share_of_available={str(k): float(v) for k, v in (params.get("asset_share_of_available") or {}).items()},
                min_sender_cash_reserve=float(params.get("min_sender_cash_reserve", 0.0)),
                start_week=int(params.get("start_week", self.time_ctrl.current_week + 1)),
                end_week=int(params["end_week"]) if params.get("end_week") is not None else None,
                memo=str(params.get("memo") or ""),
            )
            self.transfer_book.add_standing_rule(rule)
            ev = {"type": "standing_transfer_created", **rule.to_dict()}
            self.event_buffer.append(ev)
            return {"ok": True, "result": ev}

        ev = {"type": "action_acknowledged", "polis_id": polis_id, "action": action, "params": params}
        self.event_buffer.append(ev)
        return {"ok": True, "result": ev}

    def mark_player_ready(self, polis_id: str, *, auto_advance: bool = True) -> dict[str, Any]:
        """回合制前端点击“下一周”入口：全员就绪时自动按确定性阶段统一结算并推进 1 整周。"""
        st = self.time_ctrl.mark_player_ready(polis_id)
        if auto_advance and st["all_ready"]:
            step = self.advance_turn(force=True)
            return {"ready_status": st, "step_report": step}
        return {"ready_status": st, "step_report": None}

    def advance_turn(self, *, force: bool = False) -> dict[str, Any]:
        """执行回合制确定性整周结算：先清空本回合队列动作，再推进 1 整周并校验守恒。"""
        rep = self.time_ctrl.advance_turn(force=force, weeks=1)
        if not rep.advanced:
            return {"advanced": False, "waiting_for_players": rep.waiting_for_players}

        executed = [self._execute_single_action(a) for a in self.queued_actions]
        self.queued_actions.clear()
        settled_transfers = self.transfer_book.settle_weekly(week=rep.current_week)
        for tr in settled_transfers:
            self.event_buffer.append({"type": "standing_transfer_settled", **tr.to_dict()})
        ok, msg = self.ws.verify_all_conservation()
        ev = {
            "type": "turn_advanced",
            "from_week": rep.previous_week,
            "to_week": rep.current_week,
            "actions_settled": len(executed),
            "conservation_ok": ok,
        }
        self.event_buffer.append(ev)
        return {
            "advanced": True,
            "current_week": rep.current_week,
            "pro_rata_weeks": rep.pro_rata_weeks,
            "phases_executed": rep.phases_executed,
            "actions_settled": len(executed),
            "conservation": [ok, msg],
        }

    def pop_events(self) -> list[dict[str, Any]]:
        out = list(self.event_buffer)
        self.event_buffer.clear()
        return out

    def export_snapshot(self) -> dict[str, Any]:
        bundle = export_browser_bundle(
            ws=self.ws,
            features=self.features,
            catalog=self.catalog,
            fx_desk=self.fx_desk,
        )
        bundle["time_status"] = self.time_ctrl.status_dict()
        bundle["queued_actions_count"] = len(self.queued_actions)
        bundle["comms_stats"] = self.comms_hub.summary_stats()
        bundle["monetary_policy"] = self.policy_board.snapshot()
        bundle["transfers"] = self.transfer_book.snapshot()
        return bundle

    def get_realm_summary(self, capital_id: str) -> dict[str, Any]:
        """汇总某公国/联邦（都城 + 全部下属城镇）的合并财政、人口、兵力与内部净转移流向。"""
        return self.transfer_book.realm_consolidated_summary(capital_id)

    def export_comms_for(self, polis_id: str, *, faction_name: str | None = None, limit_each: int = 10) -> dict[str, Any]:
        """按严格权限过滤导出指定玩家可见的世界公聊、阵营群、私密小群与私聊消息。"""
        return self.comms_hub.view_for(polis_id, faction_name=faction_name, limit_each=limit_each)

    def export_tool_tooltips(self) -> dict[str, dict[str, Any]]:
        """导出全部政策旋钮与金融工具的极简效果速查卡（供前端工具面板 `?` 悬浮说明）。"""
        from .crisis_advisor import get_tool_help_catalog
        return get_tool_help_catalog()

    def get_crisis_advisories(
        self,
        polis_id: str,
        *,
        annual_cpi_inflation: float = 0.0,
        grain_spot_price: float = 15.0,
        bank_deposit_liabilities: float = 0.0,
        bank_loans_outstanding: float = 0.0,
        outstanding_debt: float = 0.0,
        sovereign_rating: str = "AA",
    ) -> dict[str, Any]:
        """只读危机诊断：返回当前预警与零印钞组合方案（绝不修改世界状态，玩家可自由拒绝）。"""
        return self.crisis_advisor.diagnose(
            self.ws,
            polis_id,
            policy_board=self.policy_board,
            annual_cpi_inflation=annual_cpi_inflation,
            grain_spot_price=grain_spot_price,
            bank_deposit_liabilities=bank_deposit_liabilities,
            bank_loans_outstanding=bank_loans_outstanding,
            outstanding_debt=outstanding_debt,
            sovereign_rating=sovereign_rating,
        )

    def execute_advisory_package(
        self,
        polis_id: str,
        package_id: str,
        *,
        annual_cpi_inflation: float = 0.0,
        grain_spot_price: float = 15.0,
        bank_deposit_liabilities: float = 0.0,
        bank_loans_outstanding: float = 0.0,
        outstanding_debt: float = 0.0,
        sovereign_rating: str = "AA",
    ) -> dict[str, Any]:
        """玩家主动采纳某套危机顾问组合方案：按序提交其中的标准合法动作（100% 经由 submit_action 校验）。"""
        diag = self.get_crisis_advisories(
            polis_id,
            annual_cpi_inflation=annual_cpi_inflation,
            grain_spot_price=grain_spot_price,
            bank_deposit_liabilities=bank_deposit_liabilities,
            bank_loans_outstanding=bank_loans_outstanding,
            outstanding_debt=outstanding_debt,
            sovereign_rating=sovereign_rating,
        )
        target_pkg = None
        for alert in diag["alerts"]:
            for pkg in alert["packages"]:
                if pkg["package_id"] == package_id:
                    target_pkg = pkg
                    break
            if target_pkg is not None:
                break
        if target_pkg is None:
            return {"ok": False, "reason": f"package_not_found:{package_id}"}

        results = [self.submit_action(act) for act in target_pkg["actions"]]
        return {
            "ok": all(r.get("ok") for r in results),
            "package_id": package_id,
            "title": target_pkg["title"],
            "action_results": results,
        }
