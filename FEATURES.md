# DevAI（淬渊 Cuiyuan）功能清单

> 面向中文开发者的可自部署个人 AI 助手 —— 具备闭环比学习和深度记忆系统。
> 本文档汇总项目当前已实现的全部功能模块（随迭代持续更新）。

---

## 一、对话与 Agent 核心

### 1.1 对话引擎
- **流式对话**：SSE 流式输出，支持推理模型 thinking（reasoning_content）实时透传
- **多轮上下文**：严格 user/assistant 交替，工具调用轮次闭环
- **模型灵活**：DeepSeek 默认，支持任意 OpenAI 兼容端点 / 多模型配置（`DEVAI_MODELS`）+ 会话级模型记忆
- **上下文压缩**：超阈值自动 LLM 摘要压缩（保留头尾 + 迭代再压缩 + role 交替保护 + 孤儿工具对清理）
- **实时 Token 消耗**：对话中显示输入/输出/缓存命中 token + 上下文占用进度条（含工具定义占比）

### 1.2 健壮性（故障与错误恢复）
- **统一错误分类器**：429/401/5xx/上下文超限分类 → 决定重试/压缩/中止；指数退避 + 抖动；auth 错误不误触熔断
- **熔断器**：三态熔断（CLOSED/OPEN/HALF_OPEN），按 llm/search/mcp/vision 四桶隔离，半开单探测防雪崩
- **流式静默卡死检测**：空闲 180s 无数据自动中止（watchdog）
- **输出触顶接续**：`finish_reason=length` 时自动追加元指令从断点续写拼接
- **重复调用循环检测**：工具名+参数指纹，连续相同调用注入警告引导换策略，硬阈值强制终止
- **压缩熔断**：LLM 摘要连续失败自动降级规则回退
- **Token 兜底**：单条超大截断 + 总量超窗口丢最旧（tiktoken 离线缓存）

### 1.3 状态栏与任务规划
- **任务规划（todo）**：Agent 自动拆解任务，create/done/undo/list 全程可见
- **环境状态**：系统 OS/Shell/Python、工作目录、工具调用 Top5、距上次回复间隔
- **工具调用追踪**：`[HH:MM:SS][工具调用 #N]` 时间戳前缀 + 重复调用提醒

---

## 二、记忆系统（四层）

| 层 | 实现 | 说明 |
|---|---|---|
| 短期缓存 | PromptCache | 前缀缓存命中，聊天头显示命中率 % |
| 长期文件 | MEMORY.md / USER.md | 条目化记忆，`§` 分隔，字符上限 |
| 用户画像 | 学习复盘 | 后台提取偏好/画像写入 USER.md |
| 向量语义 | RAG 知识库 | 文档分块 + 向量检索增强生成 |

- **记忆工具**：`memory` 增/删/改/查（子串匹配），`memory_search` 跨库召回
- **冷记忆降权**：90 天未使用自动标记 `[冷记忆]` 排后，不被注入
- **每日自动整理**：LLM 提炼当天对话 → 新增/冲突/归档；冲突人工确认
- **记忆压缩 + 版本化**：P0 重要性淘汰（写归档），`replace` 记录版本链
- **记忆面板**：仪表盘批量清理、维护状态查看

---

## 三、技能系统（自进化）

- **技能 CRUD**：创建/编辑/局部 patch/归档（`.archive/` 可恢复）/支持文件
- **渐进式披露**：列表轻量索引（57 字截断）+ 按需加载全文 + references/templates/scripts
- **自进化**：对话后学习复盘自动 create/patch/edit/archive 技能
- **技能策展（curator）**：后台守护线程，30 天未用自动归档；usage 统计（view/edit/patch/archive）
- **技能包**：Bundle 分组管理
- **agentskills.io 兼容格式**：SKILL.md frontmatter + 标准目录结构

---

## 四、学习闭环（淬火）

