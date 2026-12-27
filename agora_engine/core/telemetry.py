"""世界后台运行监测与动态调节触发器（World Telemetry & System Policy Triggers）。

定位：
- 这些指数不是直接展示给玩家的数值面板，而是供系统后台（或模拟导演层）监测世界健康度：
  1. 流动性指数 / 货币流通速度（Money Velocity）
  2. 和平指数与冲突烈度（Peace Index / Conflict Intensity）
  3. 全球生产指数（Production Index）
  4. 供需动态关系（Supply / Demand Ratio）
- 当指数突破 WorldConfig 里的阈值时，只产出结构化的“世界公告/任务政策建议”，绝不强行宣战或篡改账本。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import WorldConfig
from .metrics import compute_polis_metrics
from .world_state import WorldState


@dataclass(frozen=True)
class WorldTelemetrySnapshot:
    total_available_cash: float          # 全图可用货币总量 M
    recent_trade_turnover: float         # 近期跨城邦成交总额 PY
    money_velocity: float                # 货币流通速度 V = PY / M（流动性核心衡量）
    peace_index: float                   # 和平指数（0 全面混战 ~ 1 极度和平）
    conflict_intensity: float            # 冲突烈度 = 1 - peace_index
    production_index: float              # 全球生产指数（当前总产出 / 基准潜在产出）
    grain_supply_demand_ratio: float     # 全球粮食 供给/需求 动态比
    avg_stability: float
    avg_war_exhaustion: float


@dataclass(frozen=True)
class WorldPolicySuggestion:
    trigger_code: str                    # 如 LOW_LIQUIDITY / OVERHEATED_WAR / STAGNANT_PEACE / GRAIN_SHORTAGE
    severity: str                        # "info" | "warning" | "critical"
    announcement_title: str              # 可向全图发布的世界公告标题
    suggested_mission: str               # 建议触发的世界任务或政策方向
    reason: str                          # 触发所依据的真实监测指数


def compute_world_telemetry(
    state: WorldState,
    config: WorldConfig | None = None,
    recent_trade_turnover: float | None = None,
    baseline_world_output: float | None = None,
) -> WorldTelemetrySnapshot:
    cfg = config or WorldConfig()
    if not state.profiles:
        return WorldTelemetrySnapshot(0.0, 0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 1.0, 0.0)

    metrics_list = [compute_polis_metrics(state, pid, config=cfg) for pid in state.profiles]

    total_avail_cash = sum(m.available_cash for m in metrics_list)
    # 若未显式传入近期成交额，则用各国最近一周出口总额估算跨邦流通额
    if recent_trade_turnover is None:
        turnover = sum(prof.facts.last_week_exports for prof in state.profiles.values())
    else:
        turnover = float(recent_trade_turnover)

    money_velocity = turnover / total_avail_cash if total_avail_cash > 0 else 0.0

    avg_we = sum(m.war_exhaustion for m in metrics_list) / len(metrics_list)
    avg_stab = sum(m.stability for m in metrics_list) / len(metrics_list)
    at_war_share = sum(1 for prof in state.profiles.values() if prof.facts.cumulative_war_weeks > 0) / len(state.profiles)

    conflict_intensity = max(0.0, min(1.0, 0.60 * avg_we + 0.40 * at_war_share))
    peace_index = max(0.0, min(1.0, 1.0 - conflict_intensity))

    total_output = sum(m.macro.gross_output_y for m in metrics_list)
    # 若未提供基准产出，以完好度=1、稳定度=1 的潜在产出作为分母
    if baseline_world_output is None:
        potential = sum(
            m.macro.gross_output_y / max(0.1, state.profiles[m.polis_id].params.facility_integrity * (0.5 + 0.5 * m.stability))
            for m in metrics_list
        )
        prod_index = total_output / potential if potential > 0 else 1.0
    else:
        prod_index = total_output / max(1.0, baseline_world_output)

    total_grain_supply = sum(m.estimated_weekly_grain_output for m in metrics_list)
    total_grain_demand = sum(m.weekly_grain_consumption for m in metrics_list)
    grain_sd = total_grain_supply / total_grain_demand if total_grain_demand > 0 else float("inf")

    return WorldTelemetrySnapshot(
        total_available_cash=round(total_avail_cash, 2),
        recent_trade_turnover=round(turnover, 2),
        money_velocity=round(money_velocity, 4),
        peace_index=round(peace_index, 4),
        conflict_intensity=round(conflict_intensity, 4),
        production_index=round(prod_index, 4),
        grain_supply_demand_ratio=round(grain_sd, 4) if grain_sd != float("inf") else grain_sd,
        avg_stability=round(avg_stab, 4),
        avg_war_exhaustion=round(avg_we, 4),
    )


def evaluate_system_triggers(
    snapshot: WorldTelemetrySnapshot,
    config: WorldConfig | None = None,
) -> list[WorldPolicySuggestion]:
    """根据世界监测快照与配置阈值，生成动态调节世界公告/任务建议（不强行干预玩家决策）。"""
    th = (config or WorldConfig()).telemetry
    suggestions: list[WorldPolicySuggestion] = []

    if snapshot.money_velocity < th.low_liquidity_velocity:
        suggestions.append(
            WorldPolicySuggestion(
                trigger_code="LOW_LIQUIDITY",
                severity="warning",
                announcement_title="世界公告：商贸流通激励计划",
                suggested_mission="发布跨城邦运粮/贸易里程碑任务，对完成交付的商队或承保方提供一次性奖金补贴，激活货币流通。",
                reason=f"当前货币流通速度 {snapshot.money_velocity:.2%} 低于阈值 {th.low_liquidity_velocity:.2%}（全图可用现金 {snapshot.total_available_cash:,.0f}，近期成交仅 {snapshot.recent_trade_turnover:,.0f}）。",
            )
        )

    if snapshot.peace_index < th.high_conflict_peace_index:
        suggestions.append(
            WorldPolicySuggestion(
                trigger_code="OVERHEATED_WAR",
                severity="critical",
                announcement_title="世界公告：战后重建与停战调停基金",
                suggested_mission="开放低息重建联合贷款或中立国停战调停悬赏，防止全图因过度消耗陷入全面崩溃。",
                reason=f"当前和平指数降至 {snapshot.peace_index:.2f}（低于阈值 {th.high_conflict_peace_index:.2f}，平均厌战度 {snapshot.avg_war_exhaustion:.2f}）。",
            )
        )
    elif snapshot.peace_index > th.stagnant_peace_index and snapshot.money_velocity < th.low_liquidity_velocity * 1.5:
        suggestions.append(
            WorldPolicySuggestion(
                trigger_code="STAGNANT_PEACE",
                severity="info",
                announcement_title="世界公告：新商路与边境富矿竞标",
                suggested_mission="在公共区域开放高回报限时商路/资源开采权竞标，激发贸易、融资与护航竞争。",
                reason=f"世界长期高度和平（和平指数 {snapshot.peace_index:.2f}）且资金流通偏慢（{snapshot.money_velocity:.2%}）。",
            )
        )

    if snapshot.production_index < th.low_production_index:
        suggestions.append(
            WorldPolicySuggestion(
                trigger_code="LOW_PRODUCTION",
                severity="warning",
                announcement_title="世界公告：基础设施修复与增产招标",
                suggested_mission="针对设施完好度受损或资本折旧过重的城邦，发布联合技术授权或基础设施重建招标。",
                reason=f"全球生产指数降至 {snapshot.production_index:.2f}（低于阈值 {th.low_production_index:.2f}）。",
            )
        )

    if snapshot.grain_supply_demand_ratio < th.grain_shortage_sd_ratio:
        suggestions.append(
            WorldPolicySuggestion(
                trigger_code="GRAIN_SHORTAGE",
                severity="critical",
                announcement_title="世界公告：全球粮食紧急调运悬赏",
                suggested_mission="悬赏向缺粮城邦交付粮食的贸易商与护航队，并开放灌溉增产技术联合研发补贴。",
                reason=f"全球粮食供需比跌至 {snapshot.grain_supply_demand_ratio:.2f}（低于阈值 {th.grain_shortage_sd_ratio:.2f}）。",
            )
        )
    elif snapshot.grain_supply_demand_ratio > th.grain_glut_sd_ratio:
        suggestions.append(
            WorldPolicySuggestion(
                trigger_code="GRAIN_GLUT",
                severity="info",
                announcement_title="世界公告：粮食战略储备收购窗口",
                suggested_mission="开启阶段性粮食战略储备收购或鼓励人口扩张项目，缓解农业国滞销压力。",
                reason=f"全球粮食供需比高达 {snapshot.grain_supply_demand_ratio:.2f}（高于阈值 {th.grain_glut_sd_ratio:.2f}）。",
            )
        )

    return suggestions


_MTM_BASE_PRICES: dict[str, float] = {
    "grain": 15.0,
    "grain_t4": 26.0,
    "infra_t4": 32.0,
    "arms_t4": 48.0,
    "culture_t4": 34.0,
    "bullion": 85.0,
    "fuel": 25.0,
}


def compute_macro_leverage_report(
    *,
    weekly_rows: list[dict[str, object]],
    master_entries: list[dict[str, object]],
    end_prices: dict[str, float] | None = None,
    land_unit_price: float = 20.0,
    troop_unit_price: float = 25.0,
    tech_unit_price: float = 600.0,
) -> dict[str, object]:
    """计算全图期初/期末 Mark-to-Market 总财富及【贸易杠杆率】与【金融杠杆率】可观测指标。"""
    if not weekly_rows:
        return {}
    weeks = sorted({int(r["week"]) for r in weekly_rows})
    w_start, w_end = weeks[0], weeks[-1]
    rows_0 = [r for r in weekly_rows if int(r["week"]) == w_start]
    rows_t = [r for r in weekly_rows if int(r["week"]) == w_end]
    p_end = dict(_MTM_BASE_PRICES)
    if end_prices:
        p_end.update({k: float(v) for k, v in end_prices.items() if k in p_end})

    def _mtm(rows: list[dict[str, object]], p_map: dict[str, float]) -> tuple[dict[str, float], dict[str, float]]:
        tot = {"cash": 0.0, "inventory": 0.0, "land": 0.0, "troops": 0.0, "techs": 0.0, "total": 0.0}
        by_role: dict[str, float] = {}
        for r in rows:
            cash = float(r.get("net_cash_equity", r.get("total_cash", 0.0)))
            inv = sum(float(r.get(a, 0.0)) * p_map[a] for a in _MTM_BASE_PRICES)
            land = float(r.get("farmland", 0.0)) * land_unit_price
            troops = float(r.get("troops", 0.0)) * troop_unit_price
            raw_t = str(r.get("owned_techs", "")).strip()
            tech_cnt = len([x for x in raw_t.split(",") if x.strip()]) if raw_t and not raw_t.isdigit() else (int(raw_t) if raw_t.isdigit() else 0)
            techs = tech_cnt * tech_unit_price
            val = cash + inv + land + troops + techs
            tot["cash"] += cash
            tot["inventory"] += inv
            tot["land"] += land
            tot["troops"] += troops
            tot["techs"] += techs
            tot["total"] += val
            role = str(r.get("role", "other"))
            by_role[role] = by_role.get(role, 0.0) + val
        return tot, by_role

    t0, r0 = _mtm(rows_0, _MTM_BASE_PRICES)
    tt, rt = _mtm(rows_t, p_end)

    trade_gmv = 0.0
    trade_fees = 0.0
    fin_loans_issued = 0.0
    fin_structured_credit = 0.0
    fin_insurance_prem = 0.0
    for e in master_entries:
        et = str(e.get("effect_type", ""))
        rs = str(e.get("reason", ""))
        amt = abs(float(e.get("amount", 0.0)))
        if et == "CashTransferEffect":
            if "交易所成交" in rs or "跨区套利" in rs or "远期包销货款" in rs:
                trade_gmv += amt
            elif "交易所佣金" in rs:
                trade_fees += amt
            elif "保理" in rs or "仓单" in rs or "黄金抵押" in rs or "战后重建低息贷款" in rs:
                fin_structured_credit += amt
            elif "险保费" in rs:
                fin_insurance_prem += amt
        elif et == "LoanIssueEffect":
            fin_loans_issued += amt

    trade_eq_0 = sum(float(r.get("net_cash_equity", 0.0)) for r in rows_0 if r.get("role") == "trade")
    trade_eq_t = sum(float(r.get("net_cash_equity", 0.0)) for r in rows_t if r.get("role") == "trade")
    trade_eq_avg = max(1.0, (trade_eq_0 + trade_eq_t) / 2.0)

    fin_eq_0 = sum(float(r.get("net_cash_equity", 0.0)) for r in rows_0 if r.get("role") == "finance")
    fin_eq_t = sum(float(r.get("net_cash_equity", 0.0)) for r in rows_t if r.get("role") == "finance")
    fin_eq_avg = max(1.0, (fin_eq_0 + fin_eq_t) / 2.0)
    fin_total_cash_t = sum(float(r.get("total_cash", 0.0)) for r in rows_t if r.get("role") == "finance")
    fin_dep_liab_t = sum(float(r.get("deposit_liability", 0.0)) for r in rows_t if r.get("role") == "finance")

    delta_total = tt["total"] - t0["total"]
    delta_inv = max(1.0, tt["inventory"] - t0["inventory"])
    total_credit_extended = fin_loans_issued + fin_structured_credit

    return {
        "world_wealth_mtm": {
            "init_gold": round(t0["total"], 1),
            "end_gold": round(tt["total"], 1),
            "delta_gold": round(delta_total, 1),
            "total_multiple": round(tt["total"] / max(1.0, t0["total"]), 2),
            "production_net_wealth_delta": round(
                (tt["inventory"] - t0["inventory"])
                + (tt["land"] - t0["land"])
                + (tt["troops"] - t0["troops"])
                + (tt["techs"] - t0["techs"]),
                1,
            ),
            "monetary_cash_delta": round(tt["cash"] - t0["cash"], 1),
        },
        "trade_leverage": {
            "trade_capital_leverage": round(trade_gmv / trade_eq_avg, 2),
            "trade_monetization_ratio": round(trade_gmv / delta_inv, 3),
            "trade_facilitated_gmv": round(trade_gmv, 1),
            "trade_fees_earned": round(trade_fees, 1),
            "trade_avg_net_equity": round(trade_eq_avg, 1),
        },
        "financial_leverage": {
            "bank_equity_multiplier": round(fin_total_cash_t / max(1.0, fin_eq_t), 2),
            "credit_leverage_multiplier": round(total_credit_extended / fin_eq_avg, 2),
            "credit_to_init_money_ratio": round(total_credit_extended / max(1.0, t0["cash"]), 2),
            "total_credit_extended": round(total_credit_extended, 1),
            "deposits_absorbed_end": round(fin_dep_liab_t, 1),
            "insurance_premiums_collected": round(fin_insurance_prem, 1),
            "finance_end_net_equity": round(fin_eq_t, 1),
        },
        "role_wealth_multiples": {
            role: round(rt.get(role, 0.0) / max(1.0, r0.get(role, 1.0)), 2)
            for role in sorted(r0.keys())
        },
    }
