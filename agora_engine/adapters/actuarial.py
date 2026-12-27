"""精算与保险风险定价适配层（精确离散层定价 + aggregate · BSD-3-Clause 复合分布引擎）。

说明：
- 针对单次运输险/离散损失情景（如 T05），提供精确的 ground-up 免赔额与赔付上限计算，避免条件频率误算。
- 针对多笔索赔的复合损失组合（如保险城邦同时承保多条航线），调用开源库 `aggregate` 计算复合分布均值、VaR、TVaR。
"""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class DiscreteLossDistribution:
    losses: list[float]
    probabilities: list[float]

    def validate(self) -> None:
        if len(self.losses) != len(self.probabilities) or not self.losses:
            raise ValueError("损失值与概率长度必须一致且非空")
        if abs(sum(self.probabilities) - 1.0) > 1e-6:
            raise ValueError(f"概率和必须为 1，当前为 {sum(self.probabilities):.6f}")


@dataclass(frozen=True)
class LayerPricingResult:
    expected_payout: float
    pure_premium_rate: float   # 占受保货值比例
    payout_std: float
    max_payout: float
    var_95: float
    tvar_95: float


def price_discrete_layer(
    dist: DiscreteLossDistribution,
    insured_value: float,
    deductible: float = 0.0,
    cap: float | None = None,
) -> LayerPricingResult:
    """精确计算单次离散损失在给定免赔额与赔付上限下的纯保费与尾部风险（严格对齐 T05）。"""
    dist.validate()
    payouts: list[float] = []
    for loss in dist.losses:
        p = max(0.0, loss - deductible)
        if cap is not None:
            p = min(cap, p)
        payouts.append(p)

    mean = sum(pr * py for pr, py in zip(dist.probabilities, payouts))
    var = sum(pr * (py - mean) ** 2 for pr, py in zip(dist.probabilities, payouts))
    std = math.sqrt(max(0.0, var))

    # 计算 95% VaR 与 TVaR
    pairs = sorted(zip(payouts, dist.probabilities), key=lambda x: x[0])
    cum = 0.0
    var95 = pairs[-1][0]
    for py, pr in pairs:
        cum += pr
        if cum >= 0.95 - 1e-12:
            var95 = py
            break

    # 精确尾部期望 TVaR_0.95（右侧 5% 概率质量的平均赔付）
    tail_mass = 0.05
    acc_prob = 0.0
    tail_sum = 0.0
    for py, pr in reversed(pairs):
        take = min(pr, tail_mass - acc_prob)
        if take <= 0:
            break
        tail_sum += py * take
        acc_prob += take
    tvar95 = tail_sum / tail_mass if tail_mass > 0 else var95

    return LayerPricingResult(
        expected_payout=round(mean, 6),
        pure_premium_rate=round(mean / insured_value, 6) if insured_value > 0 else 0.0,
        payout_std=round(std, 6),
        max_payout=max(payouts),
        var_95=var95,
        tvar_95=round(tvar95, 6),
    )


def price_compound_with_aggregate(
    expected_claims: float,
    losses: list[float],
    probabilities: list[float],
    freq_type: str = "poisson",
) -> dict[str, float]:
    """调用开源精算库 aggregate（BSD-3-Clause）计算多笔独立航线/保单的复合损失分布均值、VaR95、TVaR95。"""
    import aggregate as agg

    xs_str = " ".join(str(x) for x in losses)
    ps_str = " ".join(str(p) for p in probabilities)
    program = f"agg Portfolio {expected_claims} claims sev dhistogram xps [{xs_str}] [{ps_str}] {freq_type}"
    port = agg.build(program)
    return {
        "expected_total_loss": round(float(port.est_m), 4),
        "std_total_loss": round(float(port.est_sd), 4),
        "var_95": round(float(port.q(0.95)), 4),
        "tvar_95": round(float(port.tvar(0.95)), 4),
    }
