r"""Agora 12-Agent LLM 仿真人自主决策模拟器（默认 78 游戏周 = 1.5 游戏年，统一总账）。

运行方式：
  1) 零费用离线干跑（校验 78 周全链路）：
     .\.venv\Scripts\python.exe run_llm_12polis.py --mock --weeks 78
  2) 真实接入 DeepSeek / 任意国内 OpenAI 兼容 API（先复制 .env.example 为 .env 并填入 Key）：
     .\.venv\Scripts\python.exe run_llm_12polis.py --weeks 78

核心原则（按创始人要求）：
- 模拟过程中若 LLM 做出荒谬或非法决策，绝不中途改规则或崩溃，而是按统一引擎规则合法拒绝并完整记录在
  `llm_decisions.jsonl`、`actions.csv` 与 `diplomacy_log.csv` 中，供事后原汁原味复盘。
- 全部 12 城邦的经济账统一记入同一本 `master_ledger.csv`，逐周校验资金、债权债务与全品类实物守恒。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from pathlib import Path
import pickle
import random
import shutil
import time
from typing import Any

from agora_engine.adapters.market import Order, clear_uniform_double_auction
from agora_engine.agents import (
    LLMConfig,
    MockPolisClient,
    PolisDecisionClient,
    build_polis_view,
)
from agora_engine.agents.llm_client import CORE_SYSTEM_PROMPT, LEGACY_AMBITION_DIRECTIVE, SYSTEM_PROMPT
from agora_engine.core.features import FeatureFlags
from agora_engine.core.fx import ExchangeRegime, MultiCurrencyFXDesk
from agora_engine.sdk.novel_studio import export_novel_dossier
from agora_engine.agents.world_events import (
    OpportunitySpec,
    WeatherState,
    roll_weather,
    sample_opportunity_for_role,
)
from agora_engine.clock import SECONDS_PER_WEEK
from agora_engine.core.bus import (
    AssetTransferEffect,
    CashTransferEffect,
    Effect,
    ProduceOrConsumeEffect,
    SystemCashEffect,
)
from agora_engine.core.comms import DiplomaticCommsHub
from agora_engine.core.config import WorldConfig, build_world_from_config
from agora_engine.core.diplomacy import MultilateralDiplomacyLedger
from agora_engine.core.fiscal import collect_weekly_domestic_tax
from agora_engine.core.monetary_policy import MonetaryPolicyBoard
from agora_engine.core.metrics import compute_polis_metrics, compute_route_metrics
from agora_engine.core.pricing import (
    compute_actuarial_war_insurance_premium,
    compute_bank_deposit_rate,
    compute_cpi_index,
    compute_dynamic_depreciation_rate,
    compute_dynamic_escort_fee,
    compute_dynamic_pop_growth_rate,
    compute_dynamic_spoilage_rate,
    compute_exchange_fee_rate,
    compute_fair_war_bond_coupon,
    compute_land_restoration_price,
    compute_sovereign_credit_rating,
    compute_transit_insurance_premium,
)
from agora_engine.core.schema import AssetId, PolisId, SimTime, SovereigntyStatus, to_gold
from agora_engine.core.telemetry import compute_macro_leverage_report, compute_world_telemetry
from agora_engine.core.world_map import InTransitMovement, RouteEdge
from agora_engine.domains.agriculture import (
    run_weekly_agriculture_cycle,
    verify_talent_exclusivity,
)
from agora_engine.domains.cds_and_forwards import (
    EuropeanOptionDesk,
    LongTermForwardBook,
    SovereignCDSDesk,
)
from agora_engine.domains.commodities import (
    BULLION_COLLATERAL_VALUE_PER_UNIT,
    DEFAULT_REFERENCE_PRICES,
    EXCHANGE_TRADED_ASSETS,
    HappinessSnapshot,
    default_border_veins,
    pledge_bullion_to_bank,
    run_weekly_commodities_and_mining,
)
from agora_engine.domains.derivatives import (
    FuturesClearingHouse,
    FuturesOrder,
    TriPartyFactoringService,
    generate_market_maker_futures_orders,
    issue_warehouse_receipt_pledge,
)
from agora_engine.domains.institutions import (
    OfftakeContractBook,
    ReparationInstallmentBook,
    TalentLeaseOffice,
    run_cross_hub_arbitrage,
)
from agora_engine.domains.v14_tools import (
    BilateralWarHedgeDesk,
    ExileRestorationOffice,
    ReconstructionTechDesk,
)
from agora_engine.domains.finance import (
    FinanceDomain,
    UnderSubscriptionRule,
    UnderwritingMode,
)
from agora_engine.domains.military import MilitaryContractKind, MilitaryService, WarOutcome
from agora_engine.domains.tech import TechEngine
from agora_engine.domains.trade import ExchangeService
from agora_engine.models.war_insurance import BondCreditPolicy, PropertyWarPolicy
from run_realistic_12polis import (
    EAST_REGION,
    UnifiedMasterLedgerBus,
    WEST_REGION,
    _adjust_trust,
    _weekly_grain_need,
)

PRESET_PATH = Path("presets/world_12_balanced_v2.json")


def _region_and_hub(pid: str) -> tuple[str, str]:
    if pid in EAST_REGION:
        return "east", "trade_east"
    if pid in WEST_REGION:
        return "west", "trade_west"
    return "central", "trade_east"


def build_asymmetric_map_dynamic(ws, cfg: WorldConfig | None = None) -> None:
    """根据当前城邦列表构建不对称东/西/中三区地理拓扑（按 config.trade_and_war.default_freight_per_unit 等比缩放运费）。"""
    pids = sorted(str(p) for p in ws.profiles.keys())
    east = [p for p in pids if p in EAST_REGION]
    west = [p for p in pids if p in WEST_REGION]
    central = [p for p in pids if p not in EAST_REGION and p not in WEST_REGION]
    base_f = float(getattr(getattr(cfg, "trade_and_war", None), "default_freight_per_unit", 2.0))
    freight_scale = max(0.1, base_f / 2.0)

    def _link(a: str, b: str, dist_w: float, freight: float, raid: float) -> None:
        ws.world_map.add_route(
            origin=PolisId(a),
            destination=PolisId(b),
            distance_seconds=dist_w * SECONDS_PER_WEEK,
            capacity_per_week=500.0,
            base_freight_per_unit=round(freight * freight_scale, 4),
            base_raid_risk=raid,
            bidirectional=True,
        )

    for i, a in enumerate(pids):
        for b in pids[i + 1 :]:
            ra, _ = _region_and_hub(a)
            rb, _ = _region_and_hub(b)
            if ra == rb:
                _link(a, b, dist_w=0.5, freight=1.1, raid=0.015)
            elif "central" in (ra, rb):
                _link(a, b, dist_w=1.0, freight=1.9, raid=0.045)
            elif {a, b} == {"trade_east", "trade_west"}:
                _link(a, b, dist_w=1.5, freight=2.4, raid=0.06)
            else:
                _link(a, b, dist_w=2.0, freight=3.5, raid=0.11)


async def run_llm_simulation(
    weeks: int = 78,
    mock: bool = False,
    output_dir: Path | None = None,
    preset_path: Path | None = None,
    seed: int = 2026,
    enable_test_disputes: bool = False,  # [AI_TEST_ONLY] 仅用于测试缓解 LLM 和平主义倾向，真人局默认关闭
    feature_tier: str = "dlc",           # core | advanced | dlc | custom
    enable_features: list[str] | None = None,
    fx_regime: str = "mixed",            # mixed | macro_float | pegged | amm_pool
    legacy_ambition: bool = False,       # 开启“青史留名”执政志向指令（不提小说二字，激发战略创造力）
    export_novel: bool = False,          # 跑完后自动调用 V2 Novel Studio 导出史实档案
    resume_from: Path | None = None,     # 从已有模拟目录的 checkpoint.pkl 无缝续跑
    extra_weeks: int = 52,               # 续跑模式下追加的周数（默认追加 52 周 = 1 游戏年）
) -> dict[str, Any]:
    t0_wall = time.perf_counter()
    rng = random.Random(seed)
    tier_l = feature_tier.lower()
    if tier_l == "core":
        features = FeatureFlags.core_only()
    elif tier_l == "advanced":
        features = FeatureFlags.advanced()
    elif tier_l == "custom":
        features = FeatureFlags.custom(enable_features or [])
    else:
        features = FeatureFlags.full_dlc()
    active_preset = preset_path or PRESET_PATH
    out_dir = output_dir or Path("sim_outputs/llm_12polis_mock" if mock else "sim_outputs/llm_12polis_live")
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(active_preset, out_dir / "preset_snapshot.json")

    cfg = WorldConfig.load_json(active_preset)
    ws = build_world_from_config(cfg, speed=1.0)
    bus = UnifiedMasterLedgerBus(ws)

    finance_dom = FinanceDomain(ws, bus, config=cfg)
    tech_eng = TechEngine(ws, bus, diffusion_decay_rate=0.38, next_gen_decay_factor=0.40)
    exchange_svc = ExchangeService(ws, bus)
    military_svc = MilitaryService(ws, bus, world_config=cfg)
    build_asymmetric_map_dynamic(ws, cfg=cfg)

    polis_ids = sorted(str(p) for p in ws.profiles.keys())
    trade_ids = [p for p in polis_ids if p.startswith("trade_")]
    fin_ids = [p for p in polis_ids if p.startswith("fin_")]
    mil_ids = [p for p in polis_ids if p.startswith("mil_")]

    for tid in trade_ids:
        for asset_code in EXCHANGE_TRADED_ASSETS:
            exchange_svc.open_exchange(tid, asset_code)

    border_veins = default_border_veins(polis_ids)
    bullion_pledged: dict[tuple[str, str], int] = {}
    receipt_collateral: dict[tuple[str, str], float] = {}
    futures_house = FuturesClearingHouse(ws, bus)
    factoring_svc = TriPartyFactoringService(ws, bus)
    talent_office = TalentLeaseOffice(ws, bus)
    offtake_book = OfftakeContractBook(ws, bus)
    reparation_book = ReparationInstallmentBook(ws, bus)
    diplomacy_ledger = MultilateralDiplomacyLedger(polis_ids)
    comms_hub = DiplomaticCommsHub(polis_ids)
    policy_board = MonetaryPolicyBoard(polis_ids)
    hedge_desk = BilateralWarHedgeDesk(ws, bus, diplomacy=diplomacy_ledger)
    recon_desk = ReconstructionTechDesk(ws, bus, diplomacy=diplomacy_ledger)
    restoration_office = ExileRestorationOffice(ws, bus, diplomacy=diplomacy_ledger)
    long_fwd_book = LongTermForwardBook(ws, bus, diplomacy=diplomacy_ledger)
    cds_desk = SovereignCDSDesk(ws, bus, diplomacy=diplomacy_ledger)
    option_desk = EuropeanOptionDesk(ws, bus)
    long_fwds_signed_cnt = 0
    long_fwds_settled_cnt = 0
    cds_opened_cnt = 0
    cds_transferred_cnt = 0
    sovereign_defaults_cnt = 0
    options_opened_cnt = 0
    options_exercised_cnt = 0
    bilateral_hedges_cnt = 0
    bond_credit_ins_cnt = 0
    hedge_claims_paid = 0
    recon_swaps_cnt = 0
    sublicenses_sold_cnt = 0
    exile_restorations_cnt = 0
    fx_trades_cnt = 0
    fx_desk: MultiCurrencyFXDesk | None = None
    fx_init_rates: dict[str, float] = {}
    if features.is_enabled("multi_currency_fx_engine"):
        fx_path = Path("presets/currencies_v2_default.json")
        if fx_path.is_file():
            fx_desk = MultiCurrencyFXDesk.load_file(fx_path)
            if fx_regime.lower() in ("macro_float", "pegged", "amm_pool"):
                fx_desk.set_global_regime(ExchangeRegime(fx_regime.lower()))
            for ccy in fx_desk.currencies:
                fx_desk.seed_balance(fx_desk.dealer_id, ccy, 15000.0)
            role_ccy = {
                "agriculture": "GRN",
                "tech": "ARC",
                "military": "IRN",
                "trade": "MRC",
                "finance": "CRN",
            }
            for p_id in polis_ids:
                p_role = ws.profiles[PolisId(p_id)].role
                home_c = "MRC" if p_id == "fin_mercantile" else role_ccy.get(p_role, "GLD")
                fx_desk.seed_balance(p_id, home_c, 1500.0)
                fx_desk.seed_balance(p_id, "GLD", 500.0)
            fx_init_rates = {c: s.rate_to_base for c, s in fx_desk.currencies.items()}
    futures_opened_cnt = 0
    receipts_issued_cnt = 0
    factoring_deals_cnt = 0
    war_bonds_issued_cnt = 0
    talent_leases_cnt = 0
    offtakes_signed_cnt = 0
    offtake_deliveries_cnt = 0
    arbitrage_deals_cnt = 0
    reparation_installments_paid = 0
    standing_war_ins: dict[str, tuple[str, int]] = {}      # policyholder -> (insurer_id, expires_week)
    standing_transit_ins: dict[str, tuple[str, int]] = {}  # policyholder -> (insurer_id, expires_week)
    insurance_policies_cnt = 0
    insurance_claims_paid = 0
    hub_recent_vol: dict[str, float] = {"trade_east": 500.0, "trade_west": 500.0}
    init_world_cash_ref = sum(int(ws.cash_of(p)) for p in polis_ids)
    sovereign_ratings_map: dict[str, str] = {p: "AA" for p in polis_ids}
    happiness_map: dict[str, HappinessSnapshot] = {
        p: HappinessSnapshot(happiness=0.72, productivity_mult=1.05, culture_consumed=0, fine_grain_consumed=0)
        for p in polis_ids
    }
    exchange_prices: dict[str, dict[str, float]] = {
        "trade_east": dict(DEFAULT_REFERENCE_PRICES),
        "trade_west": dict(DEFAULT_REFERENCE_PRICES),
    }
    base_cpi_prices: dict[str, float] = dict(DEFAULT_REFERENCE_PRICES)
    current_cpi_index: float = 100.0
    current_cpi_infl_rate: float = 0.0

    def _avg_world_prices() -> dict[str, float]:
        out: dict[str, float] = {}
        for a in DEFAULT_REFERENCE_PRICES:
            vals = [float(exchange_prices[h].get(a, DEFAULT_REFERENCE_PRICES[a])) for h in exchange_prices]
            out[a] = sum(vals) / max(1, len(vals))
        return out

    # 开局不预设任何阵营：12 个城邦完全自由组建/加入/退出阵营
    factions_state: dict[str, list[str]] = {}
    exiled_log: list[dict[str, Any]] = []

    def faction_of(pid: str) -> str | None:
        for fn, members in factions_state.items():
            if pid in members:
                return fn
        return None

    def same_faction(a: str, b: str) -> bool:
        fa = faction_of(a)
        return fa is not None and fa == faction_of(b)

    active_sys_prompt = CORE_SYSTEM_PROMPT if tier_l == "core" else SYSTEM_PROMPT
    if legacy_ambition:
        active_sys_prompt = active_sys_prompt + LEGACY_AMBITION_DIRECTIVE
    client = MockPolisClient() if mock else PolisDecisionClient(
        LLMConfig.from_env(),
        system_prompt=active_sys_prompt,
    )

    all_polis_directory = [
        {
            "id": p,
            "name": ws.profiles[PolisId(p)].display_name,
            "role": ws.profiles[PolisId(p)].role,
            "region": _region_and_hub(p)[0],
        }
        for p in polis_ids
    ]

    last_region_price = {"trade_east": 14.5, "trade_west": 14.5}
    bank_deposits: dict[tuple[str, str], int] = {}
    current_weather: WeatherState = roll_weather(rng)
    weather_log: list[dict[str, Any]] = []
    pending_opps: dict[str, OpportunitySpec | None] = {p: None for p in polis_ids}
    opp_accepted_count = 0
    in_transit_by_dest: dict[str, float] = {p: 0.0 for p in polis_ids}
    active_escorts: dict[str, float] = {}
    diplomacy_inbox: dict[str, list[dict[str, Any]]] = {p: [] for p in polis_ids}
    diplomacy_log: list[dict[str, Any]] = []
    actions_log: list[dict[str, Any]] = []
    weekly_rows: list[dict[str, Any]] = []
    war_log: list[dict[str, Any]] = []
    decisions_jsonl_path = out_dir / "llm_decisions.jsonl"
    decisions_jsonl_path.write_text("", encoding="utf-8")

    tx_seq = 0
    mov_seq = 0
    war_seq = 0
    last_war_week: dict[str, int] = {p: -10 for p in polis_ids}
    stopped_reason = f"completed_{weeks}_weeks"
    completed_weeks = 0
    start_week = 1
    end_week = weeks
    pending_shipments_meta: list[dict[str, Any]] = []

    if resume_from is not None:
        ckpt_path = Path(resume_from) / "checkpoint.pkl"
        if not ckpt_path.is_file():
            raise FileNotFoundError(f"未找到可续跑存档文件: {ckpt_path}（请先运行一次新局生成 checkpoint.pkl）")
        with ckpt_path.open("rb") as f_ck:
            st = pickle.load(f_ck)
        ws = st["ws"]
        bus = st["bus"]
        finance_dom = st["finance_dom"]
        tech_eng = st["tech_eng"]
        exchange_svc = st["exchange_svc"]
        military_svc = st["military_svc"]
        border_veins = st["border_veins"]
        bullion_pledged = st["bullion_pledged"]
        receipt_collateral = st["receipt_collateral"]
        futures_house = st["futures_house"]
        factoring_svc = st["factoring_svc"]
        talent_office = st["talent_office"]
        offtake_book = st["offtake_book"]
        reparation_book = st["reparation_book"]
        diplomacy_ledger = st["diplomacy_ledger"]
        comms_hub = st["comms_hub"]
        policy_board = st.get("policy_board") or MonetaryPolicyBoard(polis_ids)
        hedge_desk = st["hedge_desk"]
        recon_desk = st["recon_desk"]
        restoration_office = st["restoration_office"]
        long_fwd_book = st["long_fwd_book"]
        cds_desk = st["cds_desk"]
        option_desk = st["option_desk"]
        fx_desk = st["fx_desk"]
        fx_init_rates = st["fx_init_rates"]
        bank_deposits = st["bank_deposits"]
        factions_state = st["factions_state"]
        exiled_log = st["exiled_log"]
        last_region_price = st["last_region_price"]
        exchange_prices = st["exchange_prices"]
        base_cpi_prices = st["base_cpi_prices"]
        current_weather = st["current_weather"]
        weather_log = st["weather_log"]
        pending_opps = st["pending_opps"]
        opp_accepted_count = st["opp_accepted_count"]
        in_transit_by_dest = st["in_transit_by_dest"]
        active_escorts = st["active_escorts"]
        diplomacy_inbox = st["diplomacy_inbox"]
        diplomacy_log = st["diplomacy_log"]
        actions_log = st["actions_log"]
        weekly_rows = st["weekly_rows"]
        war_log = st["war_log"]
        standing_war_ins = st["standing_war_ins"]
        standing_transit_ins = st["standing_transit_ins"]
        hub_recent_vol = st["hub_recent_vol"]
        sovereign_ratings_map = st["sovereign_ratings_map"]
        happiness_map = st["happiness_map"]
        last_war_week = st["last_war_week"]
        tx_seq = st["tx_seq"]
        mov_seq = st["mov_seq"]
        war_seq = st["war_seq"]
        futures_opened_cnt = st["futures_opened_cnt"]
        receipts_issued_cnt = st["receipts_issued_cnt"]
        factoring_deals_cnt = st["factoring_deals_cnt"]
        war_bonds_issued_cnt = st["war_bonds_issued_cnt"]
        talent_leases_cnt = st["talent_leases_cnt"]
        offtakes_signed_cnt = st["offtakes_signed_cnt"]
        offtake_deliveries_cnt = st["offtake_deliveries_cnt"]
        arbitrage_deals_cnt = st["arbitrage_deals_cnt"]
        reparation_installments_paid = st["reparation_installments_paid"]
        insurance_policies_cnt = st["insurance_policies_cnt"]
        insurance_claims_paid = st["insurance_claims_paid"]
        bilateral_hedges_cnt = st["bilateral_hedges_cnt"]
        bond_credit_ins_cnt = st["bond_credit_ins_cnt"]
        hedge_claims_paid = st["hedge_claims_paid"]
        recon_swaps_cnt = st["recon_swaps_cnt"]
        sublicenses_sold_cnt = st["sublicenses_sold_cnt"]
        exile_restorations_cnt = st["exile_restorations_cnt"]
        fx_trades_cnt = st["fx_trades_cnt"]
        long_fwds_signed_cnt = st["long_fwds_signed_cnt"]
        long_fwds_settled_cnt = st["long_fwds_settled_cnt"]
        cds_opened_cnt = st["cds_opened_cnt"]
        cds_transferred_cnt = st["cds_transferred_cnt"]
        sovereign_defaults_cnt = st["sovereign_defaults_cnt"]
        options_opened_cnt = st["options_opened_cnt"]
        options_exercised_cnt = st["options_exercised_cnt"]
        pending_shipments_meta = st["pending_shipments_meta"]
        rng.setstate(st["rng_state"])
        completed_weeks = int(st["completed_weeks"])
        start_week = completed_weeks + 1
        end_week = completed_weeks + max(1, int(extra_weeks))
        stopped_reason = f"completed_{end_week}_weeks"
        old_dec = Path(resume_from) / "llm_decisions.jsonl"
        if old_dec.is_file() and old_dec.resolve() != decisions_jsonl_path.resolve():
            shutil.copy2(old_dec, decisions_jsonl_path)

    def next_tx(tag: str) -> str:
        nonlocal tx_seq
        tx_seq += 1
        return f"llm:{tag}:{tx_seq}"

    def active_debt_of(pid: str) -> tuple[int, int]:
        tot, df = 0, 0
        for ln in finance_dom.loans.values():
            if str(ln.borrower_id) == pid:
                rem = int(ln.outstanding_principal) + int(ln.outstanding_interest)
                if ln.status in ("active", "defaulted"):
                    tot += rem
                if ln.status == "defaulted":
                    df += rem
        return tot, df

    def snapshot(week: int) -> list[dict[str, Any]]:
        rows = []
        for pid in polis_ids:
            prof = ws.profiles[PolisId(pid)]
            m = compute_polis_metrics(ws, pid, config=cfg)
            dt, dd = active_debt_of(pid)
            rows.append(
                {
                    "week": week,
                    "sim_seconds": int(round(ws.clock.now)),
                    "weather": current_weather.code,
                    "polis": pid,
                    "role": prof.role,
                    "faction": faction_of(pid) or "",
                    "sovereignty": prof.sovereignty.value,
                    "east_price": last_region_price["trade_east"],
                    "west_price": last_region_price["trade_west"],
                    "cpi_index": current_cpi_index,
                    "cpi_inflation_pct": round(current_cpi_infl_rate * 100.0, 2),
                    "total_cash": int(ws.cash_of(pid)),
                    "deposit_asset": sum(amt for (dp, _), amt in bank_deposits.items() if dp == pid and amt > 0),
                    "deposit_liability": sum(amt for (_, bk), amt in bank_deposits.items() if bk == pid and amt > 0),
                    "net_cash_equity": int(ws.cash_of(pid))
                    + sum(amt for (dp, _), amt in bank_deposits.items() if dp == pid and amt > 0)
                    - sum(amt for (_, bk), amt in bank_deposits.items() if bk == pid and amt > 0),
                    "sovereign_rating": sovereign_ratings_map.get(pid, "AA"),
                    "grain": int(round(ws.asset_of(pid, "grain"))),
                    "grain_t4": int(round(ws.asset_of(pid, "grain_t4"))),
                    "infra_t4": int(round(ws.asset_of(pid, "infra_t4"))),
                    "arms_t4": int(round(ws.asset_of(pid, "arms_t4"))),
                    "culture_t4": int(round(ws.asset_of(pid, "culture_t4"))),
                    "bullion": int(round(ws.asset_of(pid, "bullion"))),
                    "fuel": int(round(ws.asset_of(pid, "fuel"))),
                    "in_transit_in": round(in_transit_by_dest[pid], 1),
                    "farmland": round(prof.land.farmland, 1),
                    "population": prof.population.population,
                    "troops": prof.params.troops,
                    "integrity": round(prof.params.facility_integrity, 3),
                    "debt_outstanding": dt,
                    "debt_defaulted": dd,
                    "owned_techs": ";".join(sorted(prof.params.owned_techs)),
                    "stability": m.stability,
                    "happiness": happiness_map[pid].happiness,
                    "war_exhaustion": m.war_exhaustion,
                }
            )
        return rows

    def dispatch_commodity_shipment(sender: str, receiver: str, asset_id: str, qty: int) -> None:
        nonlocal mov_seq
        if qty <= 0:
            return
        escorted = active_escorts.get(sender, -1.0) >= ws.clock.now or active_escorts.get(receiver, -1.0) >= ws.clock.now
        rm = compute_route_metrics(ws, sender, receiver, escorted=escorted, config=cfg)
        edge = ws.world_map.get_route(sender, receiver)
        bloc_freight_disc = 0.75 if same_faction(sender, receiver) else 1.0
        freight = int(to_gold(qty * edge.base_freight_per_unit * current_weather.freight_mult * bloc_freight_disc))
        pay_freight = min(freight, int(ws.available_cash_of(receiver)))

        effects: list[Effect] = [
            ProduceOrConsumeEffect(
                tx_id=next_tx(f"sout_{asset_id}_{sender}_{receiver}"),
                polis_id=PolisId(sender),
                asset_id=AssetId(asset_id),
                delta=-float(qty),
                reason=f"发运在途{asset_id}至 {receiver}",
            )
        ]
        if pay_freight > 0:
            effects.append(
                SystemCashEffect(
                    tx_id=next_tx(f"frt_{receiver}"),
                    polis_id=PolisId(receiver),
                    delta=-pay_freight,
                    reason=f"运费 {sender}->{receiver} ({asset_id})",
                )
            )
        bus.apply_effects(effects)

        # 黄金运输无护航时劫掠风险翻倍，劫道收益极高
        risk_mult = 2.0 if (asset_id == "bullion" and not escorted) else 1.0
        eff_risk = float(rm["effective_raid_risk"]) * current_weather.raid_mult * risk_mult
        raided = int(round(qty * eff_risk)) if (not escorted and eff_risk >= 0.08) else (1 if (not escorted and eff_risk >= 0.04 and qty >= 15) else 0)
        raided = min(qty - 1, max(0, raided)) if qty > 1 else 0
        delivered = qty - raided
        if raided > 0 and asset_id == "bullion":
            wk_now = int(ws.clock.now // SECONDS_PER_WEEK) + 1
            loss_val = int(round(raided * exchange_prices.get(_region_and_hub(receiver)[1], {}).get("bullion", 85.0)))
            actions_log.append({"week": wk_now, "actor": "raiders", "target": receiver, "domain": "raid", "outcome": "executed", "amount": loss_val, "note": f"无护航黄金商队遭劫 {raided} 盎司 ({sender}->{receiver})"})
            # 若收货方投保了常设运输险，承保金融邦自动理赔 80% 劫损
            t_ins = standing_transit_ins.get(receiver)
            if t_ins and t_ins[1] >= wk_now:
                ins_bank = t_ins[0]
                payout = min(int(round(loss_val * 0.80)), int(ws.available_cash_of(ins_bank)))
                if payout > 0:
                    nonlocal insurance_claims_paid
                    bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"tclaim_{ins_bank}_{receiver}"), payer_id=PolisId(ins_bank), payee_id=PolisId(receiver), amount=to_gold(payout), reason=f"运输险自动理赔 {ins_bank}->{receiver}")])
                    insurance_claims_paid += payout
                    actions_log.append({"week": wk_now, "actor": ins_bank, "target": receiver, "domain": "insurance", "outcome": "executed", "amount": payout, "note": "黄金劫道运输险自动理赔"})

        mov_seq += 1
        arrival = ws.clock.now + edge.distance_seconds
        mov = InTransitMovement(
            movement_id=f"LMOV-{mov_seq:04d}",
            kind="cargo",
            owner_id=PolisId(receiver),
            origin=PolisId(sender),
            destination=PolisId(receiver),
            depart_time=SimTime(ws.clock.now),
            arrival_time=SimTime(arrival),
            asset_id=AssetId(asset_id),
            qty=float(delivered),
            escorted=escorted,
        )
        ws.world_map.movements.append(mov)
        if asset_id == "grain":
            in_transit_by_dest[receiver] += delivered

        def _on_arrive(m_obj=mov, dest=receiver, a_id=asset_id, d_qty=delivered) -> None:
            m_obj.completed = True
            if a_id == "grain":
                in_transit_by_dest[dest] = max(0.0, in_transit_by_dest[dest] - d_qty)
            if d_qty > 0:
                bus.apply_effects(
                    [
                        ProduceOrConsumeEffect(
                            tx_id=next_tx(f"sin_{m_obj.movement_id}"),
                            polis_id=PolisId(dest),
                            asset_id=AssetId(a_id),
                            delta=float(d_qty),
                            reason=f"在途{a_id}抵达 {dest}",
                        )
                    ]
                )

        pending_shipments_meta.append({"mov": mov, "dest": receiver, "asset_id": asset_id, "delivered": delivered, "arrival": arrival})
        ws.clock.schedule(arrival, f"deliver:{mov.movement_id}", _on_arrive)

    def schedule_loan_due(loan) -> None:
        def _on_due() -> None:
            res = finance_dom.settle_matured_loans_for_borrower(
                loan.borrower_id, loan_ids=[loan.loan_id], tx_prefix=next_tx(f"ldue_{loan.loan_id}")
            )
            info = res.get(str(loan.loan_id), {"paid": 0, "unpaid": 0})
            _adjust_trust(ws, str(loan.borrower_id), str(loan.lender_id), fin=(-0.10 if info["unpaid"] > 0 else +0.03))

        ws.clock.schedule(float(loan.due_at), f"loan_due:{loan.loan_id}", _on_due)

    if resume_from is not None:
        # 恢复未到期在途物流与未到期贷款回调
        for pm in list(pending_shipments_meta):
            if not pm["mov"].completed:
                def _re_arrive(m_obj=pm["mov"], dest=pm["dest"], a_id=pm["asset_id"], d_qty=pm["delivered"]) -> None:
                    m_obj.completed = True
                    if a_id == "grain":
                        in_transit_by_dest[dest] = max(0.0, in_transit_by_dest[dest] - d_qty)
                    if d_qty > 0:
                        bus.apply_effects([ProduceOrConsumeEffect(tx_id=next_tx(f"sin_{m_obj.movement_id}"), polis_id=PolisId(dest), asset_id=AssetId(a_id), delta=float(d_qty), reason=f"在途{a_id}抵达 {dest}")])
                ws.clock.schedule(float(pm["arrival"]), f"deliver:{pm['mov'].movement_id}", _re_arrive)
        for ln_obj in finance_dom.loans.values():
            if ln_obj.status == "active" and float(ln_obj.due_at) > ws.clock.now:
                schedule_loan_due(ln_obj)
    else:
        weekly_rows.extend(snapshot(0))

    with decisions_jsonl_path.open("a", encoding="utf-8") as dec_file:
        for week in range(start_week, end_week + 1):
            if client.budget_exceeded():
                stopped_reason = f"budget_cap_reached_week_{week}"
                break

            # 0) 每季度（13 周）滚动一次世界天气；每 6 周为各城邦派发一次定向机遇任务
            if week == 1 or (week - 1) % 13 == 0:
                if week > 1:
                    current_weather = roll_weather(rng)
                weather_log.append({"week": week, "code": current_weather.code, "name": current_weather.name})

            if week % 6 == 0:
                lucky_polises = set(rng.sample(polis_ids, k=min(4, len(polis_ids))))
                for pid in polis_ids:
                    pending_opps[pid] = (
                        sample_opportunity_for_role(ws.profiles[PolisId(pid)].role, rng)
                        if pid in lucky_polises
                        else None
                    )
            else:
                for pid in polis_ids:
                    pending_opps[pid] = None

            weather_view = {
                "code": current_weather.code,
                "name": current_weather.name,
                "description": current_weather.description,
                "agri_role_tfp_mult": current_weather.agri_role_tfp_mult,
                "other_role_tfp_mult": current_weather.other_role_tfp_mult,
                "freight_mult": current_weather.freight_mult,
                "military_upkeep_mult": current_weather.military_upkeep_mult,
                "tech_fin_impact_note": current_weather.tech_fin_impact_note,
            }

            # [AI_TEST_ONLY] 可选边境矿脉争端测试事件（仅在 --enable-test-disputes 开启时触发，真人局关闭）
            active_dispute: dict[str, Any] | None = None
            if enable_test_disputes and week >= 10 and week % 10 == 0:
                live_veins = [
                    v for v in border_veins
                    if v.remaining_reserves > 20
                    and ws.profiles[PolisId(v.owners[0])].sovereignty == SovereigntyStatus.INDEPENDENT
                    and ws.profiles[PolisId(v.owners[1])].sovereignty == SovereigntyStatus.INDEPENDENT
                ]
                if live_veins:
                    dv = rng.choice(live_veins)
                    active_dispute = {"vein_id": dv.vein_id, "vein_name": dv.name, "asset": dv.asset_id, "side_a": dv.owners[0], "side_b": dv.owners[1]}

            # 1) 构造 12 个严格信息隔离的城邦视角 + 实时制度化数学费率与主权信用评级
            current_cpi_index, current_cpi_infl_rate = compute_cpi_index(
                current_prices=_avg_world_prices(),
                base_prices=base_cpi_prices,
            )
            ann_cpi_infl = current_cpi_infl_rate * (52.0 / max(1, week))

            # 计算每家金融邦的实时存贷比(LDR)、流动性覆盖率(LCR)与动态存款利率（锚定真实 CPI 年化通胀率）
            bank_metrics_map = {}
            for fid in fin_ids:
                dep_liab = sum(amt for (_, bk), amt in bank_deposits.items() if bk == fid and amt > 0)
                loans_out = sum(
                    int(ln.outstanding_principal)
                    for ln in finance_dom.loans.values()
                    if str(ln.lender_id) == fid and ln.status in ("active", "defaulted")
                )
                st_f = policy_board.stance_of(fid)
                bank_metrics_map[fid] = compute_bank_deposit_rate(
                    bank_available_cash=float(ws.available_cash_of(fid)),
                    bank_deposit_liabilities=float(dep_liab),
                    bank_loans_outstanding=float(loans_out),
                    annual_inflation_rate=ann_cpi_infl,
                    policy_rate_offset=st_f.policy_rate_offset,
                    reserve_ratio=st_f.reserve_ratio,
                )
            avg_weekly_dep_rate = sum(bm.weekly_deposit_rate for bm in bank_metrics_map.values()) / max(1, len(bank_metrics_map))

            # 贸易做市商理论期货价与动态佣金率
            mm_orders_this_week, futures_fair_table = generate_market_maker_futures_orders(
                ws,
                trade_hubs=trade_ids,
                exchange_prices=exchange_prices,
                weekly_deposit_rate=avg_weekly_dep_rate,
                weather_code=current_weather.code,
            )
            hub_fee_rates = {
                h: compute_exchange_fee_rate(
                    price_volatility=0.06 if current_weather.code in ("drought", "blizzard") else 0.02,
                    recent_hub_volume=hub_recent_vol.get(h, 500.0),
                    base_fee=0.028 if h == "trade_east" else 0.030,
                )
                for h in trade_ids
            }

            # 实时评定 12 国主权信用评级 (AAA ~ D)
            sovereign_ratings_obj = {}
            for pid in polis_ids:
                dt, _ = active_debt_of(pid)
                dep_a = sum(amt for (dp, _), amt in bank_deposits.items() if dp == pid and amt > 0)
                dep_l = sum(amt for (_, bk), amt in bank_deposits.items() if bk == pid and amt > 0)
                net_eq = float(ws.cash_of(pid)) + dep_a - dep_l + float(ws.asset_of(pid, "grain")) * 16.0
                prof_r = ws.profiles[PolisId(pid)]
                m_r = compute_polis_metrics(ws, pid, config=cfg)
                prior_def = sum(
                    1
                    for ln in finance_dom.loans.values()
                    if str(ln.borrower_id) == pid and ln.status == "defaulted"
                )
                sr = compute_sovereign_credit_rating(
                    debt_outstanding=float(dt),
                    net_equity=net_eq,
                    prior_defaults=prior_def,
                    stability=m_r.stability,
                )
                sovereign_ratings_obj[pid] = sr
                sovereign_ratings_map[pid] = sr.grade

            # 实时精算保费与护航参考价
            std_war_ins_prem = compute_actuarial_war_insurance_premium(
                insured_base=700.0, coverage_ratio=0.70, cap=600.0, threat_probability=0.30 if len(war_log) > 0 else 0.18
            )
            std_transit_ins_prem = compute_transit_insurance_premium(
                cargo_value=850.0, effective_raid_risk=0.11 * current_weather.raid_mult
            )
            std_escort_fee = compute_dynamic_escort_fee(
                troops_promised=35, route_raid_risk=0.08 * current_weather.raid_mult, cargo_value=600.0
            )
            institutional_rates_view = {
                "bank_deposit_rates_annual": {fid: f"{bm.annual_deposit_rate*100:.2f}%" for fid, bm in bank_metrics_map.items()},
                "bank_lcr": {fid: bm.lcr for fid, bm in bank_metrics_map.items()},
                "exchange_fee_rates": {h: f"{r*100:.2f}%" for h, r in hub_fee_rates.items()},
                "futures_fair_prices": futures_fair_table,
                "war_insurance_8w_premium": std_war_ins_prem,
                "transit_insurance_8w_premium": std_transit_ins_prem,
                "escort_4w_fee": std_escort_fee,
                "tech_advisor_6w_fees": {t: talent_office.quote_fee(t, 6) for t in polis_ids if ws.profiles[PolisId(t)].role == "tech"},
                "fx_rates_to_gld": ({c: round(s.rate_to_base, 4) for c, s in fx_desk.currencies.items()} if fx_desk else {}),
            }

            public_bonds = [
                {"bond_id": str(b.bond_id), "issuer": str(b.issuer_id), "target": str(b.war_target_id), "amount": int(b.target_amount), "coupon": b.coupon_rate}
                for b in finance_dom.war_bonds.values()
                if b.status == "active"
            ]
            avail_licenses = [
                {"tech_id": tid, "owner": str(rec.owner_id), "price": int(to_gold(int(tech_eng.evaluate_tech_value(tid).fair_value) * 0.60))}
                for tid, rec in tech_eng.ip_records.items()
            ]
            veins_public = [v.to_public_dict() for v in border_veins]
            views: dict[str, dict[str, Any]] = {}
            for pid in polis_ids:
                reg, hub = _region_and_hub(pid)
                dt, _ = active_debt_of(pid)
                my_deps = {bid: amt for (dep_p, bid), amt in bank_deposits.items() if dep_p == pid and amt > 0}
                my_pledged = {bid: qty for (own_p, bid), qty in bullion_pledged.items() if own_p == pid and qty > 0}
                my_receipts = {bid: round(val, 1) for (own_p, bid), val in receipt_collateral.items() if own_p == pid and val > 0}
                eff_tier = tech_eng.effective_research_tier(pid)
                rd_cands = [
                    {"tech_id": s.tech_id, "tier": s.tech_tier, "cost": int(s.base_research_cost), "required_talent": s.required_talent}
                    for s in tech_eng.specs.values()
                    if s.tech_id not in tech_eng.ip_records and s.tech_tier <= eff_tier
                    and not any(p.tech_id == s.tech_id and str(p.status.value) == "active" for p in tech_eng.projects.values())
                ][:4]
                opp = pending_opps.get(pid)
                opp_view = (
                    {"opp_id": opp.opp_id, "title": opp.title, "cost_cash": opp.cost_cash, "reward_summary": opp.reward_summary}
                    if opp is not None
                    else None
                )
                my_dispute = None
                if active_dispute and pid in (active_dispute["side_a"], active_dispute["side_b"]):
                    other_p = active_dispute["side_b"] if pid == active_dispute["side_a"] else active_dispute["side_a"]
                    my_dispute = {
                        "note": "[AI_TEST_ONLY] 边境矿脉归属摩擦",
                        "vein_name": active_dispute["vein_name"],
                        "opponent": other_p,
                        "options": "dispute_response 填 'fight'（强硬出兵争夺）或 'concede'（退让赔款350金币）",
                    }
                views[pid] = build_polis_view(
                    ws,
                    pid,
                    config=cfg,
                    week=week,
                    total_weeks=weeks,
                    region_name=reg,
                    regional_hub=hub,
                    last_region_prices=dict(last_region_price),
                    in_transit_in=in_transit_by_dest[pid],
                    debt_outstanding=dt,
                    diplomacy_inbox=diplomacy_inbox[pid],
                    public_war_bonds=public_bonds,
                    recent_public_wars=war_log,
                    available_rd_techs=rd_cands,
                    available_licenses=avail_licenses,
                    all_polis_public_directory=all_polis_directory,
                    deposits_in_banks=my_deps,
                    weather=weather_view,
                    pending_opportunity=opp_view,
                    factions_state={k: list(v) for k, v in factions_state.items()},
                    exchange_prices={h: dict(pm) for h, pm in exchange_prices.items()},
                    happiness=happiness_map[pid].happiness,
                    happiness_productivity_mult=happiness_map[pid].productivity_mult,
                    bullion_pledged=my_pledged,
                    receipt_collateral=my_receipts,
                    open_futures=futures_house.open_summary(),
                    border_veins_public=veins_public,
                    pending_test_dispute=my_dispute,
                    deposit_liability=sum(amt for (_, bk), amt in bank_deposits.items() if bk == pid and amt > 0),
                    sovereign_rating=sovereign_ratings_map[pid],
                    all_sovereign_ratings=dict(sovereign_ratings_map),
                    institutional_rates=institutional_rates_view,
                    casus_belli_targets=sorted(reparation_book.casus_belli.get(pid, set())),
                    diplomacy_4d=diplomacy_ledger.view_for(pid, week=week, ws=ws),
                    active_bilateral_hedges=hedge_desk.active_summary(),
                    available_sublicenses=recon_desk.available_sublicenses(week),
                    exile_restoration_quote=(
                        {
                            "estimated_price_80_land": compute_land_restoration_price(
                                land_units=80.0,
                                avg_grain_price=(last_region_price["trade_east"] + last_region_price["trade_west"]) / 2.0,
                            ),
                            "overseas_deposits": my_deps,
                        }
                        if ws.profiles[PolisId(pid)].sovereignty == SovereigntyStatus.EXILE
                        else None
                    ),
                    comms_channels=comms_hub.view_for(pid, faction_name=faction_of(pid), limit_each=4),
                )

            # 2) 并发获取 12 个城邦代理的 JSON 决策
            decisions = await client.decide_all(views)
            dec_file.write(json.dumps({"week": week, "sim_time": ws.clock.now, "decisions": decisions}, ensure_ascii=False) + "\n")

            # 清空本周已读收件箱，收集新发出的外交电报供下周投递
            next_inbox: dict[str, list[dict[str, Any]]] = {p: [] for p in polis_ids}
            hub_orders: dict[tuple[str, str], list[Order]] = {
                (h, a): [] for h in ("trade_east", "trade_west") for a in EXCHANGE_TRADED_ASSETS
            }
            week_futures_orders: list[FuturesOrder] = []
            ord_idx = 0

            # 3) 逐城邦校验并执行合法决策（非法/荒谬决策如实记录 rejected，绝不崩溃或中途改规则）
            for pid in polis_ids:
                dec = decisions.get(pid) or {}
                if not isinstance(dec, dict):
                    continue

                # 3A) 四频道外交通信投递（世界公聊 / 阵营群 / 自由拉群 / 1v1 私聊）
                for msg in (dec.get("diplomacy") or [])[:2]:
                    if not isinstance(msg, dict):
                        continue
                    ch_kind = str(msg.get("channel") or "private").lower()
                    intent = str(msg.get("intent") or "neutral")[:16]
                    text = str(msg.get("message") or "").strip()[:120]
                    if not text:
                        continue
                    if ch_kind == "public":
                        comms_hub.post_public(week=week, sender_id=pid, content=text, intent=intent)
                    elif ch_kind == "faction":
                        fn_cur = faction_of(pid)
                        if fn_cur:
                            comms_hub.post_faction(
                                week=week,
                                sender_id=pid,
                                faction_name=fn_cur,
                                faction_members=factions_state.get(fn_cur, []),
                                content=text,
                                intent=intent,
                            )
                    elif ch_kind == "group":
                        gid_req = str(msg.get("group_id") or "").strip()
                        if not gid_req or gid_req not in comms_hub.groups:
                            raw_mems = msg.get("members") or []
                            mems_list = [str(x) for x in raw_mems if isinstance(x, str)]
                            grp = comms_hub.create_group(
                                week=week,
                                creator_id=pid,
                                name=str(msg.get("group_name") or "多边密室"),
                                members=mems_list,
                            )
                            if grp:
                                gid_req = grp.group_id
                        if gid_req:
                            comms_hub.post_group(week=week, sender_id=pid, group_id=gid_req, content=text, intent=intent)
                    else:
                        to_pid = str(msg.get("to") or "")
                        if to_pid in next_inbox and to_pid != pid:
                            comms_hub.post_private(week=week, sender_id=pid, to_id=to_pid, content=text, intent=intent)
                            entry = {"week": week, "from": pid, "to": to_pid, "intent": intent, "message": text}
                            next_inbox[to_pid].append(entry)
                            if intent == "ally":
                                _adjust_trust(ws, pid, to_pid, mil=+0.02, trade=+0.02)
                            elif intent == "warn":
                                _adjust_trust(ws, pid, to_pid, mil=-0.05)

                # 3A-2) 自由组建/加入/退出阵营（每个阵营严格上限 4 个城邦，防止单极抱团）
                MAX_FACTION_MEMBERS = 4
                fa = dec.get("faction_action") or {}
                if isinstance(fa, dict):
                    act = str(fa.get("action") or "none").lower()
                    fname = str(fa.get("faction_name") or "").strip()[:24]
                    if act in ("create", "join") and fname:
                        old_f = faction_of(pid)
                        if old_f != fname:
                            cur_members = factions_state.get(fname, [])
                            if len(cur_members) >= MAX_FACTION_MEMBERS and pid not in cur_members:
                                actions_log.append({"week": week, "actor": pid, "target": fname, "domain": "faction", "outcome": "rejected", "amount": 0, "note": f"加入阵营失败:{fname}已满员(上限{MAX_FACTION_MEMBERS}国)"})
                            else:
                                if old_f and pid in factions_state.get(old_f, []):
                                    factions_state[old_f].remove(pid)
                                    if not factions_state[old_f]:
                                        del factions_state[old_f]
                                factions_state.setdefault(fname, [])
                                if pid not in factions_state[fname]:
                                    for member in factions_state[fname]:
                                        _adjust_trust(ws, pid, member, mil=+0.10, trade=+0.08, fin=+0.08)
                                    factions_state[fname].append(pid)
                                actions_log.append({"week": week, "actor": pid, "target": fname, "domain": "faction", "outcome": "executed", "amount": 0, "note": f"{act}阵营:{fname}"})
                    elif act == "leave":
                        old_f = faction_of(pid)
                        if old_f and pid in factions_state.get(old_f, []):
                            factions_state[old_f].remove(pid)
                            if not factions_state[old_f]:
                                del factions_state[old_f]
                            actions_log.append({"week": week, "actor": pid, "target": old_f, "domain": "faction", "outcome": "executed", "amount": 0, "note": f"退出阵营:{old_f}"})

                # 3B) 融资申请
                br = dec.get("borrow_request") or {}
                if isinstance(br, dict):
                    try:
                        req_amt = int(br.get("amount") or 0)
                    except (TypeError, ValueError):
                        req_amt = 0
                    if req_amt > 0 and pid not in fin_ids:
                        is_war_p = str(br.get("purpose", "")) == "war"
                        m = compute_polis_metrics(ws, pid, config=cfg)
                        net_cf = m.macro.tax_revenue_t * cfg.rates.domestic_tax_cash_scale * 0.5 - m.estimated_weekly_army_upkeep
                        best = None
                        for fid in fin_ids:
                            coll_val = bullion_pledged.get((pid, fid), 0) * BULLION_COLLATERAL_VALUE_PER_UNIT + receipt_collateral.get((pid, fid), 0.0)
                            q = finance_dom.quote_loan(fid, pid, requested_principal=req_amt, is_war_purpose=is_war_p, collateral_value=coll_val, borrower_net_weekly_cashflow=net_cf)
                            if q.can_lend and q.max_principal >= req_amt:
                                bloc_disc = 0.01 if same_faction(fid, pid) else 0.0
                                ftp_add = bank_metrics_map[fid].annual_deposit_rate * 0.25
                                rating_add = sovereign_ratings_obj[pid].spread_add
                                r = max(0.01, round((q.min_rate + q.max_rate) / 2.0 + ftp_add + rating_add - bloc_disc, 4))
                                if best is None or r < best[0]:
                                    best = (r, fid, coll_val)
                        if best:
                            rate, fid, coll_val = best
                            ln = finance_dom.issue_term_loan(fid, pid, principal=req_amt, interest_rate=rate, term_weeks=4.0, is_war_purpose=is_war_p, collateral_value=coll_val, tx_id=next_tx(f"ln_{fid}_{pid}"))
                            schedule_loan_due(ln)
                            actions_log.append({"week": week, "actor": pid, "target": fid, "domain": "finance", "outcome": "executed", "amount": req_amt, "note": f"利率 {rate*100:.2f}%"})
                        else:
                            actions_log.append({"week": week, "actor": pid, "target": "fin_*", "domain": "finance", "outcome": "rejected", "amount": req_amt, "note": "两家金融邦拒贷或额度不足"})

                # 3B-2) 跨邦存款（顺差城邦把闲钱存入金融邦生息，激活金融中介）
                da = dec.get("deposit_action") or {}
                if isinstance(da, dict) and pid not in fin_ids:
                    bank_id = da.get("bank_id")
                    try:
                        dep_amt = int(da.get("amount") or 0)
                    except (TypeError, ValueError):
                        dep_amt = 0
                    if isinstance(bank_id, str) and bank_id in fin_ids and dep_amt >= 100:
                        actual_dep = min(dep_amt, max(0, int(ws.available_cash_of(pid)) - 500))
                        if actual_dep >= 100:
                            bus.apply_effects(
                                [
                                    CashTransferEffect(
                                        tx_id=next_tx(f"dep_{pid}_{bank_id}_w{week}"),
                                        payer_id=PolisId(pid),
                                        payee_id=PolisId(bank_id),
                                        amount=to_gold(actual_dep),
                                        reason=f"跨邦存款生息 {pid}->{bank_id}",
                                    )
                                ]
                            )
                            bank_deposits[(pid, bank_id)] = bank_deposits.get((pid, bank_id), 0) + actual_dep
                            _adjust_trust(ws, pid, bank_id, fin=+0.02)
                            actions_log.append({"week": week, "actor": pid, "target": bank_id, "domain": "finance", "outcome": "executed", "amount": actual_dep, "note": "跨邦存款生息"})

                # 3B-2.5) 黄金质押入金融邦（Layer 2 进阶功能）
                pb = dec.get("pledge_bullion") or {}
                if features.is_action_allowed("pledge_bullion") and isinstance(pb, dict) and pid not in fin_ids:
                    p_bank = pb.get("bank_id")
                    try:
                        p_qty = int(pb.get("qty") or 0)
                    except (TypeError, ValueError):
                        p_qty = 0
                    if isinstance(p_bank, str) and p_bank in fin_ids and p_qty > 0:
                        pledged = pledge_bullion_to_bank(ws, bus, pid, p_bank, p_qty, bullion_pledged, tx_id=next_tx(f"plg_{pid}_{p_bank}_w{week}"))
                        if pledged > 0:
                            _adjust_trust(ws, pid, p_bank, fin=+0.03)
                            actions_log.append({"week": week, "actor": pid, "target": p_bank, "domain": "finance", "outcome": "executed", "amount": int(pledged * BULLION_COLLATERAL_VALUE_PER_UNIT), "note": f"质押黄金 {pledged} 盎司"})

                # 3B-2.8) 金融与机构工具箱（常设保险属 Layer 1 常开；其余按 FeatureFlags 精准门控）
                adv = dec.get("advanced_finance") or {}
                if isinstance(adv, dict):
                    fo = adv.get("futures_order")
                    if features.is_action_allowed("futures_order") and isinstance(fo, dict) and fo.get("side") in ("long", "short"):
                        f_hub = str(fo.get("hub") or _region_and_hub(pid)[1])
                        if f_hub not in ("trade_east", "trade_west"):
                            f_hub = _region_and_hub(pid)[1]
                        f_asset = str(fo.get("asset") or "")
                        try:
                            f_price = float(fo.get("price") or 0.0)
                            f_qty = int(fo.get("qty") or 0)
                        except (TypeError, ValueError):
                            f_price, f_qty = 0.0, 0
                        if f_asset and f_qty > 0 and 1.0 <= f_price <= 500.0:
                            week_futures_orders.append(FuturesOrder(pid, f_hub, f_asset, str(fo["side"]), f_price, f_qty))

                    wrp = adv.get("warehouse_receipt_pledge")
                    if features.is_action_allowed("warehouse_receipt_pledge") and isinstance(wrp, dict):
                        w_hub = str(wrp.get("hub") or _region_and_hub(pid)[1])
                        w_bank = str(wrp.get("bank_id") or "")
                        w_asset = str(wrp.get("asset") or "")
                        try:
                            w_qty = int(wrp.get("qty") or 0)
                        except (TypeError, ValueError):
                            w_qty = 0
                        if w_hub in trade_ids and w_bank in fin_ids and w_qty > 0:
                            rec_res = issue_warehouse_receipt_pledge(
                                ws, bus, owner_id=pid, hub_id=w_hub, bank_id=w_bank, asset_id=w_asset, qty=w_qty,
                                receipt_collateral_book=receipt_collateral, exchange_prices=exchange_prices,
                                tx_id_prefix=next_tx(f"wrp_{pid}_{w_hub}_{w_bank}_w{week}"),
                            )
                            if rec_res:
                                receipts_issued_cnt += 1
                                _adjust_trust(ws, pid, w_hub, trade=+0.02)
                                _adjust_trust(ws, pid, w_bank, fin=+0.03)
                                actions_log.append({"week": week, "actor": pid, "target": f"{w_hub}+{w_bank}", "domain": "triparty", "outcome": "executed", "amount": int(rec_res["collateral_added"]), "note": f"三方仓单质押 {w_asset}x{rec_res['qty']}"})

                    tpf = adv.get("triparty_factoring")
                    if features.is_action_allowed("triparty_factoring") and isinstance(tpf, dict):
                        t_tr = str(tpf.get("trader_id") or _region_and_hub(pid)[1])
                        t_bk = str(tpf.get("bank_id") or "")
                        t_as = str(tpf.get("asset") or "")
                        try:
                            t_qty = int(tpf.get("qty") or 0)
                        except (TypeError, ValueError):
                            t_qty = 0
                        if t_tr in trade_ids and t_bk in fin_ids and t_qty > 0:
                            deal = factoring_svc.create_deal(
                                seller_id=pid, trader_id=t_tr, bank_id=t_bk, asset_id=t_as, qty=t_qty,
                                week=week, exchange_prices=exchange_prices, tx_prefix=next_tx(f"tpf_{pid}_w{week}"),
                            )
                            if deal:
                                factoring_deals_cnt += 1
                                _adjust_trust(ws, pid, t_tr, trade=+0.02)
                                _adjust_trust(ws, pid, t_bk, fin=+0.02)
                                actions_log.append({"week": week, "actor": pid, "target": f"{t_tr}+{t_bk}", "domain": "triparty", "outcome": "executed", "amount": deal.advance_paid, "note": f"三方保理分销 {t_as}x{deal.qty} 垫资{deal.advance_paid}"})

                    wb = adv.get("war_bond")
                    if features.is_action_allowed("war_bond") and isinstance(wb, dict):
                        wb_act = str(wb.get("action") or "none").lower()
                        try:
                            wb_amt = int(wb.get("amount") or 0)
                        except (TypeError, ValueError):
                            wb_amt = 0
                        if wb_act == "issue" and wb_amt >= 300:
                            wb_tgt = str(wb.get("target") or "")
                            if wb_tgt in ws.profiles and wb_tgt != pid:
                                uw = max(fin_ids, key=lambda f: int(ws.available_cash_of(f)))
                                p_atk = ws.profiles[PolisId(pid)].params.troops * ws.profiles[PolisId(pid)].params.combat_power_per_troop
                                p_def = ws.profiles[PolisId(wb_tgt)].params.troops * ws.profiles[PolisId(wb_tgt)].params.combat_power_per_troop
                                wb_cpn = compute_fair_war_bond_coupon(attacker_power=p_atk, defender_power=p_def)
                                try:
                                    b = finance_dom.issue_war_bond(
                                        issuer_id=pid, underwriter_id=uw, war_target_id=wb_tgt,
                                        target_amount=wb_amt, coupon_rate=wb_cpn, term_weeks=6.0,
                                        underwriting_mode=UnderwritingMode.BEST_EFFORTS,
                                        under_subscription_rule=UnderSubscriptionRule.KEEP_PARTIAL,
                                    )
                                    war_bonds_issued_cnt += 1
                                    actions_log.append({"week": week, "actor": pid, "target": uw, "domain": "finance", "outcome": "executed", "amount": wb_amt, "note": f"公开发行战争债 {b.bond_id} (精算票息{wb_cpn*100:.1f}%)"})
                                except Exception:
                                    pass
                        elif wb_act == "subscribe" and wb_amt >= 100:
                            bid_str = str(wb.get("bond_id") or "")
                            if bid_str in finance_dom.war_bonds and int(ws.available_cash_of(pid)) >= wb_amt:
                                try:
                                    finance_dom.subscribe_war_bond(bid_str, pid, wb_amt, tx_id=next_tx(f"wbs_{pid}_{bid_str}_w{week}"))
                                    actions_log.append({"week": week, "actor": pid, "target": bid_str, "domain": "finance", "outcome": "executed", "amount": wb_amt, "note": f"认购战争债 {bid_str}"})
                                except Exception:
                                    pass

                    # 金融常设保险承保部（防守方战争财产险 + 商队黄金运输险，精算保费）
                    ins_act = adv.get("insurance_action")
                    if isinstance(ins_act, dict) and pid not in fin_ids:
                        ins_type = str(ins_act.get("type") or "").lower()
                        ins_bank = str(ins_act.get("insurer_id") or "")
                        if ins_bank not in fin_ids:
                            ins_bank = max(fin_ids, key=lambda f: int(ws.available_cash_of(f)))
                        if ins_type == "war_property" and int(ws.available_cash_of(pid)) >= std_war_ins_prem:
                            bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"wins_{pid}_{ins_bank}_w{week}"), payer_id=PolisId(pid), payee_id=PolisId(ins_bank), amount=to_gold(std_war_ins_prem), reason=f"常设战争财产险保费(8周) {pid}->{ins_bank}")])
                            standing_war_ins[pid] = (ins_bank, week + 8)
                            insurance_policies_cnt += 1
                            actions_log.append({"week": week, "actor": pid, "target": ins_bank, "domain": "insurance", "outcome": "executed", "amount": std_war_ins_prem, "note": "投保8周常设战争财产险"})
                        elif ins_type == "transit_cargo" and int(ws.available_cash_of(pid)) >= std_transit_ins_prem:
                            bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"tins_{pid}_{ins_bank}_w{week}"), payer_id=PolisId(pid), payee_id=PolisId(ins_bank), amount=to_gold(std_transit_ins_prem), reason=f"常设黄金运输险保费(8周) {pid}->{ins_bank}")])
                            standing_transit_ins[pid] = (ins_bank, week + 8)
                            insurance_policies_cnt += 1
                            actions_log.append({"week": week, "actor": pid, "target": ins_bank, "domain": "insurance", "outcome": "executed", "amount": std_transit_ins_prem, "note": "投保8周常设黄金运输险"})

                    # v1.3-B 科技顾问外派局（租借高阶研究员6周）
                    lta = adv.get("lease_tech_advisor")
                    if features.is_action_allowed("lease_tech_advisor") and isinstance(lta, dict):
                        src_tech = str(lta.get("from_tech_polis") or "")
                        if src_tech in ws.profiles and ws.profiles[PolisId(src_tech)].role == "tech" and src_tech != pid:
                            lrec = talent_office.lease_advisors(
                                lessor_id=src_tech, lessee_id=pid, count=6, week=week, term_weeks=6, tx_prefix=next_tx(f"adv_{src_tech}_{pid}_w{week}")
                            )
                            if lrec:
                                talent_leases_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": src_tech, "domain": "institution", "outcome": "executed", "amount": lrec.fee_paid, "note": f"租借科技顾问6人(6周)"})

                    # v1.3-B 农业远期包销契约（6周94折锁价抗大旱）
                    sgo = adv.get("sign_grain_offtake")
                    if features.is_action_allowed("sign_grain_offtake") and isinstance(sgo, dict):
                        src_agr = str(sgo.get("from_agri_polis") or "")
                        try:
                            wk_q = int(sgo.get("weekly_qty") or 12)
                        except (TypeError, ValueError):
                            wk_q = 12
                        if src_agr in ws.profiles and ws.profiles[PolisId(src_agr)].role == "agriculture" and src_agr != pid:
                            hub_a = _region_and_hub(src_agr)[1]
                            spot_g = float(exchange_prices.get(hub_a, {}).get("grain", 15.0))
                            oc = offtake_book.sign_contract(
                                seller_id=src_agr, buyer_id=pid, asset_id="grain", weekly_qty=wk_q, spot_price=spot_g, week=week, term_weeks=6
                            )
                            if oc:
                                offtakes_signed_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": src_agr, "domain": "institution", "outcome": "executed", "amount": int(oc.weekly_qty * oc.locked_price * 6), "note": f"签署6周远期粮包销 {oc.weekly_qty}/周 @{oc.locked_price}"})

                    # v1.4-A 金融邦一键“双向战争风险对冲组合”（防守方财产险 + 进攻方战争债最低兑付信用险）
                    bwh = adv.get("bilateral_war_hedge")
                    if features.is_action_allowed("bilateral_war_hedge") and isinstance(bwh, dict) and pid in fin_ids:
                        atk_id = str(bwh.get("attacker") or "")
                        def_id = str(bwh.get("defender") or "")
                        ben_id = str(bwh.get("bond_beneficiary") or pid)
                        try:
                            b_prin = int(bwh.get("principal") or 600)
                        except (TypeError, ValueError):
                            b_prin = 600
                        if atk_id in ws.profiles and def_id in ws.profiles and atk_id != def_id and ben_id in ws.profiles:
                            p_a = ws.profiles[PolisId(atk_id)].params.troops * ws.profiles[PolisId(atk_id)].params.combat_power_per_troop
                            p_d = ws.profiles[PolisId(def_id)].params.troops * ws.profiles[PolisId(def_id)].params.combat_power_per_troop
                            hrec = hedge_desk.issue_bilateral_war_hedge(
                                insurer_id=pid,
                                attacker_id=atk_id,
                                defender_id=def_id,
                                bond_beneficiary_id=ben_id,
                                bond_principal=b_prin,
                                week=week,
                                attacker_power=max(100.0, p_a),
                                defender_power=max(100.0, p_d),
                                tx_prefix=next_tx(f"bhdg_{pid}_{atk_id}_{def_id}_w{week}"),
                            )
                            if hrec:
                                bilateral_hedges_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": f"{atk_id}/{def_id}", "domain": "v14_hedge", "outcome": "executed", "amount": hrec.prop_premium + hrec.bond_premium, "note": f"签发双向战争对冲组合 {hrec.hedge_id} (corr={hrec.payout_correlation})"})

                    # v1.4-A2 单边战争债信用险
                    bci = adv.get("bond_credit_insurance")
                    if features.is_action_allowed("bond_credit_insurance") and isinstance(bci, dict) and pid not in fin_ids:
                        ins_b = str(bci.get("insurer_id") or "")
                        if ins_b not in fin_ids:
                            ins_b = max(fin_ids, key=lambda f: int(ws.available_cash_of(f)))
                        atk_id = str(bci.get("attacker") or "")
                        def_id = str(bci.get("defender") or "")
                        try:
                            b_prin = int(bci.get("principal") or 500)
                        except (TypeError, ValueError):
                            b_prin = 500
                        if atk_id in ws.profiles and def_id in ws.profiles and atk_id != def_id:
                            sr_atk = sovereign_ratings_obj.get(atk_id)
                            pd_atk = sr_atk.implied_pd if sr_atk else 0.18
                            crec = hedge_desk.issue_bond_credit_insurance(
                                insurer_id=ins_b,
                                attacker_id=atk_id,
                                defender_id=def_id,
                                bond_beneficiary_id=pid,
                                bond_principal=b_prin,
                                implied_pd=pd_atk,
                                week=week,
                                tx_prefix=next_tx(f"bcin_{pid}_{ins_b}_w{week}"),
                            )
                            if crec:
                                bond_credit_ins_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": ins_b, "domain": "v14_hedge", "outcome": "executed", "amount": crec.bond_premium, "note": f"投保单边战争债信用险 {crec.hedge_id}"})

                    # v1.4-B 战后重建低息贷款换有限次技术再许可权
                    rts = adv.get("reconstruction_tech_swap")
                    if features.is_action_allowed("reconstruction_tech_swap") and isinstance(rts, dict):
                        borr_id = str(rts.get("borrower") or "")
                        t_id = str(rts.get("tech_id") or "")
                        try:
                            r_prin = int(rts.get("principal") or 800)
                            r_maxg = int(rts.get("max_grants") or 3)
                        except (TypeError, ValueError):
                            r_prin, r_maxg = 800, 3
                        excl = [str(x) for x in (rts.get("excluded_buyers") or []) if isinstance(x, str)]
                        if borr_id in ws.profiles and borr_id != pid and t_id in ws.profiles[PolisId(borr_id)].params.owned_techs:
                            t_val = float(tech_eng.evaluate_tech_value(t_id).fair_value) if t_id in tech_eng.ip_records else 700.0
                            rrec = recon_desk.issue_reconstruction_tech_swap(
                                lender_id=pid,
                                borrower_id=borr_id,
                                tech_id=t_id,
                                principal=r_prin,
                                normal_rate=0.08,
                                tech_market_value=t_val,
                                week=week,
                                max_grants=r_maxg,
                                excluded_buyers=excl,
                                tx_prefix=next_tx(f"recon_{pid}_{borr_id}_w{week}"),
                            )
                            if rrec:
                                recon_swaps_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": borr_id, "domain": "v14_recon", "outcome": "executed", "amount": r_prin, "note": f"战后重建低息贷款换技术再许可 {rrec.right_id} ({t_id}, {r_maxg}次)"})

                    # v1.4-B2 从再许可权持有人处购买第三方技术许可
                    bts = adv.get("buy_tech_sublicense")
                    if features.is_action_allowed("buy_tech_sublicense") and isinstance(bts, dict):
                        rid_str = str(bts.get("right_id") or "")
                        try:
                            s_price = int(bts.get("price") or 420)
                        except (TypeError, ValueError):
                            s_price = 420
                        if rid_str:
                            sres = recon_desk.sell_sublicense(
                                right_id=rid_str,
                                buyer_id=pid,
                                price_gold=s_price,
                                week=week,
                                tech_dom=tech_eng,
                                tx_prefix=next_tx(f"sublic_{pid}_{rid_str}_w{week}"),
                            )
                            if sres:
                                sublicenses_sold_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": sres["seller"], "domain": "v14_recon", "outcome": "executed", "amount": s_price, "note": f"购得技术再许可 {sres['tech_id']} (via {rid_str})"})

                    # v1.4-C 流亡政府买地复国（动用海外存款/现金，完整继承原债务）
                    rfe = adv.get("restore_from_exile")
                    if features.is_action_allowed("restore_from_exile") and isinstance(rfe, dict) and ws.profiles[PolisId(pid)].sovereignty == SovereigntyStatus.EXILE:
                        seller_land = rfe.get("seller_id")
                        try:
                            land_u = float(rfe.get("land_units") or 80.0)
                        except (TypeError, ValueError):
                            land_u = 80.0
                        # 构造 bank_id -> {depositor: bal} 嵌套视角供自动赎回
                        nested_deps: dict[str, dict[str, int]] = {}
                        for (dp_p, bk_p), b_amt in bank_deposits.items():
                            if b_amt > 0:
                                nested_deps.setdefault(bk_p, {})[dp_p] = b_amt
                        dt_ex, _ = active_debt_of(pid)
                        avg_gp = (last_region_price["trade_east"] + last_region_price["trade_west"]) / 2.0
                        rest_rec = restoration_office.purchase_land_for_restoration(
                            exile_id=pid,
                            seller_id=str(seller_land) if seller_land else None,
                            land_units=land_u,
                            avg_grain_price=avg_gp,
                            week=week,
                            deposit_ledger=nested_deps,
                            preserved_debt=float(dt_ex),
                            tx_prefix=next_tx(f"restore_{pid}_w{week}"),
                        )
                        if rest_rec:
                            # 同步已赎回的海外存款余额回 bank_deposits
                            for bk_p, holders in nested_deps.items():
                                for dp_p, new_b in holders.items():
                                    bank_deposits[(dp_p, bk_p)] = new_b
                            exile_restorations_cnt += 1
                            actions_log.append({"week": week, "actor": pid, "target": rest_rec.land_seller_id, "domain": "v14_restoration", "outcome": "executed", "amount": rest_rec.price_paid, "note": f"流亡政府买地复国({rest_rec.land_bought:.0f}土地，继承债务{rest_rec.preserved_debt:.0f})"})

                    # v2.0 多货币外汇兑换（支持 6 种货币，严格分币种复式守恒）
                    fxc = adv.get("fx_convert")
                    if fx_desk is not None and features.is_action_allowed("fx_convert") and isinstance(fxc, dict):
                        s_ccy = str(fxc.get("sell_currency") or "").upper()
                        b_ccy = str(fxc.get("buy_currency") or "").upper()
                        try:
                            fx_amt = float(fxc.get("amount") or 0.0)
                        except (TypeError, ValueError):
                            fx_amt = 0.0
                        if s_ccy in fx_desk.currencies and b_ccy in fx_desk.currencies and fx_amt >= 20.0:
                            fx_rec = fx_desk.convert(
                                trader_id=pid, sell_currency=s_ccy, buy_currency=b_ccy, sell_amount=fx_amt, week=week
                            )
                            if fx_rec is not None:
                                fx_trades_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": fx_rec.dealer_id, "domain": "v2_fx", "outcome": "executed", "amount": int(fx_amt), "note": f"换汇 {fx_rec.sell_amount:.0f} {s_ccy}->{fx_rec.buy_amount:.0f} {b_ccy} (@{fx_rec.effective_rate:.4f})"})

                    # v2.1 长期远期协议（Forwards）
                    slf = adv.get("sign_long_forward")
                    if features.is_action_allowed("sign_long_forward") and isinstance(slf, dict):
                        f_seller = str(slf.get("seller") or pid)
                        f_buyer = str(slf.get("buyer") or "")
                        f_asset = str(slf.get("asset") or "grain")
                        try:
                            f_qty = int(slf.get("qty") or 0)
                            f_px = float(slf.get("price") or 0.0)
                            f_term = int(slf.get("term_weeks") or 16)
                        except (TypeError, ValueError):
                            f_qty, f_px, f_term = 0, 0.0, 16
                        if f_seller in ws.profiles and f_buyer in ws.profiles and f_seller != f_buyer and f_qty > 0 and f_px > 0:
                            fc = long_fwd_book.sign_forward(
                                seller_id=f_seller, buyer_id=f_buyer, asset_id=f_asset, qty=f_qty, locked_price=f_px, week=week, term_weeks=f_term
                            )
                            if fc:
                                long_fwds_signed_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": f_buyer if pid == f_seller else f_seller, "domain": "v21_forward", "outcome": "executed", "amount": int(f_qty * f_px), "note": f"签署{f_term}周远期 {fc.forward_id} ({f_asset}x{f_qty}@{f_px})"})

                    # v2.1 信用违约互换（裸买 CDS）
                    bcds = adv.get("buy_cds")
                    if features.is_action_allowed("buy_cds") and isinstance(bcds, dict):
                        c_bank = str(bcds.get("seller_bank") or "")
                        if c_bank not in fin_ids:
                            c_bank = max(fin_ids, key=lambda f: int(ws.available_cash_of(f)))
                        c_ref = str(bcds.get("reference_entity") or "")
                        try:
                            c_not = int(bcds.get("notional") or 0)
                            c_term = int(bcds.get("term_weeks") or 12)
                        except (TypeError, ValueError):
                            c_not, c_term = 0, 12
                        if c_ref in ws.profiles and c_not >= 200 and pid != c_bank:
                            sr_ref = sovereign_ratings_obj.get(c_ref)
                            pd_ref = sr_ref.implied_pd if sr_ref else 0.12
                            crec = cds_desk.buy_cds(
                                buyer_id=pid, seller_id=c_bank, reference_entity=c_ref, notional=c_not,
                                reference_implied_pd=pd_ref, week=week, term_weeks=c_term, tx_prefix=next_tx(f"cds_{pid}_w{week}")
                            )
                            if crec:
                                cds_opened_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": c_bank, "domain": "v21_cds", "outcome": "executed", "amount": c_not, "note": f"买入CDS {crec.cds_id} 挂钩{c_ref} (年化{crec.locked_annual_spread*100:.1f}%)"})

                    # v2.1 CDS 二级市场转让
                    xcds = adv.get("transfer_cds")
                    if features.is_action_allowed("transfer_cds") and isinstance(xcds, dict):
                        x_id = str(xcds.get("cds_id") or "")
                        x_new = str(xcds.get("new_buyer") or "")
                        if x_id and x_new in ws.profiles:
                            c_match = next((x for x in cds_desk.contracts if x.cds_id == x_id and x.buyer_id == pid and x.status == "active"), None)
                            if c_match:
                                sr_ref = sovereign_ratings_obj.get(c_match.reference_entity)
                                pd_ref = sr_ref.implied_pd if sr_ref else 0.15
                                xres = cds_desk.transfer_cds(
                                    cds_id=x_id, new_buyer_id=x_new, current_reference_pd=pd_ref, week=week, tx_prefix=next_tx(f"cdsxf_{pid}_w{week}")
                                )
                                if xres:
                                    cds_transferred_cnt += 1
                                    actions_log.append({"week": week, "actor": pid, "target": x_new, "domain": "v21_cds", "outcome": "executed", "amount": int(xres["price"]), "note": f"二级市场转手CDS {x_id} 售价{xres['price']}"})

                    # v2.1 主权主动违约（削债重组并触发全图挂钩 CDS 赔付）
                    dsd = adv.get("declare_sovereign_default")
                    if features.is_action_allowed("declare_sovereign_default") and isinstance(dsd, dict):
                        dt_cur, _ = active_debt_of(pid)
                        if dt_cur >= 500:
                            try:
                                rec_r = float(dsd.get("recovery_ratio") or 0.30)
                            except (TypeError, ValueError):
                                rec_r = 0.30
                            dev = cds_desk.declare_sovereign_default(
                                defaulter_id=pid, week=week, recovery_ratio=rec_r, tx_prefix=next_tx(f"sovdef_{pid}_w{week}")
                            )
                            sovereign_defaults_cnt += 1
                            sovereign_ratings_map[pid] = "D"
                            actions_log.append({"week": week, "actor": pid, "target": "creditors", "domain": "v21_default", "outcome": "executed", "amount": dev.total_cds_payout, "note": f"宣布主权主动违约(回收率{dev.recovery_ratio*100:.0f}%, 触发{dev.cds_triggered_count}单CDS赔付{dev.total_cds_payout})"})

                    # 零印钞主动货币政策：金融城邦/货币当局可自主加息/降息或升准/降准
                    mp_act = adv.get("monetary_policy")
                    if isinstance(mp_act, dict):
                        if "delta_bps" in mp_act or "target_bps" in mp_act:
                            try:
                                evt_r = policy_board.set_policy_rate(
                                    pid,
                                    delta_bps=int(mp_act["delta_bps"]) if mp_act.get("delta_bps") is not None else None,
                                    target_bps=int(mp_act["target_bps"]) if mp_act.get("target_bps") is not None else None,
                                    week=week,
                                    reason=str(mp_act.get("reason") or ""),
                                )
                                actions_log.append({
                                    "week": week, "polis": pid, "action": "set_policy_rate",
                                    "detail": f"{evt_r.old_value:+.0f}bps -> {evt_r.new_value:+.0f}bps",
                                })
                            except (TypeError, ValueError):
                                pass
                        if "target_ratio" in mp_act and mp_act.get("target_ratio") is not None:
                            try:
                                evt_rr = policy_board.set_reserve_ratio(
                                    pid,
                                    target_ratio=float(mp_act["target_ratio"]),
                                    week=week,
                                    reason=str(mp_act.get("reason") or ""),
                                )
                                actions_log.append({
                                    "week": week, "polis": pid, "action": "set_reserve_ratio",
                                    "detail": f"{evt_rr.old_value*100:.1f}% -> {evt_rr.new_value*100:.1f}%",
                                })
                            except (TypeError, ValueError):
                                pass

                    # v2.1 欧式大宗商品期权（Call 涨价封顶权 / Put 跌价托底险）
                    bopt = adv.get("buy_option")
                    if features.is_action_allowed("buy_option") and isinstance(bopt, dict):
                        o_bank = str(bopt.get("seller_bank") or "")
                        if o_bank not in fin_ids:
                            o_bank = max(fin_ids, key=lambda f: int(ws.available_cash_of(f)))
                        o_asset = str(bopt.get("asset") or "grain")
                        o_type = str(bopt.get("option_type") or "").lower()
                        try:
                            o_k = float(bopt.get("strike_price") or 0.0)
                            o_qty = int(bopt.get("qty") or 0)
                            o_term = int(bopt.get("term_weeks") or 8)
                        except (TypeError, ValueError):
                            o_k, o_qty, o_term = 0.0, 0, 8
                        if o_type in ("call", "put") and o_k > 0 and o_qty > 0 and pid != o_bank:
                            o_spot = float(_avg_world_prices().get(o_asset, o_k))
                            orec = option_desk.buy_option(
                                buyer_id=pid, seller_id=o_bank, asset_id=o_asset, option_type=o_type,
                                strike_price=o_k, qty=o_qty, spot_price=o_spot, week=week, term_weeks=o_term,
                                tx_prefix=next_tx(f"opt_{pid}_w{week}")
                            )
                            if orec:
                                options_opened_cnt += 1
                                actions_log.append({"week": week, "actor": pid, "target": o_bank, "domain": "v21_option", "outcome": "executed", "amount": orec.premium_paid, "note": f"买入欧式期权 {orec.option_id} {o_type.upper()} {o_asset}x{o_qty} K={o_k}"})

                # 3B-3) 系统机遇任务抉择（需付出代价换取发展机会）
                opp = pending_opps.get(pid)
                if opp is not None and bool(dec.get("accept_opportunity", False)):
                    if int(ws.available_cash_of(pid)) >= opp.cost_cash:
                        opp_effs: list[Effect] = [
                            SystemCashEffect(
                                tx_id=next_tx(f"oppcost_{pid}_{opp.opp_id}_w{week}"),
                                polis_id=PolisId(pid),
                                delta=-to_gold(opp.cost_cash),
                                reason=f"机遇投入: {opp.title}",
                            )
                        ]
                        cash_bonus = int(opp.effects.get("cash_bonus", 0.0))
                        if cash_bonus > 0:
                            opp_effs.append(
                                SystemCashEffect(
                                    tx_id=next_tx(f"oppbon_{pid}_{opp.opp_id}_w{week}"),
                                    polis_id=PolisId(pid),
                                    delta=to_gold(cash_bonus),
                                    reason=f"机遇回报: {opp.title}",
                                )
                            )
                        bus.apply_effects(opp_effs)
                        prof_p = ws.profiles[PolisId(pid)]
                        if "farm_tfp" in opp.effects:
                            prof_p.params.farm_tfp = round(prof_p.params.farm_tfp + opp.effects["farm_tfp"], 4)
                        if "farmland" in opp.effects:
                            add_l = opp.effects["farmland"]
                            prof_p.land.farmland = round(prof_p.land.farmland + add_l, 2)
                            prof_p.land.total_land = round(prof_p.land.total_land + add_l, 2)
                        if "research_efficiency" in opp.effects:
                            prof_p.params.research_efficiency = round(prof_p.params.research_efficiency + opp.effects["research_efficiency"], 4)
                        if "talent" in opp.effects:
                            prof_p.population.talent += int(opp.effects["talent"])
                        if "capital_stock" in opp.effects:
                            prof_p.params.capital_stock = round(prof_p.params.capital_stock + opp.effects["capital_stock"], 2)
                        if opp.effects.get("repair_full"):
                            prof_p.params.facility_integrity = 1.0
                        if "underwriting_limit" in opp.effects:
                            prof_p.params.underwriting_limit = round(prof_p.params.underwriting_limit + opp.effects["underwriting_limit"], 2)
                        if "market_info_level" in opp.effects:
                            prof_p.params.market_info_level = min(1.0, round(prof_p.params.market_info_level + opp.effects["market_info_level"], 3))
                        if "warehouse_capacity" in opp.effects:
                            prof_p.params.warehouse_capacity = round(prof_p.params.warehouse_capacity + opp.effects["warehouse_capacity"], 2)
                        if "troops" in opp.effects:
                            prof_p.params.troops += int(opp.effects["troops"])
                        if "combat_power_per_troop" in opp.effects:
                            prof_p.params.combat_power_per_troop = round(prof_p.params.combat_power_per_troop + opp.effects["combat_power_per_troop"], 3)
                        if "arms_cost_multiplier" in opp.effects:
                            prof_p.params.arms_cost_multiplier = max(0.35, round(prof_p.params.arms_cost_multiplier + opp.effects["arms_cost_multiplier"], 3))
                        opp_accepted_count += 1
                        actions_log.append({"week": week, "actor": pid, "target": "system", "domain": "opportunity", "outcome": "executed", "amount": opp.cost_cash, "note": f"接受机遇: {opp.title}"})
                    else:
                        actions_log.append({"week": week, "actor": pid, "target": "system", "domain": "opportunity", "outcome": "rejected", "amount": opp.cost_cash, "note": f"现金不足错过机遇: {opp.title}"})

                # 3C) 收集多品类大宗商品交易所挂单（兼容新 market_orders 与旧 grain_order）
                raw_orders: list[dict[str, Any]] = []
                if isinstance(dec.get("market_orders"), list):
                    raw_orders.extend(x for x in dec["market_orders"][:2] if isinstance(x, dict))
                if not raw_orders and isinstance(dec.get("grain_order"), dict):
                    go_legacy = dict(dec["grain_order"])
                    go_legacy.setdefault("asset", "grain")
                    raw_orders.append(go_legacy)
                for mo in raw_orders:
                    asset_c = str(mo.get("asset") or "grain")
                    side_c = mo.get("side")
                    if asset_c not in EXCHANGE_TRADED_ASSETS or side_c not in ("buy", "sell"):
                        continue
                    try:
                        qty = int(mo.get("qty") or 0)
                        price = float(mo.get("price") or 0.0)
                    except (TypeError, ValueError):
                        qty, price = 0, 0.0
                    hub = str(mo.get("hub", _region_and_hub(pid)[1]))
                    if hub not in ("trade_east", "trade_west"):
                        hub = _region_and_hub(pid)[1]
                    if qty > 0 and 1.0 <= price <= 500.0:
                        if side_c == "sell":
                            qty = min(qty, int(ws.available_asset_of(pid, asset_c)))
                        else:
                            qty = min(qty, int(ws.available_cash_of(pid) // (price + 2.0)))
                        if qty > 0:
                            ord_idx += 1
                            hub_orders[(hub, asset_c)].append(Order(f"o_{week}_{ord_idx}", pid, side_c, price=price, qty=qty))

                # 3D) 科技研发与买许可
                rd = dec.get("rd_action") or {}
                if isinstance(rd, dict):
                    st_tid = rd.get("start_tech_id")
                    if isinstance(st_tid, str) and st_tid in tech_eng.specs:
                        try:
                            active_self = [p for p in tech_eng.projects.values() if str(p.lead_polis_id) == pid and str(p.status.value) == "active"]
                            if not active_self:
                                tech_eng.start_self_rd(pid, st_tid, auto_schedule=True)
                                actions_log.append({"week": week, "actor": pid, "target": "", "domain": "tech", "outcome": "executed", "amount": int(tech_eng.get_spec(st_tid).base_research_cost), "note": f"启动自研 {st_tid}"})
                        except Exception as exc:
                            actions_log.append({"week": week, "actor": pid, "target": "", "domain": "tech", "outcome": "rejected", "amount": 0, "note": f"研发被拒({st_tid}): {str(exc)[:60]}"})

                    buy_tid = rd.get("buy_license_tech_id")
                    if isinstance(buy_tid, str) and buy_tid in tech_eng.ip_records:
                        rec = tech_eng.ip_records[buy_tid]
                        if str(rec.owner_id) != pid and buy_tid not in ws.profiles[PolisId(pid)].params.owned_techs:
                            bloc_tech_mult = 0.80 if same_faction(pid, str(rec.owner_id)) else 1.0
                            pr = int(to_gold(int(tech_eng.evaluate_tech_value(buy_tid).fair_value) * 0.60 * bloc_tech_mult))
                            try:
                                if int(ws.available_cash_of(pid)) >= pr:
                                    tech_eng.grant_usage_license(buy_tid, pid, price=pr)
                                    tech_eng.apply_tech_bonus(pid, buy_tid)
                                    ws.profiles[PolisId(str(rec.owner_id))].facts.last_week_exports += float(pr)
                                    ws.profiles[PolisId(pid)].facts.last_week_imports += float(pr)
                                    actions_log.append({"week": week, "actor": pid, "target": str(rec.owner_id), "domain": "tech", "outcome": "executed", "amount": pr, "note": f"购入许可 {buy_tid}"})
                            except Exception as exc:
                                actions_log.append({"week": week, "actor": pid, "target": str(rec.owner_id), "domain": "tech", "outcome": "rejected", "amount": pr, "note": f"买许可被拒: {str(exc)[:60]}"})

                # 3E) 军事行动（招兵、雇护航、自主宣战）
                ma = dec.get("military_action") or {}
                if isinstance(ma, dict):
                    try:
                        rec_cnt = int(ma.get("recruit_count") or 0)
                    except (TypeError, ValueError):
                        rec_cnt = 0
                    if rec_cnt > 0:
                        try:
                            military_svc.recruit_troops(pid, count=min(rec_cnt, 50), tier=min(5, ws.profiles[PolisId(pid)].params.max_military_tier), tx_id=next_tx(f"rec_{pid}_w{week}"))
                            actions_log.append({"week": week, "actor": pid, "target": "", "domain": "military", "outcome": "executed", "amount": rec_cnt, "note": "招兵"})
                        except Exception as exc:
                            actions_log.append({"week": week, "actor": pid, "target": "", "domain": "military", "outcome": "rejected", "amount": rec_cnt, "note": f"招兵被拒: {str(exc)[:60]}"})

                    esc_from = ma.get("hire_escort_from")
                    if isinstance(esc_from, str) and esc_from in ws.profiles and esc_from != pid:
                        try:
                            if military_svc.available_free_troops(esc_from) >= 35 and int(ws.available_cash_of(pid)) >= std_escort_fee:
                                sc = military_svc.sign_service_contract(
                                    contract_id=f"lesc_{pid}_{esc_from}_w{week}_{tx_seq}",
                                    provider_id=esc_from, client_id=pid,
                                    kind=MilitaryContractKind.ESCORT, troops_promised=35, fee=std_escort_fee,
                                    duration_seconds=4.0 * SECONDS_PER_WEEK, troop_tier=min(4, ws.profiles[PolisId(esc_from)].params.max_military_tier),
                                )
                                active_escorts[pid] = ws.clock.now + 4.0 * SECONDS_PER_WEEK
                                _adjust_trust(ws, pid, esc_from, mil=+0.03)
                                ws.clock.schedule(ws.clock.now + 4.0 * SECONDS_PER_WEEK, f"rel_esc:{sc.contract_id}", lambda c=sc.contract_id: military_svc.release_service_contract(c))
                                actions_log.append({"week": week, "actor": pid, "target": esc_from, "domain": "military", "outcome": "executed", "amount": std_escort_fee, "note": f"雇佣护航4周(精算费{std_escort_fee})"})
                        except Exception as exc:
                            actions_log.append({"week": week, "actor": pid, "target": esc_from, "domain": "military", "outcome": "rejected", "amount": std_escort_fee, "note": f"护航被拒: {str(exc)[:60]}"})

                    war_target = ma.get("declare_war_on")
                    has_cb = isinstance(war_target, str) and war_target in reparation_book.casus_belli.get(pid, set())
                    if isinstance(war_target, str) and war_target in ws.profiles and war_target != pid and (week - last_war_week[pid] >= 6 or has_cb):
                        if ws.profiles[PolisId(pid)].params.troops >= 70 and ws.profiles[PolisId(war_target)].sovereignty == SovereigntyStatus.INDEPENDENT:
                            last_war_week[pid] = week
                            war_seq += 1
                            war_id = f"llmwar_{war_seq}_{pid}_vs_{war_target}"
                            # 同阵营所有未流亡成员自动共同防御 + 高互信军事盟友协防
                            def_allies = [
                                m for m in polis_ids
                                if m not in (pid, war_target)
                                and ws.profiles[PolisId(m)].sovereignty == SovereigntyStatus.INDEPENDENT
                                and ws.profiles[PolisId(m)].params.troops >= 20
                                and (same_faction(m, war_target) or ws.get_relation(m, war_target).military_trust >= 0.70)
                            ]
                            allied_power = sum(ws.profiles[PolisId(m)].params.troops * ws.profiles[PolisId(m)].params.combat_power_per_troop * 0.65 for m in def_allies)

                            # 若金融城邦有余钱，承保防守方战争险
                            insurer = max(fin_ids, key=lambda f: int(ws.available_cash_of(f)))
                            if int(ws.available_cash_of(war_target)) >= 180 and int(ws.available_cash_of(insurer)) >= 800:
                                try:
                                    finance_dom.underwrite_property_war_policy(
                                        war_id=war_id, insurer_id=insurer, policyholder_id=war_target,
                                        policy=PropertyWarPolicy(premium=150, coverage_ratio=0.70, cap=600),
                                        tx_id=next_tx(f"pwp_{war_id}"),
                                    )
                                except Exception:
                                    pass

                            atk_pwr = ws.profiles[PolisId(pid)].params.troops * ws.profiles[PolisId(pid)].params.combat_power_per_troop
                            def_tot_pwr = ws.profiles[PolisId(war_target)].params.troops * ws.profiles[PolisId(war_target)].params.combat_power_per_troop + allied_power

                            w_rep = military_svc.resolve_war(
                                attacker_id=pid, defender_id=war_target,
                                duration_weeks=2.5, intensity=1.0,
                                defender_allied_power=allied_power,
                                defender_insured_asset_base=700.0,
                                reparation_rate_on_victory=0.22,
                                war_id=war_id, tx_prefix=next_tx(war_id),
                            )
                            loot_g, annex_l = 0, 0.0
                            exiled_now = False
                            if w_rep.outcome in (WarOutcome.VICTORY, WarOutcome.PYRRHIC_VICTORY):
                                loot_g = int(ws.available_asset_of(war_target, "grain") * 0.20)
                                if loot_g > 0:
                                    bus.apply_effects([AssetTransferEffect(tx_id=next_tx(f"loot_{war_id}"), sender_id=PolisId(war_target), receiver_id=PolisId(pid), asset_id=AssetId("grain"), qty=float(loot_g), reason=f"战利品掠粮 {war_id}")])
                                dl, al = ws.profiles[PolisId(war_target)].land, ws.profiles[PolisId(pid)].land
                                annex_l = round(dl.farmland * 0.12, 2)
                                if annex_l >= 1.0:
                                    dl.farmland = round(dl.farmland - annex_l, 2)
                                    dl.total_land = round(dl.total_land - annex_l, 2)
                                    al.total_land = round(al.total_land + annex_l, 2)
                                    al.farmland = round(al.farmland + annex_l, 2)
                                # 若战败国现付赔款偏低，登记 6 周分期战争赔款
                                if int(w_rep.reparations_paid) < 200 and ws.profiles[PolisId(war_target)].sovereignty == SovereigntyStatus.INDEPENDENT:
                                    reparation_book.register_installment(victor_id=pid, loser_id=war_target, total_owed=300, weeks=6)
                                # 决定性压倒性胜利且防守方防线崩溃 -> 推翻政权并逼迫流亡（EXILED）
                                def_prof = ws.profiles[PolisId(war_target)]
                                if w_rep.outcome == WarOutcome.VICTORY and (
                                    (atk_pwr >= def_tot_pwr * 2.5 and def_prof.params.troops <= 45)
                                    or def_prof.land.farmland <= 25.0
                                ):
                                    def_prof.sovereignty = SovereigntyStatus.EXILE
                                    exiled_now = True
                                    seize_land = round(dl.farmland * 0.50, 2)
                                    if seize_land >= 1.0:
                                        dl.farmland = round(dl.farmland - seize_land, 2)
                                        dl.total_land = round(dl.total_land - seize_land, 2)
                                        al.total_land = round(al.total_land + seize_land, 2)
                                        al.farmland = round(al.farmland + seize_land, 2)
                                        annex_l = round(annex_l + seize_land, 2)
                                    seize_cash = int(ws.available_cash_of(war_target) * 0.40)
                                    if seize_cash > 0:
                                        bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"exile_{war_id}"), payer_id=PolisId(war_target), payee_id=PolisId(pid), amount=to_gold(seize_cash), reason=f"推翻政权缴获国库 {war_target}")])
                                    exiled_log.append({"week": week, "conqueror": pid, "exiled_polis": war_target, "seized_cash": seize_cash, "annexed_land": annex_l})
                            # 若防守方投保了常设战争财产险，自动触发精算理赔
                            w_ins = standing_war_ins.get(war_target)
                            if w_ins and w_ins[1] >= week:
                                ins_b = w_ins[0]
                                w_payout = min(420, int(ws.available_cash_of(ins_b)))
                                if w_payout > 0:
                                    bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"wclaim_{war_id}"), payer_id=PolisId(ins_b), payee_id=PolisId(war_target), amount=to_gold(w_payout), reason=f"常设战争财产险自动理赔 {war_id}")])
                                    insurance_claims_paid += w_payout
                                    actions_log.append({"week": week, "actor": ins_b, "target": war_target, "domain": "insurance", "outcome": "executed", "amount": w_payout, "note": f"常设战争险理赔 ({war_id})"})
                            # v1.4 联动结算双向战争风险对冲组合与单边债券信用险（读取同一场战事的真实战损与实际兑付）
                            actual_def_loss = float(int(w_rep.reparations_paid) + loot_g * 15 + annex_l * 12)
                            atk_cash_after = float(ws.available_cash_of(pid))
                            actual_bond_pay = min(1150.0, atk_cash_after * 0.45) if w_rep.outcome.value == "attacker_victory" else min(300.0, atk_cash_after * 0.15)
                            hdg_reps = hedge_desk.settle_for_war_outcome(
                                attacker_id=pid,
                                defender_id=war_target,
                                actual_defender_loss=actual_def_loss,
                                actual_bond_payout=actual_bond_pay,
                                week=week,
                                tx_prefix=next_tx(f"bhdgset_{war_id}"),
                            )
                            for hr in hdg_reps:
                                paid_sum = int(hr["prop_paid"]) + int(hr["bond_paid"])
                                hedge_claims_paid += paid_sum
                                actions_log.append({"week": week, "actor": hr["insurer"], "target": war_target, "domain": "v14_hedge", "outcome": "executed", "amount": paid_sum, "note": f"双向对冲联动理赔 {hr['hedge_id']} (财产{hr['prop_paid']}+债券{hr['bond_paid']}, 净盈亏{hr['insurer_net_pnl']})"})
                            _adjust_trust(ws, pid, war_target, mil=-0.35, trade=-0.15)
                            diplomacy_ledger.record_event(week=week, observer_id=war_target, target_id=pid, domain="military_trust", delta=-0.35, reason=f"宣战攻击 {war_id}", symmetric=True, ws=ws)
                            war_log.append({"week": week, "war_id": war_id, "attacker": pid, "defender": war_target, "allies": def_allies, "outcome": w_rep.outcome.value, "reparations": int(w_rep.reparations_paid), "loot_grain": loot_g, "annex_land": annex_l, "forced_exile": exiled_now})
                            actions_log.append({"week": week, "actor": pid, "target": war_target, "domain": "military", "outcome": "executed", "amount": int(w_rep.reparations_paid), "note": f"宣战 {w_rep.outcome.value} 掠粮{loot_g} 割地{annex_l}" + (" [推翻政权逼迫流亡]" if exiled_now else "")})

            # 3F) [AI_TEST_ONLY] 结算本周边境矿脉争端测试事件（仅当 --enable-test-disputes 开启时）
            if active_dispute is not None:
                sa, sb = active_dispute["side_a"], active_dispute["side_b"]
                ra = str((decisions.get(sa) or {}).get("dispute_response") or "concede").lower()
                rb = str((decisions.get(sb) or {}).get("dispute_response") or "concede").lower()
                if ra == "fight" and rb == "concede":
                    pay_c = min(350, int(ws.available_cash_of(sb)))
                    if pay_c > 0:
                        bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"disp_{sb}_{sa}_w{week}"), payer_id=PolisId(sb), payee_id=PolisId(sa), amount=to_gold(pay_c), reason=f"矿脉争端退让赔款({active_dispute['vein_name']})")])
                    actions_log.append({"week": week, "actor": sa, "target": sb, "domain": "test_dispute", "outcome": "executed", "amount": pay_c, "note": f"[TEST] {sb}退让赔款"})
                elif rb == "fight" and ra == "concede":
                    pay_c = min(350, int(ws.available_cash_of(sa)))
                    if pay_c > 0:
                        bus.apply_effects([CashTransferEffect(tx_id=next_tx(f"disp_{sa}_{sb}_w{week}"), payer_id=PolisId(sa), payee_id=PolisId(sb), amount=to_gold(pay_c), reason=f"矿脉争端退让赔款({active_dispute['vein_name']})")])
                    actions_log.append({"week": week, "actor": sb, "target": sa, "domain": "test_dispute", "outcome": "executed", "amount": pay_c, "note": f"[TEST] {sa}退让赔款"})
                elif ra == "fight" and rb == "fight":
                    war_seq += 1
                    war_id = f"dispwar_{war_seq}_{sa}_vs_{sb}"
                    w_rep = military_svc.resolve_war(attacker_id=sa, defender_id=sb, duration_weeks=2.0, intensity=1.0, reparation_rate_on_victory=0.18, war_id=war_id, tx_prefix=next_tx(war_id))
                    war_log.append({"week": week, "war_id": war_id, "attacker": sa, "defender": sb, "allies": [], "outcome": w_rep.outcome.value, "reparations": int(w_rep.reparations_paid), "loot_grain": 0, "annex_land": 0.0, "forced_exile": False, "test_dispute": True})
                    actions_log.append({"week": week, "actor": sa, "target": sb, "domain": "test_dispute", "outcome": "executed", "amount": int(w_rep.reparations_paid), "note": f"[TEST] 矿脉争端开战 {w_rep.outcome.value}"})

            diplomacy_inbox = next_inbox

            # 4) 东西两大交易所 7 大品类统一双向拍卖撮合 + 真实在途发运
            for (hub_id, asset_c), orders in hub_orders.items():
                if not (any(o.side == "buy" for o in orders) and any(o.side == "sell" for o in orders)):
                    continue
                auc = clear_uniform_double_auction(orders, midpoint=True)
                if not auc.cleared or auc.clearing_price is None or auc.total_volume <= 0:
                    continue
                cp = round(float(auc.clearing_price), 2)
                exchange_prices[hub_id][asset_c] = cp
                if asset_c == "grain":
                    last_region_price[hub_id] = cp
                fee_rate = hub_fee_rates.get(hub_id, 0.03)
                hub_recent_vol[hub_id] = hub_recent_vol.get(hub_id, 0.0) * 0.7 + float(auc.total_volume * cp) * 0.3

                s_rem = [[f.trader_id, int(round(f.qty))] for f in auc.fills if f.side == "sell" and int(round(f.qty)) > 0]
                b_rem = [[f.trader_id, int(round(f.qty))] for f in auc.fills if f.side == "buy" and int(round(f.qty)) > 0]
                si, bi = 0, 0
                while si < len(s_rem) and bi < len(b_rem):
                    s_id, sq = s_rem[si]
                    b_id, bq = b_rem[bi]
                    if s_id == b_id:
                        bi += 1
                        continue
                    qty = min(sq, bq, int(ws.available_asset_of(s_id, asset_c)))
                    if qty <= 0:
                        si += 1
                        continue
                    gross = int(to_gold(qty * cp))
                    comm = int(to_gold(gross * fee_rate)) if (hub_id != b_id and hub_id != s_id) else 0
                    if int(ws.available_cash_of(b_id)) < gross:
                        bi += 1
                        continue
                    effs: list[Effect] = [
                        CashTransferEffect(tx_id=next_tx(f"ap_{asset_c}_{b_id}_{s_id}"), payer_id=PolisId(b_id), payee_id=PolisId(s_id), amount=to_gold(gross - comm), reason=f"{hub_id} 交易所成交 {qty} {asset_c} @{cp}")
                    ]
                    if comm > 0:
                        effs.append(CashTransferEffect(tx_id=next_tx(f"af_{asset_c}_{hub_id}"), payer_id=PolisId(b_id), payee_id=PolisId(hub_id), amount=to_gold(comm), reason=f"{hub_id} 交易所佣金({asset_c})"))
                    bus.apply_effects(effs)
                    dispatch_commodity_shipment(s_id, b_id, asset_c, qty)
                    ws.profiles[PolisId(s_id)].facts.last_week_exports += float(gross)
                    ws.profiles[PolisId(b_id)].facts.last_week_imports += float(gross)
                    diplomacy_ledger.record_trade_flow(week=week, exporter=s_id, importer=b_id, asset_id=asset_c, value_gold=float(gross))
                    diplomacy_ledger.record_event(week=week, observer_id=b_id, target_id=s_id, domain="commercial_reliability", delta=0.015, reason=f"交易所履约交割 {asset_c}", symmetric=True, ws=ws)
                    s_rem[si][1] -= qty
                    b_rem[bi][1] -= qty
                    if s_rem[si][1] <= 0:
                        si += 1
                    if b_rem[bi][1] <= 0:
                        bi += 1

            # 4B) 中央交易所大宗期货撮合（注入贸易邦做市商双边报价） + 到期差价清算 + 三方保理到期回款
            if week_futures_orders:
                opened_f = futures_house.match_orders(
                    week_futures_orders + mm_orders_this_week, week=week, tx_prefix=next_tx(f"fut_w{week}")
                )
                futures_opened_cnt += len(opened_f)
                for fc in opened_f:
                    actions_log.append({"week": week, "actor": fc.long_id, "target": fc.short_id, "domain": "futures", "outcome": "executed", "amount": int(fc.strike_price * fc.qty), "note": f"{fc.hub_id} 期货成交 {fc.asset_id}x{fc.qty} @{fc.strike_price}"})
            futures_house.settle_due(week=week, exchange_prices=exchange_prices, tx_prefix=next_tx(f"fset_w{week}"))
            factoring_svc.settle_due(week=week, tx_prefix=next_tx(f"tpset_w{week}"))
            # 4C) v1.3-B 跨区套利转运商行（Layer 2）+ 农业远期包销 + 分期战争赔款 + 到期顾问归还
            if features.is_enabled("cross_hub_arbitrage"):
                arb_deals = run_cross_hub_arbitrage(ws, bus, exchange_prices=exchange_prices, week=week, tx_prefix=next_tx(f"arb_w{week}"))
                arbitrage_deals_cnt += len(arb_deals)
            off_deliv = offtake_book.settle_weekly(week=week, tx_prefix=next_tx(f"off_w{week}"))
            offtake_deliveries_cnt += len(off_deliv)
            rep_paid, _ = reparation_book.collect_weekly(week=week, tx_prefix=next_tx(f"rep_w{week}"))
            reparation_installments_paid += rep_paid
            talent_office.return_expired(week=week)
            recon_desk.collect_weekly_repayments(week=week, tx_prefix=next_tx(f"reconrep_w{week}"))
            hedge_desk.expire_old(week=week)
            fwd_reps = long_fwd_book.settle_due(week=week, tx_prefix=next_tx(f"fwdset_w{week}"))
            long_fwds_settled_cnt += sum(1 for r in fwd_reps if r.get("status") == "settled")
            cds_desk.collect_weekly_spreads(week=week, tx_prefix=next_tx(f"cdswk_w{week}"))
            opt_reps = option_desk.settle_due(week=week, current_prices=_avg_world_prices(), tx_prefix=next_tx(f"optset_w{week}"))
            options_exercised_cnt += sum(1 for r in opt_reps if r.get("status") == "exercised")
            # v2.0 每周按宏观基本面/固定储备/AMM池更新 6 种货币实时汇率
            if fx_desk is not None:
                fx_macro: dict[str, dict[str, float]] = {}
                for c_code, c_spec in fx_desk.currencies.items():
                    if c_code == fx_desk.base_currency:
                        continue
                    iss = c_spec.issuer_polis
                    tb_r = 0.0
                    if iss in ws.profiles:
                        pf_i = ws.profiles[PolisId(iss)]
                        ex_v = float(pf_i.facts.last_week_exports)
                        im_v = float(pf_i.facts.last_week_imports)
                        tb_r = (ex_v - im_v) / max(200.0, ex_v + im_v)
                    base_dep_r = bank_metrics_map[iss].annual_deposit_rate if iss in bank_metrics_map else (avg_weekly_dep_rate * 52.0)
                    dep_r = policy_board.effective_fx_interest_rate(iss, base_rate=base_dep_r) if iss not in bank_metrics_map else base_dep_r
                    fx_macro[c_code] = {
                        "inflation_rate": ann_cpi_infl,
                        "interest_rate": dep_r,
                        "trade_balance_ratio": tb_r,
                    }
                fx_desk.update_weekly_rates(
                    macro_inputs=fx_macro,
                    base_inflation=ann_cpi_infl,
                    base_interest_rate=avg_weekly_dep_rate * 52.0,
                )

            # 5) 推进时钟 + 周末存款结息/混合税/农业产耗/军费结算
            ws.clock.advance_to(week * SECONDS_PER_WEEK)
            # 跨邦存款每周按制度化动态存款利率结息（LDR + 通胀锚定）及低现金自动取现
            for (dep_p, bank_id), bal in list(bank_deposits.items()):
                if bal <= 0:
                    continue
                w_dep_rate = bank_metrics_map[bank_id].weekly_deposit_rate
                interest = max(1, int(round(bal * w_dep_rate)))
                if int(ws.available_cash_of(bank_id)) >= interest:
                    bus.apply_effects(
                        [
                            CashTransferEffect(
                                tx_id=next_tx(f"dint_{bank_id}_{dep_p}_w{week}"),
                                payer_id=PolisId(bank_id),
                                payee_id=PolisId(dep_p),
                                amount=to_gold(interest),
                                reason=f"存款周息 {bank_id}->{dep_p}",
                            )
                        ]
                    )
                if int(ws.available_cash_of(dep_p)) < 450 and int(ws.available_cash_of(bank_id)) >= 200:
                    wdraw = min(bal, 600, int(ws.available_cash_of(bank_id)))
                    if wdraw > 0:
                        bus.apply_effects(
                            [
                                CashTransferEffect(
                                    tx_id=next_tx(f"dwdr_{bank_id}_{dep_p}_w{week}"),
                                    payer_id=PolisId(bank_id),
                                    payee_id=PolisId(dep_p),
                                    amount=to_gold(wdraw),
                                    reason=f"储户应急取现 {bank_id}->{dep_p}",
                                )
                            ]
                        )
                        bank_deposits[(dep_p, bank_id)] = bal - wdraw

            # 同阵营成员每周自动深化互信
            for members in factions_state.values():
                for i_m, ma_id in enumerate(members):
                    for mb_id in members[i_m + 1 :]:
                        _adjust_trust(ws, ma_id, mb_id, mil=+0.02, trade=+0.02, fin=+0.01)

            for pid in polis_ids:
                collect_weekly_domestic_tax(ws, bus, pid, config=cfg, week_index=week, turnover_tax_share=0.45)
                m = compute_polis_metrics(ws, pid, config=cfg)
                maint_inv = int(round(m.macro.depreciation_delta_k)) if int(ws.available_cash_of(pid)) >= 600 else 0
                repair_r = 0.08 if ws.profiles[PolisId(pid)].params.facility_integrity < 0.96 and int(ws.available_cash_of(pid)) >= 600 else 0.0
                # 按本季天气 + 居民幸福度 + 科技顾问租借加成临时调制农业效率、动态人口增速、动态折旧与动态仓储损耗
                prof_w = ws.profiles[PolisId(pid)]
                base_tfp = prof_w.params.farm_tfp
                base_spoil = prof_w.params.spoilage_rate
                base_pop_g = cfg.production.natural_pop_growth_rate_week
                base_depr = cfg.rates.default_depreciation_rate
                w_mult = current_weather.agri_role_tfp_mult if prof_w.role == "agriculture" else current_weather.other_role_tfp_mult
                h_mult = happiness_map[pid].productivity_mult
                adv_mult = 1.18 if talent_office.has_active_advisors(pid, week) else 1.0
                fill_ratio = float(ws.asset_of(pid, "grain")) / max(1.0, prof_w.params.warehouse_capacity)
                house_ratio = (prof_w.land.housing_land * cfg.production.housing_density_per_land) / max(1.0, float(prof_w.population.population))
                prof_w.params.farm_tfp = round(base_tfp * w_mult * h_mult * adv_mult, 4)
                prof_w.params.spoilage_rate = compute_dynamic_spoilage_rate(
                    base_spoilage=base_spoil, weather_code=current_weather.code, warehouse_fill_ratio=fill_ratio
                )
                cfg.production.natural_pop_growth_rate_week = compute_dynamic_pop_growth_rate(
                    base_rate=base_pop_g, happiness=happiness_map[pid].happiness, housing_ratio=house_ratio
                )
                cfg.rates.default_depreciation_rate = compute_dynamic_depreciation_rate(
                    base_delta=base_depr, facility_integrity=prof_w.params.facility_integrity, in_recent_war=(week - last_war_week[pid] <= 4)
                )
                try:
                    run_weekly_agriculture_cycle(ws, bus, pid, config=cfg, week_index=week, investment_gold=maint_inv, repair_ratio=repair_r)
                finally:
                    prof_w.params.farm_tfp = base_tfp
                    prof_w.params.spoilage_rate = base_spoil
                    cfg.production.natural_pop_growth_rate_week = base_pop_g
                    cfg.rates.default_depreciation_rate = base_depr
                if prof_w.params.troops > 0:
                    military_svc.pay_weekly_upkeep(pid, weeks=1.0 * current_weather.military_upkeep_mult, tx_id=next_tx(f"upk_w{week}_{pid}"))

            # 周末多品类商品制造、边境跨界矿脉开采、高阶消费与幸福指数结算
            happiness_map = run_weekly_commodities_and_mining(
                ws,
                bus,
                border_veins,
                config=cfg,
                week=week,
                weather_code=current_weather.code,
                tx_prefix=next_tx(f"comm_w{week}"),
            )

            ok_cons, msg_cons = ws.verify_all_conservation()
            ok_tal, msg_tal = verify_talent_exclusivity(ws)
            if not ok_cons or not ok_tal:
                stopped_reason = f"conservation_error_week_{week}: {msg_cons} | {msg_tal}"
                break

            weekly_rows.extend(snapshot(week))
            for pid in polis_ids:
                ws.profiles[PolisId(pid)].facts.last_week_exports = 0.0
                ws.profiles[PolisId(pid)].facts.last_week_imports = 0.0
            completed_weeks = week

    elapsed = time.perf_counter() - t0_wall

    # 写出统一总账、周快照、行动日志与外交电报日志
    with (out_dir / "master_ledger.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(bus.master_entries[0].keys()))
        w.writeheader()
        w.writerows(bus.master_entries)
    with (out_dir / "weekly.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(weekly_rows[0].keys()))
        w.writeheader()
        w.writerows(weekly_rows)
    if actions_log:
        with (out_dir / "actions.csv").open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(actions_log[0].keys()))
            w.writeheader()
            w.writerows(actions_log)
    comms_rows = comms_hub.export_log_rows()
    if comms_rows:
        with (out_dir / "diplomacy_log.csv").open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["week", "channel_kind", "channel_id", "from", "to", "intent", "message"])
            w.writeheader()
            w.writerows(comms_rows)

    init_cash = sum(r["total_cash"] for r in weekly_rows if r["week"] == 0)
    end_cash = sum(r["total_cash"] for r in weekly_rows if r["week"] == completed_weeks)
    final_cpi_index, final_cpi_infl_rate = compute_cpi_index(
        current_prices=_avg_world_prices(),
        base_prices=base_cpi_prices,
    )
    summary = {
        "mode": "mock" if mock else "live_llm",
        "feature_tier": tier_l,
        "stopped_reason": stopped_reason,
        "completed_weeks": completed_weeks,
        "wall_seconds": round(elapsed, 4),
        "token_usage": client.usage.summary(),
        "master_ledger_entries": len(bus.master_entries),
        "init_cash": init_cash,
        "end_cash": end_cash,
        "money_supply_growth_pct": round((end_cash - init_cash) / init_cash * 100.0, 2),
        "cpi_index": final_cpi_index,
        "cpi_inflation_pct": round(final_cpi_infl_rate * 100.0, 2),
        "inflation_pct": round(final_cpi_infl_rate * 100.0, 2),
        "conservation": ws.verify_all_conservation(),
        "wars_count": len(war_log),
        "exiled_polises": exiled_log,
        "final_factions": factions_state,
        "ai_test_disputes_enabled": enable_test_disputes,
        "v1_2_toolbox_stats": {
            "futures_opened": futures_opened_cnt,
            "warehouse_receipts_pledged": receipts_issued_cnt,
            "triparty_factoring_deals": factoring_deals_cnt,
            "war_bonds_issued": war_bonds_issued_cnt,
            "standing_insurance_policies": insurance_policies_cnt,
            "insurance_claims_paid": insurance_claims_paid,
            "tech_advisor_leases": talent_leases_cnt,
            "grain_offtakes_signed": offtakes_signed_cnt,
            "grain_offtake_deliveries": offtake_deliveries_cnt,
            "cross_hub_arbitrage_deals": arbitrage_deals_cnt,
            "reparation_installments_paid": reparation_installments_paid,
        },
        "v1_4_tools_stats": {
            "bilateral_war_hedges_issued": bilateral_hedges_cnt,
            "bond_credit_ins_issued": bond_credit_ins_cnt,
            "hedge_claims_paid": hedge_claims_paid,
            "reconstruction_tech_swaps": recon_swaps_cnt,
            "tech_sublicenses_sold": sublicenses_sold_cnt,
            "exile_restorations": exile_restorations_cnt,
            "diplomacy_4d_events_recorded": len(diplomacy_ledger.event_log),
        },
        "v2_1_derivatives_stats": {
            "long_forwards_signed": long_fwds_signed_cnt,
            "long_forwards_settled": long_fwds_settled_cnt,
            "cds_opened": cds_opened_cnt,
            "cds_transferred": cds_transferred_cnt,
            "sovereign_defaults_declared": sovereign_defaults_cnt,
            "options_opened": options_opened_cnt,
            "options_exercised": options_exercised_cnt,
        },
        "macro_leverage_metrics": compute_macro_leverage_report(
            weekly_rows=weekly_rows,
            master_entries=bus.master_entries,
            end_prices=_avg_world_prices(),
        ),
        "v2_fx_summary": (
            {
                "regime_mode": fx_regime,
                "fx_trades_count": fx_trades_cnt,
                "init_rates": fx_init_rates,
                "final_rates": fx_desk.rate_table(),
                "fx_conservation": list(fx_desk.verify_fx_conservation()),
            }
            if fx_desk is not None
            else None
        ),
        "final_sovereign_ratings": sovereign_ratings_map,
        "border_veins_end": [v.to_public_dict() for v in border_veins],
        "final_exchange_prices": exchange_prices,
        "diplomacy_messages_count": len(comms_rows),
        "comms_stats": comms_hub.summary_stats(),
        "monetary_policy_snapshot": policy_board.snapshot(),
        "tech_rd_completed": len(tech_eng.ip_records),
        "opportunities_accepted": opp_accepted_count,
        "weather_history": weather_log,
        "output_dir": str(out_dir),
    }
    (out_dir / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # 自动保存 checkpoint.pkl，随时支持 --resume-from <目录> --extra-weeks N 无缝续跑
    saved_events = list(getattr(ws.clock, "_events", []))
    try:
        if hasattr(ws.clock, "_events"):
            ws.clock._events = []
        ckpt_state = {
            "ws": ws, "bus": bus, "finance_dom": finance_dom, "tech_eng": tech_eng,
            "exchange_svc": exchange_svc, "military_svc": military_svc, "border_veins": border_veins,
            "bullion_pledged": bullion_pledged, "receipt_collateral": receipt_collateral,
            "futures_house": futures_house, "factoring_svc": factoring_svc, "talent_office": talent_office,
            "offtake_book": offtake_book, "reparation_book": reparation_book,
            "diplomacy_ledger": diplomacy_ledger, "comms_hub": comms_hub, "policy_board": policy_board,
            "hedge_desk": hedge_desk, "recon_desk": recon_desk, "restoration_office": restoration_office,
            "long_fwd_book": long_fwd_book, "cds_desk": cds_desk, "option_desk": option_desk,
            "fx_desk": fx_desk, "fx_init_rates": fx_init_rates, "bank_deposits": bank_deposits,
            "factions_state": factions_state, "exiled_log": exiled_log,
            "last_region_price": last_region_price, "exchange_prices": exchange_prices,
            "base_cpi_prices": base_cpi_prices, "current_weather": current_weather,
            "weather_log": weather_log, "pending_opps": pending_opps,
            "opp_accepted_count": opp_accepted_count, "in_transit_by_dest": in_transit_by_dest,
            "active_escorts": active_escorts, "diplomacy_inbox": diplomacy_inbox,
            "diplomacy_log": diplomacy_log, "actions_log": actions_log,
            "weekly_rows": weekly_rows, "war_log": war_log,
            "standing_war_ins": standing_war_ins, "standing_transit_ins": standing_transit_ins,
            "hub_recent_vol": hub_recent_vol, "sovereign_ratings_map": sovereign_ratings_map,
            "happiness_map": happiness_map, "last_war_week": last_war_week,
            "tx_seq": tx_seq, "mov_seq": mov_seq, "war_seq": war_seq,
            "futures_opened_cnt": futures_opened_cnt, "receipts_issued_cnt": receipts_issued_cnt,
            "factoring_deals_cnt": factoring_deals_cnt, "war_bonds_issued_cnt": war_bonds_issued_cnt,
            "talent_leases_cnt": talent_leases_cnt, "offtakes_signed_cnt": offtakes_signed_cnt,
            "offtake_deliveries_cnt": offtake_deliveries_cnt, "arbitrage_deals_cnt": arbitrage_deals_cnt,
            "reparation_installments_paid": reparation_installments_paid,
            "insurance_policies_cnt": insurance_policies_cnt, "insurance_claims_paid": insurance_claims_paid,
            "bilateral_hedges_cnt": bilateral_hedges_cnt, "bond_credit_ins_cnt": bond_credit_ins_cnt,
            "hedge_claims_paid": hedge_claims_paid, "recon_swaps_cnt": recon_swaps_cnt,
            "sublicenses_sold_cnt": sublicenses_sold_cnt, "exile_restorations_cnt": exile_restorations_cnt,
            "fx_trades_cnt": fx_trades_cnt, "long_fwds_signed_cnt": long_fwds_signed_cnt,
            "long_fwds_settled_cnt": long_fwds_settled_cnt, "cds_opened_cnt": cds_opened_cnt,
            "cds_transferred_cnt": cds_transferred_cnt, "sovereign_defaults_cnt": sovereign_defaults_cnt,
            "options_opened_cnt": options_opened_cnt, "options_exercised_cnt": options_exercised_cnt,
            "pending_shipments_meta": [pm for pm in pending_shipments_meta if not pm["mov"].completed],
            "rng_state": rng.getstate(), "completed_weeks": completed_weeks,
        }
        with (out_dir / "checkpoint.pkl").open("wb") as f_ck:
            pickle.dump(ckpt_state, f_ck)
        summary["checkpoint_path"] = str(out_dir / "checkpoint.pkl")
    finally:
        if hasattr(ws.clock, "_events"):
            ws.clock._events = saved_events

    if export_novel:
        jp, mp, _ = export_novel_dossier(out_dir)
        summary["novel_studio_outputs"] = {"dossier_json": str(jp), "chronicle_md": str(mp)}
    (out_dir / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Agora 12-Agent LLM 自主决策模拟器（默认 78 周）")
    parser.add_argument("--weeks", type=int, default=78, help="模拟总周数（默认 78 周 = 1.5 游戏年）")
    parser.add_argument("--mock", action="store_true", help="使用零费用离线 Mock 客户端测试全链路")
    parser.add_argument("--out", type=str, default=None, help="自定义输出目录")
    parser.add_argument("--preset", type=str, default=None, help="自定义预设 JSON 路径")
    parser.add_argument(
        "--enable-test-disputes",
        action="store_true",
        help="[AI_TEST_ONLY] 开启边境矿脉争端测试事件（仅用于测试缓解通用 LLM 和平主义倾向，真人局默认关闭）",
    )
    parser.add_argument(
        "--feature-tier",
        type=str,
        default="dlc",
        choices=["core", "advanced", "dlc", "custom"],
        help="功能分层模式：core（Layer1核心）/ advanced（Layer1+2）/ dlc（全三层，默认）/ custom（自定义混搭）",
    )
    parser.add_argument(
        "--enable-features",
        type=str,
        default="",
        help="custom 模式下逗号分隔的自选功能列表，如 public_war_bonds,multi_currency_fx_engine",
    )
    parser.add_argument(
        "--fx-regime",
        type=str,
        default="mixed",
        choices=["mixed", "macro_float", "pegged", "amm_pool"],
        help="v2.0 多货币汇率制度：mixed（按配置文件各币种独立）/ macro_float / pegged / amm_pool",
    )
    parser.add_argument(
        "--legacy-ambition",
        action="store_true",
        help="开启青史留名执政志向指令（鼓励战略创造力，绝不提及小说）",
    )
    parser.add_argument(
        "--export-novel-dossier",
        action="store_true",
        help="跑完后自动用 V2 Novel Studio 导出无主题史实档案(JSON+Markdown)",
    )
    parser.add_argument(
        "--resume-from",
        type=str,
        default=None,
        help="从指定旧模拟目录的 checkpoint.pkl 无缝接着往后跑",
    )
    parser.add_argument(
        "--extra-weeks",
        type=int,
        default=52,
        help="配合 --resume-from 使用：在原进度基础上继续往后跑多少周（默认 52 周）",
    )
    args = parser.parse_args()
    custom_list = [x.strip() for x in args.enable_features.split(",") if x.strip()]
    res = asyncio.run(
        run_llm_simulation(
            weeks=args.weeks,
            mock=args.mock,
            output_dir=Path(args.out) if args.out else None,
            preset_path=Path(args.preset) if args.preset else None,
            enable_test_disputes=args.enable_test_disputes,
            feature_tier=args.feature_tier,
            enable_features=custom_list,
            fx_regime=args.fx_regime,
            legacy_ambition=args.legacy_ambition,
            export_novel=args.export_novel_dossier,
            resume_from=Path(args.resume_from) if args.resume_from else None,
            extra_weeks=args.extra_weeks,
        )
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
