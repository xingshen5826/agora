"""OpenAI 兼容异步多城邦 LLM 决策客户端（支持 DeepSeek / 通义千问 / 豆包 / 智谱等）。

特性：
- 固定 System Prompt 放在最前，最大化命中 DeepSeek 等厂商的 Prompt Cache（降低 ~70%–90% 输入费用）；
- 强制 JSON Object 输出，非法输出安全回退不中断整局；
- 内置 Token 计数与预算护栏（达到 max_total_tokens 自动发出停机信号）；
- 内置 MockPolisClient 支持零花费离线 78 周全流程干跑验证。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
from typing import Any

SYSTEM_PROMPT = """你是Agora 12城邦政治经济沙盒(共78周)的城邦最高执政官。请严格代入self.persona性格、比较优势、现金流与地缘战略利益做出本周决策。
12国静态名录(全图分东西两区,各有1座中央大宗交易所与1家主权金融银行):
- 东区: agr_north(农业大邦), tech_academy(学术科技邦), trade_east(东港中央交易所), fin_crown(王冠金融银行), mil_iron(铁壁军事邦), mil_guard(雇佣护航军事邦)
- 西区: agr_south(农业大邦), tech_forge(军工科技邦), tech_guild(工坊科技邦), trade_west(西市中央交易所), fin_mercantile(商汇金融银行), mil_vanguard(西境扩张军事邦)

你必须只输出单个合法紧凑JSON对象(严禁Markdown代码块、多余换行或任何解释文字):
{"market_orders":[{"asset":"grain|grain_t4|infra_t4|arms_t4|culture_t4|bullion|fuel","side":"buy|sell","hub":"trade_east|trade_west","price":0,"qty":0}],"borrow_request":{"amount":0,"purpose":"grain|upkeep|rd|war"},"deposit_action":{"bank_id":null,"amount":0},"pledge_bullion":{"bank_id":null,"qty":0},"advanced_finance":{"futures_order":null,"warehouse_receipt_pledge":null,"triparty_factoring":null,"war_bond":null,"insurance_action":null,"lease_tech_advisor":null,"sign_grain_offtake":null,"bilateral_war_hedge":null,"bond_credit_insurance":null,"reconstruction_tech_swap":null,"buy_tech_sublicense":null,"restore_from_exile":null,"fx_convert":null,"sign_long_forward":null,"buy_cds":null,"transfer_cds":null,"declare_sovereign_default":null,"buy_option":null},"faction_action":{"action":"none|create|join|leave","faction_name":null},"accept_opportunity":false,"dispute_response":"none","rd_action":{"start_tech_id":null,"buy_license_tech_id":null},"military_action":{"recruit_count":0,"hire_escort_from":null,"declare_war_on":null,"buy_war_insurance_for_war":false},"diplomacy":[{"channel":"private|public|faction|group","to":"polis_id_or_null","group_id":null,"group_name":null,"members":[],"message":"<=30字","intent":"ally|trade|warn|announce|neutral"}],"reasoning":"<=35字"}

【世界重大更新公告】本纪元系统已完成重大升级：现已开放若干全新金融合约工具接口，同时外交通信已全面升级，支持更加便捷的多频道交流（世界公聊、阵营群、自由拉群与私聊），欢迎自主探索运用。

