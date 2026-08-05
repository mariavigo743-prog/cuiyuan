# DevAI 架构设计

## 目录

1. [高层架构总览](#高层架构总览)
2. [三层系统提示词架构](#三层系统提示词架构)
3. [闭环学习管道](#闭环学习管道)
4. [记忆系统设计](#记忆系统设计)
5. [技能系统设计](#技能系统设计)
6. [Gateway 多平台架构](#gateway-多平台架构)
7. [API 多租户架构](#api-多租户架构)
8. [核心数据流图](#核心数据流图)

---

## 高层架构总览

DevAI 由 12 个核心子系统组成，围绕三条主轴运转：**对话引擎 (Agent)**、**知识与记忆 (Memory + Skills + Learning)** 和 **多通道接入 (Gateway + API + Platforms)**。

```
┌──────────────────────────────────────────────────────────────────────────────┐
│                              DevAI 架构全景图                                  │
├──────────────────────────────────────────────────────────────────────────────┤
│                                                                                │
│  ┌─────────────────────── 接入层 ──────────────────────────────────────┐     │
│  │                                                                       │     │
│  │  ┌─────────┐  ┌──────────┐  ┌─────────┐  ┌──────────┐               │     │
│  │  │  CLI    │  │ 企业微信  │  │  飞书   │  │ 微信公众号 │               │     │
│  │  │ Adapter │  │ Adapter  │  │ Adapter │  │ Adapter   │               │     │
│  │  └────┬────┘  └────┬─────┘  └────┬────┘  └─────┬─────┘               │     │
│  │       └─────────────┴─────────────┴─────────────┘                     │     │
│  │                          │ MessageEvent                                │     │
│  │                          ▼                                             │     │
│  │  ┌───────────────────────────────────────────────────────────────┐   │     │
│  │  │                    Gateway Runner                               │   │     │
│  │  │  ┌──────────────┐  ┌──────────────────┐  ┌──────────────────┐ │   │     │
│  │  │  │  Auth         │  │  SessionManager   │  │  SlashDispatcher  │ │   │     │
│  │  │  │  Middleware   │─▶│  (Agent 缓存)     │  │  (/new /model...) │ │   │     │
│  │  │  └──────────────┘  └────────┬─────────┘  └──────────────────┘ │   │     │
│  │  │                              │                                   │   │     │
│  │  │                              ▼                                   │   │     │
│  │  │  ┌──────────────────────────────────────────────────────────┐  │   │     │
│  │  │  │                DeliveryRouter                             │  │   │     │
│  │  │  │     (消息回发 → 平台适配器 / 本地存储)                      │  │   │     │
│  │  │  └──────────────────────────────────────────────────────────┘  │   │     │
│  │  └───────────────────────────────────────────────────────────────┘   │     │
│  │                                                                       │     │
│  │  ┌───────────────────────────────────────────────────────────────┐   │     │
│  │  │                     DevAI API (FastAPI)                        │   │     │
│  │  │  ┌────────┐  ┌──────────┐  ┌──────────┐  ┌────────┐          │   │     │
│  │  │  │  JWT    │  │ Tenant   │  │  Agent    │  │  SSE   │          │   │     │
│  │  │  │  Auth   │─▶│Isolation │─▶│  Pool     │─▶│ Stream │          │   │     │
│  │  │  └────────┘  └──────────┘  │  (LRU)    │  └────────┘          │   │     │
│  │  │                             └──────────┘                       │   │     │
│  │  └───────────────────────────────────────────────────────────────┘   │     │
│  └───────────────────────────────────────────────────────────────────────┘     │
│                                    │                                            │
│                                    ▼                                            │
│  ┌─────────────────────── 核心层 ──────────────────────────────────────┐     │
│  │                                                                       │     │
│  │  ┌───────────────────────────────────────────────┐                   │     │
│  │  │              AIAgent (核心引擎)                 │                   │     │
│  │  │                                               │                   │     │
│  │  │  ┌─────────────┐  ┌──────────────────┐       │                   │     │
│  │  │  │ System      │  │  Tool Executor   │       │                   │     │
│  │  │  │ Prompt      │  │  (registry.get)  │       │                   │     │
│  │  │  │ Builder     │  └──────────────────┘       │                   │     │
│  │  │  │ (stable/     │                            │                   │     │
│  │  │  │  context/    │  ┌──────────────────┐       │                   │     │
│  │  │  │  volatile)   │  │ Context          │       │                   │     │
│  │  │  └─────────────┘  │ Compressor       │       │                   │     │
│  │  │                    │ (head+summary     │       │                   │     │
│  │  │  ┌─────────────┐  │  +tail)           │       │                   │     │
│  │  │  │ Prompt      │  └──────────────────┘       │                   │     │
│  │  │  │ Cache       │                             │                   │     │
│  │  │  │ (SHA-256)   │                             │                   │     │
│  │  │  └─────────────┘                             │                   │     │
│  │  └───────────────────────┬───────────────────────┘                   │     │
│  │                          │                                            │     │
│  │           ┌──────────────┼──────────────┐                            │     │
│  │           ▼              ▼              ▼                             │     │
│  │  ┌──────────────┐ ┌──────────────┐ ┌──────────────┐                  │     │
│  │  │   Memory     │ │   Skills     │ │  Learning    │                  │     │
│  │  │   System     │ │   System     │ │  System      │                  │     │
│  │  └──────┬───────┘ └──────┬───────┘ └──────┬───────┘                  │     │
│  │         │                │                │                           │     │
│  └─────────┼────────────────┼────────────────┼───────────────────────────┘     │
│            │                │                │                                  │
│            ▼                ▼                ▼                                  │
│  ┌─────────────────────── 存储层 ──────────────────────────────────────┐     │
│  │  ┌────────────┐  ┌────────────┐  ┌──────────┐  ┌─────────────┐     │     │
│  │  │ MemoryStore│  │ SkillStore │  │SessionDB  │  │NativeVector │     │     │
│  │  │ (§分隔符)   │  │ (SKILL.md) │  │(SQLite+   │  │ Provider    │     │     │
│  │  │ 原子写入    │  │  + .usage  │  │ FTS5)     │  │(语义搜索)    │     │     │
│  │  └────────────┘  └────────────┘  └──────────┘  └─────────────┘     │     │
│  │                                                                       │     │
│  │  ┌────────────┐  ┌────────────┐  ┌──────────┐                       │     │
│  │  │ Pairing    │  │ CronJob    │  │ Config   │                       │     │
│  │  │ Store      │  │ Store      │  │ (YAML)   │                       │     │
│  │  │ (HMAC时序) │  │ (JSON)     │  │          │                       │     │
│  │  └────────────┘  └────────────┘  └──────────┘                       │     │
│  └───────────────────────────────────────────────────────────────────────┘     │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 子系统清单

| 子系统 | 模块数 | 核心职责 |
|--------|--------|----------|
| `agent` | 8 | 对话引擎：系统提示词组装、Claude Agent SDK 集成、工具执行、上下文压缩、前缀缓存 |
| `memory` | 6 | 记忆存储：§ 分隔符持久化、MemoryProvider 可插拔后端、MemoryManager 编排、NativeVector 语义搜索 |
| `skills` | 4 | 技能系统：渐进式披露索引(T1-3)、CRUD 六操作、使用统计追踪 |
| `learning` | 4 | 闭环学习：后台复盘 Fork、学习图谱构建、图谱变异编辑 |
| `tools` | 10 | 工具系统：注册表、文件/终端/MCP/委托/记忆/定时任务/搜索/消息发送 |
| `platforms` | 7 | 平台适配：BaseAdapter ABC、CLI、企业微信、飞书、微信公众号适配器、PlatformRegistry |
| `gateway` | 7 | 多平台网关：GatewayRunner、SessionManager、DeliveryRouter、SlashDispatcher、AuthMiddleware |
| `auth` | 3 | 认证授权：JWT 令牌(HS256)、配对认证(HMAC时序安全)、API Key 哈希存储 |
| `cron` | 3 | 定时任务：CronJobStore、CronScheduler、作业CRUD |
| `api` | 14 | REST API：FastAPI 多租户、JWT 认证中间件、SSE 流式、AgentPool (LRU)、Route Handler ×5 |
| `state` | 1 | 会话存储：SQLite + WAL 模式、FTS5 全文搜索、会话/消息 CRUD |
| `utils` | 1 | 工具函数：路径管理、配置加载(环境变量展开)、原子替换、JSON 序列化 |

---

## 三层系统提示词架构

DevAI 采用与 Hermes 兼容的三层系统提示词架构，优化 API 前缀缓存和上下文管理：

```
┌─────────────────────────────────────────────────────────┐
│                   系统提示词组装                          │
│                                                         │
│  ┌───────────────────────────────────────────────────┐ │
│  │  L1: Stable 层 (会话期间不变)                       │ │
│  │                                                   │ │
│  │  DEFAULT_AGENT_IDENTITY  ─── Agent 身份与行为准则    │ │
│  │  SKILLS_GUIDANCE         ─── 技能使用指导            │ │
│  │  MEMORY_GUIDANCE         ─── 记忆读写指导            │ │
│  │  TASK_COMPLETION_GUIDANCE── 任务完成规范             │ │
│  │  skills_list()           ─── 技能名称+描述索引(Tier1)│ │
│  │  PLATFORM_HINTS[platform]── 平台特定提示             │ │
│  └───────────────────────────────────────────────────┘ │
│                         │                               │
│  ┌───────────────────────────────────────────────────┐ │
│  │  L2: Context 层 (按工作目录变化)                    │ │
│  │                                                   │ │
│  │  AGENTS.md / CLAUDE.md ─── 项目上下文文件            │ │
│  │  .cursorrules           ─── 编辑器规则              │ │
│  │  DEVELOPMENT.md         ─── 开发指南               │ │
│  │  CONTRIBUTING.md        ─── 贡献指南               │ │
│  └───────────────────────────────────────────────────┘ │
│                         │                               │
│  ┌───────────────────────────────────────────────────┐ │
│  │  L3: Volatile 层 (每轮可能更新，需要时 invalidate)   │ │
│  │                                                   │ │
│  │  memory_snapshot      ─── 冻结的记忆快照             │ │
│  │  timestamp            ─── 当前 UTC 时间             │ │
│  │  model + session_id   ─── 运行时元数据              │ │
│  └───────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────┘
```

**关键设计决策：**

1. **Stable 层字节稳定性**：`PromptCache` 通过 SHA-256 checksum 保证 Stable 层在会话期间完全不变。任何修改都会使 LLM API 的前缀缓存失效，增加延迟和成本。仅在技能安装/卸载、记忆变更时才 invalidate。

2. **Context 层按项目隔离**：`system_prompt.py:_build_context_files_block()` 自动扫描工作目录下的 `AGENTS.md`、`CLAUDE.md` 等文件，最多加载 8000 字符。

3. **Volatile 层冻结快照**：`MemoryStore` 在 `load_from_disk()` 时冻结 `_system_prompt_snapshot`，会话期间不再重新读取磁盘，确保上下文一致性。

```
构建流程:
  build_system_prompt(agent)
    → Stable: DEFAULT_AGENT_IDENTITY + Skills Block (Tier 1) + Platform Hint
    → Context: 扫描工作目录 _CONTEXT_FILE_NAMES
    → Volatile: memory_store.build_system_prompt_text() + timestamp

缓存策略:
  AIAgent._build_system_prompt() 首次调用后缓存结果
  PromptCache 通过 SHA-256 checksum 验证缓存有效性
  触发 invalidate 的条件:
    - 技能被安装/删除/编辑
    - 记忆被添加/修改/删除
    - 手动调用 agent.invalidate_prompt_cache()
```

---

## 闭环学习管道

DevAI 的核心创新：**每轮对话自动学习，越用越懂用户**。

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                             闭环学习管道 (Closed Learning Loop)              │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                               │
│   会话 N                                                                       │
│   ┌──────────┐      ┌───────────────┐      ┌──────────────────┐             │
│   │ 用户输入  │ ───▶ │ AIAgent.run() │ ───▶ │ LLM 推理/工具执行  │             │
│   └──────────┘      └───────────────┘      └────────┬─────────┘             │
│                                                     │                        │
│     每轮完成后 (异步，不阻塞响应):                       │                        │
│     ┌─────────────────────────────────────────────────┘                      │
│     │                                                                         │
│     ├─ 1. [后台 Fork] learning/review.py                                     │
│     │    ├── 克隆当前 Agent 状态 (get_snapshot)                                │
│     │    ├── 独立子进程/协程运行复盘 Prompt                                     │
│     │    ├── 判断是否应更新记忆 (MemoryStore.add/replace/remove)               │
│     │    ├── 判断是否应创建新技能 (create_skill)                                │
│     │    ├── 判断是否应优化现有技能 (patch_skill)                               │
│     │    └── 输出: ReviewResult {                                         │
│     │          memory_ops: [add/replace/remove],                              │
│     │          skill_ops: [create/patch/delete],                              │
│     │          insights: [学习到的关键发现],                                    │
│     │          confidence: 0.0-1.0                                             │
│     │        }                                                                 │
│     │                                                                         │
│     ├─ 2. [记忆同步] MemoryManager.sync_all()                                │
│     │    ├── 更新 MemoryStore (§分隔符持久化)                                  │
│     │    ├── 遍历所有 MemoryProvider                                           │
│     │    │    ├── NativeVectorProvider: 增量更新语义索引                       │
│     │    │    └── 自定义 Provider: 按接口同步                                   │
│     │    └── 更新 checksum (用于漂移检测)                                      │
│     │                                                                         │
│     └─ 3. [周期性 Curator] (每 N 次会话或按 cron)                             │
│          ├── 扫描 usage.json 中 stale_days > 30 的技能                        │
│          ├── 归档低使用率技能 → .archive/                                      │
│          ├── 合并相似技能 (patch 操作)                                          │
│          ├── 更新技能描述 (基于最新使用模式)                                    │
│          └── 输出 CuratorReport                                                │
│                                                                               │
│   会话 N+1 (下次启动)                                                           │
│   ┌──────────────────────────────────────────────────────────────┐           │
│   │  系统提示词包含：                                              │           │
│   │  ├── 最新 MemoryStore 快照 (含本轮提取的新记忆)                  │           │
│   │  ├── 更新后的技能索引 (新增技能出现在列表中)                      │           │
│   │  ├── 优化后的技能指令 (经 Curator 维护)                         │           │
│   │  └── 学习图谱上下文 (关联知识的结构化表示)                       │           │
│   └──────────────────────────────────────────────────────────────┘           │
│                                                                               │
└─────────────────────────────────────────────────────────────────────────────┘
```

### ReviewResult 模型

```python
# learning/review.py 中的 ReviewResult
class ReviewResult:
    session_id: str                     # 被复盘会话的 ID
    timestamp: str                      # UTC ISO 8601
    memory_ops: list[MemoryOp]          # 建议的记忆操作
    skill_ops: list[SkillOp]            # 建议的技能操作
    insights: list[str]                 # 学到的新知识/模式
    confidence: float                   # 0.0-1.0 置信度
    reasoning: str                      # Agent 给出的推理说明
```

---

## 记忆系统设计

DevAI 的记忆系统采用**分层持久化 + 可插拔后端**设计：

```
┌─────────────────────────────────────────────────────────────────┐
│                         记忆系统分层                              │
├─────────────────────────────────────────────────────────────────┤
│                                                                   │
│  Layer 1: Prompt Cache (进程内)                                    │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  系统提示词 SHA-256 checksum     │ 会话期间字节稳定           │  │
│  │  invalidate 触发: 技能变更/记忆变更/手动调用                 │  │
│  └───────────────────────────────────────────────────────────┘  │
│                               │                                   │
│                               ▼                                   │
│  Layer 2: MemoryStore (§ 分隔符持久化存储)                         │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  MEMORY.md (§ 分隔)           │ Agent 私人笔记                │  │
│  │  USER.md (§ 分隔)             │ 用户画像                      │  │
│  │                               │                               │  │
│  │  特性:                                                        │  │
│  │  ├── 原子写入 (tempfile + os.replace)                        │  │
│  │  ├── 文件锁 (.lock 侧车文件)                                   │  │
│  │  ├── 外部漂移检测 (checksum diff → .bak + 报错)              │  │
│  │  ├── 注入扫描 (中英文提示注入模式检测)                          │  │
│  │  ├── 字符预算: memory 2200 / user 1375 (FIFO 淘汰)           │  │
│  │  └── 批量操作: apply_batch (all-or-nothing)                  │  │
│  └───────────────────────────────────────────────────────────┘  │
│                               │                                   │
│                               ▼                                   │
│  Layer 3: MemoryProvider (可插拔外部后端)                          │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  MemoryProvider ABC:                                        │  │
│  │  ├── initialize()          — 启动时加载资源                   │  │
│  │  ├── system_prompt_block() — 静态系统提示词块 (会话级冻结)     │  │
│  │  ├── prefetch(query)       — 每轮对话前检索相关记忆           │  │
│  │  ├── sync_turn(u, a)       — 每轮对话后异步同步               │  │
│  │  ├── get_tool_schemas()    — 暴露给 Agent 的工具定义           │  │
│  │  ├── handle_tool_call()    — 处理 Agent 的工具调用             │  │
│  │  └── shutdown()            — 优雅关闭                        │  │
│  │                                                             │  │
│  │  Default: NativeVectorProvider (可选)                       │  │
│  │  ├── Sentence Transformers 模型编码                          │  │
│  │  ├── 余弦相似度检索 (min_similarity=0.3)                    │  │
│  │  ├── 增量索引 + JSON 持久化                                  │  │
│  │  └── 自动降级: sentence-transformers 不可用时返回空结果       │  │
│  └───────────────────────────────────────────────────────────┘  │
│                               │                                   │
│                               ▼                                   │
│  Layer 4: MemoryManager (编排层)                                  │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  单例模式, 管理 MemoryStore + 零或多个 MemoryProvider        │  │
│  │                                                             │  │
│  │  build_system_prompt()    → 快照 + Provider 静态块           │  │
│  │  prefetch_all(query)      → 所有 Provider 并发检索           │  │
│  │  sync_all(u, a)           → 后台线程池异步同步                │  │
│  │  initialize_providers()   → 缓存各 Provider 的提示词块       │  │
│  │  handle_tool_call()       → 分派到能处理的 Provider           │  │
│  │                                                             │  │
│  │  StreamingContextScrubber:                                   │  │
│  │  ├── 流式剥离 <memory-context>...</memory-context>           │  │
│  │  ├── 状态机: NORMAL→INSIDE_OPEN→INSIDE_FENCE→INSIDE_CLOSE  │  │
│  │  └── 支持 chunk 边界切分场景                                   │  │
│  └───────────────────────────────────────────────────────────┘  │
│                                                                   │
└─────────────────────────────────────────────────────────────────┘
```

### 冻结快照模式

```
会话启动流程:
  1. MemoryStore.load_from_disk()
      ├── 读取 MEMORY.md → memory_entries (list)
      ├── 读取 USER.md → user_entries (list)
      ├── 计算 checksum (drift detection baseline)
      └── 冻结 _system_prompt_snapshot = _build_snapshot_text()

  2. 快照内容:
      <memory>
      条目1
      §
      条目2
      §
      ...
      </memory>
      <user>
      用户画像条目
      §
      ...
      </user>

  3. Agent 使用:
      AIAgent._build_system_prompt()
        → MemoryStore.build_system_prompt_text() → 返回冻结快照

  4. 会话期间写入:
      MemoryStore.add/replace/remove 仅更新 memory_entries list
      _system_prompt_snapshot 维持不变
      磁盘写入: 原子替换 (tempfile + os.replace + fsync)

  5. 下次会话:
      load_from_disk() 重新加载 → 生成新的快照
```

---

## 技能系统设计

DevAI 技能系统兼容 `agentskills.io` 规范，采用**渐进式披露 (Progressive Disclosure)** 架构：

```
┌─────────────────────────────────────────────────────────────────┐
│                     渐进式披露三层次 (Tier 1-3)                   │
├─────────────────────────────────────────────────────────────────┤
│                                                                   │
│  Tier 1: skills_list(skills_dir)                                  │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  仅解析 SKILL.md 的 YAML frontmatter                         │  │
│  │  返回: { name, description, category, version }              │  │
│  │  Token 开销: ~50-100 tokens/skill (轻量)                    │  │
│  │  用途: 系统提示词中的技能索引、"可用技能"列表                    │  │
│  └───────────────────────────────────────────────────────────┘  │
│                               │                                   │
│                               ▼  (Agent 决定使用时)               │
│  Tier 2: skill_view(name, skills_dir)                             │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  加载完整 SKILL.md 内容 (YAML frontmatter + Markdown body)    │  │
│  │  返回: { success, name, content, metadata, support_files }   │  │
│  │  最大: 2MB/skill                                              │  │
│  │  用途: Agent 加载技能指令、技能详情页                            │  │
│  └───────────────────────────────────────────────────────────┘  │
│                               │                                   │
│                               ▼  (引用具体文件时)                  │
│  Tier 3: skill_view(name, skills_dir, file_path="ref/x.md")       │
│  ┌───────────────────────────────────────────────────────────┐  │
│  │  加载技能子目录中的关联文件                                     │  │
│  │  支持子目录: references, templates, scripts, assets           │  │
│  │  路径遍历防护: resolve() + relative_to() 验证                 │  │
│  │  用途: 加载参考文档、代码模板、示例脚本                          │  │
│  └───────────────────────────────────────────────────────────┘  │
│                                                                   │
└─────────────────────────────────────────────────────────────────┘
```

### 技能目录结构

```
skills/
├── code-review/
│   ├── SKILL.md              ← YAML frontmatter + Markdown 指令
│   └── references/
│       └── security-checklist.md
├── git-workflow/
│   └── SKILL.md
├── python-debug/
│   ├── SKILL.md
│   └── templates/
│       └── logging_config.py
├── fastapi-dev/
│   ├── SKILL.md
│   └── references/
│       ├── dependencies.md
│       └── async-best-practices.md
├── sql-optimize/
│   └── SKILL.md
├── api-doc-gen/
│   └── SKILL.md
├── wechat-bot-dev/
│   ├── SKILL.md
│   └── scripts/
│       └── webhook_handler.py
├── .archive/                 ← 归档技能 (delete 操作移入)
└── .usage.json               ← 使用统计 (view_count, use_count, ...)
```

### 技能生命周期

```
创建 (create_skill)     →    活跃 (active)     →    编辑 (edit/patch)
                                  │
                                  │ 周期性 Curator 检查
                                  │
                                  ▼
                           陈旧 (stale, >30天无活动)
                                  │
                                  ├── 低价值 → 归档 (archive)
                                  │
                                  └── 高价值 + 需要更新 → Curator 自动优化
```

### 六操作 CRUD 模型

| 操作 | 函数 | 说明 |
|------|------|------|
| `create` | `create_skill(name, category, content)` | 创建新技能目录 + SKILL.md |
| `edit` | `edit_skill(name, content)` | 全量重写 SKILL.md (带备份) |
| `patch` | `patch_skill(name, old, new)` | 精确/模糊查找替换 |
| `delete` | `delete_skill(name)` | 归档到 .archive (不硬删除) |
| `write_file` | `write_skill_file(name, subdir, filename, content)` | 添加关联文件 |
| `remove_file` | `remove_skill_file(name, subdir, filename)` | 删除关联文件 + 清理空目录 |

---

## Gateway 多平台架构

```
┌──────────────────────────────────────────────────────────────────────┐
│                    Gateway 消息处理管道                               │
├──────────────────────────────────────────────────────────────────────┤
│                                                                        │
│  PlatformAdapter.connect()                                             │
│         │                                                              │
│         │ [新消息到达]                                                   │
│         ▼                                                              │
│  ┌──────────────────────┐                                             │
│  │  MessageEvent        │  (标准化消息格式)                              │
│  │  ├─ text: str         │                                             │
│  │  ├─ platform: str     │  "cli" | "wecom" | "feishu" | ...          │
│  │  ├─ chat_id: str      │                                             │
│  │  ├─ chat_type: str    │  "dm" | "group" | "channel" | "thread"    │
│  │  ├─ user_id: str      │                                             │
│  │  ├─ user_name: str    │                                             │
│  │  ├─ thread_id: str?   │                                             │
│  │  ├─ media_urls: list  │                                             │
│  │  └─ timestamp: str?   │                                             │
│  └──────────┬───────────┘                                             │
│             │                                                          │
│             ▼                                                          │
│  ┌──────────────────────┐                                             │
│  │ GatewayRunner         │                                             │
│  │ _handle_message()     │                                             │
│  └──────────┬───────────┘                                             │
│             │                                                          │
│             ├─ 1. 认证检查                                              │
│             │    ├─ CLI: 自动授权                                       │
│             │    ├─ 已配对: PairingStore.is_approved()                  │
│             │    ├─ allowlisted: 白名单匹配                              │
│             │    └─ 未授权 → 返回 "请发送 /pair 获取配对代码"             │
│             │                                                          │
│             ├─ 2. SessionSource.from_event(event)                      │
│             │    └─ 构建确定性会话键 (session_key)                       │
│             │                                                          │
│             ├─ 3. Slash Command 检测                                    │
│             │    ├─ /new /model /skills /memory /usage /compress ...   │
│             │    └─ 匹配 → 直接处理，不经过 Agent                         │
│             │                                                          │
│             ├─ 4. SessionManager.get_or_create_agent()                 │
│             │    ├─ 缓存命中 → 复用已有 Agent (保持上下文)               │
│             │    └─ 缓存未命中 → 创建新 AIAgent 实例                     │
│             │                                                          │
│             ├─ 5. Agent.run(event.text)                                │
│             │    └─ Claude Agent SDK → LLM API → 流式输出收集           │
│             │                                                          │
│             └─ 6. DeliveryRouter.deliver(response)                     │
│                  ├─ origin → 回发到消息来源平台                           │
│                  ├─ wecom:room-xxx → 发送到指定企微群                    │
│                  ├─ local → 保存到 ~/.devai/deliveries/                 │
│                  └─ dead_target → 跳过 (永久失败标记)                    │
│                                                                        │
└──────────────────────────────────────────────────────────────────────┘
```

### SessionSource 会话键构建

```
SessionSource:
  platform:    "wecom"
  chat_id:     "room-001"
  chat_type:   "group"
  user_id:     "user-42"

get_session_key(source):
  dm:      "wecom:dm:user-42:user-42:default"
  group:   "wecom:group:room-001:default"
  thread:  "wecom:thread:room-001:thread-1:default"
  channel: "wecom:channel:room-001:default"
```

### 内置斜杠命令 (9个)

| 命令 | 别名 | 功能 |
|------|------|------|
| `/new` | `/reset`, `/clear` | 开始新对话 |
| `/model` | — | 查看/切换 AI 模型 |
| `/skills` | — | 浏览已安装技能 |
| `/memory` | — | 查看/添加/搜索记忆 |
| `/usage` | `/stats` | 查看使用统计 |
| `/compress` | — | 手动触发上下文压缩 |
| `/stop` | — | 停止当前操作 |
| `/help` | `/?` | 显示帮助信息 |
| `/status` | — | 查看平台连接状态 |

---

## API 多租户架构

DevAI API 基于 Claude Agent SDK 官方推荐的多租户模式，实施**五层隔离**：

```
┌──────────────────────────────────────────────────────────────────────┐
│              DevAI API 五层隔离架构 (Claude Agent SDK)               │
├──────────────────────────────────────────────────────────────────────┤
│                                                                        │
│  Layer 1: setting_sources: []                                          │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  不加载任何文件系统配置 (AGENTS.md, CLAUDE.md 等)                 │  │
│  │  防止租户 A 的项目文件污染租户 B 的 Agent 行为                    │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
│  Layer 2: CLAUDE_CODE_DISABLE_AUTO_MEMORY=1                           │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  阻止自动加载全局记忆文件 (MEMORY.md, USER.md)                    │  │
│  │  每个租户通过自己的 MemoryStore 管理记忆                          │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
│  Layer 3: 每租户独立 cwd (工作目录)                                     │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  data/api/agents/<tenant_id>/<user_id>/                          │  │
│  │  沙箱化文件系统访问，租户间完全隔离                                │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
│  Layer 4: 每租户独立 CLAUDE_CONFIG_DIR                                │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  data/api/agents/<tenant_id>/<user_id>/.claude/                   │  │
│  │  租户特定的 Agent 配置，互不可见                                   │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
│  Layer 5: 每租户独立 egress 规则 (网络访问策略)                          │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  通过环境变量限制每个租户的网络访问范围                             │  │
│  │  生产环境可配置为仅允许租户自己的外部 API 端点                     │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
│  存储层隔离:                                                            │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  sessions.db:  data/api/tenants/<tenant_id>/sessions.db          │  │
│  │  memory:       memories/tenants/<tenant_id>/MEMORY.md            │  │
│  │  skills:       skills/tenants/<tenant_id>/                       │  │
│  │  cron jobs:    cron/tenants/<tenant_id>/                         │  │
│  │  api keys:     auth/tenants/<tenant_id>/                         │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
│  AgentPool LRU 缓存:                                                    │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  容量: 128 Agent 实例                                            │  │
│  │  逐出策略: 闲时 TTL 3600s + LRU                                  │  │
│  │  后台逐出线程: 每 300s 检查一次                                    │  │
│  │  Key: tenant_id:user_id                                          │  │
│  │  配置变更检测: model/api_key/base_url 变更时重建 Agent            │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                        │
└──────────────────────────────────────────────────────────────────────┘
```

### 请求生命周期

```
HTTP Request
  → CORS Middleware (最外层)
  → AuthMiddleware (JWT 验证)
     ├── 排除路径: /api/health, /api/docs, /api/redoc, /api/v1/auth/*
     ├── Authorization: Bearer <token>
     └── 注入 request.state.user = {user_id, tenant_id, scopes, ...}
  → TenantIsolationMiddleware (租户验证)
     ├── 读取 request.state.user.tenant_id
     └── 设置响应头 X-Tenant-Id
  → Route Handler
     ├── get_current_user(Depends) → 验证 JWT
     ├── get_agent_pool() → AgentPool 单例
     ├── get_session_store() → APISessionStore 单例
     └── 业务逻辑
  → Response (JSON or SSE Stream)
```

---

## 核心数据流图

### 场景 1: 一次完整的 Messenger Chat 对话

```
用户 (企业微信)
  │
  ├─ 发送消息 "帮我写一个排序函数"
  │
  ▼
企业微信 Webhook → WeComAdapter.receive()
  │
  ├─ 解密消息体 (AES)
  ├─ 构造 MessageEvent
  │
  ▼
GatewayRunner._handle_message(event)
  │
  ├─ 1. AuthMiddleware.check_access()
  │    └─ PairingStore.is_approved("wecom", "user-001") → True
  │
  ├─ 2. SlashDispatcher.dispatch()
  │    └─ 不匹配 "帮我..." (非斜杠命令)
  │
  ├─ 3. SessionManager.get_or_create_agent(source)
  │    ├─ key = "wecom:dm:user-001:user-001:default"
  │    ├─ 缓存命中 → AIAgent 实例 (保持上下文)
  │    └─ SessionManager.record_message(source)
  │
  ├─ 4. agent.run("帮我写一个排序函数")
  │    ├─ _build_system_prompt()
  │    │    ├─ Stable: DEFAULT_AGENT_IDENTITY + Skills List + Platform Hints
  │    │    └─ Volatile: memory_snapshot + timestamp
  │    │
  │    ├─ ClaudeAgentOptions(system_prompt, model, allowed_tools, cwd)
  │    │
  │    ├─ query(prompt, options) → Stream[Message]
  │    │    ├─ Message(type="assistant", content=[text_block, tool_use, ...])
  │    │    └─ Message(type="tool_result", ...)
  │    │
  │    └─ _format_sdk_message() → 流式 yield 给 Gateway
  │
  ├─ 5. DeliveryRouter.deliver(response)
  │    └─ WeComAdapter.send_message(target, content)
  │         └─ HTTP POST 企业微信 API → 用户看到回复
  │
  └─ 6. [异步] 后台复盘 → learning/review.py
       └─ 提取关键信息 → MemoryStore.add(...)
```

### 场景 2: 记忆写入流程

```
Agent 决定记录一条记忆:
  │
  ▼
MemoryStore.add("user", "用户偏好 Python 3.11+ 的 match 语法")
  │
  ├─ _normalize_target("user") → "user"
  │
  ├─ _scan_injection(content)
  │    └─ 检查是否匹配 _INJECTION_PATTERNS (9种模式)
  │    └─ 安全 → 继续
  │
  ├─ 获取 _lock (threading.Lock)
  │
  ├─ _lock_file(path) → ".lock" 侧车文件
  │    ├─ Windows: msvcrt.locking(fd, LK_LOCK)
  │    └─ Unix: fcntl.flock(fd, LOCK_EX)
  │
  ├─ _verify_no_drift("user")
  │    ├─ 读取磁盘 USER.md → 计算 checksum
  │    ├─ 与内存 checksum 比较
  │    └─ 不匹配 → 创建 .bak + 返回 "Error: 检测到外部漂移"
  │
  ├─ user_entries.append("用户偏好 Python 3.11+ 的 match 语法")
  │
  ├─ _enforce_char_limit(user_entries, 1375)
  │    └─ while sum(len(e)) > 1375: pop(0)  # FIFO 淘汰
  │
  ├─ _atomic_write(user_path, _entries_to_text(user_entries))
  │    ├─ tempfile.mkstemp() → write(content.encode) → fsync
  │    └─ os.replace(tmp_path, user_path)  # 原子替换
  │
  ├─ _update_checksum("user")
  │
  ├─ 释放文件锁
  │
  └─ 返回 "已添加到 user 记忆"
```

### 场景 3: 技能创建流程

```
/create_skill 调用:
  │
  ▼
skills/manager.py:create_skill("python-sorting", "coding", content, skills_dir)
  │
  ├─ _validate_name("python-sorting")
  │    └─ SKILL_NAME_RE: ^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$
  │    └─ 通过 → 继续
  │
  ├─ 检查 skills_dir/python-sorting/SKILL.md 是否已存在
  │    └─ 未存在 → 继续
  │
  ├─ 处理 content:
  │    ├─ 无 frontmatter → 注入: _build_frontmatter_block(name, category, desc)
  │    │    ---
  │    │    name: python-sorting
  │    │    description: Python排序算法实现指南
  │    │    category: coding
  │    │    version: 1.0.0
  │    │    created: 2026-07-26T...
  │    │    ---
  │    │
  │    └─ 有 frontmatter → validate required keys (name, description)
  │
  ├─ skill_dir.mkdir(parents=True)
  │
  ├─ skill_path.write_text(full_content, encoding="utf-8")
  │
  └─ 返回 {"success": True, "path": str(skill_path), "error": None}
  │
  ▼
Agent.invalidate_prompt_cache()  ← 下次对话 Skill 即出现在索引中
```

### 场景 4: 定时任务 (Cron) 执行流程

```
CronScheduler (后台守护线程)
  │
  ├─ 每 tick_interval 秒扫描一次所有租户的 crons
  │
  ├─ 对每个启用的 job:
  │    ├─ 检查 should_fire(job.schedule)
  │    │    ├─ type=cron → 解析 5-field cron 表达式
  │    │    └─ type=interval → 检查距上次执行是否已过 value 秒
  │    │
  │    ├─ 触发执行:
  │    │    ├─ 创建子 Agent 会话 (专用 session_id)
  │    │    ├─ agent.run(job.prompt) → 收集输出
  │    │    └─ 写入输出: cron/tenants/<tenant>/output/<job_id>/<ts>.md
  │    │
  │    ├─ 交付: DeliveryRouter.deliver(job.delivery)
  │    │    ├─ "origin" → 回发到消息来源
  │    │    └─ "wecom:room-xxx" → 发送到指定群
  │    │
  │    └─ 记录执行: job.last_run_at = now, job.run_count += 1
  │
  └─ 每 N 次执行后: prune_outputs (保留最近 50 个)
```
