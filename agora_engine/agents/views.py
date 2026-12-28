"""严格信息隔离的城邦视角生成器（Visibility-Filtered Polis View）。

原则：
- 每个城邦 Agent 只能看到：自身完整状态、公开市场价格、公开发行的战争债券、自身双边关系、
  以及上周发给自己的外交私信；
- 绝不向城邦泄露其他城邦的秘密兵力、私密合同或私有余额（符合设计稿 3.2 / 4.2 节）。
"""

from __future__ import annotations

from typing import Any

from ..core.config import WorldConfig
from ..core.metrics import compute_polis_metrics
from ..core.schema import PolisId, Visibility
from ..core.world_state import WorldState

POLIS_PERSONAS: dict[str, str] = {
    "agr_north": "务实农商领主：以高效余粮换取现金与科技授权，深知富而不强易遭吞并，渴望通过组建或加入强力阵营获得安全感，并把闲钱存入金融邦生息避险。",
    "agr_south": "精明谷物大亨：灵活根据供需与气候调价出货，积极寻求军事保护伞与同盟阵营，善用金融存款与科技合作稳固地位。",
    "tech_academy": "学术垄断派：狂热追逐前沿科技树与专利授权收入，寻找可靠阵营庇护实验室，同时不排斥向其他阵营高价出售非核心技术。",
    "tech_forge": "军工技术霸主：专攻工业与军工科技，既向盟友提供技术优势，也善于在列强争霸中大赚军火专利钱。",
    "tech_guild": "河口工坊联盟：精明的实业家，评估各大阵营的筹码后再决定结盟、自立门户或保持战略自主，以实用科技赚取巨额回报。",
    "trade_east": "东港商帮巨头：精于撮合、跨阵营贸易与商业联盟，靠交易所佣金与低买高卖做大财富，善于花钱雇佣护航并拉拢阵营保障商路。",
    "trade_west": "西市豪商寡头：敏锐捕捉供需与气候价差，既重视阵营安全保障，也深知跨阵营贸易能带来超额利润，善于运用金融杠杆。",
    "fin_crown": "冷酷王冠银行家：核心使命是吸纳各国存款、灵活放贷、发行战争险并收割利差，倾向于主导或支持一个强大阵营以维护金融霸权。",
    "fin_mercantile": "激进商汇金融家：以灵活信贷与存款条件竞争全球资本，敢于资助野心城邦扩军或打仗以收割战时高息与战后红利。",
    "mil_iron": "铁壁霸权鹰派：崇尚实力与威慑！渴望主导强大军事同盟，对孤立无援的富庶目标或敌对阵营对手敢于发动决定性战争，甚至彻底推翻对方政权、吞并土地！",
    "mil_vanguard": "西境扩张狂人：极具侵略性的铁血统帅！厌恶一盘散沙与漫长和平，善用金融借贷加速扩军，一旦兵力占优就果断宣战，追求彻底击垮对手、迫其流亡并吞并领土！",
    "mil_guard": "务实雇佣兵统帅：精明强悍，一方面高价出售护航保护费，另一方面时刻寻找最有利的阵营筹码或落单肥羊，必要时雷霆出击。",
}