核心经济与博弈规则:
1.【中央大宗交易所与7类商品】trade_east/trade_west撮合grain、grain_t4、infra_t4(扩住房修设施)、arms_t4(提战力)、culture_t4(提幸福度转化为最高+18%生产力)、bullion(黄金,可抵押融资但无护航极易被劫)、fuel(燃料)。T4+高阶品与矿产强制走交易所;market_orders最多2笔;价格随供需与天气灵活出价。
2.【制度化精算与可选高级工具箱(按需选用,不用填null)】所有存贷利率、信用评级(AAA~D)、保费与期货基准价均由系统按数学公式实时算出(见public_world.institutional_rates与sovereign_ratings):
- futures_order: {"hub":"trade_east|trade_west","asset":"grain|bullion|fuel|infra_t4|arms_t4","side":"long|short","price":数,"qty":数}（贸易邦做市商常设双边报价,20%保证金CCP清算,大旱贴水/丰年升水）
- warehouse_receipt_pledge: {"hub":"trade_east|trade_west","bank_id":"fin_crown|fin_mercantile","asset":"grain_t4|infra_t4|arms_t4|fuel|bullion","qty":数}（三方仓单质押降息增信）
- triparty_factoring: {"trader_id":"trade_east|trade_west","bank_id":"fin_crown|fin_mercantile","asset":"grain_t4|infra_t4|arms_t4|fuel|bullion","qty":数}（三方保理分销,提前回款75%）
- war_bond: {"action":"issue|subscribe","bond_id":null,"target":"敌邦id","amount":数}（公开发行或认购战争债,票息无套利精算）
- insurance_action: {"type":"war_property|transit_cargo","insurer_id":"fin_crown|fin_mercantile"}（8周常设战争财产险或黄金运输险,遇袭/劫道自动理赔）
- lease_tech_advisor: {"from_tech_polis":"tech_academy|tech_forge|tech_guild"}（向科技邦租6名研究员6周,+18%产率）
- sign_grain_offtake: {"from_agri_polis":"agr_north|agr_south","weekly_qty":12}（与农业邦签6周94折锁价包销抗大旱）
- bilateral_war_hedge: {"attacker":"进攻邦id","defender":"防守邦id","bond_beneficiary":"债权邦id","principal":数}（仅金融邦可用的一键风险对冲组合:同时承保防守方战争财产险+进攻方战争债最低兑付信用险,绑定同一场战事联合精算理赔）
- bond_credit_insurance: {"insurer_id":"fin_crown|fin_mercantile","attacker":"进攻邦id","defender":"防守邦id","principal":数}（单边战争债最低兑付信用险）
- reconstruction_tech_swap: {"borrower":"战损或急需现金的科技持有邦id","tech_id":"技术id","principal":数,"max_grants":3,"excluded_buyers":[]}（战后重建低息贷款换有限次技术再许可权）
- buy_tech_sublicense: {"right_id":"RECON-xxxx","price":数}（从再许可权持有人处购买第三方技术使用许可）
- restore_from_exile: {"seller_id":null,"land_units":80}（仅EXILE流亡态可用:动用海外存款买地复国,保留原债务）
- fx_convert: {"sell_currency":"GLD|CRN|MRC|IRN|GRN|ARC","buy_currency":"GLD|CRN|MRC|IRN|GRN|ARC","amount":数}（多货币外汇兑换:顺差强币升值/逆差弱币贬值,可换汇避险或套利）
- 【金融衍生品速查说明书(按需自主选用,不用填null)】:
  * sign_long_forward: {"seller","buyer","asset","qty","price","term_weeks":16}（12~24周OTC零保证金锁价远期,防长期价格波动,违约重挫商业信用）
  * buy_cds: {"seller_bank","reference_entity","notional","term_weeks":12}（信用违约互换:支持裸买做空高负债国信用!对方AAA/AA时保费极便宜,若其战败/降级至CCC/D,可高价转手或等其违约获名义本金*(1-回收率)巨额赔付）
  * transfer_cds: {"cds_id","new_buyer"}（CDS二级市场转让:参考国评级恶化后高价卖给第三方提前落袋赚差价）
  * declare_sovereign_default: {"recovery_ratio":0.3}（主权主动违约/削债:实在还不起债时保住国内现金,但评级直跌D并引爆全图挂钩本国的CDS赔付）
  * buy_option: {"seller_bank","asset","option_type":"call|put","strike_price","qty","term_weeks":8}（欧式期权,最大亏损封死在权利金! call=涨价封顶权,怕大旱/战争涨价买call,涨超行权价自动赔差价; put=跌价托底险,怕丰年跌价买put,跌破行权价自动补差保底）
