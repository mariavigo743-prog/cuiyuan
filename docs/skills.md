# DevAI 技能开发指南

## 目录

1. [什么是技能](#什么是技能)
2. [SKILL.md 格式规范](#skillmd-格式规范)
3. [渐进式披露架构](#渐进式披露架构)
4. [从零创建新技能](#从零创建新技能)
5. [本地测试技能](#本地测试技能)
6. [技能生命周期](#技能生命周期)
7. [最佳实践](#最佳实践)
8. [内置技能目录](#内置技能目录)

---

## 什么是技能

技能 (Skill) 是 DevAI 的核心扩展机制。每个技能是一个独立的 **SKILL.md** 文件，包含 YAML 前置元数据 (frontmatter) 和 Markdown 指令体。当 Agent 需要特定领域的专业知识时，它会按需加载对应技能的完整指令。

### 为什么要用技能而不是直接写入系统提示词？

1. **Token 高效**：系统提示词只包含 Tier 1 的索引 (name + description)，不加载所有技能的完整内容
2. **按需加载**：Agent 只在需要时加载技能的完整指令（Tier 2），关联文件（Tier 3）更是仅当明确引用时才加载
3. **可插拔**：技能独立存储，可以共享、版本化、安装/卸载
4. **自进化**：Agent 可以自动创建和改进技能
5. **agentskills.io 兼容**：遵循渐进式披露规范，与其他 Agent 框架互操作

### 技能系统架构

```
System Prompt (会话开始)
├── Stable 层
│   ├── DEFAULT_AGENT_IDENTITY    (Agent 身份与行为准则)
│   ├── SKILLS_GUIDANCE           (如何使用技能)
│   ├── MEMORY_GUIDANCE           (如何使用记忆)
│   └── Skills List (Tier 1)      (name + description 索引)
│
├── Context 层 (AGENTS.md 等)
│
└── Volatile 层 (记忆快照 + 时间戳)

Agent 运行时:
  skills_list()     → Tier 1: 扫描所有 SKILL.md 的 frontmatter
  skill_view(name)  → Tier 2: 加载完整 SKILL.md 内容
  skill_view(n, f)  → Tier 3: 加载关联文件 (references/ templates/ scripts/ assets/)
```

---

## SKILL.md 格式规范

### 完整格式

```markdown
---
name: skill-name
description: 一句话描述，用于 Tier 1 索引列表显示
category: software-development
version: 1.0.0
tags: [标签1, 标签2, 标签3]
related_skills: [related-skill-a, related-skill-b]
metadata:
  hermes:
    tags: [标签1, 标签2, 标签3]
---

# 技能标题

## When to Use

何时使用此技能。给 Agent 一个清晰的触发条件。

## Instructions

详细的指令内容。这是 Agent 工作时会遵循的指导。
应该具体、可操作，包含步骤和标准。

## Examples

### 示例 1：场景名称

具体的输入和期望输出，帮助 Agent 理解如何应用指令。

### 示例 2：场景名称

第二个示例展示不同的使用场景。

## References (可选)

- [外部文档链接](https://example.com)
```

### Frontmatter 字段详解

| 字段 | 必填 | 类型 | 说明 |
|------|------|------|------|
| `name` | 是 | string | 技能目录名，lowercase-hyphen，3-64 字符，正则: `^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$` |
| `description` | 是 | string | 一句话描述，用于 Tier 1 索引。应清晰说明技能功能 |
| `category` | 否 | string | 技能分类。常用值见下表。默认 `general` |
| `version` | 否 | string | 语义版本号，如 `1.0.0`。默认 `1.0.0` |
| `tags` | 否 | list | 标签列表，用于搜索和索引 |
| `related_skills` | 否 | list | 关联技能名称列表 |
| `metadata` | 否 | dict | 额外元数据。`metadata.hermes.tags` 为 Hermes Agent 兼容标签 |
| `agent_created` | 否 | bool | 系统字段，标记此技能是否由 Agent 自动创建 |
| `pinned` | 否 | bool | 是否在技能列表中置顶显示 |

### 分类参考

| 分类 | 适用场景 |
|------|----------|
| `software-development` | 编程、架构、DevOps、代码审查 |
| `data-science` | 数据分析、SQL、ML、可视化 |
| `writing` | 文档、写作、翻译、编辑 |
| `design` | UI/UX、前端设计、配色 |
| `business` | 项目管理、商业分析 |
| `general` | 通用用途 |

### Markdown 指令体规范

- 使用标准 Markdown 语法
- 包含清晰的标题层次（##， ###）
- 提供具体的代码示例（标注语言）
- 使用表格组织检查清单和参数
- 最大 2 MB（系统硬限制）

---

## 渐进式披露架构

渐进式披露是 DevAI 技能系统的核心设计理念——**在需要之前不加载完整内容**。

```
Tier 1: skills_list(skills_dir)
┌─────────────────────────────────────────────────────┐
│ 输入: 技能目录路径                                    │
│ 操作: 扫描所有 SKILL.md，只解析 YAML frontmatter      │
│ 输出: [{name, description, category, version}, ...]  │
│ Token 开销: ~50-100 tokens/skill                     │
│ 用途: 系统提示词中的"可用技能"列表                      │
└─────────────────────────────────────────────────────┘
                        │
                        │ Agent 决定需要某技能的完整指令
                        ▼
Tier 2: skill_view("skill-name", skills_dir)
┌─────────────────────────────────────────────────────┐
│ 输入: 技能名称 + 技能目录路径                          │
│ 操作: 加载完整 SKILL.md (frontmatter + markdown body) │
│ 输出: {success, name, content, metadata, support_files}│
│ 包括: 可用关联文件列表 (Tier 3 选项)                   │
│ 用途: Agent 获取完整指令来执行任务                      │
└─────────────────────────────────────────────────────┘
                        │
                        │ Agent 需要查看引用的具体文件
                        ▼
Tier 3: skill_view("skill-name", skills_dir, "references/checklist.md")
┌─────────────────────────────────────────────────────┐
│ 输入: 技能名称 + 技能目录 + 文件相对路径                │
│ 操作: 验证路径在技能目录内，加载文件内容                 │
│ 输出: {success, name, content, tier: 3, file: "..."} │
│ 安全: path.resolve() + relative_to() 验证防路径遍历     │
│ 用途: 加载参考文档、模板、脚本等                        │
└─────────────────────────────────────────────────────┘
```

### Token 节省效果

假设有 7 个内置技能，每个平均 300 行指令：

| 方式 | Token 数 (近似) |
|------|----------------|
| 全部加载到系统提示词 | ~10,000 tokens |
| Tier 1 索引 + 按需 1 个 Tier 2 | ~1,200 tokens |
| 节省 | ~88% |

---

## 从零创建新技能

### 完整示例：创建 "Python 日志配置" 技能

**步骤 1：创建目录结构**

```bash
mkdir -p ~/.devai/skills/python-logging/references
mkdir -p ~/.devai/skills/python-logging/templates
```

**步骤 2：编写 SKILL.md**

创建 `~/.devai/skills/python-logging/SKILL.md`：

```markdown
---
name: python-logging
description: Python 生产级日志配置指南，覆盖结构化 JSON 日志、级别规范、日志轮转、Sentry 集成
category: software-development
version: 1.0.0
tags: [python, logging, 日志, json, 生产配置]
related_skills: [python-debug, fastapi-dev]
---

# Python 日志配置指南

## When to Use

当用户需要配置 Python 应用的日志系统时使用此技能。适用于：
- 新项目初始化日志配置
- 迁移到结构化 JSON 日志
- 配置日志轮转和保留策略
- 集成日志聚合平台（ELK / Loki / Datadog）

## Instructions

### 1. 结构化 JSON 日志（推荐生产环境）

```python
import logging
import json
from datetime import datetime, timezone

class JsonFormatter(logging.Formatter):
    """输出结构化 JSON 格式的日志，便于日志聚合平台采集。"""

    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }
        # 异常信息
        if record.exc_info and record.exc_info[0]:
            log_entry["exception"] = self.formatException(record.exc_info)

        # 业务上下文（通过 extra 传入）
        for key in ("user_id", "request_id", "trace_id", "duration_ms"):
            if hasattr(record, key):
                log_entry[key] = getattr(record, key)

        return json.dumps(log_entry, ensure_ascii=False)
```

### 2. 日志级别使用规范

| 级别 | 何时使用 | 示例 |
|------|----------|------|
| DEBUG | 开发调试细节 | `logger.debug("SQL: %s, params: %s", sql, params)` |
| INFO | 关键业务操作 | `logger.info("订单创建成功 order_id=%s", order.id)` |
| WARNING | 可恢复的异常情况 | `logger.warning("Redis 连接重试第 %d 次", retry)` |
| ERROR | 操作失败但不影响系统 | `logger.error("发送邮件失败 user_id=%s", user.id)` |
| CRITICAL | 系统级故障 | `logger.critical("数据库连接池耗尽")` |

### 3. 日志配置工厂函数

```python
import logging
import logging.handlers
from pathlib import Path

def setup_logging(
    app_name: str,
    log_dir: str = "./logs",
    level: str = "INFO",
    json_format: bool = True,
    max_bytes: int = 10 * 1024 * 1024,  # 10 MB
    backup_count: int = 10,
) -> None:
    """配置应用日志系统。

    Args:
        app_name: 应用名称，用于日志文件和 logger 前缀。
        log_dir: 日志目录路径。
        level: 根日志级别。
        json_format: 是否使用 JSON 格式（False 则使用文本格式）。
        max_bytes: 单个日志文件最大大小。
        backup_count: 保留的历史文件数。
    """
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper()))

    # 清除已有的处理器
    root.handlers.clear()

    # 应用日志文件（带轮转）
    app_handler = logging.handlers.RotatingFileHandler(
        log_path / f"{app_name}.log",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    app_handler.setLevel(logging.DEBUG)

    # 错误日志单独文件
    error_handler = logging.handlers.RotatingFileHandler(
        log_path / f"{app_name}.error.log",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    error_handler.setLevel(logging.ERROR)

    # 控制台输出（开发环境）
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)

    # 设置格式
    if json_format:
        json_fmt = JsonFormatter()
        app_handler.setFormatter(json_fmt)
        error_handler.setFormatter(json_fmt)
    else:
        text_fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        app_handler.setFormatter(text_fmt)
        error_handler.setFormatter(text_fmt)

    root.addHandler(app_handler)
    root.addHandler(error_handler)
    root.addHandler(console_handler)

    # 抑制第三方库的过多日志
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

    root.info("%s 日志系统已初始化", app_name)
```

### 4. 请求上下文追踪

```python
import contextvars
import uuid

# 使用 contextvars 在异步环境中传递请求 ID
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default=""
)
trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "trace_id", default=""
)


class ContextFilter(logging.Filter):
    """将 request_id 和 trace_id 注入日志记录。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get("")
        record.trace_id = trace_id_var.get("")
        return True


# 在 FastAPI 中间件中使用:
# @app.middleware("http")
# async def add_trace_context(request: Request, call_next):
#     request_id_var.set(str(uuid.uuid4())[:8])
#     trace_id = request.headers.get("X-Trace-Id", str(uuid.uuid4()))
#     trace_id_var.set(trace_id)
#     response = await call_next(request)
#     response.headers["X-Request-Id"] = request_id_var.get()
#     return response
```

## Examples

### 示例 1：FastAPI 应用添加结构化日志

```python
# app/main.py
from app.logging_config import setup_logging

# 应用启动时初始化
setup_logging(
    app_name="my-api",
    log_dir="/var/log/my-api",
    level="INFO",
    json_format=True,
)

# 之后在任意模块中使用
import logging
logger = logging.getLogger(__name__)

@app.get("/users/{user_id}")
async def get_user(user_id: int):
    logger.info("获取用户信息 user_id=%d", user_id)
    # ...
```

### 示例 2：添加业务上下文

```python
logger.info(
    "订单支付成功",
    extra={
        "user_id": user.id,
        "order_id": order.id,
        "amount": str(order.total),
        "duration_ms": 245,
    },
)
# JSON 输出中包含这些额外字段
```

## References

- [Python logging 官方文档](https://docs.python.org/3/library/logging.html)
- [Python logging Cookbook](https://docs.python.org/3/howto/logging-cookbook.html)
- 关联文件: [references/log-levels.md](references/log-levels.md)
- 模板: [templates/logging_config.py](templates/logging_config.py)
```

**步骤 3：添加关联文件（可选）**

```bash
# 参考文档
cat > ~/.devai/skills/python-logging/references/log-levels.md << 'EOF'
# 日志级别速查表

| 级别 | 数值 | 说明 |
|------|------|------|
| CRITICAL | 50 | 系统崩溃，需要立即人工介入 |
| ERROR | 40 | 功能故障，但系统仍可运行 |
| WARNING | 30 | 潜在问题，值得关注 |
| INFO | 20 | 正常业务流程记录 |
| DEBUG | 10 | 诊断信息 |
| NOTSET | 0 | 不设置级别（继承父 logger） |
EOF

# 代码模板
cat > ~/.devai/skills/python-logging/templates/logging_config.py << 'EOF'
"""日志配置模板 — 直接复制到项目中使用。"""
# ... (完整的 setup_logging 函数代码)
EOF
```

**步骤 4：验证技能已安装**

```bash
devai skills
# 应该看到 python-logging 出现在列表中
```

---

## 本地测试技能

### 方式一：通过 CLI 验证

```bash
# 查看技能列表 (Tier 1)
devai skills

# 查看技能详情 (Tier 2)
devai skills --name python-logging

# 在对话中触发技能
devai "请帮我给当前项目配置结构化 JSON 日志"
# Agent 应该自动加载 python-logging 技能
```

### 方式二：通过 API 验证

```bash
# Tier 1: 列出技能
curl http://localhost:8000/api/v1/skills/ \
  -H "Authorization: Bearer <token>"

# Tier 2: 查看详情
curl http://localhost:8000/api/v1/skills/python-logging \
  -H "Authorization: Bearer <token>"

# Tier 3: 查看关联文件
curl "http://localhost:8000/api/v1/skills/python-logging?file=references/log-levels.md" \
  -H "Authorization: Bearer <token>"
```

### 方式三：编程式测试

```python
from pathlib import Path
from devai.skills.index import skills_list, skill_view

skills_dir = Path("~/.devai/skills").expanduser()

# Tier 1
all_skills = skills_list(skills_dir)
for s in all_skills:
    print(f"{s['name']} — {s['description']}")

# Tier 2
result = skill_view("python-logging", skills_dir)
if result["success"]:
    print(f"Content length: {len(result['content'])} chars")
    print(f"Support files: {result['support_files']}")

# Tier 3
result = skill_view("python-logging", skills_dir, "references/log-levels.md")
if result["success"]:
    print(result["content"])
```

---

## 技能生命周期

```
┌──────────┐     ┌──────────┐     ┌──────────┐     ┌──────────┐
│ 创建      │────▶│ 活跃      │────▶│ 陈旧      │────▶│ 归档      │
│ (create)  │     │ (active)  │     │ (stale)   │     │ (archive) │
└──────────┘     └──────────┘     └──────────┘     └──────────┘
                       │                 │
                       │ 编辑/修补        │ Curator 定期检查
                       ▼                 ▼
                  ┌──────────┐     ┌──────────┐
                  │ 优化      │     │ 合并      │
                  │ (edit/    │     │ (absorbed │
                  │  patch)   │     │  _into)   │
                  └──────────┘     └──────────┘
```

### 各阶段说明

| 阶段 | 触发条件 | 系统行为 |
|------|----------|----------|
| **创建** | 用户或 Agent 调用 `create_skill()` | 创建目录 + SKILL.md，注入 frontmatter |
| **活跃** | 技能被创建并可用 | 出现在 skills_list() 中，可被 Agent 加载 |
| **编辑** | 调用 `edit_skill()` 或 `patch_skill()` | 创建时间戳备份，更新 SKILL.md 内容 |
| **陈旧** | `last_activity_at > 30 天` (stale_days 配置) | Curator 可将其识别为需要审查的候选 |
| **归档** | 调用 `delete_skill()` | 移动到 .archive/ 目录，保留时间戳文件名 |
| **合并** | `delete_skill(absorbed_into="other-skill")` | 归档 + 创建 .absorbed_into 标记文件 |

### 使用统计追踪

系统通过 `usage.json` 自动追踪每个技能的使用情况：

```json
{
  "code-review": {
    "name": "code-review",
    "view_count": 156,
    "use_count": 89,
    "patch_count": 3,
    "edit_count": 1,
    "last_activity_at": "2026-07-25T14:30:00Z",
    "created_at": "2026-01-15T00:00:00Z",
    "agent_created": false
  }
}
```

| 统计字段 | 说明 |
|----------|------|
| `view_count` | skill_view() 被调用次数 |
| `use_count` | 技能被实际执行次数 |
| `patch_count` | patch_skill() 被调用次数 |
| `edit_count` | edit_skill() 被调用次数 |
| `last_activity_at` | 最后活动时间 (ISO 8601) |
| `agent_created` | 是否由 Agent 自动创建 |

---

## 最佳实践

### 1. 描述要具体

```markdown
# ❌ 太宽泛
description: 帮助写代码

# ✅ 精准
description: Python FastAPI 项目开发指南，覆盖项目结构、路由设计、Pydantic 模型、依赖注入和异步处理
```

### 2. 指令要可操作

```markdown
# ❌ 太抽象
## Instructions
写代码时要考虑性能。

# ✅ 可操作
## Instructions
### 性能检查清单
1. 检查 ORM 查询是否有 N+1 问题
2. 使用 EXPLAIN ANALYZE 分析慢查询
3. 确认批量操作使用了批次处理
4. 验证缓存策略并声明失效逻辑
```

### 3. 包含完整的代码示例

```python
# ❌ 伪代码
def process_data():
    # 处理数据
    pass

# ✅ 可运行的完整示例
from typing import Optional
import httpx

async def fetch_user_data(user_id: int) -> Optional[dict]:
    """从用户服务获取用户数据，带重试和超时。"""
    async with httpx.AsyncClient(timeout=10.0) as client:
        for attempt in range(3):
            try:
                resp = await client.get(f"http://user-service/users/{user_id}")
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPError:
                if attempt == 2:
                    return None
                await asyncio.sleep(2 ** attempt)
```

### 4. 结构化组织内容

- 使用清晰的 `##` 和 `###` 标题层次
- 检查清单用 Markdown 表格
- 代码块标注语言类型
- 示例独立成章
- 关联文件放在子目录中按需加载

### 5. 关联文件策略

```
skill-name/
├── SKILL.md                        # 核心指令（保持简洁，< 500 行）
├── references/                     # 参考文档（按需加载）
│   ├── api-reference.md            # API 详细参考
│   ├── configuration-guide.md      # 配置详细指南
│   └── advanced-patterns.md        # 高级模式
├── templates/                      # 代码模板（按需加载）
│   ├── project-structure/          # 项目脚手架
│   └── config-template.yaml        # 配置模板
└── scripts/                        # 辅助脚本（按需加载）
    └── setup.sh                    # 环境搭建脚本
```

### 6. 版本管理

```markdown
---
name: my-skill
version: 2.1.0
---

## 变更日志

### v2.1.0 (2026-07-26)
- 新增异步处理最佳实践章节
- 更新 Docker 部署示例以使用 Python 3.12

### v2.0.0 (2026-06-15)
- 重构项目结构建议
- 移除过时的同步 ORM 示例（破坏性变更）
```

### 7. 安全考量

- 技能指令中不要包含硬编码的密钥、Token 或密码
- 使用环境变量引用 `${VAR}` 而非直接写值
- 关联文件同样适用于大小限制（2 MB）
- 路径遍历防护由系统自动处理（无需在技能中考虑）

---

## 内置技能目录

DevAI 预装了 7 个中文开发技能：

### 1. code-review — 代码审查

**文件：** `skills/code-review/SKILL.md`
**分类：** software-development
**行数：** ~217 行

五维度全面代码审查流程：

- **安全**：SQL 注入、XSS、敏感信息泄露、权限校验、文件上传、依赖安全、SSRF、反序列化 (8 项)
- **性能**：N+1 查询、无索引查询、内存占用、缓存策略、连接管理、循环内 I/O (6 项)
- **逻辑正确性**：边界条件、并发安全、错误处理、幂等性、数据类型、条件覆盖 (6 项)
- **代码规范**：命名、函数长度、圈复杂度、魔法数字、重复代码、注释质量 (6 项)
- **可维护性**：测试覆盖、配置分离、向后兼容、日志充足、文档同步 (5 项)

P0（阻断）/ P1（重要）/ P2（建议）三级分级，附完整代码示例。

### 2. git-workflow — Git 工作流

**文件：** `skills/git-workflow/SKILL.md`
**分类：** software-development
**行数：** ~239 行

- 分支策略：Trunk-Based Development + Git Flow 简化版
- Conventional Commits：9 种 type 枚举 + commitlint 配置
- PR 描述模板：`.github/PULL_REQUEST_TEMPLATE.md`
- Rebase vs Merge 决策树
- 冲突解决完整流程

### 3. python-debug — Python 调试

**文件：** `skills/python-debug/SKILL.md`
**分类：** software-development
**行数：** ~292 行

- pdb 交互式调试器（10 个常用命令 + 条件断点 + 事后剖析）
- 生产级 JSON 结构化日志配置
- Traceback 分析：常见错误模式 + 快速诊断
- cProfile 性能剖析 + snakeviz 火焰图
- tracemalloc 内存泄漏定位
- 多线程死锁调试

### 4. fastapi-dev — FastAPI 开发

**文件：** `skills/fastapi-dev/SKILL.md`
**分类：** software-development
**行数：** ~374 行

- 推荐项目结构（routes / schemas / services / repositories）
- 路由设计模式（分页、搜索、权限、OpenAPI 文档增强）
- Pydantic V2 模型：field_validator、model_validator
- 依赖注入：JWT 认证、数据库会话、权限检查
- 异步最佳实践：asyncio.gather、run_in_executor
- pytest 测试：AsyncClient + ASGITransport
- 生产部署：Docker 多阶段构建 + Gunicorn + Uvicorn

### 5. sql-optimize — SQL 优化

**文件：** `skills/sql-optimize/SKILL.md`
**分类：** data-science
**行数：** ~289 行

- EXPLAIN ANALYZE 输出解读（PG + MySQL）
- 索引策略：复合/覆盖/部分/全文搜索索引
- 6 种常见反模式及重写方案
  - 函数包裹索引列 → 范围查询 / 表达式索引
  - SELECT * + 多余 JOIN → 只查需要的列
  - WHERE OR → UNION ALL
  - 大偏移量分页 → 游标分页
  - 循环逐条 SQL → WHERE IN / ANY
  - 隐式类型转换 → 保持一致类型
- PostgreSQL 专项：并行查询、物化视图、表分区
- MySQL 专项：慢查询日志、InnoDB 缓冲池、utf8mb4

### 6. api-doc-gen — API 文档生成

**文件：** `skills/api-doc-gen/SKILL.md`
**分类：** software-development
**行数：** ~335 行

- API 文档标准模板结构
- 单接口文档格式（Endpoint + 参数表 + 请求/响应示例 + 错误码）
- 认证文档模式
- OpenAPI/Swagger 最佳实践（FastAPI 自动生成增强）
- 文档质量检查清单（10 项）
- 幂等性支付接口完整文档示例

### 7. wechat-bot-dev — 微信机器人开发

**文件：** `skills/wechat-bot-dev/SKILL.md`
**分类：** software-development
**行数：** ~326 行

- 三大平台对比：个人号 / 公众号 / 企业微信
- FastAPI Webhook 接收消息（XML 解析 + 签名验证）
- 消息可靠性保证：排重、异步处理、错误兜底
- 主动推送：客服消息（48h）+ 模板消息
- Access Token 管理器（双重检查锁并发安全）
- 企业微信群机器人 Webhook
- 常见踩坑记录（11 个问题 + 解决方案）
- 智能客服完整流程示例
