# DevAI 模块参考

本文档按 12 个子系统列出全部 72 个 Python 模块，包含每个模块的用途、关键导出、依赖关系和设计来源。

---

## agent 子系统 (8 模块)

核心对话引擎：系统提示词组装、Claude Agent SDK 集成、工具执行、上下文压缩、前缀缓存。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `agent/__init__.py` | 包入口，导出公共 API | `AIAgent`, `create_agent` | hermes agent/__init__.py |
| `agent/loop.py` | 核心对话循环，管理会话生命周期、消息历史、工具执行、上下文压缩、SDK 集成 | `AIAgent` (class: `run()`, `reset()`, `get_snapshot()`, `estimate_tokens()`, `should_compress()`, `maybe_compress()`, `invalidate_prompt_cache()`, `get_usage_report()`), `create_agent()` | hermes conversation_loop.py, Claude Agent SDK query() |
| `agent/system_prompt.py` | 三层提示词组装 (stable/context/volatile)，扫描上下文文件，构建记忆快照 | `build_system_prompt(agent)`, `build_identity_block(soul_path)` | hermes system_prompt.py |
| `agent/tool_executor.py` | 工具执行调度器，从注册表查找工具，支持同步/异步处理器，执行结果规范化与分类 | `execute_tool_call(tool_name, args, agent)`, `classify_result(tool_name, result)` | hermes tool_executor.py, tool_dispatch_helpers.py |
| `agent/prompt_builder.py` | 提示词模板常量：身份标识、平台提示(CLI/企微/飞书)、功能指导(记忆/技能/任务) | `DEFAULT_AGENT_IDENTITY`, `PLATFORM_HINTS`, `MEMORY_GUIDANCE`, `SKILLS_GUIDANCE`, `TASK_COMPLETION_GUIDANCE`, `CONTEXT_FILE_NAMES`, `PROJECT_MARKERS` | hermes prompt_builder.py |
| `agent/context.py` | 上下文引擎 ABC，定义 token 追踪、压缩判断、压缩执行的抽象契约 | `ContextEngine` (ABC: `name`, `update_from_response()`, `should_compress()`, `compress()`, `on_session_start()`, `on_session_end()`, `on_tool_call()`) | hermes context_engine.py |
| `agent/compressor.py` | 上下文压缩器实现：保护 head+tail，中间生成规则摘要。历史章节标题防止被误认为当前任务 | `ContextCompressor` (class), `create_compressor()`, `SUMMARY_PREFIX` | hermes context_compressor.py |
| `agent/cache.py` | 提示词缓存管理：SHA-256 checksum 确保系统提示词字节稳定以复用 API 前缀缓存 | `PromptCache` (class: `get_or_build()`, `invalidate()`, `is_valid()`, `get_version()`, `compare_checksum()`) | hermes prompt_caching.py |

---

## memory 子系统 (6 模块)

记忆存储：§ 分隔符持久化、MemoryProvider 可插拔后端、MemoryManager 编排、NativeVector 语义搜索。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `memory/__init__.py` | 包文档字符串 | — | — |
| `memory/store.py` | § 分隔符持久化记忆存储：双文件(MEMORY.md/USER.md)、冻结快照、原子写入、文件锁、漂移检测、注入扫描(9种模式)、批量操作、字符预算FIFO淘汰 | `MemoryStore` (class: `load_from_disk()`, `save_to_disk()`, `add()`, `replace()`, `remove()`, `apply_batch()`, `get_snapshot()`, `build_system_prompt_text()`, `set_injection_scanner()`), `_MemorySnapshot`, `ENTRY_DELIMITER` | hermes tools/memory_tool.py |
| `memory/provider.py` | 可插拔记忆后端 ABC：initialize → system_prompt_block → prefetch → sync_turn → get_tool_schemas → handle_tool_call → shutdown 完整生命周期 | `MemoryProvider` (ABC: 7个抽象方法) | hermes agent/memory_provider.py |
| `memory/providers/__init__.py` | 内置记忆后端包文档 | — | — |
| `memory/providers/native.py` | 基于 Sentence Transformers 的本地语义记忆搜索：多语言 MiniLM 模型、余弦相似度检索、增量索引、JSON 持久化、自动降级 | `NativeVectorProvider` (class: `initialize()`, `prefetch()`, `sync_turn()`, `search_memory` tool, `rebuild_memory_index` tool), `is_available`, `index_size` | hermes native_vector_provider.py |
| `memory/manager.py` | 记忆编排器：管理 MemoryStore + MemoryProvider 列表、`<memory-context>` 围栏注入、流式擦洗状态机(StreamingContextScrubber)、后台线程池异步同步、技能脚手架剥离 | `MemoryManager` (class: `load()`, `add_provider()`, `build_system_prompt()`, `prefetch_all()`, `sync_all()`, `initialize_providers()`, `handle_tool_call()`, `shutdown()`), `StreamingContextScrubber`, `strip_memory_context()`, `strip_skill_scaffold()` | hermes agent/memory_manager.py |

