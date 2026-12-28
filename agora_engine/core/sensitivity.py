"""Agora Engine 参数敏感性分析与安全边界探测器（零第三方依赖）。

功能：
1. OAT（One-At-a-Time）单因素扰动扫描：对任意预设 JSON 中的参数（支持点路径与
   `initial_polises.*.tax_rate` 通配符）做 ±delta 扰动，计算对各项宏观指标的
   弧弹性（Arc Elasticity）与综合敏感度排行榜（Tornado 排名）。
2. 安全运行区间探测（Safe Operating Range）：对高敏感参数做多档倍率扫描，
   检测复式守恒、CPI 通胀/通缩护栏、货币供给增速、灭国崩盘阈值，输出推荐安全区间。
3. 同时输出纯 JSON 结构化报告与人类/AI 易读的 Markdown 体检报告。

CLI 用法：
  python -m agora_engine.core.sensitivity --weeks 52 --delta 0.20 --out sim_outputs/sensitivity_audit
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


DEFAULT_KPI_KEYS: Tuple[str, ...] = (
    "cpi_inflation_pct",
    "money_supply_growth_pct",
    "world_wealth_multiple",
    "trade_capital_leverage",
    "bank_equity_multiplier",
    "wars_count",
    "exiled_count",
)

KPI_LABELS: Dict[str, str] = {
    "cpi_inflation_pct": "CPI物价通胀(%)",
    "money_supply_growth_pct": "货币供给增速(%)",
    "world_wealth_multiple": "全图财富倍数",
    "trade_capital_leverage": "贸易资本杠杆",
    "bank_equity_multiplier": "金融权益乘数",
    "wars_count": "战争次数",
    "exiled_count": "流亡城邦数",
}


@dataclass(frozen=True)
class ParameterSpec:
    """待扫描参数定义。"""
    path: str
    label: str
    min_value: float = 1e-6
    max_value: Optional[float] = None


DEFAULT_PARAMETERS: Tuple[ParameterSpec, ...] = (
    ParameterSpec("production.grain_output_scale", "粮食产出缩放系数", min_value=0.005, max_value=0.5),
    ParameterSpec("production.grain_production_cost_per_unit", "单位产粮成本", min_value=0.2, max_value=20.0),
    ParameterSpec("production.grain_consumption_per_100_pop", "百人周粮耗", min_value=0.2, max_value=5.0),
    ParameterSpec("production.natural_pop_growth_rate_week", "周人口自然增长率", min_value=0.0005, max_value=0.05),
    ParameterSpec("rates.default_tax_rate", "基准税率(全局)", min_value=0.02, max_value=0.45),
    ParameterSpec("initial_polises.*.tax_rate", "各城邦实际税率(全图缩放)", min_value=0.02, max_value=0.45),
    ParameterSpec("rates.domestic_tax_cash_scale", "国内税收货币化系数", min_value=0.3, max_value=12.0),
    ParameterSpec("rates.default_depreciation_rate", "资本周折旧率", min_value=0.001, max_value=0.1),
    ParameterSpec("rates.default_spoilage_rate", "粮食周损耗率", min_value=0.002, max_value=0.2),
    ParameterSpec("interest_rates.normal_min_rate", "平时贷款基准下限利率", min_value=0.005, max_value=0.3),
    ParameterSpec("trade_and_war.default_freight_per_unit", "基准单位运费", min_value=0.2, max_value=15.0),
    ParameterSpec("trade_and_war.war_facility_damage_per_week", "战时设施周损毁率", min_value=0.005, max_value=0.25),
)


@dataclass
class HealthGuardrails:
    """用于判断某参数档位是否处于“经济健康安全区间”的护栏。"""
    min_cpi_inflation_pct: float = -35.0
    max_cpi_inflation_pct: float = 80.0
    min_money_growth_pct: float = -40.0
    max_money_growth_pct: float = 300.0
    max_exiled_count: int = 4
    require_conservation: bool = True


def _get_param_values(cfg: Dict[str, Any], path: str) -> List[float]:
    parts = path.split(".")
    cur: Any = cfg
    for idx, part in enumerate(parts):
        if part == "*":
            if not isinstance(cur, dict):
                return []
            rest = ".".join(parts[idx + 1 :])
            vals: List[float] = []
            for sub in cur.values():
                if isinstance(sub, dict):
                    vals.extend(_get_param_values(sub, rest))
            return vals
        if not isinstance(cur, dict) or part not in cur:
            return []
        cur = cur[part]
    return [float(cur)] if isinstance(cur, (int, float)) else []


def _scale_param_in_place(
    cfg: Dict[str, Any],
    path: str,
    multiplier: float,
    min_value: float = 1e-6,
    max_value: Optional[float] = None,
) -> float:
    """按倍率缩放指定参数路径（支持通配符 `*`），返回缩放后均值。"""
    parts = path.split(".")

    def _apply(node: Any, depth: int) -> List[float]:
        part = parts[depth]
        if part == "*":
            if not isinstance(node, dict):
                return []
            out: List[float] = []
            for sub in node.values():
                out.extend(_apply(sub, depth + 1))
            return out
        if not isinstance(node, dict) or part not in node:
            return []
        if depth == len(parts) - 1:
            if isinstance(node[part], (int, float)) and not isinstance(node[part], bool):
                new_v = float(node[part]) * multiplier
                if new_v < min_value:
                    new_v = min_value
                if max_value is not None and new_v > max_value:
                    new_v = max_value
                node[part] = round(new_v, 6)
                return [node[part]]
            return []
        return _apply(node[part], depth + 1)

    updated = _apply(cfg, 0)
    if not updated:
        raise KeyError(f"参数路径在预设中未找到或非数值: {path}")
    return sum(updated) / len(updated)


def extract_kpis(summary: Dict[str, Any]) -> Dict[str, float]:
    """从 run_llm_simulation 返回的 summary 字典提取统一宏观 KPI。"""
    macro = summary.get("macro_leverage_metrics") or {}
    world = macro.get("world") or {}
    trade = macro.get("trade_leverage") or {}
    fin = macro.get("finance_leverage") or {}
    cons = summary.get("conservation")
    cons_ok = 1.0 if (isinstance(cons, (list, tuple)) and len(cons) > 0 and bool(cons[0])) else 0.0
    return {
        "cpi_inflation_pct": float(summary.get("cpi_inflation_pct", 0.0)),
        "money_supply_growth_pct": float(summary.get("money_supply_growth_pct", 0.0)),
        "world_wealth_multiple": float(world.get("wealth_multiple", 1.0)),
        "trade_capital_leverage": float(trade.get("trade_capital_leverage", 0.0)),
        "bank_equity_multiplier": float(fin.get("bank_equity_multiplier", 1.0)),
        "wars_count": float(summary.get("wars_count", 0)),
        "exiled_count": float(len(summary.get("exiled_polises") or [])),
        "conservation_ok": cons_ok,
    }


def evaluate_health(kpis: Dict[str, float], guardrails: HealthGuardrails) -> Tuple[bool, List[str]]:
    """检查单次运行是否满足经济健康护栏，返回 (是否健康, 告警原因列表)。"""
    reasons: List[str] = []
    if guardrails.require_conservation and kpis.get("conservation_ok", 0.0) < 0.5:
        reasons.append("复式总账或实物守恒校验失败")
    cpi = kpis.get("cpi_inflation_pct", 0.0)
    if cpi < guardrails.min_cpi_inflation_pct:
        reasons.append(f"严重通缩(CPI={cpi:+.1f}%)")
    if cpi > guardrails.max_cpi_inflation_pct:
        reasons.append(f"恶性通胀(CPI={cpi:+.1f}%)")
    m2 = kpis.get("money_supply_growth_pct", 0.0)
    if m2 < guardrails.min_money_growth_pct:
        reasons.append(f"货币紧缩崩盘(M2={m2:+.1f}%)")
    if m2 > guardrails.max_money_growth_pct:
        reasons.append(f"货币超发失控(M2={m2:+.1f}%)")
    exiled = int(round(kpis.get("exiled_count", 0.0)))
    if exiled > guardrails.max_exiled_count:
        reasons.append(f"大面积灭国(流亡={exiled}国)")
    return (len(reasons) == 0), reasons


def _default_sim_runner(
    preset_dict: Dict[str, Any],
    weeks: int,
    seed: int,
    feature_tier: str,
    fx_regime: str,
) -> Dict[str, Any]:
    """调用真实 12 城邦内核（零费用 Mock 模式）跑完一局并返回 summary。"""
    from run_llm_12polis import run_llm_simulation

    with tempfile.TemporaryDirectory(prefix="agora_sens_") as td:
        td_path = Path(td)
        p_file = td_path / "preset.json"
        out_dir = td_path / "out"
        p_file.write_text(json.dumps(preset_dict, ensure_ascii=False), encoding="utf-8")
        return asyncio.run(
            run_llm_simulation(
                weeks=weeks,
                mock=True,
                output_dir=out_dir,
                preset_path=p_file,
                seed=seed,
                feature_tier=feature_tier,
                fx_regime=fx_regime,
            )
        )


def compute_arc_elasticity(
    y_low: float,
    y_base: float,
    y_high: float,
    x_low: float,
    x_base: float,
    x_high: float,
) -> float:
    """计算标准弧弹性 E = (Δy / scale_y) / (Δx / x_base)，兼顾基线接近 0 的百分比指标。"""
    if x_base == 0 or x_high == x_low:
        return 0.0
    rel_dx = (x_high - x_low) / abs(x_base)
    if abs(rel_dx) < 1e-12:
        return 0.0
    # 对于可能接近 0 的百分比类指标（如通胀率 0% 附近），使用 max(|y_base|, 10.0) 防止除零爆炸
    scale_y = max(abs(y_base), 1.0)
    if abs(y_base) < 1.0 and max(abs(y_high), abs(y_low)) <= 100.0:
        scale_y = max(abs(y_base), 10.0) if abs(y_high - y_low) > 2.0 else 1.0
    rel_dy = (y_high - y_low) / scale_y
    return round(rel_dy / rel_dx, 4)


def classify_sensitivity(score: float) -> str:
    if score >= 0.80:
        return "CRITICAL"
    if score >= 0.25:
        return "MODERATE"
    return "LOW"


def _average_kpis(kpi_list: Sequence[Dict[str, float]]) -> Dict[str, float]:
    keys = list(kpi_list[0].keys())
    return {
        k: round(sum(d[k] for d in kpi_list) / len(kpi_list), 4)
        for k in keys
    }


def run_sensitivity_scan(
    preset_path: Path = Path("presets/world_12_balanced_v2.json"),
    parameters: Sequence[ParameterSpec] = DEFAULT_PARAMETERS,
    weeks: int = 52,
    delta_pct: float = 0.20,
    seeds: Sequence[int] = (2026,),
    feature_tier: str = "dlc",
    fx_regime: str = "mixed",
    probe_top_n: int = 4,
    probe_multipliers: Sequence[float] = (0.4, 0.7, 1.0, 1.4, 1.8),
    guardrails: Optional[HealthGuardrails] = None,
    runner: Optional[Callable[[Dict[str, Any], int, int, str, str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行完整的 OAT 参数敏感性扫描 + Top 参数安全边界探测。"""
    t0 = time.perf_counter()
    guard = guardrails or HealthGuardrails()
    sim_fn = runner or _default_sim_runner
    base_cfg = json.loads(Path(preset_path).read_text(encoding="utf-8"))

    def _eval_cfg(cfg: Dict[str, Any]) -> Dict[str, float]:
        runs = [extract_kpis(sim_fn(cfg, weeks, s, feature_tier, fx_regime)) for s in seeds]
        return _average_kpis(runs)

    base_kpis = _eval_cfg(base_cfg)
    base_healthy, base_warnings = evaluate_health(base_kpis, guard)
    total_runs = len(seeds)

    param_results: List[Dict[str, Any]] = []
    for spec in parameters:
        base_vals = _get_param_values(base_cfg, spec.path)
        if not base_vals:
            continue
        x_base = sum(base_vals) / len(base_vals)

        cfg_low = copy.deepcopy(base_cfg)
        x_low = _scale_param_in_place(cfg_low, spec.path, 1.0 - delta_pct, spec.min_value, spec.max_value)
        kpis_low = _eval_cfg(cfg_low)

        cfg_high = copy.deepcopy(base_cfg)
        x_high = _scale_param_in_place(cfg_high, spec.path, 1.0 + delta_pct, spec.min_value, spec.max_value)
        kpis_high = _eval_cfg(cfg_high)
        total_runs += 2 * len(seeds)

        elasticities: Dict[str, float] = {}
        deltas: Dict[str, float] = {}
        for kpi in DEFAULT_KPI_KEYS:
            elasticities[kpi] = compute_arc_elasticity(
                kpis_low[kpi], base_kpis[kpi], kpis_high[kpi], x_low, x_base, x_high
            )
            deltas[kpi] = round(kpis_high[kpi] - kpis_low[kpi], 4)

        # 综合敏感度得分：取对宏观核心指标的绝对弹性均值 + 最大弹性加权
        abs_es = [abs(v) for v in elasticities.values()]
        max_e = max(abs_es) if abs_es else 0.0
        mean_e = sum(abs_es) / len(abs_es) if abs_es else 0.0
        composite = round(0.6 * max_e + 0.4 * mean_e, 4)
        top_kpi = max(elasticities.items(), key=lambda kv: abs(kv[1]))[0]

        param_results.append(
            {
                "path": spec.path,
                "label": spec.label,
                "base_value": round(x_base, 6),
                "low_value": round(x_low, 6),
                "high_value": round(x_high, 6),
                "composite_sensitivity": composite,
                "tier": classify_sensitivity(composite),
                "dominant_kpi": top_kpi,
                "dominant_elasticity": elasticities[top_kpi],
                "elasticities": elasticities,
                "raw_span_high_minus_low": deltas,
                "kpis_low": kpis_low,
                "kpis_high": kpis_high,
            }
        )

    param_results.sort(key=lambda r: r["composite_sensitivity"], reverse=True)

    # 安全边界探测：对排名最靠前的 Top N 高敏感参数扫描多档倍率
    safe_probes: List[Dict[str, Any]] = []
    spec_by_path = {s.path: s for s in parameters}
    for row in param_results[: max(0, probe_top_n)]:
        spec = spec_by_path[row["path"]]
        points: List[Dict[str, Any]] = []
        safe_vals: List[float] = []
        for mult in probe_multipliers:
            if math.isclose(mult, 1.0):
                val = row["base_value"]
                kpis = base_kpis
            else:
                cfg_m = copy.deepcopy(base_cfg)
                val = _scale_param_in_place(cfg_m, spec.path, mult, spec.min_value, spec.max_value)
                kpis = _eval_cfg(cfg_m)
                total_runs += len(seeds)
            ok, warns = evaluate_health(kpis, guard)
            if ok:
                safe_vals.append(val)
            points.append(
                {
                    "multiplier": mult,
                    "value": round(val, 6),
                    "healthy": ok,
                    "warnings": warns,
                    "cpi_inflation_pct": kpis["cpi_inflation_pct"],
                    "money_supply_growth_pct": kpis["money_supply_growth_pct"],
                    "world_wealth_multiple": kpis["world_wealth_multiple"],
                    "exiled_count": int(round(kpis["exiled_count"])),
                }
            )
        safe_probes.append(
            {
                "path": spec.path,
                "label": spec.label,
                "base_value": row["base_value"],
                "safe_min": min(safe_vals) if safe_vals else None,
                "safe_max": max(safe_vals) if safe_vals else None,
                "all_points_healthy": all(p["healthy"] for p in points),
                "points": points,
            }
        )

    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "meta": {
            "preset_path": str(preset_path),
            "weeks": weeks,
            "delta_pct": delta_pct,
            "seeds": list(seeds),
            "feature_tier": feature_tier,
            "fx_regime": fx_regime,
            "total_simulations": total_runs,
            "wall_seconds": elapsed,
        },
        "baseline": {
            "healthy": base_healthy,
            "warnings": base_warnings,
            "kpis": base_kpis,
        },
        "sensitivity_ranking": param_results,
        "safe_operating_ranges": safe_probes,
    }


