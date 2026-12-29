# Changelog（版本更新日志）

本文件记录 **Agora Engine** 每次发布的变更内容与接口兼容性说明。  
如果你将 Agora 嵌入外部游戏或工具中，升级前只需扫一眼对应版本的 **Breaking Changes（破坏性变更）** 栏即可。

---

## [v2.1.5] - 2026-12-30
### 新增与研究（Added & Research）
- **城邦规模（N）适应性边界与 12 国角色配比压测框架（`agora_engine/core/scaling_benchmark.py` + `docs/城邦规模与角色配比指南.md`）**：完成 2 ~ 48 国（13 档位）与 12 国 6 种角色配比的 52 周实证压测，界定黄金甜点区（10–16 国）、单极垄断警戒区（5–9 国）、超大规模分层区（25+ 国）及 12 国三条结构红线。
- **多兵种全链路闭环（`world_state.py`、`metrics.py`、`military.py`）**：
  - `UnitTypeSpec` 新增可选实物维护 `upkeep_inputs: dict[str, float]`（军粮/饲草/弹药），`MilitaryService.pay_weekly_upkeep()` 同批次原子扣除金饷 + 实物并记录缺口 `assets_shortfall`；
  - 新增 `MilitaryService.recruit_unit(..., strict=True)` 一键原子募兵（扣钱+实物+人口+兵营容量，超支整笔拦截）；
  - `metrics.py` 的 `instant_combat_power` / `estimated_weekly_army_upkeep` 及 `resolve_war` 战损扣减（`apply_casualties`）全面贯通多兵种 `unit_roster`，杜绝兵力与编成脱节。
- **分成制实物纳贡（`agora_engine/core/transfers.py`、`browser_json.py`）**：`StandingTransferRule` 新增 `asset_share_of_available`，支持下属城镇按库存比例动态上缴实物贡赋。
- **核心设计哲学写入首页（`README.md`）**：正式确立“现实中没有的，引擎里绝不造（反保姆主义 + 透明内阁赋能）”第一公理。

### 破坏性变更（Breaking Changes）
- **无**（100% 向后兼容 `v2.1.0` ~ `v2.1.4`）。

---

## [v2.1.4] - 2026-12-29
### 修复（Fixed）
- **更新器白名单补全（`agora_updater.py`）**：将新增的 `tools/` 开发者工具目录纳入安全升级白名单 `ALLOWED_DIRS`，后续一键升级将自动同步 `tools/llm_cost_saver/` 等工具包。
- **旧版更新器过渡态自检兼容（`tests/test_v2_universal.py`）**：修复从 `v2.1.1` 旧版更新器首次升级时因本地尚无 `tools/` 目录导致自检报 `ModuleNotFoundError: No module named 'tools'` 的问题。

### 破坏性变更（Breaking Changes）
- **无**。

---

## [v2.1.3] - 2026-12-29
### 新增（Added）
- **零印钞转移支付与多层级政体纳贡/拨款模块（`agora_engine/core/transfers.py`）**：原生支持“公国都城 + 下属城镇”多层级隶属关系（`set_parent`、`realm_consolidated_summary`）、一次性与周期性非税收转移支付（下属城镇向都城按固定额/可用现金比例/实物定期纳贡 `tribute`，都城向边疆军镇或灾区拨款补贴 `fiscal_grant` / `defense_subsidy` / `disaster_relief`）、发送方保命现金底线与拖欠账本（`arrears`）。全程 100% 走 `SettlementBus` 守恒划转，零凭空印钞。
- **浏览器双向会话接入（`agora_engine/core/browser_json.py`）**：新增 `set_realm_parent`、`transfer_payment`、`create_standing_transfer` 三条 JSON 指令与 `get_realm_summary(capital_id)` 公国合并财务视图；回合制 `advance_turn()` 自动结算周期性纳贡与拨款。

### 破坏性变更（Breaking Changes）
- **无**（100% 向后兼容 `v2.1.2` / `v2.1.1` / `v2.0.0`）。

---

## [v2.1.2] - 2026-12-29
### 新增与优化（Added & Improved）
- **配方原生支持实物 + 现金 + 人口 + 副产物 + 指定用地原子结算（`agora_engine/core/catalog.py`）**：`ProductRecipe` 新增 `cash_input`、`cash_output`、`extra_outputs`、`population_cost`、`land_type`；`execute_recipe_production` 新增 `strict_batch_count=True` 全有或全无原子拦截模式，募兵/建房超支直接在内核单批次拦截，零扣款、零脏数据。
- **多兵种分档编成与维护/战力原生核算（`agora_engine/core/world_state.py`、`agora_engine/domains/military.py`）**：新增 `UnitTypeSpec`、`DomainParams.unit_specs` 与 `unit_roster`，原生支持任意自定义多兵种（如弓/盾/骑/砲四档）分档周维护费、战费、分账明细（`UpkeepReport.breakdown`）与总战力核算；未配置多兵种时 100% 向后兼容原有单一标量 `upkeep_per_troop_week`。
- **同类单一标量扩展（`LandAllocation.custom_land` & `DomainParams.asset_spoilage_overrides`）**：支持外部游戏扩展自定义用地类型（如 `port_land`、`mine_land`）及按商品独立的易腐损耗率覆盖。

### 破坏性变更（Breaking Changes）
- **无**（100% 向后兼容 `v2.1.1` / `v2.1.0` / `v2.0.0`）。

---