---

## skills 子系统 (4 模块)

技能系统：渐进式披露索引 (Tier 1-3)、六操作 CRUD、使用统计追踪。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `skills/__init__.py` | 包文档 | — | — |
| `skills/index.py` | 技能发现与索引引擎：轻量 YAML 解析器(自实现)、目录遍历过滤、Tier 1/2/3 渐进式披露、路径遍历防护 | `parse_frontmatter()`, `iter_skill_files()`, `skills_list()` (Tier 1), `skill_view()` (Tier 2-3), `get_skill_path()` | hermes tools/skills_tool.py |
| `skills/manager.py` | 技能 CRUD 六操作：create/edit/patch/delete(archive)/write_file/remove_file。含名称/文件名校验、原子写入、时间戳备份、frontmatter 自动注入 | `create_skill()`, `edit_skill()`, `patch_skill()`, `delete_skill()`, `write_skill_file()`, `remove_skill_file()` | hermes tools/skill_manager_tool.py |
| `skills/usage.py` | 技能使用统计：view_count/use_count/patch_count/edit_count、last_activity_at、agent_created 标记、陈旧检测(>30天)、原子 JSON 持久化 | `UsageTracker`, `bump_view()`, `bump_use()`, `bump_patch()`, `bump_edit()`, `mark_agent_created()`, `list_stale_skills()`, `get_usage_tracker()` | hermes tools/skill_usage.py |

---

## learning 子系统 (4 模块)

闭环学习：后台复盘 Fork、学习图谱构建、图谱变异编辑。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `learning/__init__.py` | 包文档 | — | — |
| `learning/review.py` | 后台复盘引擎：克隆 Agent 快照，独立子进程运行复盘 Prompt，提取记忆操作和技能操作建议 | `ReviewResult` (dataclass: memory_ops, skill_ops, insights, confidence, reasoning), `BackgroundReviewer` | hermes learning/review.py |
| `learning/graph.py` | 学习图谱构建：知识点节点、关系边、向量嵌入、语义聚类 | `LearningGraph`, `KnowledgeNode`, `RelationEdge` | hermes learning/graph.py |
| `learning/mutations.py` | 图谱编辑操作：添加/合并/删除节点、建立/删除关系、图谱序列化 | `GraphMutation`, `apply_mutation()`, `merge_nodes()` | hermes learning/mutations.py |

---

## tools 子系统 (10 模块)

工具系统：注册表、文件/终端/MCP/委托/记忆/定时任务/搜索/消息发送。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `tools/__init__.py` | 工具包入口 | — | — |
| `tools/registry.py` | 工具注册表：按名称注册/获取工具处理器，支持动态注册和工具描述查询 | `ToolRegistry`, `registry` (module-level singleton), `ToolEntry` | hermes tools/registry.py |
| `tools/file_ops.py` | 文件操作工具：读/写/编辑文件，glob 模式匹配，grep 内容搜索 | `read_file()`, `write_file()`, `edit_file()`, `glob_search()`, `grep_search()` | hermes tools/file_ops.py |
| `tools/terminal.py` | 终端执行工具：在 Git Bash (sh) 环境中执行 shell 命令，超时控制、输出捕获 | `bash()`, `run_command()` | hermes tools/terminal.py |
| `tools/mcp.py` | MCP 协议集成工具：连接 MCP 服务器、工具发现、协议适配 | `MCPClient`, `connect_mcp_server()`, `list_mcp_tools()` | hermes tools/mcp.py |
| `tools/delegate.py` | 子 Agent 委托工具：创建子 Agent、委托任务、收集结果 | `delegate_task()`, `create_sub_agent()` | hermes tools/delegate.py |
| `tools/memory_tools.py` | 记忆操作工具：封装 MemoryStore 的 add/replace/remove 为 LLM 可调用工具 | `memory_add()`, `memory_replace()`, `memory_remove()`, `memory_search()` | hermes tools/memory_tool.py |
| `tools/cron_tools.py` | 定时任务管理工具：创建/编辑/删除/列出定时任务 | `cron_create()`, `cron_list()`, `cron_delete()` | hermes tools/cron_tools.py |
| `tools/search_tools.py` | 搜索工具：Web 搜索 (web_search)、网页抓取 (web_fetch)、会话搜索 (session_search) | `web_search()`, `web_fetch()`, `session_search()` | hermes tools/search_tools.py |
| `tools/send_message.py` | 消息发送工具：通过 DeliveryRouter 向指定目标发送消息 | `send_message()`, `notify_user()` | hermes tools/send_message.py |

