"""Agora v2.0 多货币账本与三模式外汇兑换引擎（core/fx.py）。

设计原则：
- 原生支持 >=5 种自定义主权/区域货币（默认内置 6 种，配置表可任意增删；若全图仅启用 GLD，
  自动 100% 退化兼容 v1.4 单货币模式）。
- 三种标准汇率形成机制全部实现，支持按货币或全局随时切换（ExchangeRegime）：
  1. PEGGED      ：固定锚定/金本位（锚定基准币 GLD，需维持外汇储备，储备枯竭触发脱锚贬值）；
  2. MACRO_FLOAT ：宏观基本面浮动汇率（PPP 购买力平价 + IRP 利率平价 + 贸易顺逆差动态驱动）；
  3. AMM_POOL    ：恒定乘积外汇做市池（x * y = k，由真实换汇供需直接产生滑点与实时汇价）。
- 严格分币种复式守恒：每笔换汇在客户与做市银行/外汇池之间双向过账，内置 verify_fx_conservation()
  逐币种校验全图每种货币总量 100% 守恒，绝不凭空造钱。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import math
from pathlib import Path
from typing import Any


class ExchangeRegime(str, Enum):
    PEGGED = "pegged"            # 固定锚定 / 金本位
    MACRO_FLOAT = "macro_float"  # 宏观基本面浮动（PPP + IRP + 贸易顺逆差）
    AMM_POOL = "amm_pool"        # 恒定乘积外汇做市池 (x * y = k)


@dataclass
class CurrencySpec:
    """单一货币定义：汇率统一以 1 单位该货币可兑换多少单位基准币（GLD）表示（rate_to_base）。"""

    code: str                                      # 如 GLD, CRN, MRC, IRN, GRN, ARC
    name: str
    issuer_polis: str                              # 发行城邦 ID（GLD 为 "world_gold"）
    regime: ExchangeRegime = ExchangeRegime.MACRO_FLOAT
    rate_to_base: float = 1.0                      # 1 单位本币 = rate_to_base 单位基准币 GLD
    peg_target_rate: float = 1.0                   # PEGGED 模式下的目标锚定汇率
    fx_reserve_base: float = 2000.0                # 发行邦持有的基准币外汇储备（用于维护固定汇率）
    min_reserve_threshold: float = 400.0           # 低于该警戒线时固定汇率触发脱锚贬值
    base_spread: float = 0.008                     # 银行基础买卖点差（如 0.8%）
    depegged: bool = False

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CurrencySpec":
        return cls(
            code=str(d["code"]).upper(),
            name=str(d.get("name", d["code"])),
            issuer_polis=str(d.get("issuer_polis", "world_gold")),
            regime=ExchangeRegime(str(d.get("regime", "macro_float"))),
            rate_to_base=float(d.get("rate_to_base", 1.0)),
            peg_target_rate=float(d.get("peg_target_rate", d.get("rate_to_base", 1.0))),
            fx_reserve_base=float(d.get("fx_reserve_base", 2000.0)),
            min_reserve_threshold=float(d.get("min_reserve_threshold", 400.0)),
            base_spread=float(d.get("base_spread", 0.008)),
        )


@dataclass
class FXTradeRecord:
    tx_id: str
    week: int
    trader_id: str
    dealer_id: str
    sell_currency: str
    sell_amount: float
    buy_currency: str
    buy_amount: float
    mid_rate: float
    effective_rate: float
    spread_fee_in_buy: float
    regime_used: str


class MultiCurrencyFXDesk:
    """多币种账户账本 + 三模式外汇做市与汇率演化中枢。"""

    def __init__(
        self,
        currencies: list[CurrencySpec],
        *,
        base_currency: str = "GLD",
        dealer_id: str = "fx_clearing_pool",
    ) -> None:
        self.base_currency = base_currency.upper()
        self.dealer_id = dealer_id
        self.currencies: dict[str, CurrencySpec] = {c.code: c for c in currencies}
        if self.base_currency not in self.currencies:
            self.currencies[self.base_currency] = CurrencySpec(
                code=self.base_currency,
                name="国际金本位基准币",
                issuer_polis="world_gold",
                regime=ExchangeRegime.PEGGED,
                rate_to_base=1.0,
                peg_target_rate=1.0,
                base_spread=0.004,
            )
        # 账户余额表：balances[account_id][currency_code] = float
        self.balances: dict[str, dict[str, float]] = {}
        # 初始全图各币种供给记录（用于严格分币种守恒校验）
        self.initial_supply: dict[str, float] = {c: 0.0 for c in self.currencies}
        self.trades: list[FXTradeRecord] = []
        self._seq = 0

    def seed_balance(self, account_id: str, currency_code: str, amount: float) -> None:
        code = currency_code.upper()
        if code not in self.currencies:
            raise ValueError(f"未注册币种: {code}")
        acct = self.balances.setdefault(account_id, {})
        acct[code] = round(acct.get(code, 0.0) + float(amount), 6)
        self.initial_supply[code] = round(self.initial_supply.get(code, 0.0) + float(amount), 6)

    def balance_of(self, account_id: str, currency_code: str) -> float:
        return round(self.balances.get(account_id, {}).get(currency_code.upper(), 0.0), 4)

    def set_global_regime(self, regime: ExchangeRegime) -> None:
        """一键切换全图所有非基准货币的汇率制度（方便横向对比 pegged / macro_float / amm_pool）。"""
        for code, spec in self.currencies.items():
            if code != self.base_currency:
                spec.regime = regime
                if regime == ExchangeRegime.PEGGED:
                    spec.depegged = False

    def cross_rate(self, from_ccy: str, to_ccy: str) -> float:
        """计算中间价交叉汇率：1 单位 from_ccy = ? 单位 to_ccy。"""
        f_code, t_code = from_ccy.upper(), to_ccy.upper()
        if f_code == t_code:
            return 1.0
        # 若任一方启用 AMM_POOL，且做市池双边均有流动性，则直接按池内恒定乘积价格报价
        f_spec, t_spec = self.currencies[f_code], self.currencies[t_code]
        if f_spec.regime == ExchangeRegime.AMM_POOL or t_spec.regime == ExchangeRegime.AMM_POOL:
            pool_f = self.balance_of(self.dealer_id, f_code)
            pool_t = self.balance_of(self.dealer_id, t_code)
            if pool_f > 0 and pool_t > 0:
                return round(pool_t / pool_f, 6)
        return round(f_spec.rate_to_base / max(1e-6, t_spec.rate_to_base), 6)

    def quote_conversion(
        self,
        *,
        sell_currency: str,
        buy_currency: str,
        sell_amount: float,
    ) -> dict[str, float]:
        """事前报价：支持 AMM 恒定乘积滑点报价与宏观/固定汇率点差报价。"""
        s_code, b_code = sell_currency.upper(), buy_currency.upper()
        if s_code == b_code or sell_amount <= 0:
            return {"buy_amount": max(0.0, sell_amount), "mid_rate": 1.0, "effective_rate": 1.0, "spread_fee": 0.0}

        s_spec, b_spec = self.currencies[s_code], self.currencies[b_code]
        spread = max(s_spec.base_spread, b_spec.base_spread)
        mid = self.cross_rate(s_code, b_code)

        if s_spec.regime == ExchangeRegime.AMM_POOL or b_spec.regime == ExchangeRegime.AMM_POOL:
            x = self.balance_of(self.dealer_id, s_code)
            y = self.balance_of(self.dealer_id, b_code)
            if x <= 0 or y <= 0:
                return {"buy_amount": 0.0, "mid_rate": mid, "effective_rate": 0.0, "spread_fee": 0.0}
            # 恒定乘积 AMM：dy = y * dx_net / (x + dx_net)
            dx_net = sell_amount * (1.0 - spread)
            dy = (y * dx_net) / (x + dx_net)
            gross_no_fee = (y * sell_amount) / (x + sell_amount)
            fee_in_buy = max(0.0, gross_no_fee - dy)
            eff_rate = dy / sell_amount
            return {
                "buy_amount": round(dy, 4),
                "mid_rate": round(y / x, 6),
                "effective_rate": round(eff_rate, 6),
                "spread_fee": round(fee_in_buy, 4),
            }

        gross_buy = sell_amount * mid
        fee_in_buy = gross_buy * spread
        net_buy = gross_buy - fee_in_buy
        return {
            "buy_amount": round(net_buy, 4),
            "mid_rate": round(mid, 6),
            "effective_rate": round(net_buy / sell_amount, 6),
            "spread_fee": round(fee_in_buy, 4),
        }

    def convert(
        self,
        *,
        trader_id: str,
        sell_currency: str,
        buy_currency: str,
        sell_amount: float,
        week: int = 1,
        dealer_id: str | None = None,
    ) -> FXTradeRecord | None:
        """原子双向复式换汇：客户扣 sell_ccy 增 buy_ccy，做市商反向过账（全币种 100% 守恒）。"""
        s_code, b_code = sell_currency.upper(), buy_currency.upper()
        dealer = dealer_id or self.dealer_id
        if trader_id == dealer or s_code == b_code or sell_amount <= 0:
            return None
        if self.balance_of(trader_id, s_code) < sell_amount - 1e-6:
            return None

        q = self.quote_conversion(sell_currency=s_code, buy_currency=b_code, sell_amount=sell_amount)
        buy_amt = q["buy_amount"]
        if buy_amt <= 0 or self.balance_of(dealer, b_code) < buy_amt - 1e-6:
            return None

        # 严格双向复式记账
        self.balances.setdefault(trader_id, {})
        self.balances.setdefault(dealer, {})
        self.balances[trader_id][s_code] = round(self.balance_of(trader_id, s_code) - sell_amount, 6)
        self.balances[dealer][s_code] = round(self.balance_of(dealer, s_code) + sell_amount, 6)
        self.balances[dealer][b_code] = round(self.balance_of(dealer, b_code) - buy_amt, 6)
        self.balances[trader_id][b_code] = round(self.balance_of(trader_id, b_code) + buy_amt, 6)

        # 若为固定汇率卖本币换基准币，消耗发行邦外汇储备
        s_spec = self.currencies[s_code]
        b_spec = self.currencies[b_code]
        if s_spec.regime == ExchangeRegime.PEGGED and b_code == self.base_currency:
            s_spec.fx_reserve_base = max(0.0, s_spec.fx_reserve_base - buy_amt)
        elif b_spec.regime == ExchangeRegime.PEGGED and s_code == self.base_currency:
            b_spec.fx_reserve_base += sell_amount

        # 若为 AMM 模式，换汇后自动更新基准参考汇价
        if s_spec.regime == ExchangeRegime.AMM_POOL and b_code == self.base_currency:
            ps = self.balance_of(dealer, s_code)
            pb = self.balance_of(dealer, b_code)
            if ps > 0 and pb > 0:
                s_spec.rate_to_base = round(pb / ps, 6)
        elif b_spec.regime == ExchangeRegime.AMM_POOL and s_code == self.base_currency:
            ps = self.balance_of(dealer, s_code)
            pb = self.balance_of(dealer, b_code)
            if ps > 0 and pb > 0:
                b_spec.rate_to_base = round(ps / pb, 6)

        self._seq += 1
        rec = FXTradeRecord(
            tx_id=f"FX-{self._seq:05d}",
            week=week,
            trader_id=trader_id,
            dealer_id=dealer,
            sell_currency=s_code,
            sell_amount=round(sell_amount, 4),
            buy_currency=b_code,
            buy_amount=buy_amt,
            mid_rate=q["mid_rate"],
            effective_rate=q["effective_rate"],
            spread_fee_in_buy=q["spread_fee"],
            regime_used=s_spec.regime.value if s_code != self.base_currency else b_spec.regime.value,
        )
        self.trades.append(rec)
        return rec

    def update_weekly_rates(
        self,
        *,
        macro_inputs: dict[str, dict[str, float]],
        base_inflation: float = 0.02,
        base_interest_rate: float = 0.04,
        alpha_ppp: float = 0.35,
        beta_irp: float = 0.25,
        gamma_tb: float = 0.12,
    ) -> dict[str, float]:
        """每周按各货币所选制度更新汇率：
        - PEGGED：检查外汇储备，跌破阈值触发脱锚贬值；
        - MACRO_FLOAT：PPP 购买力平价 + IRP 利率平价 + 贸易顺逆差；
        - AMM_POOL：直接由池内储备比决定（无需外部覆盖）。
        """
        updated: dict[str, float] = {}
        for code, spec in self.currencies.items():
            if code == self.base_currency:
                spec.rate_to_base = 1.0
                updated[code] = 1.0
                continue

            if spec.regime == ExchangeRegime.PEGGED:
                if spec.fx_reserve_base < spec.min_reserve_threshold:
                    spec.depegged = True
                    # 储备枯竭触发一次性脱锚贬值压力（按缺口比例）
                    shortfall_ratio = (spec.min_reserve_threshold - spec.fx_reserve_base) / max(1.0, spec.min_reserve_threshold)
                    spec.rate_to_base = round(max(0.25, spec.rate_to_base * (1.0 - 0.18 * shortfall_ratio)), 6)
                else:
                    spec.depegged = False
                    spec.rate_to_base = spec.peg_target_rate
            elif spec.regime == ExchangeRegime.MACRO_FLOAT:
                m = macro_inputs.get(code, {})
                pi_c = float(m.get("inflation_rate", base_inflation))
                r_c = float(m.get("interest_rate", base_interest_rate))
                tb_ratio = max(-0.50, min(0.50, float(m.get("trade_balance_ratio", 0.0))))

                # 高通胀贬值（PPP）、高利率升值（IRP）、贸易顺差升值
                ppp_factor = ((1.0 + max(-0.20, base_inflation)) / max(0.50, 1.0 + max(-0.20, pi_c))) ** alpha_ppp
                irp_factor = ((1.0 + max(0.0, r_c)) / max(0.50, 1.0 + max(0.0, base_interest_rate))) ** beta_irp
                tb_factor = math.exp(gamma_tb * tb_ratio)
                # 单周温和阻尼，防止无界发散
                weekly_mult = (ppp_factor * irp_factor * tb_factor) ** 0.25
                spec.rate_to_base = round(max(0.20, min(5.0, spec.rate_to_base * weekly_mult)), 6)
            elif spec.regime == ExchangeRegime.AMM_POOL:
                p_base = self.balance_of(self.dealer_id, self.base_currency)
                p_c = self.balance_of(self.dealer_id, code)
                if p_base > 0 and p_c > 0:
                    spec.rate_to_base = round(p_base / p_c, 6)
            updated[code] = spec.rate_to_base
        return updated

    def verify_fx_conservation(self, tol: float = 1e-3) -> tuple[bool, str]:
        """逐币种校验全图每种货币的总量是否与初始供给严格守恒。"""
        for code, init_s in self.initial_supply.items():
            cur_s = sum(acct.get(code, 0.0) for acct in self.balances.values())
            if abs(cur_s - init_s) > tol:
                return False, f"币种 {code} 不守恒: current={cur_s:.4f} vs init={init_s:.4f}"
        return True, f"多币种守恒校验通过（共校验 {len(self.initial_supply)} 种货币）"

    def rate_table(self) -> dict[str, dict[str, Any]]:
        return {
            code: {
                "name": s.name,
                "regime": s.regime.value,
                "rate_to_base": s.rate_to_base,
                "depegged": s.depegged,
                "fx_reserve_base": round(s.fx_reserve_base, 1),
            }
            for code, s in self.currencies.items()
        }

    @classmethod
    def load_file(cls, path: str | Path) -> "MultiCurrencyFXDesk":
        fpath = Path(path)
        raw = json.loads(fpath.read_text(encoding="utf-8"))
        specs = [CurrencySpec.from_dict(x) for x in raw.get("currencies", [])]
        return cls(
            specs,
            base_currency=str(raw.get("base_currency", "GLD")),
            dealer_id=str(raw.get("dealer_id", "fx_clearing_pool")),
        )