## [v2.1.1] - 2026-12-28
### 新增（Added）
- **零费用参数敏感性扫描与安全边界探测器（`agora_engine/core/sensitivity.py`）**：支持 OAT 单因素扰动弹性矩阵、龙卷风排行榜、通配符批量缩放（如 `initial_polises.*.tax_rate`）及安全运行区间探测，一键输出 JSON 与 Markdown 体检报告。
- **开发者实用小工具集与 LLM 省钱插件（`tools/llm_cost_saver/`）**：正式建立 `tools/` 开发者工具目录；首发零第三方依赖的独立多 Agent LLM 降本插件（前缀缓存优化、无损 JSON 瘦身、思考链控流、强弱模型分层路由、空闲跳帧、人民币预算熔断与 10 秒 Prompt 体检 CLI），实测降本 35%–55%，可直接复用于任意外部游戏或模拟项目。
- **旁路危机顾问、组合方案生成器与工具效果速查卡（`agora_engine/core/crisis_advisor.py`）**：严格无侵入只读诊断 5 类真实经济危机（拉弗过税/钱荒/主权债务/恶性通胀/银行挤兑），自动生成明码标价的零印钞组合方案包（支持玩家/AI 一键采纳或直接驳回一意孤行），并提供 12 项核心旋钮/金融工具的极简效果速查卡 JSON（`export_tool_tooltips`）供前端工具面板 `?` 提示使用。
- **零印钞主动货币政策旋钮（`agora_engine/core/monetary_policy.py`）**：新增基准政策利率偏移（`set_policy_rate`，-300~+800 bps）与法定存款准备金率（`set_reserve_ratio`，5%~60%），零资金创设、100% 复式守恒，同步传导至银行存款利率、对外贷款利率、可贷准备金上限、外汇 IRP 利率平价及浏览器 JSON 会话协议。
- **财政拉弗曲线与地图运费接回（`agora_engine/core/fiscal.py`、`run_llm_12polis.py`）**：引入 `laffer_compliance_factor` 体现过度征税反噬税基的真实经济规律（绝不后台凭空注资托底），并将 `trade_and_war.default_freight_per_unit` 正式接回不对称地图运费缩放。
- **标准 Python 包化（`pyproject.toml` + `agora_engine/__version__.py`）**：支持一行命令 `pip install --upgrade git+https://github.com/xingshen5826/agora.git` 增量更新，或通过 `@v2.1.1` 锁定/回滚任意历史版本，核心仍保持 100% 零第三方依赖。
- **内置零依赖一键更新器（`agora_updater.py` + `更新Agora.bat`）**：提供图形窗口与命令行双模式，支持联网检查 GitHub 最新版 / 离线 ZIP 安全导入、升级前自动备份到 `.backup/`、严格跳过 `.env` 与 `custom/` 目录、一键回滚与升级后内核自检。
- **目录隔离规范（`custom/`）**：明确 `agora_engine/` 为官方升级区，`custom/` 为用户自定义自留地。
- **按真实计费权重计算 Token 预算（`TokenUsageTracker.billable_credits`）**：缓存命中按 `0.2x`、非缓存输入按 `1.0x`、输出按 `3.0x` 折算，避免开启前缀缓存后因原始 token 数偏大导致模拟提前触发护栏。

### 破坏性变更（Breaking Changes）
- **无**（100% 向后兼容 `v2.1.0` 与 `v2.0.0` 全部公开接口）。

---

## [v2.1.0] - 2026-12-27
### 新增（Added）
- **四大金融衍生品体系补全**（`agora_engine/domains/cds_and_forwards.py`）：新增 12–24 周长期远期协议（`LongTermForwardBook`）、主权违约机制与裸 CDS 信用违约互换（`SovereignCDSDesk`，支持二级市场盯市转让与按比例理赔）、纯 Python Black-Scholes 欧式期权（`EuropeanOptionDesk`）。
- **四通道外交通讯中心**（`agora_engine/core/comms.py`）：支持全服公告（`public`）、阵营频道（`faction`）、2–5 国加密群聊（`group`）与双边私聊（`private`），并同步接入 `AgoraEmbeddedSession.export_comms_for`。
- **Novel Studio 历史编年史生成器**（`agora_engine/sdk/novel_studio.py`）：无主题世界观历史档案导出，支持按事件密度将 78 引擎周自适应映射为 20–50 叙事年。
- **无缝断点续跑（Checkpoint）**：模拟结束自动保存 `checkpoint.pkl`，支持 `--resume-from <目录> --extra-weeks N` 无缝续演。
- **玩家与 AI 通用金融工具说明书**（`docs/金融工具说明书.md`）。

### 破坏性变更（Breaking Changes）
- **无**（在 `v2.0.0` 基础上纯增量扩展；原有 `AgoraEmbeddedSession`、`DualTimeController`、`FeatureFlags`、`Catalog`、`FX` 接口全部保持兼容）。

---

## [v2.0.0] - 2026-12-26
### 新增（Added）
- **100% 零第三方依赖内核**：内置纯 Python 复式总账 `PurePythonLedger` 与复合泊松精算分布，无需 `pip install` 即可直接嵌入浏览器 Pyodide 或轻量后端。
- **五大类全配方化商品引擎**（`agora_engine/core/catalog.py` + `presets/catalog_v2_default.json`）。
- **多货币与三模式外汇引擎**（`agora_engine/core/fx.py` + `presets/currencies_v2_default.json`）：原生支持 6 币种与 `pegged / macro_float / amm_pool` 三种汇率制度。
- **三层模块化 + 自定义混搭功能开关**（`agora_engine/core/features.py`）：`core_only` / `advanced` / `full_dlc` / `custom([...])`。
- **双向实时浏览器 JSON 会话与双时间模式**（`agora_engine/core/browser_json.py` + `agora_engine/core/time_adapter.py`）：同时支持连续时钟与回合制“全员点击下一周”。

### 破坏性变更（Breaking Changes）
- 面向外部游戏接入的全新 V2 架构基线；V1 原有 12 国模拟脚本与账本接口仍保持兼容。
