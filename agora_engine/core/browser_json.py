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