def render_markdown_report(report: Dict[str, Any]) -> str:
    """将敏感性扫描结果渲染为带龙卷风条形图的 Markdown 体检报告。"""
    meta = report["meta"]
    base = report["baseline"]
    ranking = report["sensitivity_ranking"]
    probes = report["safe_operating_ranges"]

    lines: List[str] = [
        "# Agora Engine 参数敏感性体检报告",
        "",
        f"- **扫描预设**：`{meta['preset_path']}`",
        f"- **模拟周期**：{meta['weeks']} 周 × 扰动幅度 `±{int(meta['delta_pct']*100)}%` × 种子 `{meta['seeds']}`",
        f"- **累计沙盒跑局**：{meta['total_simulations']} 局（纯本地零 API 费用，耗时 **{meta['wall_seconds']} 秒**）",
        f"- **基线健康状态**：{'健康通过' if base['healthy'] else '存在告警: ' + ' / '.join(base['warnings'])}",
        "",
        "## 1. 基线宏观指标",
        "| 指标 | 基线值 |",
        "| :--- | ---: |",
    ]
    for k in DEFAULT_KPI_KEYS:
        lines.append(f"| {KPI_LABELS.get(k, k)} | {base['kpis'].get(k, 0):.2f} |")

    lines.extend(
        [
            "",
            "## 2. 参数敏感度龙卷风排行榜（按综合敏感度降序）",
            "",
            "| 排名 | 参数 | 基准值 | 等级 | 综合敏感度 | 龙卷风强度 | 最受影响指标（弹性） |",
            "| :---: | :--- | ---: | :---: | ---: | :--- | :--- |",
        ]
    )
    max_comp = max((r["composite_sensitivity"] for r in ranking), default=1.0) or 1.0
    for idx, r in enumerate(ranking, 1):
        bar_n = max(1, int(round((r["composite_sensitivity"] / max_comp) * 16)))
        bar = "█" * bar_n
        dom = f"{KPI_LABELS.get(r['dominant_kpi'], r['dominant_kpi'])} (`{r['dominant_elasticity']:+.2f}`)"
        lines.append(
            f"| {idx} | **{r['label']}** (`{r['path']}`) | `{r['base_value']}` | `{r['tier']}` | "
            f"**{r['composite_sensitivity']:.3f}** | `{bar}` | {dom} |"
        )

    lines.extend(
        [
            "",
            "## 3. 全指标弹性矩阵（参数变动 +1% 对各指标的影响弹性）",
            "",
            "| 参数 | CPI通胀 | 货币增速 | 财富倍数 | 贸易杠杆 | 金融乘数 | 战争次数 | 流亡数 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for r in ranking:
        e = r["elasticities"]
        lines.append(
            f"| {r['label']} | {e['cpi_inflation_pct']:+.2f} | {e['money_supply_growth_pct']:+.2f} | "
            f"{e['world_wealth_multiple']:+.2f} | {e['trade_capital_leverage']:+.2f} | "
            f"{e['bank_equity_multiplier']:+.2f} | {e['wars_count']:+.2f} | {e['exiled_count']:+.2f} |"
        )

    if probes:
        lines.extend(
            [
                "",
                "## 4. Top 高敏感参数安全运行区间（Safe Operating Range）",
                "",
                "| 参数 | 基准值 | 推荐安全区间 | 风险档位告警 |",
                "| :--- | ---: | :--- | :--- |",
            ]
        )
        for p in probes:
            s_range = (
                f"`{p['safe_min']}` ~ `{p['safe_max']}`"
                if p["safe_min"] is not None
                else "无安全档位（需收紧）"
            )
            bad_pts = [
                f"{pt['multiplier']}x(`{pt['value']}`): {','.join(pt['warnings'])}"
                for pt in p["points"]
                if not pt["healthy"]
            ]
            warn_str = "全部扫描档位均健康" if not bad_pts else "；".join(bad_pts)
            lines.append(f"| **{p['label']}** (`{p['path']}`) | `{p['base_value']}` | {s_range} | {warn_str} |")

    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Agora Engine 零费用参数敏感性扫描器")
    parser.add_argument("--preset", type=str, default="presets/world_12_balanced_v2.json", help="目标世界预设 JSON")
    parser.add_argument("--weeks", type=int, default=52, help="每局扫描周数（默认 52 周）")
    parser.add_argument("--delta", type=float, default=0.20, help="OAT 扰动比例（默认 0.20 即 ±20%）")
    parser.add_argument("--seeds", type=str, default="2026", help="逗号分隔的随机种子列表，如 2026,2027")
    parser.add_argument("--feature-tier", type=str, default="dlc", choices=["core", "advanced", "dlc"])
    parser.add_argument("--fx-regime", type=str, default="mixed", choices=["mixed", "macro_float", "pegged", "amm_pool"])
    parser.add_argument("--probe-top", type=int, default=4, help="对 Top N 敏感参数做安全区间探测")
    parser.add_argument("--out", type=str, default="sim_outputs/sensitivity_audit", help="报告输出目录")
    args = parser.parse_args(argv)

    seed_list = [int(s.strip()) for s in args.seeds.split(",") if s.strip()]
    report = run_sensitivity_scan(
        preset_path=Path(args.preset),
        weeks=args.weeks,
        delta_pct=args.delta,
        seeds=seed_list,
        feature_tier=args.feature_tier,
        fx_regime=args.fx_regime,
        probe_top_n=args.probe_top,
    )
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "sensitivity_report.json"
    md_path = out_dir / "sensitivity_report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_text = render_markdown_report(report)
    md_path.write_text(md_text, encoding="utf-8")
    print(md_text)
    print(f"已保存报告: {json_path} 与 {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
