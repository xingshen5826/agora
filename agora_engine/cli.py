"""Agora Engine 文字交互界面（第一步：第一笔粮食交易）。"""

from __future__ import annotations

import time

from .scenario import GrainTradeScenario, TradeChoice

SPEED_OPTIONS = [0.5, 1.0, 1.5, 2.0]


def _line(char: str = "─", width: int = 66) -> str:
    return char * width


def _print_header(sc: GrainTradeScenario) -> None:
    cfg = sc.config
    round_title = "第 1 轮｜基准局（价格 vs 等待时间）" if cfg.round_number == 1 else "第 2 轮｜加入 60 秒限时投资机会"
    print()
    print(_line("═"))
    print(f" Agora（城邦广场）· {round_title}")
    print(f" 时钟：{sc.clock.format_now()} ｜ 当前倍率：{sc.clock.speed:g}×")
    print(_line("─"))
    in_transit = sc.ledger.in_transit_grain()
    print(
        f" 农业国 A（你）  现金：{sc.a.cash:>6,}   仓库粮食：{sc.a.grain:>2} 单位"
        + (f"   （全图在途粮食：{in_transit} 单位）" if in_transit else "")
    )
    print(f" 贸易商 B        现金：{sc.b.cash:>6,}   仓库粮食：{sc.b.grain:>2} 单位")
    print(f" 消费国 C        现金：{sc.c.cash:>6,}   仓库粮食：{sc.c.grain:>2} 单位")
    print(_line("═"))


def _print_trade_options(sc: GrainTradeScenario) -> None:
    cfg = sc.config
    wait_str = sc.clock.format_real_wait(cfg.transit_seconds)
    print("\n【当前报价与选项】")
    print(
        f"  [1] 卖给贸易商 B（即时买断）：立刻收 {cfg.grain_qty * cfg.b_unit_price:,} 金币，"
        f"交付 {cfg.grain_qty} 单位粮食；运费与转售由 B 承担。"
    )
    print(
        f"  [2] 直售消费国 C（等交货）  ：立刻发运，现在收 0；{cfg.transit_seconds:.0f} 标准秒后（当前 {sc.clock.speed:g}× 约 {wait_str}）"
        f"到货收 {cfg.grain_qty * cfg.c_unit_price:,}，扣运费 {cfg.freight_fee}，净收 {cfg.grain_qty * cfg.c_unit_price - cfg.freight_fee:,}。"
    )
    print(f"  [3] 保留粮食                ：不交易，保留 {cfg.grain_qty} 单位粮食，现金 0。")
    if cfg.has_investment:
        print(
            f"\n  [!] 本轮特别情报：{cfg.invest_deadline:.0f} 标准秒内有一项限时投资，"
            f"需立即投入 {cfg.invest_cost:,} 现金，第 {cfg.invest_payout_time:.0f} 标准秒收回 {cfg.invest_payout:,}（净赚 {cfg.invest_payout - cfg.invest_cost:,}）。"
        )
    print(f"  [s] 切换时钟倍率（当前 {sc.clock.speed:g}×，可选 0.5 / 1 / 1.5 / 2）")


def _prompt_speed(sc: GrainTradeScenario) -> None:
    raw = input("请输入新倍率（0.5 / 1 / 1.5 / 2，回车取消）：").strip()
    if not raw:
        return
    try:
        val = float(raw)
        if val not in SPEED_OPTIONS:
            print("仅支持 0.5、1、1.5、2。")
            return
        sc.clock.set_speed(val)
        print(f"已切换全局倍率为 {val:g}×（规则与到期标准秒不变，仅改变现实等待估算）。")
    except ValueError:
        print("输入无效，未修改倍率。")


