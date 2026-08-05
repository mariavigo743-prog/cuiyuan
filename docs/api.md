# DevAI API 参考

## 目录

1. [认证](#认证)
2. [端点总览](#端点总览)
3. [Chat 端点组](#chat-端点组)
4. [Conversations 端点组](#conversations-端点组)
5. [Memories 端点组](#memories-端点组)
6. [Skills 端点组](#skills-端点组)
7. [Cron 端点组](#cron-端点组)
8. [System 端点组](#system-端点组)
9. [SSE 流式协议](#sse-流式协议)
10. [错误响应格式](#错误响应格式)
11. [速率限制与租户隔离](#速率限制与租户隔离)

---

## 认证

DevAI API 使用 **JWT Bearer Token** 进行认证。所有端点（除 `/api/health`、`/api/docs`、`/api/redoc`、`/api/v1/auth/login`、`/api/v1/auth/register`）均需在 HTTP 请求头中携带有效令牌。

### 获取 Token

```
POST /api/v1/auth/login
POST /api/v1/auth/register
```

**请求示例：**

```bash
curl -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{
    "username": "admin",
    "password": "your-password"
  }'
```

**响应示例：**

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer"
}
```

### 使用 Token

在所有受保护请求中携带：

```
Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...
```

### Token 参数说明

| 参数 | 说明 |
|------|------|
| `access_token` | 短期访问令牌，默认有效期 **60 分钟** |
| `refresh_token` | 长期刷新令牌，默认有效期 **30 天** |
| `token_type` | 固定值 `"bearer"` |

### Token Payload 结构

```json
{
  "sub": "user-42",          // 用户 ID
  "tenant_id": "acme-corp",  // 租户 ID
  "scopes": ["chat:read", "chat:write"],  // 权限范围
  "iat": 1690000000,         // 签发时间 (Unix timestamp)
  "exp": 1690003600,         // 过期时间
  "jti": "abc123def456",     // 唯一令牌标识
  "type": "access"           // 令牌类型
}
```

### 刷新 Token

```
POST /api/v1/auth/token/refresh
Authorization: Bearer <refresh_token>
```

### API Key 认证（服务间调用）

在开发环境中，也支持通过 `X-API-Key` header 进行认证：

```bash
curl -H "X-API-Key: dvai-..." http://localhost:8000/api/v1/chat/
```

**注意：** API Key 前缀为 `dvai-`，生产环境中需要配置密钥存储。

---

## 端点总览

| 方法 | 路径 | 说明 | 认证 |
|------|------|------|------|
| `POST` | `/api/v1/chat/` | 发起对话 (SSE 流式/非流式) | Bearer Token |
| `GET` | `/api/v1/conversations/` | 列出会话 | Bearer Token |
| `GET` | `/api/v1/conversations/{id}` | 获取会话详情 | Bearer Token |
| `GET` | `/api/v1/conversations/{id}/messages` | 获取会话消息 | Bearer Token |
| `PATCH` | `/api/v1/conversations/{id}/title` | 更新会话标题 | Bearer Token |
| `DELETE` | `/api/v1/conversations/{id}` | 删除会话 (软删除) | Bearer Token |
| `POST` | `/api/v1/conversations/search` | 全文搜索会话 | Bearer Token |
| `POST` | `/api/v1/conversations/{id}/search` | 搜索会话内消息 | Bearer Token |
| `GET` | `/api/v1/memories/` | 列出记忆条目 | Bearer Token |
| `POST` | `/api/v1/memories/` | 添加记忆条目 | Bearer Token |
| `PUT` | `/api/v1/memories/` | 替换记忆条目 | Bearer Token |
| `DELETE` | `/api/v1/memories/` | 删除记忆条目 | Bearer Token |
| `POST` | `/api/v1/memories/batch` | 批量操作记忆 | Bearer Token |
| `GET` | `/api/v1/skills/` | 列出技能 (Tier 1) | Bearer Token |
| `GET` | `/api/v1/skills/{name}` | 查看技能详情 (Tier 2-3) | Bearer Token |
| `POST` | `/api/v1/skills/` | 创建技能 | Bearer Token |
| `PUT` | `/api/v1/skills/{name}` | 全量编辑技能 | Bearer Token |
| `PATCH` | `/api/v1/skills/{name}` | 局部编辑技能 | Bearer Token |
| `DELETE` | `/api/v1/skills/{name}` | 归档技能 | Bearer Token |
| `POST` | `/api/v1/skills/{name}/files` | 写入关联文件 | Bearer Token |
| `DELETE` | `/api/v1/skills/{name}/files` | 删除关联文件 | Bearer Token |
| `GET` | `/api/v1/cron/` | 列出定时任务 | Bearer Token |
| `GET` | `/api/v1/cron/{job_id}` | 获取任务详情 | Bearer Token |
| `POST` | `/api/v1/cron/` | 创建定时任务 | Bearer Token |
| `PATCH` | `/api/v1/cron/{job_id}` | 更新定时任务 | Bearer Token |
| `DELETE` | `/api/v1/cron/{job_id}` | 删除定时任务 | Bearer Token |
| `GET` | `/api/v1/cron/{job_id}/outputs` | 列出任务输出 | Bearer Token |
| `GET` | `/api/v1/cron/{job_id}/outputs/{file}` | 读取输出内容 | Bearer Token |
| `POST` | `/api/v1/cron/{job_id}/outputs/prune` | 清理旧输出 | Bearer Token |
| `GET` | `/api/v1/cron/scheduler/status` | 调度器状态 | Bearer Token |
| `GET` | `/api/health` | 健康检查 | 无 |

---

## Chat 端点组

### POST /api/v1/chat/ — 发起对话

**默认使用 SSE 流式返回。** 通过 `stream: false` 可切换为非流式。

**认证：** Bearer Token

#### 请求体 (ChatRequest)

```json
{
  "message": "你好，帮我写一个 Python 函数",
  "conversation_id": null,
  "model": "deepseek:deepseek-chat",
  "stream": true
}
```

| 字段 | 类型 | 必填 | 约束 | 说明 |
|------|------|------|------|------|
| `message` | string | 是 | 1 - 100,000 字符 | 用户输入消息 |
| `conversation_id` | string | 否 | — | 已有会话 ID，不传则创建新会话 |
| `model` | string | 否 | — | 指定模型，如 `deepseek:deepseek-chat`，覆盖租户默认值 |
| `stream` | boolean | 否 | 默认 `true` | 是否使用 SSE 流式输出 |

#### 响应 (SSE 流式, stream=true)

```
HTTP/1.1 200 OK
Content-Type: text/event-stream
Cache-Control: no-cache
Connection: keep-alive
X-Accel-Buffering: no
X-Conversation-Id: abc123def456
X-Tenant-Id: acme-corp

data: {"type":"text","content":"你好！我来帮你写一个 Python 函数。\n\n"}

data: {"type":"text","content":"这是一个快速排序的实现：\n\n```python\n"}

data: {"type":"text","content":"def quicksort(arr):\n    if len(arr) <= 1:\n        return arr\n"}

data: {"type":"text","content":"    pivot = arr[len(arr) // 2]\n    left = [x for x in arr if x < pivot]\n    middle = [x for x in arr if x == pivot]\n    right = [x for x in arr if x > pivot]\n    return quicksort(left) + middle + quicksort(right)\n```\n\n这个实现使用了列表推导式，时间复杂度 O(n log n)，空间复杂度 O(n)。"}

data: {"type":"done","conversation_id":"abc123def456"}
```

SSE 事件类型详见 [SSE 流式协议](#sse-流式协议) 章节。

#### 响应 (非流式, stream=false)

```json
{
  "conversation_id": "abc123def456",
  "response": "完整响应文本...",
  "model": "deepseek:deepseek-chat",
  "tool_calls": [],
  "usage": null
}
```

#### cURL 示例

**流式调用：**

```bash
curl -X POST http://localhost:8000/api/v1/chat/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "message": "帮我写一个 Python 的快速排序函数",
    "conversation_id": null,
    "stream": true
  }'
```

**非流式调用：**

```bash
curl -X POST http://localhost:8000/api/v1/chat/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "message": "帮我写一个 Python 的快速排序函数",
    "stream": false
  }'
```

**续写已有会话：**

```bash
curl -X POST http://localhost:8000/api/v1/chat/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "message": "能不能再优化一下？",
    "conversation_id": "abc123def456",
    "stream": true
  }'
```

#### 响应状态码

| 状态码 | 说明 |
|--------|------|
| 200 | SSE 流式成功 / 非流式成功返回 ChatResponse |
| 401 | Token 缺失、过期或无效 |
| 403 | 无权访问该会话（租户不匹配） |
| 404 | 指定的 conversation_id 不存在 |

---

## Conversations 端点组

### GET /api/v1/conversations/ — 列出会话

```bash
curl http://localhost:8000/api/v1/conversations/?limit=50 \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**响应：**

```json
{
  "conversations": [
    {
      "id": "abc123def456",
      "title": "Python 函数编写",
      "model": "deepseek:deepseek-chat",
      "provider": "deepseek",
      "source_platform": "api",
      "started_at": "2026-07-26T08:30:00Z",
      "ended_at": null,
      "input_tokens": 1500,
      "output_tokens": 800,
      "message_count": 12
    }
  ],
  "total": 1,
  "tenant_id": "acme-corp"
}
```

### GET /api/v1/conversations/{id} — 获取会话详情

```bash
curl http://localhost:8000/api/v1/conversations/abc123def456?include_messages=true \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**查询参数：**

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `include_messages` | boolean | `true` | 是否包含消息历史 |
| `message_limit` | integer | 不限 | 限制返回的消息数量 |

### GET /api/v1/conversations/{id}/messages — 获取消息列表

```bash
curl "http://localhost:8000/api/v1/conversations/abc123def456/messages?limit=50&offset=0" \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**响应：**

```json
{
  "messages": [
    {
      "id": 1,
      "session_id": "abc123def456",
      "role": "user",
      "content": "帮我写一个 Python 的快速排序",
      "created_at": "2026-07-26T08:30:00Z"
    },
    {
      "id": 2,
      "session_id": "abc123def456",
      "role": "assistant",
      "content": "好的，这是一个快速排序的实现...",
      "created_at": "2026-07-26T08:30:15Z"
    }
  ],
  "total": 2,
  "conversation_id": "abc123def456"
}
```

### PATCH /api/v1/conversations/{id}/title — 更新标题

```bash
curl -X PATCH http://localhost:8000/api/v1/conversations/abc123def456/title \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{"title": "Python 快速排序实现"}'
```

### DELETE /api/v1/conversations/{id} — 删除会话（软删除）

```bash
curl -X DELETE http://localhost:8000/api/v1/conversations/abc123def456 \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

### POST /api/v1/conversations/search — 全文搜索会话

```bash
curl -X POST http://localhost:8000/api/v1/conversations/search \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{"query": "快速排序", "limit": 20}'
```

### POST /api/v1/conversations/{id}/search — 搜索会话内消息

```bash
curl -X POST http://localhost:8000/api/v1/conversations/abc123def456/search \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{"query": "pivot", "limit": 20}'
```

---

## Memories 端点组

### GET /api/v1/memories/ — 列出记忆

```bash
curl http://localhost:8000/api/v1/memories/?target=memory \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**响应：**

```json
{
  "memory": ["用户偏好 Python 3.11+", "项目使用 FastAPI 框架"],
  "user": ["用户名: Alice", "角色: 后端开发者"],
  "memory_count": 2,
  "user_count": 2,
  "tenant_id": "acme-corp"
}
```

### POST /api/v1/memories/ — 添加记忆

```bash
curl -X POST http://localhost:8000/api/v1/memories/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "target": "memory",
    "content": "用户偏好使用 FastAPI 框架"
  }'
```

**靶向字段说明：**

| 值 | 说明 | 存储文件 |
|----|------|----------|
| `memory` | Agent 私人笔记 (技能、偏好、上下文) | MEMORY.md |
| `user` | 用户画像 (偏好、习惯、个人信息) | USER.md |

**注入防护：** 系统自动扫描 9 种提示注入模式（中文 + 英文），危险内容将被拒绝写入。

### PUT /api/v1/memories/ — 替换记忆

```bash
curl -X PUT http://localhost:8000/api/v1/memories/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "target": "memory",
    "old_text": "用户偏好 Python",
    "new_text": "用户偏好 Python 3.11+ 的 match 语法"
  }'
```

### DELETE /api/v1/memories/ — 删除记忆

```bash
curl -X DELETE http://localhost:8000/api/v1/memories/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "target": "memory",
    "old_text": "用户偏好 Python"
  }'
```

### POST /api/v1/memories/batch — 批量操作 (all-or-nothing)

```bash
curl -X POST http://localhost:8000/api/v1/memories/batch \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "target": "memory",
    "operations": [
      {"op": "add", "content": "项目采用微服务架构"},
      {"op": "replace", "old_text": "旧记忆", "new_text": "新记忆"},
      {"op": "remove", "old_text": "过时的记忆"}
    ]
  }'
```

---

## Skills 端点组

### GET /api/v1/skills/ — 列出技能 (Tier 1)

```bash
curl http://localhost:8000/api/v1/skills/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**响应：**

```json
{
  "skills": [
    {
      "name": "code-review",
      "description": "代码审查 —— 覆盖安全、性能、规范、逻辑正确性的全面审查流程",
      "category": "software-development",
      "version": "1.0.0"
    }
  ],
  "total": 7,
  "tenant_id": "acme-corp"
}
```

### GET /api/v1/skills/{name} — 查看技能详情 (Tier 2-3)

**Tier 2 (查看完整 SKILL.md)：**

```bash
curl http://localhost:8000/api/v1/skills/code-review \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**响应：**

```json
{
  "success": true,
  "name": "code-review",
  "content": "# 代码审查 (Code Review)\n\n## When to Use\n\n...",
  "metadata": {
    "name": "code-review",
    "description": "代码审查 —— 覆盖安全、性能、规范...",
    "category": "software-development",
    "version": "1.0.0"
  },
  "tier": 2,
  "file": null,
  "error": null,
  "support_files": ["references/checklist.md"]
}
```

**Tier 3 (查看关联文件)：**

```bash
curl "http://localhost:8000/api/v1/skills/code-review?file=references/checklist.md" \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

### POST /api/v1/skills/ — 创建技能

```bash
curl -X POST http://localhost:8000/api/v1/skills/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "name": "python-code-review",
    "category": "coding",
    "content": "---\nname: python-code-review\ndescription: Python 代码审查专家\n---\n\n# Python Code Review\n\n你是一个 Python 代码审查专家..."
  }'
```

**约束：** 技能名称需符合 `^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$`（小写字母+数字+连字符，3-64字符）

### PUT /api/v1/skills/{name} — 全量编辑

```bash
curl -X PUT http://localhost:8000/api/v1/skills/code-review \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{"content": "---\nname: code-review\n...\n\n# 新的完整内容"}'
```

自动创建时间戳备份。

### PATCH /api/v1/skills/{name} — 局部编辑

```bash
curl -X PATCH http://localhost:8000/api/v1/skills/code-review \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "old_text": "## When to Use",
    "new_text": "## 何时使用此技能"
  }'
```

先尝试精确匹配，失败后回退到空白字符标准化模糊匹配。

### DELETE /api/v1/skills/{name} — 归档技能（软删除）

```bash
curl -X DELETE http://localhost:8000/api/v1/skills/old-skill \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

技能移动到 `.archive/` 目录，保留时间戳文件名。

### POST /api/v1/skills/{name}/files — 写入关联文件

```bash
curl -X POST http://localhost:8000/api/v1/skills/code-review/files \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "subdir": "references",
    "filename": "security-checklist.md",
    "content": "# 安全检查清单\n..."
  }'
```

**有效子目录：** `references`, `templates`, `scripts`, `assets`

### DELETE /api/v1/skills/{name}/files — 删除关联文件

```bash
curl -X DELETE "http://localhost:8000/api/v1/skills/code-review/files?subdir=references&filename=old.md" \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

---

## Cron 端点组

### GET /api/v1/cron/ — 列出定时任务

```bash
curl "http://localhost:8000/api/v1/cron/?enabled_only=true" \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

**响应：**

```json
{
  "jobs": [
    {
      "id": "abc123",
      "name": "每日工作日报",
      "description": "每工作日 18:00 生成工作总结",
      "prompt": "总结今天的代码提交和开发进展...",
      "schedule": {"type": "cron", "value": "0 18 * * 1-5"},
      "delivery": "origin",
      "enabled": true,
      "next_run_at": "2026-07-27T18:00:00Z",
      "last_run_at": "2026-07-26T18:00:00Z",
      "run_count": 42,
      "created_at": "2026-07-01T00:00:00Z"
    }
  ],
  "total": 1,
  "tenant_id": "acme-corp"
}
```

### POST /api/v1/cron/ — 创建定时任务

```bash
curl -X POST http://localhost:8000/api/v1/cron/ \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "name": "每日工作日报",
    "description": "每工作日 18:00 生成工作总结",
    "prompt": "总结今天的代码提交和开发进展...",
    "schedule": {"type": "cron", "value": "0 18 * * 1-5"},
    "delivery": "origin",
    "enabled": true
  }'
```

**调度类型：**

| 类型 | 格式 | 示例 |
|------|------|------|
| `cron` | 标准 5 字段 cron 表达式 | `"0 9 * * 1-5"` — 工作日 9:00 |
| `interval` | 秒数值 | `"3600"` — 每小时 |

**常用 cron 表达式：**

| 表达式 | 含义 |
|--------|------|
| `0 9 * * *` | 每天 9:00 (UTC) |
| `0 18 * * 1-5` | 工作日 18:00 |
| `*/30 * * * *` | 每 30 分钟 |
| `0 0 1 * *` | 每月 1 日 0:00 |

**交付目标：**

| 值 | 说明 |
|----|------|
| `origin` | 回发到消息来源 |
| `local` | 保存到本地文件系统 |
| `wecom:<chat_id>` | 发送到企业微信指定群/联系人 |
| `feishu:<chat_id>` | 发送到飞书指定群/联系人 |

### PATCH /api/v1/cron/{job_id} — 更新定时任务

```bash
curl -X PATCH http://localhost:8000/api/v1/cron/abc123 \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..." \
  -H "Content-Type: application/json" \
  -d '{
    "enabled": false,
    "prompt": "更新后的提示词内容..."
  }'
```

所有字段均为可选，仅传入需修改的字段。

### GET /api/v1/cron/{job_id}/outputs — 查看输出文件

```bash
curl "http://localhost:8000/api/v1/cron/abc123/outputs?limit=20" \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

### GET /api/v1/cron/{job_id}/outputs/{filename} — 读取输出内容

```bash
curl http://localhost:8000/api/v1/cron/abc123/outputs/20260726_180000.md \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

### POST /api/v1/cron/{job_id}/outputs/prune — 清理旧输出

```bash
curl -X POST "http://localhost:8000/api/v1/cron/abc123/outputs/prune?keep=50" \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

### GET /api/v1/cron/scheduler/status — 调度器状态

```bash
curl http://localhost:8000/api/v1/cron/scheduler/status \
  -H "Authorization: Bearer eyJhbGciOiJIUzI1NiIs..."
```

---

## System 端点组

### GET /api/health — 健康检查

```bash
curl http://localhost:8000/api/health
```

**响应：**

```json
{
  "status": "ok",
  "version": "0.1.0",
  "timestamp": "2026-07-26T08:30:00Z"
}
```

### GET / — API 根路径

```bash
curl http://localhost:8000/
```

**响应：**

```json
{
  "name": "DevAI API",
  "version": "0.1.0",
  "docs": "/api/docs",
  "health": "/api/health"
}
```

---

## SSE 流式协议

DevAI 的对话接口使用 **Server-Sent Events (SSE)** 进行流式输出。前端应使用浏览器内置的 `EventSource` API 或自行实现 SSE 解析器。

### 事件格式

每个事件以 `data: <json>\n\n` 格式推送：

```
data: {"type":"<event_type>", ...payload}\n\n
```

### 事件类型

| 事件类型 | 说明 | Payload |
|----------|------|---------|
| `text` | 文本内容块 | `{"type":"text", "content":"..."}` |
| `tool_call` | 工具调用开始 | `{"type":"tool_call", "name":"read", "input":{...}}` |
| `tool_result` | 工具调用结果 | `{"type":"tool_result", "name":"read", "output":"..."}` |
| `error` | 错误信息 | `{"type":"error", "message":"..."}` |
| `done` | 对话完成 | `{"type":"done", "conversation_id":"abc123"}` |

### 完整流式响应示例

```
data: {"type":"text","content":"你好！我来帮你。"}

data: {"type":"text","content":"\n\n首先让我查看相关文件。"}

data: {"type":"tool_call","name":"read_file","input":{"path":"/app/main.py"}}

data: {"type":"tool_result","name":"read_file","output":"..."}

data: {"type":"text","content":"基于文件内容，建议如下修改："}

data: {"type":"text","content":"\n\n1. 添加类型注解\n2. 优化异常处理\n"}

data: {"type":"done","conversation_id":"abc123def456"}
```

### JavaScript 客户端示例

```javascript
const eventSource = new EventSource('/api/v1/chat/', {
  // EventSource 不支持 POST，需要使用 fetch + ReadableStream
});

// 推荐使用 fetch + ReadableStream 方式：
async function chatStream(message, conversationId) {
  const response = await fetch('http://localhost:8000/api/v1/chat/', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': 'Bearer ' + token,
    },
    body: JSON.stringify({
      message: message,
      conversation_id: conversationId || null,
      stream: true,
    }),
  });

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';

    for (const line of lines) {
      if (line.startsWith('data: ')) {
        const data = JSON.parse(line.slice(6));
        handleSSEEvent(data);
      }
    }
  }
}

function handleSSEEvent(data) {
  switch (data.type) {
    case 'text':
      process.stdout.write(data.content);  // 流式输出到界面
      break;
    case 'tool_call':
      console.log(`调用工具: ${data.name}`);
      break;
    case 'done':
      console.log(`对话完成, conversation_id: ${data.conversation_id}`);
      break;
    case 'error':
      console.error(`错误: ${data.message}`);
      break;
  }
}
```

---

## 错误响应格式

### 标准错误响应

```json
{
  "detail": "人类可读的错误描述"
}
```

### 验证错误响应 (422)

```json
{
  "detail": "请求参数验证失败",
  "errors": [
    {
      "field": "body.message",
      "message": "ensure this value has at least 1 characters",
      "type": "value_error.any_str.min_length"
    }
  ]
}
```

### 常见错误码

| HTTP 状态码 | 说明 | 示例场景 |
|------------|------|----------|
| 400 | 请求参数错误 | target 参数无效、内容为空 |
| 401 | 未认证 | Token 缺失/过期/无效、缺少 Authorization header |
| 403 | 无权限 / 租户隔离 | 尝试访问其他租户的会话、缺少必要 scope |
| 404 | 资源不存在 | 会话/技能/任务/记忆条目不存在 |
| 409 | 冲突 | 技能名已存在、用户名已存在 |
| 413 | 实体过大 | 文件上传超限 |
| 422 | 验证失败 | Pydantic 请求体验证不通过 |
| 429 | 速率限制 | 请求频率超限 |
| 500 | 服务器内部错误 | 未处理的异常 |
| 501 | 功能未实现 | 技能安装功能尚未实现 |

### 租户隔离错误

```json
{
  "detail": "禁止访问其他租户的数据",
  "error_code": "tenant_isolation_violation"
}
```

---

## 速率限制与租户隔离

### 租户隔离架构

DevAI API 实现**五层隔离**，确保多租户数据安全：

| 层 | 隔离机制 | 说明 |
|----|----------|------|
| 1 | `setting_sources: []` | 不加载文件系统配置 |
| 2 | `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` | 禁止自动加载全局记忆 |
| 3 | 每租户 cwd | 独立工作目录 |
| 4 | 每租户 `CLAUDE_CONFIG_DIR` | 独立 Agent 配置 |
| 5 | 每租户 egress 规则 | 独立网络策略 |

### 数据存储隔离

```
data/api/tenants/<tenant_id>/sessions.db    — 会话数据
memories/tenants/<tenant_id>/MEMORY.md      — 记忆数据
skills/tenants/<tenant_id>/                 — 技能目录
cron/tenants/<tenant_id>/                   — 定时任务
```

### 中间件链

```
CORS Middleware
  → AuthMiddleware (JWT 验证, 排除路径)
    → TenantIsolationMiddleware (租户验证, 响应头注入)
      → Route Handler
```

### 排除路径（无需认证）

以下路径跳过认证中间件：

- `/api/health` — 健康检查
- `/api/docs`, `/api/redoc`, `/api/openapi.json` — API 文档
- `/api/v1/auth/login`, `/api/v1/auth/register`, `/api/v1/auth/token/refresh` — 认证端点
- `/dashboard` — Web Dashboard 静态文件

### AgentPool 容量管理

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `MAX_AGENTS` | 128 | 最大同时活跃 Agent 数 |
| `IDLE_TTL_SECONDS` | 3600 | 闲置超时 (1小时) |
| `EVICT_CHECK_INTERVAL` | 300 | 逐出检查间隔 (5分钟) |

当 Agent 数量达到上限时，自动逐出最久未使用 (LRU) 的 Agent；闲置超过 1 小时的 Agent 由后台线程自动清理。
