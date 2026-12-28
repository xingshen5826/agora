"""Agora V2 SDK — Novel Studio（无主题真实政治经济史实档案生成器）。

定位（对应三层同心圆架构的 V2 创作者赋能层）：
- Agora 引擎本身保持“无主题（Theme-Agnostic）”纯政治经济推演；
- Novel Studio 负责把任意一局模拟产出的客观账本、周快照、战报、外交电报、气候与汇率，
  自动提炼为可供写小说 Agent（或人类作家）自由套壳演绎的【真实历史档案】：
  1. 事件密度自适应时间尺度放大（引擎内 78 周 -> 史实叙事 20~50 年，按事件密度自动定标）；
  2. 纪元大事年表（Timeline of Turning Points）；
  3. 列国兴衰画像与执政指纹（Polis Arcs & Archetype Fingerprints）；
  4. 无主题世界观留白槽（worldbuilding_skin），方便下游自由赋予古风/蒸汽/星际/架空皮肤。
"""

from __future__ import annotations

import collections
import csv
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any


_SEASONS = ("春", "夏", "秋", "冬")


@dataclass(frozen=True)
class HistoricalTimescale:
    engine_weeks: int
    event_density_score: float
    narrative_years: int
    years_per_week: float

    def format_week(self, week: int) -> str:
        """将引擎周数等比映射为纪元年月/季节（如 '纪元第 14 年·秋'）。"""
        w = max(0, int(week))
        exact_year = w * self.years_per_week
        yr = max(1, int(exact_year) + 1)
        frac = exact_year - int(exact_year)
        season = _SEASONS[min(3, int(frac * 4))]
        return f"纪元第 {yr:02d} 年·{season}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine_weeks": self.engine_weeks,
            "event_density_score": round(self.event_density_score, 2),
            "narrative_years": self.narrative_years,
            "years_per_week": round(self.years_per_week, 4),
            "mapping_note": f"引擎 {self.engine_weeks} 周按事件密度({self.event_density_score:.1f})等比放大为 {self.narrative_years} 历史年（约每 1 引擎周 ≈ {self.years_per_week:.2f} 历史年）",
        }


def compute_adaptive_timescale(
    *,
    engine_weeks: int,
    wars_count: int,
    exiles_count: int,
    tech_count: int,
    diplomacy_count: int,
    major_finance_count: int,
    weather_shifts: int,
    min_years: int = 20,
    max_years: int = 50,
) -> HistoricalTimescale:
    """按本局真实事件密度，将引擎周数等比放大到 20~50 历史年（事件越密集，历史跨度越长）。"""
    w = max(1, int(engine_weeks))
    # 综合事件密度评分（0 ~ 100）
    score = (
        min(28.0, wars_count * 4.5)
        + min(18.0, exiles_count * 9.0)
        + min(16.0, tech_count * 1.4)
        + min(16.0, (diplomacy_count / 120.0))
        + min(12.0, major_finance_count * 0.8)
        + min(10.0, weather_shifts * 1.6)
    )
    ratio = max(0.0, min(1.0, score / 85.0))
    span_years = int(round(min_years + ratio * (max_years - min_years)))
    # 按实际运行周数占标准 78 周的比例微调，避免短局被硬拉成 50 年
    span_years = max(min_years, min(max_years, int(round(span_years * min(1.15, w / 70.0)))))
    return HistoricalTimescale(
        engine_weeks=w,
        event_density_score=round(score, 2),
        narrative_years=span_years,
        years_per_week=span_years / float(w),
    )