def build_polis_view(
    ws: WorldState,
    polis_id: str,
    *,
    config: WorldConfig,
    week: int,
    total_weeks: int,
    region_name: str,
    regional_hub: str,
    last_region_prices: dict[str, float],
    in_transit_in: float,
    debt_outstanding: int,
    diplomacy_inbox: list[dict[str, Any]],
    public_war_bonds: list[dict[str, Any]],
    recent_public_wars: list[dict[str, Any]],
    available_rd_techs: list[dict[str, Any]],
    available_licenses: list[dict[str, Any]],
    all_polis_public_directory: list[dict[str, Any]],
    deposits_in_banks: dict[str, int] | None = None,
    weather: dict[str, Any] | None = None,
    pending_opportunity: dict[str, Any] | None = None,
    factions_state: dict[str, list[str]] | None = None,
    exchange_prices: dict[str, dict[str, float]] | None = None,
    happiness: float = 0.70,
    happiness_productivity_mult: float = 1.0,
    bullion_pledged: dict[str, int] | None = None,
    receipt_collateral: dict[str, float] | None = None,
    open_futures: list[dict[str, Any]] | None = None,
    border_veins_public: list[dict[str, Any]] | None = None,
    pending_test_dispute: dict[str, Any] | None = None,
    deposit_liability: int = 0,
    sovereign_rating: str = "AA",
    all_sovereign_ratings: dict[str, str] | None = None,
    institutional_rates: dict[str, Any] | None = None,
    casus_belli_targets: list[str] | None = None,
    diplomacy_4d: dict[str, Any] | None = None,
    active_bilateral_hedges: list[dict[str, Any]] | None = None,
    available_sublicenses: list[dict[str, Any]] | None = None,
    exile_restoration_quote: dict[str, Any] | None = None,
    comms_channels: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pid = PolisId(polis_id)
    prof = ws.profiles[pid]
    m = compute_polis_metrics(ws, pid, config=config)
    factions = factions_state or {}
    my_faction_name = None
    my_allies: list[str] = []
    for fname, members in factions.items():
        if polis_id in members:
            my_faction_name = fname
            my_allies = [x for x in members if x != polis_id]
            break

    my_veins = [v for v in (border_veins_public or []) if polis_id in v.get("shared_between", []) and float(v.get("remaining_reserves", 0)) > 0]
    commodities_inv = {
        a: int(round(ws.asset_of(pid, a)))
        for a in ("grain", "grain_t4", "infra", "infra_t4", "arms_t4", "culture_t4", "bullion", "fuel")
    }
    commodities_nonzero = {k: v for k, v in commodities_inv.items() if k == "grain" or v > 0}

    self_view: dict[str, Any] = {
        "id": polis_id,
        "role": prof.role,
        "sovereignty_status": prof.sovereignty.value,
        "faction": {"name": my_faction_name, "allies": my_allies} if my_faction_name else None,
        "persona": POLIS_PERSONAS.get(polis_id, "务实执政官"),
        "region": region_name,
        "nearest_exchange": regional_hub,
        "cash": int(ws.cash_of(pid)),
        "available_cash": int(ws.available_cash_of(pid)),
        "deposit_asset": sum((deposits_in_banks or {}).values()),
        "deposit_liability": deposit_liability,
        "net_cash_equity": int(ws.cash_of(pid)) + sum((deposits_in_banks or {}).values()) - deposit_liability,
        "sovereign_rating": sovereign_rating,
        "grain": commodities_inv["grain"],
        "commodities": commodities_nonzero,
        "in_transit_grain": round(in_transit_in, 1),
        "weekly_grain_need": round(m.weekly_grain_consumption, 1),
        "est_weekly_grain_output": round(m.estimated_weekly_grain_output, 1),
        "farmland": round(prof.land.farmland, 1),
        "population": prof.population.population,
        "talent_available": m.available_talent_slots,
        "troops": prof.params.troops,
        "weekly_upkeep": round(m.estimated_weekly_army_upkeep, 1),
        "debt_outstanding": debt_outstanding,
        "facility_integrity": round(prof.params.facility_integrity, 2),
        "stability": round(m.stability, 2),
        "happiness": round(happiness, 3),
        "happiness_productivity_mult": round(happiness_productivity_mult, 3),
        "war_exhaustion": round(m.war_exhaustion, 2),
        "owned_techs": sorted(prof.params.owned_techs),
    }
    # 仅在非空时附带可选字段，避免无意义空壳浪费 Token
    if pending_opportunity is not None:
        self_view["pending_opportunity"] = pending_opportunity
    if deposits_in_banks:
        self_view["deposits_in_banks"] = deposits_in_banks
    if bullion_pledged:
        self_view["bullion_pledged"] = bullion_pledged
    if receipt_collateral:
        self_view["receipt_collateral"] = receipt_collateral
    if casus_belli_targets:
        self_view["casus_belli_targets"] = casus_belli_targets
    if my_veins:
        self_view["my_border_veins"] = my_veins
    if exile_restoration_quote is not None:
        self_view["exile_restoration_quote"] = exile_restoration_quote
    if pending_test_dispute is not None:
        self_view["pending_test_dispute"] = pending_test_dispute

    active_veins = [
        {"id": v["vein_id"], "asset": v["asset"], "owners": v["shared_between"], "rem": v["remaining_reserves"]}
        for v in (border_veins_public or [])
        if float(v.get("remaining_reserves", 0)) > 0
    ]
    w_obj = weather or {"code": "normal", "name": "气候平稳"}
    w_compact = {"code": w_obj.get("code"), "name": w_obj.get("name")}
    pub: dict[str, Any] = {
        "weather": w_compact,
        "active_factions": factions,
        "regional_grain_prices": last_region_prices,
        "exchange_prices": exchange_prices or {},
        "sovereign_ratings": all_sovereign_ratings or {},
        "institutional_rates": institutional_rates or {},
        "available_rd_techs": available_rd_techs,
        "available_tech_licenses": available_licenses,
    }
    if open_futures:
        pub["open_futures"] = open_futures
    if active_veins:
        pub["border_veins"] = active_veins
    if public_war_bonds:
        pub["open_public_war_bonds"] = public_war_bonds
    if active_bilateral_hedges:
        pub["active_bilateral_hedges"] = active_bilateral_hedges
    if available_sublicenses:
        pub["available_sublicenses"] = available_sublicenses
    if recent_public_wars:
        pub["recent_public_wars"] = recent_public_wars[-4:]

    res: dict[str, Any] = {
        "week": week,
        "total_weeks": total_weeks,
        "self": self_view,
        "public_world": pub,
    }
    if diplomacy_4d:
        res["diplomacy_4d"] = diplomacy_4d
    if comms_channels:
        res["comms_channels"] = comms_channels
    elif diplomacy_inbox:
        res["diplomacy_inbox"] = diplomacy_inbox[-6:]
    return res
