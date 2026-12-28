# Agora Developer Tools（开发者实用小工具集）

本目录收录在开发与实测 **Agora Engine** 过程中沉淀下来的**通用、零第三方依赖、可独立拿走复用**的开发者实用小工具。它们与 Agora 主引擎完全解耦，不仅可用于 Agora，也可直接嵌入你的任何外部游戏或 AI 模拟项目。

| 工具目录 | 定位与用途 | 独立使用方式 |
| :--- | :--- | :--- |
| [**`llm_cost_saver/`**](llm_cost_saver/README.md) | **多 Agent LLM 模拟省钱插件**（前缀缓存锁定 + 无损 JSON 瘦身 + 强弱模型分层路由 + 思考链控流 + 人民币实时账本与熔断护栏），实测降本 **35%–55%** | 直接复制 `llm_cost_saver/` 目录到你的项目，或 `pip install ./tools/llm_cost_saver` |
