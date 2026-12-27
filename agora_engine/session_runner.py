"""有状态试玩会话运行器（基于确定性动作日志重放，供 agora-playtest-host 子代理调用）。

用法示例：
  python -m agora_engine.session_runner reset
  python -m agora_engine.session_runner status
  python -m agora_engine.session_runner act loan
  python -m agora_engine.session_runner act invest
  python -m agora_engine.session_runner act trade sell_to_b --qty 6
  python -m agora_engine.session_runner act advance
  python -m agora_engine.session_runner act raid pay_toll
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .step2 import RaidResponse, RouteMode, Step2World

STATE_FILE = Path("agora_session_log.json")


def _load_actions() -> list[dict]:
    if not STATE_FILE.exists():
        return []
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def _save_actions(actions: list[dict]) -> None:
    STATE_FILE.write_text(json.dumps(actions, ensure_ascii=False, indent=2), encoding="utf-8")


def _apply_action(world: Step2World, act: dict) -> str:
    op = act["op"]
    if op == "loan":
        return world.take_loan()
    if op == "invest":
        return world.take_investment()
    if op == "trade":
        mode = RouteMode(act["mode"])
        qty = act.get("qty")
        return world.choose_trade(mode, qty=qty)
    if op == "advance":
        res = world.advance_to_raid_or_week_end()
        if res == "RAID_PENDING":
            return "推进至途中劫掠点，等待玩家抉择（pay_toll 交过路费 / force 强行突破）。"
        return f"本周已结算完毕，进入第 {world.week} 周。"
    if op == "raid":
        msg = world.resolve_raid(RaidResponse(act["response"]))
        world.finish_week()
        return f"{msg} 随后推进至本周末结算，进入第 {world.week} 周。"
    raise ValueError(f"未知操作: {op}")


def rebuild_world(actions: list[dict]) -> Step2World:
    world = Step2World(speed=1.0, raid_enabled=True)
    for act in actions:
        _apply_action(world, act)
    return world


def format_status(world: Step2World, last_msg: str = "", recent_entries: int = 8) -> str:
    cfg = world.cfg
    c_price = world.current_c_unit_price()
    loan_rate = int(round(world.current_loan_rate() * 100))
    loan_int = world.current_loan_interest()
    lines = []
    if last_msg:
        lines.append(f"[执行结果] {last_msg}")
        lines.append("")
    lines.append(f"=== Agora 第二步试玩 | 第 {world.week} 周 | {world.clock.format_now()} ===")
    lines.append(
        f"农业国 A（你）: 现金 {world.a.cash:,} | 粮食 {world.a.grain} 单位（周末自耗 {cfg.a_weekly_consumption}，新产 {cfg.a_weekly_production}；累计缺粮 {world.a.grain_shortage_total}）"
    )
    lines.append(f"贸易商 B      : 现金 {world.b.cash:,} | 粮食 {world.b.grain} 单位（即时收购价 {cfg.b_unit_price}/单位）")
    lines.append(
        f"消费国 C      : 现金 {world.c.cash:,} | 粮食 {world.c.grain} 单位（到货收购价 {c_price}/单位，周末消耗 {cfg.c_weekly_consumption}）"
    )
    lines.append(
        f"金融城邦 F    : 现金 {world.f.cash:,} | 贷款报价：借 {cfg.loan_principal:,}，整期利率 {loan_rate}%（利息 {loan_int}）"
    )
    lines.append(f"军事城邦 M    : 现金 {world.m.cash:,} | 护航报价：预付 {cfg.escort_fee} 金币（免于途中劫掠）")
    if world.ledger.in_transit_grain() > 0:
        lines.append(f"在途粮食      : {world.ledger.in_transit_grain()} 单位")

    lines.append("")
    if world.pending_raid and not world.pending_raid.resolved:
        r = world.pending_raid
        lines.append("[!] 途中遭遇劫掠！请选择应对：")
        lines.append(f"  - raid pay_toll : 支付过路费 {r.toll} 金币保住全部粮食（当前现金 {world.a.cash:,}）")
        lines.append(f"  - raid force    : 强行突破，损失 {r.grain_loss} 单位在途粮食")
    else:
        lines.append("【本周可组合执行的操作】")
        if world.current_week_loan is None:
            lines.append(f"  - loan               : 向 F 贷款 {cfg.loan_principal:,}（利率 {loan_rate}%，到期还 {cfg.loan_principal + loan_int:,}）")
        if not world.current_week_invested:
            lines.append(f"  - invest             : 参与本周限时投资（付 {cfg.invest_cost:,}，90s 后收回 {cfg.invest_payout:,}，净赚 250）")
        if world.current_week_route is None:
            lines.append(f"  - trade sell_to_b    : 卖给贸易商 B（{cfg.b_unit_price}/单位，立刻收钱，可指定 --qty 留口粮）")
            lines.append(f"  - trade direct_bare  : 直售 C 无护航（{c_price}/单位，到货扣运费 {cfg.freight_fee}，途中会遇劫）")
            lines.append(f"  - trade direct_escort: 直售 C 雇 M 护航（需预付护航费 {cfg.escort_fee}，安全到货）")
            lines.append("  - trade hold         : 本周不卖，保留粮食")
        lines.append("  - advance            : 推进时间（若无护航直售则先停在劫掠点，否则直接结算本周末）")

    if world.ledger.entries:
        lines.append("")
        lines.append(f"【最近账本流水（最多 {recent_entries} 条）】")
        for e in world.ledger.entries[-recent_entries:]:
            lines.append(f"  t={e.time:5.0f}s | {e.description}")

    ok, msg = world.ledger.verify_conservation()
    lines.append("")
    lines.append(f"【账本校验: {'OK' if ok else 'ERROR'}】{msg}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Agora Step 2 会话运行器")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("reset", help="重置新会话")
    sub.add_parser("status", help="查看当前状态")

    act_p = sub.add_parser("act", help="执行一步操作")
    act_p.add_argument("op", choices=["loan", "invest", "trade", "advance", "raid"])
    act_p.add_argument("arg", nargs="?", default=None)
    act_p.add_argument("--qty", type=int, default=None)

    args = parser.parse_args()
    if args.cmd == "reset":
        _save_actions([])
        world = rebuild_world([])
        print(format_status(world, "已开启新的第二步试玩会话。"))
        return

    actions = _load_actions()
    if args.cmd == "status":
        world = rebuild_world(actions)
        print(format_status(world))
        return

    new_act: dict = {"op": args.op}
    if args.op == "trade":
        if not args.arg:
            raise SystemExit("trade 需要指定模式：sell_to_b / direct_bare / direct_escort / hold")
        new_act["mode"] = args.arg
        if args.qty is not None:
            new_act["qty"] = args.qty
    elif args.op == "raid":
        if not args.arg:
            raise SystemExit("raid 需要指定应对：pay_toll / force")
        new_act["response"] = args.arg

    world = rebuild_world(actions)
    msg = _apply_action(world, new_act)
    actions.append(new_act)
    _save_actions(actions)
    print(format_status(world, last_msg=msg))


if __name__ == "__main__":
    main()