---

## platforms 子系统 (7 模块)

平台适配器：BaseAdapter ABC、CLI、企业微信、飞书、微信公众号适配器、PlatformRegistry。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `platforms/__init__.py` | 平台包入口 | — | — |
| `platforms/base.py` | 平台适配器 ABC：消息标准化 (MessageEvent)、发送结果 (SendResult)、适配器生命周期 (connect/disconnect/send_message) + 可选方法 (send_image/send_typing_indicator/get_user_info) | `BasePlatformAdapter` (ABC), `MessageEvent` (dataclass), `SendResult` (dataclass) | hermes gateway/platforms/base.py |
| `platforms/cli.py` | CLI 终端适配器：从 stdin 读取消息，格式化输出到 stdout，支持 Rich 美化 | `CLIAdapter` | hermes platforms/cli.py |
| `platforms/registry.py` | 平台注册表：注册/查找/实例化适配器、内置注册、插件发现 (importlib)、全局单例 | `PlatformRegistry` (class: `register()`, `get()`, `list_platforms()`, `instantiate()`, `discover_plugins()`, `register_builtins()`), `platform_registry` (singleton) | hermes gateway/platform_registry.py |
| `platforms/wecom.py` | 企业微信适配器：Webhook 接收、消息加解密 (AES)、主动推送、Markdown 格式适配 | `WeComAdapter` | hermes platforms/wecom.py |
| `platforms/feishu.py` | 飞书适配器：事件订阅、消息发送、交互式卡片、Token 管理 | `FeishuAdapter` | hermes platforms/feishu.py |
| `platforms/wechat_mp.py` | 微信公众号适配器：XML 消息解析、签名验证、客服消息、模板消息、Access Token 管理 (双重检查锁) | `WeChatMPAdapter` | hermes platforms/wechat_mp.py |

---

## gateway 子系统 (7 模块)

多平台消息网关：GatewayRunner、SessionManager、DeliveryRouter、SlashDispatcher、AuthMiddleware。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `gateway/__init__.py` | Gateway 包入口，导出所有公共 API | `GatewayRunner`, `start_gateway`, `GatewayConfig`, `PlatformConfig`, `SessionManager`, `SessionSource`, `DeliveryRouter`, `DeliveryTarget`, `SlashDispatcher`, `slash_dispatcher`, `AuthMiddleware` | — |
| `gateway/config.py` | 网关配置管理：从 config.yaml 加载平台配置、环境变量补充密钥、新/旧格式兼容 | `GatewayConfig` (dataclass: `load()`, `enabled_platforms()`, `to_dict()`), `PlatformConfig` | hermes gateway/config.py |
| `gateway/runner.py` | 网关主进程：适配器生命周期管理、消息处理管道 (认证→会话→Agent→交付)、信号处理、健康检查 | `GatewayRunner` (class: `start()`, `stop()`, `_handle_message()`, `get_status()`), `start_gateway()` | hermes gateway/run.py |
| `gateway/session.py` | 多平台会话管理：SessionSource 确定性键构建、Agent 缓存、闲置逐出、LLM 模型解析 | `SessionManager` (class: `get_session_key()`, `get_or_create_agent()`, `record_message()`, `evict_idle_agents()`), `SessionSource` (frozen dataclass) | hermes gateway/session.py |
| `gateway/delivery.py` | 消息交付路由：按平台路由消息、死目标管理、本地文件存储 | `DeliveryRouter` (class: `register_adapter()`, `deliver()`, `mark_dead()`, `revive()`), `DeliveryTarget` (class: `parse()`) | hermes gateway/delivery.py |
| `gateway/slash.py` | 斜杠命令系统：9个内置命令(/new /model /skills /memory /usage /compress /stop /help /status)、命令注册/调度、多平台帮助格式化 | `SlashDispatcher` (class: `register()`, `dispatch()`, `is_slash_command()`), `SlashCommand`, `slash_dispatcher` (singleton) | hermes gateway/slash_commands.py |
| `gateway/auth.py` | 网关认证中间件：4种访问策略(disabled/allowlisted/paired/open)、配对代码流程、管理员判定、平台本地化授权提示 | `AuthMiddleware` (class: `check_access()`, `handle_pair_command()`, `handle_verify_command()`, `approve_user()`, `revoke_user()`) | hermes gateway/auth.py |

---