def _advance_phase(sc: GrainTradeScenario) -> None:
    remaining = sc.config.transit_seconds - sc.clock.now
    if remaining <= 0:
        sc.advance_to_end()
        return
    wait_str = sc.clock.format_real_wait(sc.config.transit_seconds)
    print(f"\n距第 {sc.config.transit_seconds:.0f} 标准秒最终结算还有 {remaining:.0f} 标准秒（{sc.clock.speed:g}× 下现实需 {wait_str}）。")
    print("  [回车 / 1] 立即快进到最终结算（无等待，账本完全一致）")
    print("  [2]        按当前倍率实时倒计时等待（可按 Ctrl+C 随时改为快进）")
    mode = input("选择推进方式 [默认 1]：").strip()
    if mode == "2" and sc.clock.speed > 0:
        try:
            print("开始实时推进...")
            while sc.clock.now < sc.config.transit_seconds:
                step_real = min(1.0, (sc.config.transit_seconds - sc.clock.now) / sc.clock.speed)
                time.sleep(step_real)
                sc.clock.advance_real_seconds(step_real)
                rem_sim = max(0.0, sc.config.transit_seconds - sc.clock.now)
                print(
                    f"\r  当前 t={sc.clock.now:5.1f} / {sc.config.transit_seconds:.0f} 标准秒"
                    f"（剩余现实时间约 {sc.clock.format_real_wait(sc.config.transit_seconds)}）   ",
                    end="",
                    flush=True,
                )
            print()
            sc.finished = True
            return
        except KeyboardInterrupt:
            print("\n已中断实时等待，改为直接快进至最终结算。")
    sc.advance_to_end()


def _print_report(sc: GrainTradeScenario) -> None:
    _print_header(sc)
    print("\n【本轮流水账本】")
    if not sc.ledger.entries:
        print("  （无交易记录）")
    for entry in sc.ledger.entries:
        print(f"  t={entry.time:4.0f}s | {entry.description}")

    print("\n【因果复盘】")
    print(f"  {sc.explain_outcome()}")

    ok, msg = sc.ledger.verify_conservation()
    tag = "OK" if ok else "ERROR"
    print(f"\n【账本校验 · {tag}】\n  {msg}")


def run_round(round_number: int) -> None:
    sc = GrainTradeScenario(round_number=round_number, speed=1.0)
    _print_header(sc)

    # 1. 做出粮食交易选择
    while sc.trade_choice is None:
        _print_trade_options(sc)
        cmd = input("\n你的选择 [1/2/3/s]：").strip().lower()
        if cmd == "s":
            _prompt_speed(sc)
            continue
        mapping = {
            "1": TradeChoice.SELL_TO_B,
            "2": TradeChoice.DIRECT_TO_C,
            "3": TradeChoice.HOLD,
        }
        if cmd not in mapping:
            print("请输入 1、2、3 或 s。")
            continue
        result = sc.choose_trade(mapping[cmd])
        print(f"\n>> {result}")

    # 2. 第 2 轮：限时投资决策
    if sc.config.has_investment:
        _print_header(sc)
        can_do, reason = sc.can_invest()
        print("\n【第 2 轮：60 标准秒内限时投资机会】")
        print(f"  状态：{reason}")
        if can_do:
            ans = input("  是否投入 1,100 金币参与该投资？（y/n，默认 y）：").strip().lower()
            if ans in ("", "y", "yes"):
                print(f"\n>> {sc.take_investment()}")
            else:
                print("\n>> 你放弃了本次投资机会。")
        else:
            input("  无法参与该投资，按回车继续推进时间...")

    # 3. 推进至第 90 标准秒结算
    _advance_phase(sc)
    _print_report(sc)


def main() -> None:
    print("欢迎来到 Agora（城邦广场）— 政经沙盒引擎 v0.1 原型")
    print("当前模块：第一步 · 第一笔粮食交易（验证“流动性与中间商价值”）")

    while True:
        print("\n" + _line("─"))
        print("请选择要试玩的轮次：")
        print("  [1] 第 1 轮：基准局（卖给中间商 B vs 直售 C vs 保留）")
        print("  [2] 第 2 轮：流动性反转（加入 60 秒内 1,100 -> 1,350 投资机会）")
        print("  [q] 退出")
        choice = input("请选择 [1/2/q]：").strip().lower()
        if choice == "1":
            run_round(1)
        elif choice == "2":
            run_round(2)
        elif choice in ("q", "quit", "exit"):
            print("再见。")
            break
        else:
            print("请输入 1、2 或 q。")
