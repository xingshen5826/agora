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
    use_external_aggregate: bool = False,
) -> dict[str, float]:
    """计算多笔独立航线/保单的复合损失分布均值、标准差、VaR95、TVaR95。

    默认采用纯 Python 标准库精确复合泊松卷积实现（零第三方依赖，适合浏览器/Pyodide）；
    本地开发如需用开源库 `aggregate` 交叉核对，传入 use_external_aggregate=True 即可。
    """
    if use_external_aggregate:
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

    # 纯 Python 精确离散复合泊松分布（按 k=0..K_max 逐阶卷积，零外部依赖）
    lam = max(0.0, float(expected_claims))
    sev_dist: dict[float, float] = {}
    for x, p in zip(losses, probabilities):
        rx = round(float(x), 4)
        sev_dist[rx] = sev_dist.get(rx, 0.0) + float(p)

    # 理论解析均值与标准差（复合泊松精确公式：E[S]=lam*E[X], Var[S]=lam*E[X^2]）
    e_x = sum(x * p for x, p in sev_dist.items())
    e_x2 = sum((x * x) * p for x, p in sev_dist.items())
    exact_mean = lam * e_x
    exact_sd = math.sqrt(max(0.0, lam * e_x2))

    # 离散卷积求分布分位数（VaR95 与 TVaR95）
    max_k = min(35, max(12, int(lam + 6.0 * math.sqrt(max(1.0, lam)) + 4)))
    conv: dict[float, float] = {0.0: 1.0}  # S_0 = 0
    total_dist: dict[float, float] = {}
    p_k = math.exp(-lam)
    for k in range(max_k + 1):
        if k > 0:
            p_k = p_k * lam / k
            next_conv: dict[float, float] = {}
            for s_val, s_prob in conv.items():
                if s_prob < 1e-12:
                    continue
                for x_val, x_prob in sev_dist.items():
                    nv = round(s_val + x_val, 4)
                    next_conv[nv] = next_conv.get(nv, 0.0) + s_prob * x_prob
            conv = next_conv
        for s_val, s_prob in conv.items():
            total_dist[s_val] = total_dist.get(s_val, 0.0) + p_k * s_prob

    pairs = sorted(total_dist.items(), key=lambda kv: kv[0])
    cum = 0.0
    var95 = pairs[-1][0] if pairs else 0.0
    for val, pr in pairs:
        cum += pr
        if cum >= 0.95 - 1e-12:
            var95 = val
            break
    tail_mass = 0.05
    acc = 0.0
    t_sum = 0.0
    for val, pr in reversed(pairs):
        take = min(pr, tail_mass - acc)
        if take <= 0:
            break
        t_sum += val * take
        acc += take
    tvar95 = t_sum / acc if acc > 1e-9 else var95

    return {
        "expected_total_loss": round(exact_mean, 4),
        "std_total_loss": round(exact_sd, 4),
        "var_95": round(var95, 4),
        "tvar_95": round(tvar95, 4),
    }
