"""Agora v2.0 三层模块化功能开关体系（Core / Advanced / DLC）。

设计原则：
- Layer 1 (CORE)          ：始终开启，保证政治经济核心闭环完整运转；
- Layer 2 (ADVANCED)      ：进阶策略层，可随难度一键开启或关闭；
- Layer 3 (DLC_WALLSTREET)：华尔街/大师级扩展包（期货、三方结构化金融、双向对冲、重建再许可、流亡复国、多币种外汇），可独立开关；
- 同时支持单功能细粒度覆盖（overrides），并可导出为纯 JSON 给浏览器前端动态渲染可用按钮与界面。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any


LAYER1_CORE_FEATURES: tuple[str, ...] = (
    "unified_double_entry_ledger",
    "spot_commodity_exchange",
    "basic_bank_deposit_and_loan",
    "sovereign_credit_rating",
    "domestic_tax_and_weather",
    "diplomacy_4d_ledger",
    "basic_war_and_reparations",
    "recipe_catalog_core",
    "standing_war_and_transit_insurance",  # 零门槛保险：下放回 Layer 1 盘活金融与冲突博弈
    "cross_hub_arbitrage",                 # 后台自动价差套利：下放回 Layer 1 防止现货横盘死水
)

LAYER2_ADVANCED_FEATURES: tuple[str, ...] = (
    "bullion_collateral_pledge",
    "grain_offtake_contracts",
    "long_term_forwards",
    "tech_advisor_lease",
    "public_war_bonds",
    "reparation_installments_and_casus_belli",
    "luxury_happiness_and_city_specials",
)

LAYER3_DLC_FEATURES: tuple[str, ...] = (
    "ccp_futures_and_market_maker",
    "triparty_warehouse_receipt_pledge",
    "triparty_factoring",
    "bilateral_war_hedge_bundle",
    "bond_credit_insurance",
    "sovereign_default_and_cds",
    "european_commodity_options",
    "reconstruction_tech_sublicense_swap",
    "exile_land_restoration",
    "multi_currency_fx_engine",
)

# 动作名 -> 所属功能开关映射（供引擎执行层与浏览器前端自动过滤）
ACTION_TO_FEATURE: dict[str, str] = {
    "market_orders": "spot_commodity_exchange",
    "borrow_request": "basic_bank_deposit_and_loan",
    "deposit_action": "basic_bank_deposit_and_loan",
    "pledge_bullion": "bullion_collateral_pledge",
    "insurance_action": "standing_war_and_transit_insurance",
    "sign_grain_offtake": "grain_offtake_contracts",
    "sign_long_forward": "long_term_forwards",
    "lease_tech_advisor": "tech_advisor_lease",
    "war_bond": "public_war_bonds",
    "futures_order": "ccp_futures_and_market_maker",
    "warehouse_receipt_pledge": "triparty_warehouse_receipt_pledge",
    "triparty_factoring": "triparty_factoring",
    "bilateral_war_hedge": "bilateral_war_hedge_bundle",
    "bond_credit_insurance": "bond_credit_insurance",
    "buy_cds": "sovereign_default_and_cds",
    "transfer_cds": "sovereign_default_and_cds",
    "declare_sovereign_default": "sovereign_default_and_cds",
    "buy_option": "european_commodity_options",
    "reconstruction_tech_swap": "reconstruction_tech_sublicense_swap",
    "buy_tech_sublicense": "reconstruction_tech_sublicense_swap",
    "restore_from_exile": "exile_land_restoration",
    "fx_convert": "multi_currency_fx_engine",
}


@dataclass
class FeatureFlags:
    """三层开关配置：第一层常开，第二/三层可一键开关，并支持按单项覆盖。"""

    enable_advanced: bool = True
    enable_dlc: bool = True
    overrides: dict[str, bool] = field(default_factory=dict)

    @classmethod
    def core_only(cls) -> "FeatureFlags":
        """新手/极简难度：仅开 Layer 1 核心层。"""
        return cls(enable_advanced=False, enable_dlc=False)

    @classmethod
    def advanced(cls) -> "FeatureFlags":
        """进阶难度：开启 Layer 1 + Layer 2。"""
        return cls(enable_advanced=True, enable_dlc=False)

    @classmethod
    def full_dlc(cls) -> "FeatureFlags":
        """完整大师/DLC 模式：全部三层开启。"""
        return cls(enable_advanced=True, enable_dlc=True)

    @classmethod
    def custom(cls, enable_features: list[str] | tuple[str, ...] | set[str]) -> "FeatureFlags":
        """自定义混搭模式：Layer 1 常开，用户可从 Layer 2 和 Layer 3 中自由挑选任意单个工具开启。"""
        toggleable = set(LAYER2_ADVANCED_FEATURES) | set(LAYER3_DLC_FEATURES)
        chosen = {str(f).strip() for f in enable_features if str(f).strip() in toggleable}
        return cls(
            enable_advanced=False,
            enable_dlc=False,
            overrides={f: True for f in sorted(chosen)},
        )

    @staticmethod
    def list_toggleable_features() -> dict[str, list[str]]:
        """返回前端自定义复选框菜单所需的全部可自由勾选功能列表。"""
        return {
            "layer2_advanced": list(LAYER2_ADVANCED_FEATURES),
            "layer3_dlc": list(LAYER3_DLC_FEATURES),
        }

    def is_enabled(self, feature_name: str) -> bool:
        if feature_name in LAYER1_CORE_FEATURES:
            return True  # Layer 1 始终常开，不可关闭
        if feature_name in self.overrides:
            return bool(self.overrides[feature_name])
        if feature_name in LAYER2_ADVANCED_FEATURES:
            return self.enable_advanced
        if feature_name in LAYER3_DLC_FEATURES:
            return self.enable_dlc
        return False

    def is_action_allowed(self, action_name: str) -> bool:
        feat = ACTION_TO_FEATURE.get(action_name)
        if feat is None:
            return True
        return self.is_enabled(feat)

    def active_features(self) -> dict[str, list[str]]:
        return {
            "layer1_core": list(LAYER1_CORE_FEATURES),
            "layer2_advanced": [f for f in LAYER2_ADVANCED_FEATURES if self.is_enabled(f)],
            "layer3_dlc": [f for f in LAYER3_DLC_FEATURES if self.is_enabled(f)],
        }

    def allowed_actions(self) -> list[str]:
        return [act for act in ACTION_TO_FEATURE if self.is_action_allowed(act)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "enable_advanced": self.enable_advanced,
            "enable_dlc": self.enable_dlc,
            "overrides": dict(self.overrides),
            "active_features": self.active_features(),
            "allowed_actions": self.allowed_actions(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FeatureFlags":
        return cls(
            enable_advanced=bool(data.get("enable_advanced", True)),
            enable_dlc=bool(data.get("enable_dlc", True)),
            overrides={str(k): bool(v) for k, v in (data.get("overrides") or {}).items()},
        )

    @classmethod
    def load_file(cls, path: str | Path) -> "FeatureFlags":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