## auth 子系统 (3 模块)

认证授权：JWT 令牌管理、配对认证、API Key 哈希存储。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `auth/__init__.py` | 认证包文档 | — | — |
| `auth/credentials.py` | 凭证池管理：多租户凭证存储、加密/解密、轮换支持 | `CredentialPool` | hermes auth/credentials.py |
| `auth/pairing.py` | 配对认证存储：HMAC 时序安全的配对代码生成/验证、白名单管理、过期清理 | `PairingStore` (class: `generate_code()`, `verify_code()`, `is_approved()`, `add_to_allowlist()`, `remove_from_allowlist()`, `list_approved()`, `list_pending()`) | hermes auth/pairing.py |

---

## cron 子系统 (3 模块)

定时任务：CronJobStore、CronScheduler、作业 CRUD。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `cron/__init__.py` | Cron 包文档 | — | — |
| `cron/jobs.py` | 定时任务存储：JSON 持久化、CRUD、输出文件管理、cron 表达式解析 | `CronJobStore` (class: `create_job()`, `get_job()`, `list_jobs()`, `update_job()`, `delete_job()`, `get_output_files()`, `read_output()`, `prune_outputs()`) | hermes cron/jobs.py |
| `cron/scheduler.py` | 定时任务调度器：后台守护线程、cron/interval 双模式、任务触发执行、状态监控 | `CronScheduler` (class: `start()`, `stop()`, `get_status()`), `get_scheduler()` | hermes cron/scheduler.py |

---

## api 子系统 (14 模块)

FastAPI 多租户 REST API：JWT 认证、SSE 流式、AgentPool 五层隔离、Route Handler。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `api/__init__.py` | API 包文档 | — | — |
| `api/__main__.py` | 入口点：`python -m devai.api` 启动 uvicorn | `main()` | — |
| `api/app.py` | FastAPI 应用工厂：CORS、认证/租户中间件、路由注册、静态文件挂载(Dashboard)、健康检查、请求日志 | `create_app()`, `app` (module-level instance) | Claude Agent SDK 多租户参考 |
| `api/auth.py` | JWT 认证管理：access token (60min)/refresh token (30d) 创建与验证 (HS256)、API Key HMAC-SHA256 哈希存储、时序安全比较 | `create_access_token()`, `create_refresh_token()`, `create_token_pair()`, `verify_token()`, `hash_api_key()`, `verify_api_key()`, `generate_api_key()`, `decode_token_no_verify()` | hermes api/auth.py |
| `api/deps.py` | FastAPI 依赖注入：get_agent_pool()、get_session_store()、get_current_user()、get_current_tenant()、get_optional_user()、require_scope()、get_current_user_from_api_key() | `get_agent_pool()`, `get_session_store()`, `get_current_user()`, `get_current_tenant()`, `get_optional_user()`, `require_scope()` | — |
| `api/middleware.py` | API 中间件：AuthMiddleware (JWT 验证)、TenantIsolationMiddleware (租户隔离)、排除路径、租户不匹配错误 | `AuthMiddleware`, `TenantIsolationMiddleware`, `EXCLUDED_PATHS`, `tenant_mismatch_error()` | — |
| `api/pool.py` | 多租户 Agent 池：LRU 缓存 (MAX 128)、闲时 TTL 逐出 (3600s)、后台逐出线程、五层隔离创建、流式对话接口 | `AgentPool` (class: `get_or_create()`, `stream_chat()`, `evict_idle()`, `get_status()`, `shutdown()`) | Claude Agent SDK 五层隔离模式 |
| `api/store.py` | 多租户会话持久化：SQLite + FTS5、每租户独立数据库文件、会话/消息 CRUD、全文搜索、Token 统计、租户净化 (路径遍历防护) | `APISessionStore` (class: `create_conversation()`, `get_conversation()`, `list_conversations()`, `delete_conversation()`, `append_message()`, `get_messages()`, `search_conversations()`, `search_messages()`, `get_tenant_stats()`) | — |
| `api/routes/__init__.py` | Routes 包文档 | — | — |
| `api/routes/chat.py` | 对话 API：POST /chat/ SSE 流式端点 (text/tool_call/tool_result/error/done 事件)、非流式回退、conversation_id 管理 | `ChatRequest`, `ChatResponse`, `TitleRequest`, `SearchRequest` | — |
| `api/routes/conversations.py` | 会话 API：GET 列表/详情、GET 消息历史、PATCH 标题、DELETE 软删除、POST 全文搜索(FTS5) | Router: GET/POST/PATCH/DELETE /conversations | — |
| `api/routes/memories.py` | 记忆 API：GET 列表、POST 添加、PUT 替换、DELETE 删除、POST 批量操作(all-or-nothing) | `MemoryAddRequest`, `MemoryReplaceRequest`, `MemoryRemoveRequest`, `MemoryBatchRequest` | — |
| `api/routes/skills.py` | 技能 API：GET 列表(Tier1)、GET 详情(Tier2-3)、POST 创建、PUT 全量编辑、PATCH 局部编辑、DELETE 归档、POST/DELETE 关联文件、POST install | `SkillCreateRequest`, `SkillEditRequest`, `SkillPatchRequest`, `SkillFileWriteRequest`, `SkillInstallRequest` | — |
| `api/routes/cron.py` | 定时任务 API：GET 列表/详情、POST 创建、PATCH 更新、DELETE 删除、GET 输出列表/内容、POST 清理旧输出、GET 调度器状态 | `CronCreateRequest`, `CronUpdateRequest`, `CronSchedule` | — |