def _read_csv_if_exists(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _estimate_mtm_wealth(row: dict[str, str]) -> float:
    prices = {
        "grain": 15.0,
        "grain_t4": 26.0,
        "infra_t4": 32.0,
        "arms_t4": 48.0,
        "culture_t4": 34.0,
        "bullion": 85.0,
        "fuel": 25.0,
    }
    cash = float(row.get("net_cash_equity", row.get("total_cash", 0.0)) or 0.0)
    inv = sum(float(row.get(k, 0.0) or 0.0) * p for k, p in prices.items())
    land = float(row.get("farmland", 0.0) or 0.0) * 20.0
    troops = float(row.get("troops", 0.0) or 0.0) * 25.0
    return round(cash + inv + land + troops, 1)


def build_novel_dossier(
    sim_dir: str | Path,
    *,
    min_years: int = 20,
    max_years: int = 50,
) -> dict[str, Any]:
    """从任意一局 Agora 模拟输出目录自动提炼无主题《真实历史档案》字典。"""
    sdir = Path(sim_dir)
    summary_path = sdir / "run_summary.json"
    if not summary_path.is_file():
        raise FileNotFoundError(f"未找到模拟摘要文件: {summary_path}")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    weekly = _read_csv_if_exists(sdir / "weekly.csv")
    actions = _read_csv_if_exists(sdir / "actions.csv")
    diplomacy = _read_csv_if_exists(sdir / "diplomacy_log.csv")

    weeks_done = int(summary.get("completed_weeks", 78))
    wars_count = int(summary.get("wars_count", 0))
    exiles = summary.get("exiled_polises") or []
    tech_done = int(summary.get("tech_rd_completed", 0))
    dip_cnt = int(summary.get("diplomacy_messages_count", len(diplomacy)))
    weather_hist = summary.get("weather_history") or []
    tb = summary.get("v1_2_toolbox_stats") or {}
    v14 = summary.get("v1_4_tools_stats") or {}
    major_fin_cnt = (
        int(tb.get("futures_opened", 0))
        + int(tb.get("warehouse_receipts_pledged", 0))
        + int(tb.get("triparty_factoring_deals", 0))
        + int(tb.get("war_bonds_issued", 0))
        + int(tb.get("standing_insurance_policies", 0))
        + int(tb.get("grain_offtakes_signed", 0))
        + int(v14.get("bilateral_war_hedges_issued", 0))
        + int(v14.get("reconstruction_tech_swaps", 0))
    )

    timescale = compute_adaptive_timescale(
        engine_weeks=weeks_done,
        wars_count=wars_count,
        exiles_count=len(exiles),
        tech_count=tech_done,
        diplomacy_count=dip_cnt,
        major_finance_count=major_fin_cnt,
        weather_shifts=len(weather_hist),
        min_years=min_years,
        max_years=max_years,
    )

    # 1) 提取纪元大事年表（Turning Points）
    timeline: list[dict[str, Any]] = []
    for w_ev in weather_hist:
        wk = int(w_ev.get("week", 1))
        code = str(w_ev.get("code", "normal"))
        if code in ("drought", "blizzard") or wk == 1:
            timeline.append(
                {
                    "engine_week": wk,
                    "era_date": timescale.format_week(wk),
                    "category": "climate",
                    "headline": f"气候转折：{w_ev.get('name', code)}",
                    "actors": ["world"],
                }
            )

    interesting_domains = {
        "faction",
        "military",
        "triparty",
        "insurance",
        "institution",
        "v14_hedge",
        "v14_recon",
        "v14_restoration",
        "raid",
        "v2_fx",
    }
    for act in actions:
        if act.get("outcome") != "executed":
            continue
        dom = str(act.get("domain", ""))
        note = str(act.get("note", ""))
        wk = int(act.get("week", 0) or 0)
        is_major = (
            (dom == "military" and ("宣战" in note or "流亡" in note))
            or dom in ("faction", "triparty", "institution", "v14_hedge", "v14_recon", "v14_restoration", "raid", "v2_fx")
            or (dom == "tech" and ("完成" in note or "启动研发" in note))
            or (dom == "insurance" and "理赔" in note)
        )
        if is_major and dom in interesting_domains | {"tech"}:
            timeline.append(
                {
                    "engine_week": wk,
                    "era_date": timescale.format_week(wk),
                    "category": dom,
                    "headline": f"{act.get('actor')} -> {act.get('target')}: {note}",
                    "actors": [act.get("actor", ""), act.get("target", "")],
                    "amount_gold": float(act.get("amount", 0) or 0),
                }
            )

    for ex in exiles:
        wk = int(ex.get("week", 0))
        timeline.append(
            {
                "engine_week": wk,
                "era_date": timescale.format_week(wk),
                "category": "regime_overthrow",
                "headline": f"政权倾覆：{ex.get('conqueror')} 攻破 {ex.get('exiled_polis')}，迫其流亡（割地 {ex.get('annexed_land')}，缴获 {ex.get('seized_cash')}）",
                "actors": [ex.get("conqueror", ""), ex.get("exiled_polis", "")],
            }
        )

    timeline.sort(key=lambda x: (x["engine_week"], x["category"]))

    # 2) 按城邦统计兴衰轨迹与行为指纹（Polis Dossiers）
    by_polis_rows: dict[str, list[dict[str, str]]] = collections.defaultdict(list)
    for r in weekly:
        by_polis_rows[r["polis"]].append(r)

    act_counts: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    wars_initiated: collections.Counter[str] = collections.Counter()
    wars_targeted: collections.Counter[str] = collections.Counter()
    for a in actions:
        if a.get("outcome") != "executed":
            continue
        actor = a.get("actor", "")
        target = a.get("target", "")
        dom = a.get("domain", "")
        act_counts[actor][dom] += 1
        if dom == "military" and "宣战" in str(a.get("note", "")):
            wars_initiated[actor] += 1
            wars_targeted[target] += 1

    # 外交最频繁互动对象（盟友/对手线索）
    dip_ally_pairs: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    dip_warn_pairs: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    sample_quotes: dict[str, list[str]] = collections.defaultdict(list)
    public_announcements: list[dict[str, Any]] = []
    secret_group_plots: list[dict[str, Any]] = []
    for d in diplomacy:
        fr, to = d.get("from", ""), d.get("to", "")
        ch_kind = str(d.get("channel_kind") or "private").lower()
        ch_id = str(d.get("channel_id") or "")
        intent = d.get("intent", "")
        msg = str(d.get("message", "")).strip()
        wk_d = int(d.get("week", 0) or 0)
        if ch_kind == "public" and msg and len(public_announcements) < 20:
            public_announcements.append({"era_date": timescale.format_week(wk_d), "from": fr, "intent": intent, "message": msg})
        elif ch_kind == "group" and msg and len(secret_group_plots) < 20:
            secret_group_plots.append({"era_date": timescale.format_week(wk_d), "group_id": ch_id, "from": fr, "to": to, "message": msg})
        if intent in ("ally", "trade"):
            for t_one in to.split(","):
                if t_one and t_one != "ALL":
                    dip_ally_pairs[fr][t_one] += 1
        elif intent == "warn":
            for t_one in to.split(","):
                if t_one and t_one != "ALL":
                    dip_warn_pairs[fr][t_one] += 1
        if msg and len(sample_quotes[fr]) < 4:
            tag = f"公聊" if ch_kind == "public" else (f"群:{ch_id}" if ch_kind == "group" else f"致 {to}")
            sample_quotes[fr].append(f"[{timescale.format_week(wk_d)} {tag}] {msg}")

    polis_dossiers: list[dict[str, Any]] = []
    for pid in sorted(by_polis_rows.keys()):
        prows = sorted(by_polis_rows[pid], key=lambda x: int(x["week"]))
        r0, rt = prows[0], prows[-1]
        w_series = [(int(r["week"]), _estimate_mtm_wealth(r)) for r in prows]
        peak_wk, peak_val = max(w_series, key=lambda x: x[1])
        trough_wk, trough_val = min(w_series, key=lambda x: x[1])
        w0_val, wt_val = w_series[0][1], w_series[-1][1]
        growth_mult = round(wt_val / max(1.0, w0_val), 2)

        # 自动归纳执政风格标签（客观数据推导，不硬编剧情）
        traits: list[str] = []
        if wars_initiated[pid] >= 2:
            traits.append("扩张鹰派")
        elif wars_initiated[pid] == 0 and wars_targeted[pid] == 0:
            traits.append("长治守成派")
        if str(rt.get("sovereign_rating", "AAA")) in ("D", "CCC", "B"):
            traits.append("高杠杆债台高筑")
        if float(rt.get("deposit_liability", 0) or 0) > 10000:
            traits.append("国际金融资金池枢纽")
        if float(rt.get("deposit_asset", 0) or 0) > 5000:
            traits.append("海外资本食利大户")
        if growth_mult >= 4.0:
            traits.append("爆发式实业崛起")
        if str(rt.get("sovereignty", "")) == "exile":
            traits.append("亡国流亡政权")
        if not traits:
            traits.append("稳健均衡城邦")

        polis_dossiers.append(
            {
                "polis_id": pid,
                "role": rt.get("role", ""),
                "final_faction": rt.get("faction", "") or "不结盟独立邦",
                "final_sovereignty": rt.get("sovereignty", "independent"),
                "final_rating": rt.get("sovereign_rating", "AA"),
                "historical_arc": {
                    "start_wealth_gold": w0_val,
                    "end_wealth_gold": wt_val,
                    "wealth_multiple": growth_mult,
                    "peak_era": timescale.format_week(peak_wk),
                    "peak_wealth_gold": peak_val,
                    "trough_era": timescale.format_week(trough_wk),
                    "trough_wealth_gold": trough_val,
                    "end_net_cash_equity": float(rt.get("net_cash_equity", rt.get("total_cash", 0)) or 0),
                    "end_debt": float(rt.get("debt_outstanding", 0) or 0),
                    "end_troops": int(float(rt.get("troops", 0) or 0)),
                    "end_population": int(float(rt.get("population", 0) or 0)),
                },
                "governance_fingerprint": {
                    "derived_traits": traits,
                    "wars_initiated": wars_initiated[pid],
                    "wars_suffered": wars_targeted[pid],
                    "top_action_domains": dict(act_counts[pid].most_common(4)),
                    "closest_partners": [k for k, _ in dip_ally_pairs[pid].most_common(3)],
                    "primary_rivals": [k for k, _ in dip_warn_pairs[pid].most_common(3)],
                },
                "diplomatic_voice_samples": sample_quotes[pid],
                "worldbuilding_skin": {
                    "custom_nation_name": None,
                    "era_aesthetic_tag": None,
                    "signature_characters": [],
                },
            }
        )

    return {
        "schema": "agora-novel-studio-dossier-v2.0",
        "theme_mode": "theme_agnostic",
        "source_simulation_dir": str(sdir),
        "timescale": timescale.to_dict(),
        "macro_history_summary": {
            "final_factions": summary.get("final_factions", {}),
            "wars_count": wars_count,
            "exiled_polises": exiles,
            "cpi_index": summary.get("cpi_index"),
            "cpi_inflation_pct": summary.get("cpi_inflation_pct"),
            "money_supply_growth_pct": summary.get("money_supply_growth_pct"),
            "macro_leverage_metrics": summary.get("macro_leverage_metrics"),
            "v2_fx_summary": summary.get("v2_fx_summary"),
            "tech_rd_completed": tech_done,
            "diplomacy_messages_count": dip_cnt,
        },
        "polis_dossiers": polis_dossiers,
        "chronicle_timeline": timeline[:120],
        "public_announcements": public_announcements,
        "secret_group_plots": secret_group_plots,
        "writer_agent_brief": (
            "本档案为无主题的真实政治经济史实骨架。你可以自由赋予任何世界观（古典城邦、中世纪商业共和国、"
            "蒸汽朋克大陆或星际联邦），将各 polis_id 替换为你的原创国名与人物，但请严格尊重本档案中的"
            "纪元兴衰节点、债台高筑/贸易顺差因果、阵营分合与真实外交话语风格进行史诗化创作。"
        ),
    }


def render_chronicle_markdown(dossier: dict[str, Any]) -> str:
    """将结构化历史档案渲染为人类可读的史官体《编年史与列国志》Markdown。"""
    ts = dossier["timescale"]
    macro = dossier["macro_history_summary"]
    lines: list[str] = [
        "# Agora 史实编年史与列国兴衰档案（无主题底座）",
        "",
        f"> **时间尺度映射**：{ts['mapping_note']}",
        f"> **宏观底色**：战争 `{macro['wars_count']}` 场｜政权流亡 `{len(macro.get('exiled_polises') or [])}` 次｜"
        f"科技突破 `{macro['tech_rd_completed']}` 项｜外交电报 `{macro['diplomacy_messages_count']}` 封｜"
        f"期末 CPI `{macro.get('cpi_index')}`（物价通胀 `{macro.get('cpi_inflation_pct')}%`，货币增速 `{macro.get('money_supply_growth_pct')}%`）",
        "",
        "## 一、终局地缘格局",
    ]
    for fn, mems in (macro.get("final_factions") or {}).items():
        lines.append(f"- **{fn}**：{', '.join(mems)}")

    fx = macro.get("v2_fx_summary")
    if isinstance(fx, dict) and fx.get("final_rates"):
        lines.extend(["", "## 二、多币种汇率兴衰（兑国际基准币 GLD）"])
        for c, info in fx["final_rates"].items():
            init_r = (fx.get("init_rates") or {}).get(c, 1.0)
            lines.append(f"- **{c}**（{info['name']}｜{info['regime']}）：`{init_r:.3f}` → **`{info['rate_to_base']:.4f}`**")

    lines.extend(["", "## 三、列国兴衰画像与执政指纹"])
    for p in dossier["polis_dossiers"]:
        arc = p["historical_arc"]
        fp = p["governance_fingerprint"]
        lines.append(
            f"### {p['polis_id']}（{p['role']}｜终局阵营：{p['final_faction']}｜信用评级：{p['final_rating']}）"
        )
        lines.append(
            f"- **兴衰弧光**：总财富 `{arc['start_wealth_gold']:,.0f}` → `{arc['end_wealth_gold']:,.0f}`（`{arc['wealth_multiple']}×`），"
            f"巅峰于 **{arc['peak_era']}**（`{arc['peak_wealth_gold']:,.0f}`），低谷于 **{arc['trough_era']}**；"
            f"期末净现金 `{arc['end_net_cash_equity']:,.0f}`，负债 `{arc['end_debt']:,.0f}`，常备军 `{arc['end_troops']}`。"
        )
        lines.append(
            f"- **史实特征**：{'、'.join(fp['derived_traits'])}｜主战 `{fp['wars_initiated']}` 次 / 遇袭 `{fp['wars_suffered']}` 次｜"
            f"核心伙伴：{', '.join(fp['closest_partners']) or '无'}｜主要对手：{', '.join(fp['primary_rivals']) or '无'}"
        )
        if p["diplomatic_voice_samples"]:
            lines.append(f"- **原始外交原声**：{p['diplomatic_voice_samples'][0]}")

    lines.extend(["", "## 四、纪元大事年表（节选关键拐点）"])
    for ev in dossier["chronicle_timeline"][:60]:
        lines.append(f"- **{ev['era_date']}**（W{ev['engine_week']}｜`{ev['category']}`）：{ev['headline']}")

    return "\n".join(lines) + "\n"


def export_novel_dossier(
    sim_dir: str | Path,
    *,
    out_dir: str | Path | None = None,
    min_years: int = 20,
    max_years: int = 50,
) -> tuple[Path, Path, dict[str, Any]]:
    """一键生成并写出 `historical_dossier.json`（给写小说 Agent）与 `historical_chronicle.md`（给人读）。"""
    dossier = build_novel_dossier(sim_dir, min_years=min_years, max_years=max_years)
    target_dir = Path(out_dir) if out_dir is not None else (Path(sim_dir) / "novel_studio")
    target_dir.mkdir(parents=True, exist_ok=True)
    json_path = target_dir / "historical_dossier.json"
    md_path = target_dir / "historical_chronicle.md"
    json_path.write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_chronicle_markdown(dossier), encoding="utf-8")
    return json_path, md_path, dossier
