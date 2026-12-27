# SETUP_FOR_AGENT.md — Agora Engine 自动化环境安装与验收手册

如果你是协助用户运行 **Agora Engine** 的 AI Agent（或开发者），请严格按以下 4 步自动完成环境部署与自检：

## 1. 检查 Python 版本
需要 **Python 3.11+**（推荐 3.11–3.13）。

## 2. 创建独立虚拟环境并安装全部第三方依赖
```bash
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# macOS / Linux
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt
```

> **注意**：`abcFinance` 与 `aggregate` 为核心账本与精算依赖，`openai` 与 `python-dotenv` 为大模型客户端依赖，均已列在 `requirements.txt` 中，必须安装。

## 3. 运行零费用自动化自检（约 3 秒）
```bash
# Step A: 运行核心单元测试（v1.4 四大工具 + 期货持有成本 + CPI 指数）
.\.venv\Scripts\python.exe -c "import tests.test_v14_tools as t; t.test_multilateral_diplomacy_4d_and_dependency(); t.test_bilateral_war_hedge_and_joint_settlement(); t.test_reconstruction_tech_swap_and_excluded_buyer(); t.test_exile_restoration_with_overseas_deposit_and_debt_preservation(); t.test_futures_convenience_yield_and_cpi_inflation(); print('UNIT TESTS PASSED')"

# Step B: 运行 10 周全链路 Mock 沙盒（校验总账 100% 守恒与宏观杠杆输出）
.\.venv\Scripts\python.exe run_llm_12polis.py --mock --weeks 10 --out sim_outputs/agent_verify
```
若输出 `UNIT TESTS PASSED` 且 `sim_outputs/agent_verify/run_summary.json` 中 `"conservation": [true, ...]`，说明环境 100% 就绪。

## 4. （可选）接入真实大模型 API
请用户运行 `python setup_api_gui.py`（或复制 `.env.example` 为 `.env` 并填入自己的 API Key），然后运行：
```bash
.\.venv\Scripts\python.exe run_llm_12polis.py --weeks 78 --out sim_outputs/live_run
```
