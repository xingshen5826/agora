"""10 秒静态 Prompt 体检与省钱估算器（命令行可直接运行）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from .compactor import LosslessPromptCompactor, PrefixCacheOptimizer, estimate_tokens


def diagnose_prompt_waste(
    *,
    system_prompt: str,
    sample_state: Any,
    current_cost_per_run_cny: float = 10.0,
    min_cache_tokens: int = 1024,
) -> Dict[str, Any]:
    """扫描一回合的 system + 动态状态，定位浪费源并估算接入插件后的预计费用。"""
    compactor = LosslessPromptCompactor()
    prefix_opt = PrefixCacheOptimizer(min_cache_tokens=min_cache_tokens)

    cache_audit = prefix_opt.audit_system_prompt(system_prompt)
    _, c_stats = compactor.compact_json(sample_state)

    sys_tok = cache_audit.system_est_tokens
    usr_raw_tok = c_stats.raw_est_tokens
    usr_cmp_tok = c_stats.compact_est_tokens
    total_raw_in = max(1, sys_tok + usr_raw_tok)

    # 估算接入插件后的输入成本压缩比（前缀缓存按 0.2x、动态区按无损瘦身后 1.0x）
    optimized_eff_in = sys_tok * 0.2 + usr_cmp_tok * 1.0
    in_saving_ratio = max(0.0, min(0.75, 1.0 - optimized_eff_in / total_raw_in))
    # 假设输入占总成本 ~70%，输出与思考链控流再省 ~10%
    total_est_saving_pct = round(min(68.0, (in_saving_ratio * 0.70 + 0.10) * 100.0), 1)
    est_new_cost = round(current_cost_per_run_cny * (1.0 - total_est_saving_pct / 100.0), 2)

    return {
        "cache_audit": cache_audit.to_dict(),
        "state_compaction": c_stats.to_dict(),
        "current_cost_per_run_cny": current_cost_per_run_cny,
        "estimated_saving_pct": total_est_saving_pct,
        "estimated_new_cost_cny": est_new_cost,
        "estimated_saved_cny_per_run": round(current_cost_per_run_cny - est_new_cost, 2),
    }


def format_diagnosis_report(res: Dict[str, Any]) -> str:
    ca = res["cache_audit"]
    sc = res["state_compaction"]
    lines = [
        "=== LLM Cost Saver Prompt 10 秒体检报告 ===",
        f"1. 前缀缓存健康度: {'就绪' if ca['cache_ready'] else '未命中/存在隐患'} (system 约 {ca['system_est_tokens']} tokens，触发线 {ca['min_cache_threshold']})",
    ]
    for b in ca["cache_breakers"]:
        lines.append(f"   - [缓存杀手] {b}")
    for r in ca["recommendations"]:
        lines.append(f"   - [建议] {r}")
    lines.extend(
        [
            f"2. 状态 JSON 无损瘦身: {sc['raw_chars']} -> {sc['compact_chars']} 字符 (直接省 {sc['saved_tokens_pct']}% 状态输入 token)",
            f"3. 预计单局费用对比: ¥{res['current_cost_per_run_cny']:.2f} -> ¥{res['estimated_new_cost_cny']:.2f} "
            f"(预计每局省 ¥{res['estimated_saved_cny_per_run']:.2f}，降本约 {res['estimated_saving_pct']}%)",
        ]
    )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Agora Developer Tool: LLM Cost Saver Prompt 体检器")
    parser.add_argument("--diagnose", type=str, default=None, help="包含 system_prompt 与 sample_state 的 JSON 文件路径")
    parser.add_argument("--cost", type=float, default=10.0, help="当前单局平均花费（元人民币，默认 10.0）")
    parser.add_argument("--demo", action="store_true", help="运行内置演示样例")
    args = parser.parse_args(argv)

    if args.diagnose:
        data = json.loads(Path(args.diagnose).read_text(encoding="utf-8"))
        sys_p = str(data.get("system_prompt") or "")
        state = data.get("sample_state") or {}
    else:
        # 内置典型多 Agent 模拟浪费样例（演示缓存杀手 + 冗余 JSON）
        sys_p = "你是策略游戏里的国家AI，现在是第 12 回合（2026-12-28）。请输出 JSON 决策。"
        state = {
            "turn": 12,
            "nation": "IronKingdom",
            "cash": 1245.6789123,
            "debt": 0,
            "notes": "",
            "pending_alerts": [],
            "empty_buffs": {},
            "neighbors": [
                {"id": f"n{i}", "trust": 0.512345, "war": False, "embargo": None, "history": []}
                for i in range(1, 10)
            ],
        }

    res = diagnose_prompt_waste(system_prompt=sys_p, sample_state=state, current_cost_per_run_cny=args.cost)
    print(format_diagnosis_report(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
