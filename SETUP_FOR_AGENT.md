# SETUP_FOR_AGENT.md — Agora Engine v2.1.1 自动化部署、升级与验收手册

如果你是协助开发者将 **Agora Engine** 植入浏览器游戏或本地运行的 AI Agent，请按以下步骤执行：

## 0. 一键安装与后续无缝升级（无需重装）
- **推荐（嵌入外部项目作为标准 Python 包）**：
  ```bash
  # 首次安装或随时一键升级到最新版（纯 Python 零第三方依赖）
  python -m pip install --upgrade git+https://github.com/xingshen5826/agora.git

  # 锁定或一键回滚到指定版本（例如 v2.1.0）
  python -m pip install git+https://github.com/xingshen5826/agora.git@v2.1.0
  ```
- **如果是直接解压目录使用**：双击 `更新Agora.bat` 或运行 `python agora_updater.py --upgrade` 即可安全升级（自动备份到 `.backup/`，绝不覆盖 `.env` 与 `custom/`）；也可 `python agora_updater.py --rollback` 一键回滚。
- 升级前建议扫一眼 `CHANGELOG.md` 确认是否存在 Breaking Changes。

## 1. 环境要求
- **Python 3.11+**（核心引擎 **100% 纯 Python 标准库零第三方依赖**，可直接嵌入 Pyodide 浏览器 WASM 环境或轻量后端，无需安装任何第三方包即可运行全部经济/金融/外汇/配方/回合制逻辑！）
- 仅当需要调用外部大模型 API（DeepSeek / 通义千问等）跑 12-Agent 自主模拟时，才需安装 `openai` 与 `python-dotenv`：
```bash
python -m pip install -r requirements.txt
```

## 2. 一键零依赖自检（约 2 秒）
```bash
# Step A: 运行全部 9 项 v2.0 + v1.4 单元测试（零第三方依赖即可通过）
python -c "import tests.test_v2_universal as t2, tests.test_v14_tools as t14; t2.test_v2_catalog_recipes_and_archetype_routing(); t2.test_v2_fx_six_currencies_and_three_regimes(); t2.test_v2_feature_layers_and_browser_json_export(); t2.test_v2_zero_dep_bidirectional_and_dual_time(); t14.test_multilateral_diplomacy_4d_and_dependency(); t14.test_bilateral_war_hedge_and_joint_settlement(); t14.test_reconstruction_tech_swap_and_excluded_buyer(); t14.test_exile_restoration_with_overseas_deposit_and_debt_preservation(); t14.test_futures_convenience_yield_and_cpi_inflation(); print('ALL 9 V2.0 TESTS PASSED!')"

# Step B: 运行 10 周满血 DLC + 六币种外汇 Mock 沙盒
python run_llm_12polis.py --mock --weeks 10 --feature-tier dlc --fx-regime mixed --out sim_outputs/agent_verify_v2
```
检查 `sim_outputs/agent_verify_v2/run_summary.json` 中 `"conservation": [true, ...]` 与 `"fx_conservation": [true, ...]`，两者为 `true` 即表示环境与引擎 100% 就绪。

## 3. 浏览器前端 / 外部游戏嵌入式接入入口
- 双向实时会话：`agora_engine.core.browser_json.AgoraEmbeddedSession`（支持 `ingest_external_state`、`submit_action`、`mark_player_ready`、`advance_turn`、`pop_events`、`export_snapshot`）
- 双时间模式：`agora_engine.core.time_adapter.DualTimeController`（`turn_based` 全员点击下一周 / `continuous` 连续时钟）
- 三层 + 自定义混搭开关：`agora_engine.core.features.FeatureFlags`（`core_only` / `advanced` / `full_dlc` / `custom([...])`）
- 配方化商品表：`presets/catalog_v2_default.json`
- 六币种外汇表：`presets/currencies_v2_default.json`
