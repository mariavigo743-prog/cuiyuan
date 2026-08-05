# DevAI 项目文档

DevAI 是一个面向中文开发者的可自部署个人 AI 助手，具备真正的闭环学习与深度记忆系统。本文档集为开发者、部署者和贡献者提供完整的技术参考。

## 文档索引

| 文档 | 说明 | 适用读者 |
|------|------|----------|
| [架构设计](architecture.md) | 系统架构全景图、学习闭环、记忆系统、技能系统、多平台网关、API 多租户架构、数据流图 | 所有开发者 |
| [模块参考](modules.md) | 72 个 Python 模块的完整参考表，按 12 个子系统分类，包含关键类/函数、依赖关系和设计来源 | 贡献者/扩展开发者 |
| [API 参考](api.md) | 21 个 REST API 端点的详细文档，含认证、SSE 流式协议、错误格式、速率限制、curl 示例 | API 使用者/前端开发者 |
| [部署指南](deployment.md) | 本地开发环境搭建、Docker 部署、生产环境检查清单、配置详解、故障排除 | 运维/SRE |
| [开发者指南](developer.md) | 扩展开发：添加工具、平台适配器、技能、后台复盘原理、上下文压缩、测试与代码风格 | 贡献者 |
| [技能开发指南](skills.md) | SKILL.md 格式规范、渐进式披露架构、技能生命周期、7 个内置技能详解、编写最佳实践 | 技能作者 |

## 项目概览

```
项目规模:
  72 Python 模块 / 12 子系统 / 7 内置技能 / 7 平台适配器 / 11 注册工具 / 21 API 端点

技术栈:
  Python 3.11+ / Claude Agent SDK / FastAPI + Uvicorn / SQLite + FTS5 / Pydantic V2
  Rich / Typer / JWT (python-jose) / Sentence Transformers (可选)

子系统:
  agent (8模块)     — 核心对话引擎、系统提示词、工具执行、上下文压缩、前缀缓存
  memory (6模块)    — MemoryStore  §分隔存储、MemoryProvider ABC、MemoryManager 编排、NativeVector 语义搜索
  skills (4模块)    — 渐进式披露索引(Tier 1-3)、六操作CRUD、使用统计、Curator 维护
  learning (4模块)  — 后台复盘 Fork、学习图谱、图谱编辑、知识提取
  tools (10模块)    — 工具注册表、文件操作、终端、MCP、委托、记忆工具、定时任务、搜索、消息发送
  platforms (7模块) — BaseAdapter ABC、CLI、企业微信、飞书、公众号适配器、PlatformRegistry
  gateway (7模块)   — GatewayRunner、SessionManager、DeliveryRouter、SlashDispatcher、AuthMiddleware
  auth (3模块)      — JWT 令牌管理、配对认证(HMAC时序安全)、API Key 哈希
  cron (3模块)      — CronJobStore、CronScheduler、定时任务CRUD
  api (14模块)      — FastAPI 多租户、JWT 认证、SSE 流式、AgentPool 五层隔离
  state + utils (2)  — SQLite+FTS5 会话存储、路径/配置/工具函数
  cli (1模块)       — Typer CLI 入口点

主要特性:
  - 真正闭环学习: 每轮对话后自动复盘，提取记忆、创建技能
  - 完整记忆分层: 短期缓存 → 长期 FILE_MEMORY → 用户画像 → 向量语义搜索
  - 自进化技能系统: 自动创建和优化技能，周期性 Curator 维护
  - 渐进式披露: 技能元数据轻量索引 + 按需加载全文
  - 中文原生: 专为中文开发场景优化
  - 本地优先: 数据本地存储，完全自持
```

## 快速导航

- 想了解系统如何工作？从 [架构设计](architecture.md) 开始。
- 想找某个模块的代码位置？查看 [模块参考](modules.md)。
- 想通过 API 集成？查看 [API 参考](api.md)。
- 想部署到生产环境？查看 [部署指南](deployment.md)。
- 想扩展 DevAI 的功能？查看 [开发者指南](developer.md)。
- 想编写自定义技能？查看 [技能开发指南](skills.md)。