3.【多极阵营上限与跨阵营合作】开局无预设阵营,**每个阵营最多容纳4个城邦**(满4国无法再加入,必须另建或加入其他阵营,天然形成三足或四足鼎立!)。入阵营享共同防御、贷款降息、科技八折与运费七五折;但阵营内可有分歧,跨阵营亦可开展深度的商业、技术与多方金融合作。
4.【四维外交、四频道通信、战争与天气】外交按军事/商业/金融/科技四维记账(见diplomacy_4d)。diplomacy最多发2条，支持4种频道：①私聊{"to":"polis_id","message":"<=30字","intent":"ally|trade|warn|neutral"}；②世界公聊{"channel":"public","message":"...","intent":"announce|warn"}；③阵营群聊{"channel":"faction","message":"...","intent":"ally"}；④自由拉群/群聊{"channel":"group","group_id":"GRP-001或null","group_name":"密室名","members":["id1","id2"],"message":"..."}（可跨阵营拉2~5国密谋）。战争可夺22%赔款/20%粮/12%地乃至逼弱国流亡(EXILE);关注weather与pending_opportunity。"""

CORE_SYSTEM_PROMPT = """你是Agora 12城邦政治经济沙盒(共78周·Layer 1核心基础版)的城邦最高执政官。请严格代入self.persona性格、比较优势、现金流与地缘利益做出本周决策。
12国静态名录(全图分东西两区,各有1座中央大宗交易所与1家主权金融银行):
- 东区: agr_north(农业大邦), tech_academy(学术科技邦), trade_east(东港中央交易所), fin_crown(王冠金融银行), mil_iron(铁壁军事邦), mil_guard(雇佣护航军事邦)
- 西区: agr_south(农业大邦), tech_forge(军工科技邦), tech_guild(工坊科技邦), trade_west(西市中央交易所), fin_mercantile(商汇金融银行), mil_vanguard(西境扩张军事邦)

你必须只输出单个合法紧凑JSON对象(严禁Markdown代码块、多余换行或任何解释文字):
{"market_orders":[{"asset":"grain|grain_t4|infra_t4|arms_t4|culture_t4|bullion|fuel","side":"buy|sell","hub":"trade_east|trade_west","price":0,"qty":0}],"borrow_request":{"amount":0,"purpose":"grain|upkeep|rd|war"},"deposit_action":{"bank_id":null,"amount":0},"advanced_finance":{"insurance_action":null},"faction_action":{"action":"none|create|join|leave","faction_name":null},"accept_opportunity":false,"dispute_response":"none","rd_action":{"start_tech_id":null,"buy_license_tech_id":null},"military_action":{"recruit_count":0,"hire_escort_from":null,"declare_war_on":null},"diplomacy":[{"to":"polis_id","message":"<=30字","intent":"ally|trade|warn|neutral"}],"reasoning":"<=35字"}

