# Agora Engine（城邦广场）v2.1.1

**零第三方强依赖 · 浏览器/Pyodide 直接可跑 · 100% 复式守恒 · 全 JSON 双向实时协议 · 一键热更新的通用政治经济沙盒内核**

Agora 是一个纯 Python 标准库打造的城邦政治经济沙盒内核：规则与展示层彻底解耦，既可独立运行 12 国大模型自主演化，也可作为**嵌入式经济与金融内核**无缝植入任意外部策略游戏或浏览器前端（同时支持连续时钟与回合制“全员点击下一周”）。

## 核心设计哲学（Design Philosophy）

1. **现实中没有的，引擎里绝不造（反保姆主义）**：现实世界里没有任何一个国家能靠“开坛做法、向上天祈祷降下黄金和粮食”来度过危机——一切困难都只能靠地球上真实存在的经济、政治、外交与金融手段去解决。因此 Agora 坚持 **100% 复式守恒与零凭空救市**，系统绝不凭空发钱、不暗中锁血托底；透支国力就会真实面对通胀、紧缩、债务违约、汇率脱锚甚至战败流亡。
2. **工具是绝境里的“活路”，而不是刁难玩家的门槛**：提供丰富的外交、贸易、货币政策与金融衍生品工具（远期、期货、期权、CDS、仓单质押、技术换重建贷、转移支付等），不是为了炫技，而是让玩家与 AI 在既定的硬核规则下，依靠自己的政治、外交与金融手段去真正救自己。
3. **透明可信的“诚实内阁”（零门槛赋能，绝不替你做决定）**：内置旁路危机顾问（`CrisisAdvisor`）与极简工具效果速查卡（`TOOL_TOOLTIPS`）。玩家无需先读懂金融学教材，也不用担心工具是陷阱——遇到危机时内阁直接呈报多套零印钞合法组合方案，明码标价写清**能解什么急、要付什么代价**；采纳、微调或一意孤行驳回，决定权永远交还给玩家自己。

## 10 秒无缝升级与回滚（老用户不用重装）

- **方式一（嵌入自己项目推荐 · 一行 `pip` 增量升级/回滚）**：
  ```bash
  # 升级到 GitHub 最新版（零第三方依赖，不碰你自己的代码与配置）
  pip install --upgrade git+https://github.com/xingshen5826/agora.git

  # 锁定或秒回滚到任意历史版本
  pip install git+https://github.com/xingshen5826/agora.git@v2.1.0
  ```
- **方式二（本地文件夹用户 · 双击一键安全更新）**：
  - 双击根目录 **`更新Agora.bat`**（或运行 `python agora_updater.py`）打开图形窗口，支持联网检查更新、离线 ZIP 导入升级、自动备份到 `.backup/`、一键回滚与升级后内核自检。
  - **目录隔离约定**：请把你的自定义配方 JSON、货币表或桥接代码放在 **`custom/`** 目录中，更新器永远不会触碰 `custom/`、`.env` 与 `sim_outputs/`。
  - 每次版本差异与兼容性请见 [CHANGELOG.md](CHANGELOG.md)。

---

## v2.0.0 通用嵌入式底座（供外部游戏 / 浏览器前端直接接入）

1. **零第三方强依赖（纯 Python 标准库即开即跑）**
   - 复式总账（`PurePythonLedger`）与复合泊松精算分布已全部内置纯 Python 实现，无需 `pip install` 任何重型库即可直接跑在浏览器 Pyodide 或轻量后端（本地研究仍保留 `abcFinance` / `aggregate` 可选对照开关）。
2. **五大类全配方化商品引擎**（`agora_engine/core/catalog.py` + `presets/catalog_v2_default.json`）
   - 零代码新增商品与 Leontief 投入产出配方，自动注册进统一总账并按 `survival / industrial / luxury / precious_mineral / city_special` 五大原型自动路由数学公式。