- **对话后自动复盘**：后台 fork 独立 LLM 调用，提炼记忆 + 创建/改进技能
- **间隔触发**：每 N 次对话（默认 5），可配置 `DEVAI_LEARNING_ENABLED/INTERVAL`
- **三端覆盖**：API / CLI / gateway 对话后都触发
- **写后 lint**：write_file/edit_file 写入前对 .py 做语法检查，坏文件阻止落盘

---

## 五、工具系统（32+ 内置工具 + MCP + 插件）

### 5.1 内置工具
- **终端/执行**：bash、python_exec（沙盒 Code Interpreter，超时/截断/隔离）
- **文件**：read_file、write_file、edit_file、glob、grep
- **网络**：web_search（多后端回退）、webpage_save（入知识库）、weather、translate
- **屏幕理解**：see_screen（截屏 + 视觉描述）
- **自动操作**：screen_click/type/move/scroll/key/drag（真实鼠标键盘）
- **浏览器**：open_webpage（Chrome/Edge 真实开窗 + 截图视觉理解）、browser
- **接管模式**：screen_takeover（授权期免审批，FAILSAFE 急停）
- **计划/记忆/搜索**：todo、memory、session_search（FTS5 历史会话搜索）
- **知识库**：knowledge_base（RAG 增删查）
- **子代理**：delegate_task（并发批量 + 结果合并）
- **定时**：cronjob、timer、clock
- **消息**：send_message（跨平台推送）

### 5.2 工具门控（check_fn）
- 工具按前置条件自动出现/消失（如 RAG 关闭时 knowledge_base 不进 schema）
- 运行时 fail-closed 拦截 + MCP 断连 server 工具自动隐藏

### 5.3 MCP 集成
- 任意 MCP 服务器接入（stdio/HTTP），工具命名 `server__tool`
- 内置 MCP 服务：filesystem / memory / github / cua-driver 等
- 服务面板：启用/停用、连接状态、工具列表热重载
- 一键安装 cua-driver（Windows 桌面控制驱动）

### 5.4 插件系统
- 三类来源：zip / URL / 本地路径
- 三类能力：技能 / Python 工具 / 生命周期钩子
- `devai plugin` CLI + 前端插件面板

---

## 六、安全与治理

### 6.1 审批模式（4 档）
| 模式 | 行为 |
|---|---|
| auto | 全自动放行（含 bash） |
| standard | 高危审批 / 中危耗预算，预算透支需审批 |
| strict | 全部审批 |
| readonly | 只读放行，修改类直接拒绝不弹窗 |

- 会话级覆盖（持久化）+ 全局 env 默认；接管模式下屏幕工具免审批

### 6.2 风险预算
- 工具三级风险（low 自动 / medium 耗 1 点 / high 必审批）
- 每日预算（默认 10），跨天自动重置，按租户隔离

### 6.3 审计日志
- 每个工具调用留痕（工具/参数/结果/outcome/耗时），JSONL 存储
- 审计面板 + 拒绝聚合视图

### 6.4 安全防线
- 危险命令检测（rm -rf / fork bomb 等）+ 工具级风险分级
- 提示注入扫描（工具结果/记忆/技能正文/MCP 描述）
- 插件 SSRF 拦截 + 路径穿越防护 + 密钥脱敏（redact）

---

## 七、智能运维

### 7.1 定时任务（Cron）
- 调度格式：cron 表达式 / 间隔（`30m`/`2h`/`1d`）/ 一次性（ISO/相对时长）
- 执行历史台账（runs）、手动运行、暂停、静默模式 `[SILENT]`
- 中文调度预设（每小时/每天早 8 点/每周一…）+ 人类可读预览
- 完成/失败通知进通知中心；注入 executor 真实执行