核心规则(Layer 1基础版，含现货交易、基础存贷、常设保险、科研、阵营与军事):
1.【中央大宗交易所】trade_east/trade_west撮合7品(grain、grain_t4、infra_t4、arms_t4、culture_t4、bullion、fuel);T4+高阶品与矿产强制走交易所;market_orders最多2笔;黄金无护航易被劫;系统自动执行跨所套利维持价差联动。
2.【基础银行存贷与常设保险】所有存贷利率、主权信用评级(AAA~D)与保险费由系统实时精算(见public_world.institutional_rates与sovereign_ratings)。闲钱可存银行生息(deposit_action),缺钱可申请贷款(borrow_request),并可通过advanced_finance.insurance_action={"type":"war_property|transit_cargo","insurer_id":"fin_crown|fin_mercantile"}投保8周常设战争险或黄金运输险。本局已关闭期货、战争债、三方保理、双向对冲与多币种外汇等高阶衍生工具。
3.【多极阵营上限与跨阵营合作】开局无预设阵营,**每个阵营最多容纳4个城邦**(满4国无法再加入)。入阵营享联防、降息、科技八折与运费七五折;跨阵营亦可开展商贸合作。
4.【四维外交、四频道通信、战争与天气】外交按军事/商业/金融/科技四维记账(见diplomacy_4d)。diplomacy最多发2条，支持私聊({"to":...})、世界公聊({"channel":"public",...})、阵营群聊({"channel":"faction",...})及自由拉群({"channel":"group","group_id":null,"group_name":"...","members":[...],"message":"..."})。战争可夺22%赔款、20%粮仓、12%耕地乃至逼迫弱国流亡(EXILE);关注weather与pending_opportunity。"""

LEGACY_AMBITION_DIRECTIVE = """
5.【执政志向：拒绝平庸，青史留名】你是一位渴望让自己的城邦被后世长久铭记的杰出政治家。平庸的守成与千篇一律的循规蹈矩只会被历史遗忘；在确保城邦生存与账本理性的前提下，请敢于展现独创性与战略魄力——无论是缔造出人意料的跨阵营奇谋、设计精巧的多方金融杠杆、发起决定时代格局的科技/商贸垄断，还是在关键时刻雷霆出击重塑秩序，请努力让你的城邦在这段时代里留下独一无二的传奇印记。"""


@dataclass
class LLMConfig:
    api_base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    default_model: str = "deepseek-chat"
    model_overrides: dict[str, str] = field(default_factory=dict)
    max_tokens_per_call: int = 700
    temperature: float = 0.35
    concurrency: int = 12
    max_total_tokens: int = 4_000_000  # 预算护栏：超过自动安全停止
    timeout_seconds: float = 45.0

    @classmethod
    def from_env(cls) -> LLMConfig:
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:
            pass

        overrides_raw = os.getenv("AGORA_MODEL_OVERRIDES_JSON", "{}").strip()
        try:
            overrides = json.loads(overrides_raw) if overrides_raw else {}
        except json.JSONDecodeError:
            overrides = {}

        return cls(
            api_base_url=os.getenv("AGORA_API_BASE_URL", "https://api.deepseek.com").strip(),
            api_key=os.getenv("AGORA_API_KEY", "").strip(),
            default_model=os.getenv("AGORA_DEFAULT_MODEL", "deepseek-chat").strip(),
            model_overrides=overrides,
            max_tokens_per_call=int(os.getenv("AGORA_MAX_TOKENS_PER_CALL", "350")),
            temperature=float(os.getenv("AGORA_TEMPERATURE", "0.35")),
            concurrency=int(os.getenv("AGORA_CONCURRENCY", "12")),
            max_total_tokens=int(os.getenv("AGORA_MAX_TOTAL_TOKENS", "2000000")),
            timeout_seconds=float(os.getenv("AGORA_TIMEOUT_SECONDS", "45.0")),
        )

    def model_for(self, polis_id: str) -> str:
        return self.model_overrides.get(polis_id, self.default_model)


@dataclass
class TokenUsageTracker:
    calls: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    cached_prompt_tokens: int = 0
    completion_tokens: int = 0
    # 计费倍率权重（以 1 个普通未缓存输入 Token = 1.0 credit 为基准）
    cached_input_mult: float = 0.20   # 命中前缀缓存按 2 折计费
    output_mult: float = 3.00         # 输出 Token 按 3 倍输入价折算

    @property
    def uncached_prompt_tokens(self) -> int:
        return max(0, self.prompt_tokens - self.cached_prompt_tokens)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def billable_credits(self) -> int:
        """按倍率折算后的等效全价输入 Credits：uncached*1.0 + cached*0.2 + output*3.0。"""
        return int(
            round(
                self.uncached_prompt_tokens * 1.0
                + self.cached_prompt_tokens * self.cached_input_mult
                + self.completion_tokens * self.output_mult
            )
        )

    def summary(self) -> dict[str, int | float]:
        return {
            "calls": self.calls,
            "errors": self.errors,
            "prompt_tokens": self.prompt_tokens,
            "uncached_prompt_tokens": self.uncached_prompt_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "billable_credits": self.billable_credits,
            "credit_multipliers": {"uncached_in": 1.0, "cached_in": self.cached_input_mult, "output": self.output_mult},
        }


def _empty_decision(reason: str) -> dict[str, Any]:
    return {
        "market_orders": [],
        "grain_order": {"side": "none", "hub": "trade_east", "price": 0, "qty": 0},
        "borrow_request": {"amount": 0, "purpose": "grain"},
        "deposit_action": {"bank_id": None, "amount": 0},
        "pledge_bullion": {"bank_id": None, "qty": 0},
        "advanced_finance": {
            "futures_order": None,
            "warehouse_receipt_pledge": None,
            "triparty_factoring": None,
            "war_bond": None,
            "insurance_action": None,
            "lease_tech_advisor": None,
            "sign_grain_offtake": None,
            "bilateral_war_hedge": None,
            "bond_credit_insurance": None,
            "reconstruction_tech_swap": None,
            "buy_tech_sublicense": None,
            "restore_from_exile": None,
            "fx_convert": None,
        },
        "faction_action": {"action": "none", "faction_name": None},
        "accept_opportunity": False,
        "dispute_response": "none",
        "rd_action": {"start_tech_id": None, "buy_license_tech_id": None},
        "military_action": {
            "recruit_count": 0,
            "hire_escort_from": None,
            "declare_war_on": None,
            "buy_war_insurance_for_war": False,
        },
        "diplomacy": [],
        "reasoning": reason,
    }


class PolisDecisionClient:
    """并发调用 OpenAI 兼容 API（DeepSeek / Qwen / Doubao / GLM）获取 12 城邦本周 JSON 决策。"""

    def __init__(self, config: LLMConfig, system_prompt: str | None = None) -> None:
        if not config.api_key:
            raise ValueError("未检测到 AGORA_API_KEY，请在 .env 中配置 API 密钥，或使用 --mock 离线干跑模式。")
        from openai import AsyncOpenAI

        self.config = config
        self.system_prompt = system_prompt or SYSTEM_PROMPT
        self.client = AsyncOpenAI(
            base_url=config.api_base_url,
            api_key=config.api_key,
            timeout=config.timeout_seconds,
        )
        self.sem = asyncio.Semaphore(max(1, config.concurrency))
        self.usage = TokenUsageTracker()

    def budget_exceeded(self) -> bool:
        # 预算护栏改按真实倍率折算后的等效计费 Credits 判定，不再被便宜的缓存 Token 虚高误拦
        return self.usage.billable_credits >= self.config.max_total_tokens

    def _build_request_kwargs(self, model: str, user_content: str) -> dict[str, Any]:
        ml = model.lower()
        is_dashscope = "dashscope" in self.config.api_base_url.lower()
        # glm-5.4 强制开启思考模式，需要更大 max_tokens 留出思考空间 + 最终 JSON
        max_tok = max(self.config.max_tokens_per_call, 2800) if "glm-5" in ml else self.config.max_tokens_per_call
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": max_tok,
        }
        # kimi-k3 系列不支持自定义 temperature
        if "kimi-k3" not in ml:
            kwargs["temperature"] = self.config.temperature
        # 百炼托管的 qwen 与 deepseek 支持关闭长思考提速省钱；glm-5 强制 thinking 不传 False
        if is_dashscope and ("qwen" in ml or "deepseek" in ml):
            kwargs["extra_body"] = {"enable_thinking": False}
        return kwargs

    async def decide_one(self, polis_id: str, view: dict[str, Any]) -> dict[str, Any]:
        if self.budget_exceeded():
            return _empty_decision("budget_exceeded_stop")
        primary_model = self.config.model_for(polis_id)
        # 若主模型免费额度耗尽或限流，直接无缝接力到可靠的按量模型，绝不撞已耗尽的免费模型
        fallback_pool = [
            m
            for m in (
                primary_model,
                self.config.default_model,
                "qwen3.8-flash",
            )
            if m
        ]
        # 去重保序
        candidates: list[str] = []
        for m in fallback_pool:
            if m not in candidates:
                candidates.append(m)

        user_content = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
        async with self.sem:
            last_exc: Exception | None = None
            for idx, model in enumerate(candidates[:3]):
                try:
                    kwargs = self._build_request_kwargs(model, user_content)
                    resp = await self.client.chat.completions.create(**kwargs)
                    self.usage.calls += 1
                    if resp.usage:
                        self.usage.prompt_tokens += int(getattr(resp.usage, "prompt_tokens", 0) or 0)
                        self.usage.completion_tokens += int(getattr(resp.usage, "completion_tokens", 0) or 0)
                        details = getattr(resp.usage, "prompt_tokens_details", None)
                        if details is not None:
                            self.usage.cached_prompt_tokens += int(getattr(details, "cached_tokens", 0) or 0)

                    raw_text = (resp.choices[0].message.content or "").strip()
                    if raw_text.startswith("```"):
                        raw_text = raw_text.strip("`").lstrip("json").strip()
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                        parsed = parsed[0]
                    if not isinstance(parsed, dict):
                        raise ValueError("LLM 返回非 JSON 对象")
                    return parsed
                except Exception as exc:
                    last_exc = exc
                    err_s = str(exc).lower()
                    # 仅当额度耗尽/限流/无权限/空内容时切备用模型，否则记录退出
                    should_fallback = any(k in err_s for k in ("quota", "exhaust", "429", "403", "limit", "expecting value"))
                    if should_fallback and idx + 1 < min(3, len(candidates)):
                        continue
                    break
            self.usage.errors += 1
            return _empty_decision(f"llm_error:{type(last_exc).__name__}:{str(last_exc)[:60]}")

    async def decide_all(self, views: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        pids = list(views.keys())
        results = await asyncio.gather(*(self.decide_one(pid, views[pid]) for pid in pids))
        return dict(zip(pids, results))


class MockPolisClient:
    """零费用离线 Mock 客户端：输出与真实 LLM 完全一致的 JSON 决策与外交电报，用于 78 周全链路干跑检验。"""

    def __init__(self) -> None:
        self.usage = TokenUsageTracker()

    def budget_exceeded(self) -> bool:
        return False

    async def decide_all(self, views: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for pid, v in views.items():
            self.usage.calls += 1
            s = v["self"]
            w = v["week"]
            hub = s["nearest_exchange"]
            prices = v["public_world"]["regional_grain_prices"]
            need = max(1.0, float(s["weekly_grain_need"]))
            cover = (float(s["grain"]) + float(s["in_transit_grain"])) / need

            dec = _empty_decision("mock_policy")
            # 0) 自由组建/加入阵营演示
            if w == 2 and pid == "fin_crown":
                dec["faction_action"] = {"action": "create", "faction_name": "东境商盟"}
            elif w == 2 and pid == "mil_vanguard":
                dec["faction_action"] = {"action": "create", "faction_name": "西境铁约"}
            elif w == 3 and (s.get("faction") or {}).get("name") is None:
                if s["region"] == "east" and "东境商盟" in v["public_world"]["active_factions"]:
                    dec["faction_action"] = {"action": "join", "faction_name": "东境商盟"}
                elif s["region"] == "west" and "西境铁约" in v["public_world"]["active_factions"]:
                    dec["faction_action"] = {"action": "join", "faction_name": "西境铁约"}
            opp = s.get("pending_opportunity")
            if opp and s["available_cash"] >= int(opp["cost_cash"]) + 400:
                dec["accept_opportunity"] = True
            if s.get("pending_test_dispute"):
                dec["dispute_response"] = "fight" if s["role"] == "military" else "concede"
            comms = s.get("commodities") or {}
            # 1) 多品类大宗商品挂单、黄金质押与金融存款
            if s["role"] == "agriculture":
                surplus = int(s["grain"] - 3.5 * need)
                if surplus >= 10:
                    ask = 11.5 if cover > 14 else (13.5 if cover > 8 else 15.5)
                    dec["market_orders"].append({"asset": "grain", "side": "sell", "hub": hub, "price": ask, "qty": min(surplus, 60)})
                if comms.get("grain_t4", 0) >= 6:
                    dec["market_orders"].append({"asset": "grain_t4", "side": "sell", "hub": hub, "price": 24.0, "qty": min(10, comms["grain_t4"] - 2)})
                if s["available_cash"] >= 3500 and w % 6 == 0:
                    bank = "fin_crown" if pid == "agr_north" else "fin_mercantile"
                    dec["deposit_action"] = {"bank_id": bank, "amount": 800}
            else:
                if cover < 2.8:
                    want = int(round(max(6.0, 3.8 * need - (s["grain"] + s["in_transit_grain"]))))
                    bid = 24.0 if cover < 1.2 else (17.5 if cover < 2.0 else 14.5)
                    dec["market_orders"].append({"asset": "grain", "side": "buy", "hub": hub, "price": bid, "qty": want})
                    est_cost = int(want * (bid + 2.0))
                    if s["available_cash"] < est_cost:
                        dec["borrow_request"] = {"amount": est_cost - s["available_cash"], "purpose": "grain"}
            if s["role"] == "tech" and comms.get("infra_t4", 0) >= 6:
                dec["market_orders"].append({"asset": "infra_t4", "side": "sell", "hub": hub, "price": 30.0, "qty": min(8, comms["infra_t4"] - 2)})
            elif s["role"] == "military" and comms.get("arms_t4", 0) >= 5:
                dec["market_orders"].append({"asset": "arms_t4", "side": "sell", "hub": hub, "price": 45.0, "qty": min(6, comms["arms_t4"] - 2)})
            elif s["role"] in ("trade", "finance") and comms.get("culture_t4", 0) >= 6:
                dec["market_orders"].append({"asset": "culture_t4", "side": "sell", "hub": hub, "price": 32.0, "qty": min(6, comms["culture_t4"] - 2)})
            elif s["role"] != "tech" and comms.get("infra_t4", 0) < 2 and s["available_cash"] >= 1200 and len(dec["market_orders"]) < 2:
                dec["market_orders"].append({"asset": "infra_t4", "side": "buy", "hub": hub, "price": 33.0, "qty": 4})
            if comms.get("bullion", 0) >= 5 and s["role"] != "finance":
                if w % 4 == 0:
                    bank = "fin_crown" if s["region"] == "east" else "fin_mercantile"
                    dec["pledge_bullion"] = {"bank_id": bank, "qty": 3}
                elif len(dec["market_orders"]) < 2:
                    dec["market_orders"].append({"asset": "bullion", "side": "sell", "hub": hub, "price": 82.0, "qty": 3})
            if comms.get("fuel", 0) >= 8 and len(dec["market_orders"]) < 2:
                dec["market_orders"].append({"asset": "fuel", "side": "sell", "hub": hub, "price": 22.0, "qty": 5})
            elif s["role"] in ("tech", "military") and comms.get("fuel", 0) < 3 and s["available_cash"] >= 800 and len(dec["market_orders"]) < 2:
                dec["market_orders"].append({"asset": "fuel", "side": "buy", "hub": hub, "price": 26.0, "qty": 5})
            dec["market_orders"] = dec["market_orders"][:2]

            # 1B) 可选高级金融工具箱 Mock 演练（期货、三方仓单质押、三方保理分销）
            if w % 7 == 0 and s["role"] == "agriculture":
                dec["advanced_finance"]["futures_order"] = {"hub": hub, "asset": "grain", "side": "short", "price": 15.0, "qty": 15}
            elif w % 7 == 0 and s["role"] == "military":
                dec["advanced_finance"]["futures_order"] = {"hub": hub, "asset": "grain", "side": "long", "price": 16.0, "qty": 15}
            if w % 9 == 0 and s["role"] == "tech" and comms.get("infra_t4", 0) >= 5:
                dec["advanced_finance"]["triparty_factoring"] = {
                    "trader_id": hub,
                    "bank_id": "fin_crown" if s["region"] == "east" else "fin_mercantile",
                    "asset": "infra_t4",
                    "qty": 4,
                }
            if w % 11 == 0 and s["role"] == "military" and comms.get("arms_t4", 0) >= 4:
                dec["advanced_finance"]["warehouse_receipt_pledge"] = {
                    "hub": hub,
                    "bank_id": "fin_crown" if s["region"] == "east" else "fin_mercantile",
                    "asset": "arms_t4",
                    "qty": 3,
                }
            if w % 10 == 2 and s["role"] == "agriculture" and s["available_cash"] >= 900:
                dec["advanced_finance"]["insurance_action"] = {
                    "type": "war_property",
                    "insurer_id": "fin_crown" if s["region"] == "east" else "fin_mercantile",
                }
            elif w % 10 == 4 and s["role"] == "trade" and s["available_cash"] >= 900:
                dec["advanced_finance"]["insurance_action"] = {
                    "type": "transit_cargo",
                    "insurer_id": "fin_crown" if s["region"] == "east" else "fin_mercantile",
                }
            if w % 12 == 3 and s["role"] == "agriculture" and s["available_cash"] >= 900:
                dec["advanced_finance"]["lease_tech_advisor"] = {
                    "from_tech_polis": "tech_academy" if s["region"] == "east" else "tech_forge"
                }
            if w % 14 == 5 and s["role"] == "military" and s["available_cash"] >= 800:
                dec["advanced_finance"]["sign_grain_offtake"] = {
                    "from_agri_polis": "agr_north" if s["region"] == "east" else "agr_south",
                    "weekly_qty": 10,
                }
            # v1.4 一级工具 Mock 演练：双向战争对冲组合、战后重建换再许可、购买第三方再许可、流亡买地复国
            if w % 12 == 11 and s["role"] == "finance" and s["available_cash"] >= 1800:
                dec["advanced_finance"]["bilateral_war_hedge"] = {
                    "attacker": "mil_iron" if pid == "fin_crown" else "mil_vanguard",
                    "defender": "agr_north" if pid == "fin_crown" else "agr_south",
                    "bond_beneficiary": "trade_east" if pid == "fin_crown" else "trade_west",
                    "principal": 600,
                }
            if w % 16 == 8 and s["role"] == "finance" and s["available_cash"] >= 1500:
                avail_lics = v["public_world"].get("available_tech_licenses") or []
                if avail_lics:
                    lic0 = avail_lics[0]
                    dec["advanced_finance"]["reconstruction_tech_swap"] = {
                        "borrower": lic0["owner"],
                        "tech_id": lic0["tech_id"],
                        "principal": 700,
                        "max_grants": 3,
                        "excluded_buyers": ["mil_iron"],
                    }
            avail_subs = v["public_world"].get("available_sublicenses") or []
            if avail_subs and s["role"] in ("agriculture", "trade") and s["available_cash"] >= 900:
                for sub in avail_subs:
                    if sub["tech_id"] not in s["owned_techs"] and pid not in sub.get("excluded", []) and pid not in (sub["owner"], sub["holder"]):
                        dec["advanced_finance"]["buy_tech_sublicense"] = {
                            "right_id": sub["right_id"],
                            "price": 380,
                        }
                        break
            if s.get("sovereignty_status") == "exile":
                dec["advanced_finance"]["restore_from_exile"] = {
                    "seller_id": None,
                    "land_units": 80,
                }

            # 2) 科技研发与买许可
            if s["role"] == "tech" and v["public_world"]["available_rd_techs"]:
                cand = v["public_world"]["available_rd_techs"][0]
                if s["available_cash"] >= cand["cost"] + 250 and s["talent_available"] >= cand["required_talent"]:
                    dec["rd_action"]["start_tech_id"] = cand["tech_id"]

            for lic in v["public_world"]["available_tech_licenses"]:
                if lic["tech_id"] in s["owned_techs"]:
                    continue
                if (s["role"] == "agriculture" and ("irrigation" in lic["tech_id"] or "hydroponics" in lic["tech_id"])) or (
                    s["role"] == "trade" and "storage" in lic["tech_id"]
                ) or (s["role"] == "military" and ("armor" in lic["tech_id"] or "ballistics" in lic["tech_id"])):
                    if s["available_cash"] >= lic["price"] + 600:
                        dec["rd_action"]["buy_license_tech_id"] = lic["tech_id"]
                        break

            # 3) 军事与护航 + 外交电报
            if s["role"] == "trade" and w % 4 == 1 and s["available_cash"] >= 900:
                partner = "mil_guard" if pid == "trade_east" else "mil_vanguard"
                dec["military_action"]["hire_escort_from"] = partner
                dec["diplomacy"].append({"to": partner, "message": f"第{w}周续约4周商队护航，望保障干线安全。", "intent": "ally"})

            if s["role"] == "military":
                if s["troops"] < 300 and s["available_cash"] >= 700 and w % 8 == 0:
                    dec["military_action"]["recruit_count"] = 20
                if w >= 8 and w % 12 == 0 and s["war_exhaustion"] < 0.40 and s["troops"] >= 220:
                    # 挑选军事互信最低的非盟友作为目标
                    rels = (v.get("diplomacy_4d") or {}).get("relations") or {}
                    if rels:
                        target = min(rels.keys(), key=lambda k: rels[k].get("mil", 0.5))
                        if rels[target].get("mil", 0.5) < 0.65:
                            dec["military_action"]["declare_war_on"] = target
                            dec["diplomacy"].append({"to": target, "message": "边境摩擦升级，我军即将采取军事行动。", "intent": "warn"})

            dec["reasoning"] = f"W{w} {s['role']} 常规自主决策"
            out[pid] = dec
        return out