3. **多货币与三模式外汇引擎**（`agora_engine/core/fx.py` + `presets/currencies_v2_default.json`）
   - 原生支持 ≥5 种自定义货币（默认内置 6 种 `GLD/CRN/MRC/IRN/GRN/ARC`，单币种时无缝退化兼容 v1.4），支持 `pegged`（固定锚定+储备枯竭脱锚）、`macro_float`（PPP+IRP+贸易顺逆差浮动）、`amm_pool`（恒定乘积做市池）按币种或全局自由切换，逐币种 100% 复式守恒。
4. **三层模块化 + 自定义混搭功能开关**（`agora_engine/core/features.py` + `presets/features_*.json`）
   - **Layer 1 核心层（常开）**：含复式总账、现货交易所、基础存贷、主权评级、常设保险、跨所套利、四维外交与基础配方；
   - **Layer 2 进阶层（可一键开关）** / **Layer 3 华尔街 DLC 层（可一键开关）**；
   - **Custom 自定义混搭模式**：`FeatureFlags.custom([...])` 或 `--feature-tier custom --enable-features ...`，可从 Layer 2/3 中像点菜一样自由勾选任意单个工具。
5. **双向实时 JSON 接入会话 + 双时间模式**（`agora_engine/core/browser_json.py` + `agora_engine/core/time_adapter.py`）
   - `AgoraEmbeddedSession` 支持外部项目实时同步数据（`ingest_external_state`）、提交 JSON 动作（`submit_action`）、拉取增量事件流（`pop_events`）与导出完整纯 JSON 快照（`export_snapshot`）；
   - `DualTimeController` 原生兼容**连续时钟（600标准秒=1周）**与**回合制“全员点击下一周”（就绪屏障 + 确定性五阶段清算）**。

### 零依赖一键自检（全部 9 项 v2.0 + v1.4 单元测试）

```bash
python -c "import tests.test_v2_universal as t2, tests.test_v14_tools as t14; t2.test_v2_catalog_recipes_and_archetype_routing(); t2.test_v2_fx_six_currencies_and_three_regimes(); t2.test_v2_feature_layers_and_browser_json_export(); t2.test_v2_zero_dep_bidirectional_and_dual_time(); t14.test_multilateral_diplomacy_4d_and_dependency(); t14.test_bilateral_war_hedge_and_joint_settlement(); t14.test_reconstruction_tech_swap_and_excluded_buyer(); t14.test_exile_restoration_with_overseas_deposit_and_debt_preservation(); t14.test_futures_convenience_yield_and_cpi_inflation(); print('ALL 9 V2.0 TESTS PASSED!')"
```

### 按难度/混搭/汇率模式运行 12 国沙盒

```bash
# 零费用 Mock 模式（支持 core / advanced / dlc / custom）
python run_llm_12polis.py --mock --weeks 78 --feature-tier dlc --fx-regime mixed --out sim_outputs/v2_demo
python run_llm_12polis.py --mock --weeks 78 --feature-tier custom --enable-features public_war_bonds,multi_currency_fx_engine
```

---

## 核心特性（v1.4 稳定闭环）

- **统一复式总账与守恒校验**：现金、债权债务、在途物资与人才独占严格守恒；银行存款负债与自有净权益彻底拆账。
- **五大比较优势城邦**：农业、科技、贸易、金融、军事各有专精，合作出于效率而非强制垄断。
- **7 大分级大宗商品 + 边境共享矿脉**：粮食 / 高阶粮 / 基建 / 军备 / 文化（幸福度→生产力加成）/ 黄金 / 燃料，配合 5 条跨界共享矿脉与季度天气周期。
- **华尔街级金融与博弈工具箱**（玩家/AI 均可直接调用）：
  - 主权信用评级（AAA–D）、CPI 实体物价指数、贸易/金融杠杆率指标；
  - 东西两大中央交易所、CCP 期货做市商（持有成本模型）、跨区套利；
  - 三方仓单质押、三方保理分销、战争债券、常设战争险/货运险、**双向战争风险对冲组合**；
  - 农业远期包销、科技顾问租借、**战后重建低息贷款换有限次技术再许可**；
  - **四维定向外交账本**（军事/商业/金融/科技独立分账 + 不对称贸易依赖度）、**4 国上限多极阵营**、**流亡政府动用海外存款买地复国**（完整继承原债，严禁洗债）。