---

## state + utils + cli (4 模块)

基础设施：SQLite+FTS5 会话存储、路径/配置/工具函数、CLI 入口。

| 模块 | 用途 | 关键导出 | 灵感来源 |
|------|------|----------|----------|
| `state.py` | SQLite 会话数据库：WAL 模式、FTS5 全文本搜索、会话/消息 CRUD、Token 统计、元数据管理 | `SessionDB` (class: `create_session()`, `append_message()`, `get_messages()`, `search_sessions()`, `search_messages()`, `get_stats()`, `vacuum()`) | hermes hermes_state.py |
| `utils.py` | 工具函数集：路径管理(get_devai_home/get_config_dir/...)、原子替换(atomic_replace)、配置加载(load_config + ${VAR} 展开)、环境文件加载、JSON 读写、时间工具 | `get_devai_home()`, `get_config_dir()`, `get_memories_dir()`, `get_skills_dir()`, `atomic_replace()`, `load_config()`, `cfg_get()`, `load_env_file()`, `utc_now_iso()` | — |
| `__init__.py` | 顶层包文档 | — | — |
| `__main__.py` | `python -m devai` 入口 | `main()` | — |
| `cli.py` | Typer CLI 入口：devai 命令、子命令 (chat/skills/memory/gateway) | `main()`, CLI app | — |

---

## 内置技能目录 (7 个 SKILL.md)

| 技能目录 | 分类 | 说明 |
|----------|------|------|
| `skills/code-review/SKILL.md` | software-development | 五维度代码审查（安全/性能/正确性/规范/可维护性），P0/P1/P2 分级 |
| `skills/git-workflow/SKILL.md` | software-development | Git 工作流：Trunk-Based Development、Conventional Commits、PR 模板、rebase vs merge |
| `skills/python-debug/SKILL.md` | software-development | Python 调试：pdb/logging JSON/traceback/cProfile/snakeviz/死锁诊断 |
| `skills/fastapi-dev/SKILL.md` | software-development | FastAPI 开发指南：项目结构、路由、Pydantic V2、依赖注入、异步、Docker 部署 |
| `skills/sql-optimize/SKILL.md` | data-science | SQL 优化：EXPLAIN、索引策略、6种反模式、PostgreSQL/MySQL 专项 |
| `skills/api-doc-gen/SKILL.md` | software-development | API 文档生成：OpenAPI/Swagger、Markdown 模板、幂等性文档 |
| `skills/wechat-bot-dev/SKILL.md` | software-development | 微信机器人：三大平台对比、消息处理、Access Token、踩坑记录 |

---

## 模块依赖关系图

```
cli.py → agent/loop.py → agent/system_prompt.py
                       → agent/tool_executor.py → tools/registry.py
                       → agent/compressor.py → agent/context.py
                       → agent/cache.py
                       → memory/store.py
                       → skills/index.py

api/app.py → api/middleware.py → api/auth.py
           → api/routes/*.py → api/deps.py → api/pool.py → agent/loop.py
                                            → api/store.py → state.py

gateway/runner.py → gateway/config.py
                  → gateway/session.py → agent/loop.py
                  → gateway/delivery.py
                  → gateway/slash.py
                  → gateway/auth.py → auth/pairing.py
                  → platforms/registry.py → platforms/base.py

memory/manager.py → memory/store.py
                  → memory/provider.py → memory/providers/native.py

skills/manager.py → skills/index.py
skills/usage.py   → (独立)

learning/review.py → agent/loop.py (snapshot)
learning/graph.py  → (独立)
learning/mutations.py → learning/graph.py

cron/jobs.py     → (独立 JSON)
cron/scheduler.py → cron/jobs.py → agent/loop.py
```