### 7.2 守护监控（Guardian）
- 检查器：磁盘剩余 / 进程存活 / URL 健康 / 关键词搜索 / 端口连通 / 证书过期
- 规则级时间窗口门禁（支持跨午夜）+ 冷却防重复
- 告警落盘 + 主动推送（顶栏通知 + 桌面通知 + 浏览器 Notification）
- 新手友好：中文表单 + 5 个一键模板

### 7.3 通知中心
- 微信式顶栏铃铛：聚合守护告警 / 定时任务失败 / 钩子事件
- 角标计数 + 点击跳转面板 + 全部已读（localStorage 持久化）

### 7.4 钩子（Hooks）
- 事件钩子：chat.start/end、tool.call、guardian.alert、cron.complete 等
- 动作：webhook 推送（支持自定义 headers）、命令执行、日志、顶栏通知
- 国内机器人预设（钉钉/飞书/企微）+ 触发历史

### 7.5 Goal 判官模式
- `/goal <目标>` 持久会话目标
- 每轮后 judge 模型判定 done/continue/wait，未完成自动续跑（有界 3 次）

---

## 八、接入方式

### 8.1 Web 前端（15 个面板）
聊天 / 工作区文件 / 知识库 / 记忆 / 技能 / 插件 / MCP 服务 / 定时任务 / 守护 / 钩子 / 通知 / 审计 / 预算 / 统计 / 设置

前端特色：
- ChatGPT/Claude 对话风 UI + 流式增量 Markdown 渲染（代码块流式成形）
- 会话侧栏索引 + 右侧 TOC 大纲 + 对话索引条
- 忙时消息队列 / 流式卡住提示 / 气泡内就地编辑 / 图片放大 + 双击点赞
- 会话搜索高亮 / 模型与审批下拉 / 朗读 / 主题跟随系统
- 命令面板 Ctrl+K / 消息重发 / 相对时间戳

### 8.2 CLI
- `devai` 交互式对话（`:` 冒号命令：model/stats/reset/goal 等）
- 子命令：skills / memory / config / doctor / plugin / gateway

### 8.3 桌面版（Electron）
- 无边框毛玻璃窗口 + 自定义标题栏 + 托盘 + 开机自启
- 全局快捷键 Ctrl+Shift+Space + 系统通知 + 首启引导
- PyInstaller 打包后端 exe，内置离线 tiktoken 缓存

### 8.4 消息平台（Gateway）
- 企业微信 / 飞书 / 微信公众号 / CLI 四端接入
- 会话隔离 + 授权 + 后台进程通知

### 8.5 REST API
- FastAPI 多租户 API，JWT 认证，SSE 流式
- 20+ 路由：chat / conversations / memories / skills / cron / guardian / hooks / audit / budget / stats / workspace / notifications / plugins / mcp / settings

---

## 九、统计与可视化

- 用量统计面板（9 卡）：token 消耗 / 模型分布 / 工具使用 / 成本估算
- 会话统计：input/output tokens、缓存命中率、耗时
- 模型分布详情（按模型分组 token/成本）

---

## 十、部署

- **本地优先**：数据存 `~/.devai/`（config/memories/skills/sessions/audit）
- **多租户**：租户隔离（记忆/技能/定时任务/预算）
- **单命令启动**：`python -m devai.api.run_single`
- **桌面安装包**：NSIS 安装程序 + portable 单 exe

---

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.11+ · FastAPI · litellm · SSE 流式 |
| 模型 | DeepSeek（默认）· 任意 OpenAI 兼容端点 |
| 存储 | SQLite（会话/状态）· JSONL（记忆/审计/告警）· 文件（技能/记忆）· 向量（RAG） |
| 搜索 | FTS5 全文搜索（含 CJK trigram）+ LIKE 兜底 |
| 前端 | 原生 HTML/JS/CSS 单文件（零构建） |
| 桌面 | Electron · PyInstaller |
| 集成 | MCP · 企业微信/飞书/微信公众号 · REST API |

---

*功能随迭代持续演进，最新细节以代码与 `memory` 记录为准。*