---

## 3 分钟快速上手

### 1. 环境准备（Python 3.11+）

```bash
pip install -r requirements.txt
```

### 2. 零花钱 2 秒体验全功能 78 周沙盒（Mock 模式）

```bash
python run_llm_12polis.py --mock --weeks 78 --out sim_outputs/demo_mock
```

运行后可在 `sim_outputs/demo_mock/` 查看：
- `run_summary.json`：全图总财富倍数、CPI 通胀率、贸易/金融杠杆率、主权评级与守恒校验结果；
- `weekly.csv`：12 国 78 周完整资产负债表与资源快照；
- `master_ledger.csv`：每一笔资金、借贷与实物流转的统一复式总账。

### 3. 接入你自己的大模型 API 跑 12 国自主博弈（可选）

```bash
# 打开可视化窗口填入你自己的 DeepSeek / 通义千问等 API Key（自动生成本地 .env）
python setup_api_gui.py

# 启动 78 周 12 国大模型自主演化
python run_llm_12polis.py --weeks 78 --out sim_outputs/my_live_run
```

### 4. 运行单元测试

```bash
python -c "import tests.test_v14_tools as t; t.test_multilateral_diplomacy_4d_and_dependency(); t.test_bilateral_war_hedge_and_joint_settlement(); t.test_reconstruction_tech_swap_and_excluded_buyer(); t.test_exile_restoration_with_overseas_deposit_and_debt_preservation(); t.test_futures_convenience_yield_and_cpi_inflation(); print('ALL PASSED')"
```

---

## 开发者实用小工具（Developer Tools）

在开发 Agora 过程中沉淀出的**通用、零第三方依赖、可独立拿走复用**的开发者工具统一放在 [`tools/`](tools/README.md) 目录中，不仅适用于 Agora，也可直接嵌入你自己的其他游戏或 AI 模拟项目：

- **[`tools/llm_cost_saver/`](tools/llm_cost_saver/README.md) — 多 Agent LLM 模拟省钱插件（实测降本 35%–55%）**
  - 如果你在开发多 Agent 策略游戏或大模型模拟时按量付费成本偏高，可以直接使用此插件（兼容 OpenAI / 通义千问 DashScope / DeepSeek / 智谱等全部 OpenAI 兼容接口）：
  - 一站式集成 **隐式前缀缓存重排（命中率 45%–70%）+ 无损 JSON 状态瘦身 + 非关键回合关闭隐形思考链 + 强弱模型分层路由 + 空闲回合跳帧 + 人民币实时账本与预算熔断护栏**。
  - **10 秒先给 Prompt 做体检**：`python -m tools.llm_cost_saver --demo --cost 10.0`
  - **1 行代码接入**：在原 `OpenAI` / `AsyncOpenAI` 客户端外包一层 `CostSavingClient(...)` 即可。

---

## 目录结构

- `agora_engine/core/`：统一总账 `bus.py`、世界状态 `world_state.py`、15 条数学定价 `pricing.py`、四维外交 `diplomacy.py`、财政税收 `fiscal.py`、宏观杠杆指标 `telemetry.py`、数字地图 `world_map.py`
- `agora_engine/domains/`：农业/科技/贸易/金融/军事领域模块、大宗商品与矿脉 `commodities.py`、期货/保理/仓单 `derivatives.py`、实体机构 `institutions.py`、v1.4 组合工具箱 `v14_tools.py`
- `agora_engine/agents/`：多模型异步客户端 `llm_client.py`、信息隔离视角 `views.py`、天气与机遇 `world_events.py`
- `presets/`：多套可定制世界参数预设（默认 `world_12_balanced_v2.json`）
- `tests/`：v1.4 核心工具与经济学公式单元测试
- `run_llm_12polis.py`：12 城邦模拟主入口
- `setup_api_gui.py`：桌面 API 密钥配置工具
