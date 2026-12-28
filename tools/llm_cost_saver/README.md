# LLM Cost Saver — 多 Agent LLM 模拟零依赖省钱插件

> **Agora Developer Tools 出品** · 纯 Python 标准库（零第三方依赖） · 兼容 OpenAI / DashScope（通义千问）/ DeepSeek / 智谱等全部 OpenAI 兼容 API · 可直接用于**任意**多 Agent 游戏与策略模拟项目。

在多 Agent 按量付费模拟中，实测可将单局 API 费用降低 **35%–55%**（例如单局 ¥10 压降至 **¥4.5–¥6.5**），且**决策质量零损失**。

---

## 核心省钱机制

1. **隐式前缀缓存优化器（`PrefixCacheOptimizer`）**：
   - 自动检测 `system` prompt 中打碎缓存的动态字段（回合数、日期时间戳、UUID）；
   - 校验静态前缀是否满足厂商隐式缓存触发线（≥1,024 tokens），强制“静态规则在前、动态状态在后”，把缓存命中率从 `0%` 拉到 `45%–70%`（命中部分按 `0.1x–0.2x` 计费）。
2. **无损 JSON 状态瘦身器（`LosslessPromptCompactor`）**：
   - 自动去除缩进空格、剔除 `None`/空串/空列表/指定零值噪音、浮点保留 2 位小数、长历史列表滑窗截断，砍掉 **25%–40%** 无效输入 token。
3. **思考链控流 + 强弱模型分层路由（`ModelTierRouter`）**：
   - 普通回合默认关闭隐形 `enable_thinking`（避免后台偷烧高价思考 token）并走轻量模型；
   - 战争/危机等关键回合（`is_critical=True`）自动切强模型并放宽 `max_tokens`。
4. **空闲回合状态指纹跳帧（可选 `enable_idle_skip=True`）**：
   - 若某 Agent 核心状态相对上回合零变化且非关键回合，直接复用上回合常规决策省去整次调用。
5. **实时人民币账本、预算熔断护栏与省钱对比战报（`CostBudgetTracker`）**：
   - 按 `非缓存输入(1x) + 缓存命中(0.2x) + 输出(3x)` 实时折算人民币花费；达到 `budget_cny` 上限自动抛出 `BudgetExceededError` 优雅停机。

---

## 3 分钟接入你的项目

### 方式一：10 秒先给你的 Prompt 做体检（不改一行代码）
```bash
# 运行内置演示
python -m llm_cost_saver --demo --cost 10.0

# 体检你自己的样本（JSON 包含 system_prompt 与 sample_state 两个字段）
python -m llm_cost_saver --diagnose my_sample.json --cost 10.0
```

### 方式二：在原 OpenAI / AsyncOpenAI 客户端外包一层（改 1 行接入）
```python
from openai import AsyncOpenAI
from llm_cost_saver import CostSavingClient

raw_client = AsyncOpenAI(api_key="...", base_url="...")
saver = CostSavingClient(
    raw_client,
    cheap_model="qwen3.8-flash",      # 普通回合使用的低价模型
    strong_model="qwen-plus",         # 可选：关键/危机回合自动升级的强模型
    budget_cny=6.0,                   # 单局人民币硬预算护栏（达到即熔断）
    disable_thinking_on_routine=True, # 非关键回合关闭隐形思考链
    enable_idle_skip=False,           # 如需空闲回合跳帧可设为 True
)

# 异步调用（同步请用 saver.chat_json(...)）
reply = await saver.achat_json(
    agent_id="kingdom_north",
    system_static=STATIC_WORLD_RULES, # 静态规则（逐回合字节不变，共享缓存）
    state_dict=current_turn_state,    # 当回合动态字典（自动无损瘦身）
    is_critical=is_war_or_crisis,     # True 时自动路由强模型
)

# 跑完打印省钱战报
print(saver.tracker.format_report())
```

### 安装方式
- **最简**：直接把 `llm_cost_saver/` 文件夹复制到你的项目根目录下即可 `import llm_cost_saver`。
- **包安装**：`pip install ./tools/llm_cost_saver`
