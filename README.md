# Agora Engine（城邦广场）v1.4

**无界面可运行（Headless-First）· 100% 复式守恒 · 极度可定制的政治经济沙盒引擎**

Agora 是一个纯 Python 打造的城邦政治经济沙盒内核：规则与美术彻底解耦，所有城邦共用一本统一复式总账，原生内置 15 条经济学/精算定价公式与多方金融外交工具箱，支持自由定制世界预设，也支持 12 个独立大模型 Agent 自主结盟、贸易、金融博弈与战争演化。

---

## 核心特性（v1.4）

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

## 目录结构

- `agora_engine/core/`：统一总账 `bus.py`、世界状态 `world_state.py`、15 条数学定价 `pricing.py`、四维外交 `diplomacy.py`、财政税收 `fiscal.py`、宏观杠杆指标 `telemetry.py`、数字地图 `world_map.py`
- `agora_engine/domains/`：农业/科技/贸易/金融/军事领域模块、大宗商品与矿脉 `commodities.py`、期货/保理/仓单 `derivatives.py`、实体机构 `institutions.py`、v1.4 组合工具箱 `v14_tools.py`
- `agora_engine/agents/`：多模型异步客户端 `llm_client.py`、信息隔离视角 `views.py`、天气与机遇 `world_events.py`
- `presets/`：多套可定制世界参数预设（默认 `world_12_balanced_v2.json`）
- `tests/`：v1.4 核心工具与经济学公式单元测试
- `run_llm_12polis.py`：12 城邦模拟主入口
- `setup_api_gui.py`：桌面 API 密钥配置工具
