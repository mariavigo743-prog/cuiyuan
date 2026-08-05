# 淬渊 · Cuiyuan

> 每一次对话，都是一次淬火。

```
      淬          渊
   ┌────────┐  ┌────────┐
   │ 磨砺锋刃 │  │ 深藏不露 │
   │ 温故知新 │  │ 厚积薄发 │
   └────────┘  └────────┘
   每轮对话淬炼    记忆沉入深渊
```

**淬渊**（Cuiyuan）是一个面向中文开发者的可自部署个人 AI 助手。

它不是又一个聊天机器人——它是一柄在对话中反复淬炼的剑，也是一座深藏记忆的渊。

- **淬**：每一次对话，都是一次淬火。推理、执行、复盘、进化，循环往复，越用越锋利。
- **渊**：记忆如渊，深藏不露。短期缓存、长期记忆、用户画像、向量语义，层层沉淀，厚积薄发。

[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-orange.svg)](#)

---

## 淬渊之道

| 意象 | 含义 | 在淬渊中的实现 |
|------|------|----------------|
| **淬火** | 反复加热、锤打、冷却 | 每轮对话后自动复盘，提取记忆、淬炼技能 |
| **锋刃** | 越磨越利，切中要害 | 自进化技能系统，自动创建、优化、策展技能 |
| **深渊** | 静水深流，藏而不露 | 分层记忆：短期缓存 → 长期文件 → 用户画像 → 向量语义 |
| **温故** | 反复温习，方有所得 | 技能渐进式披露，按需加载，Token 高效 |
| **知新** | 从旧知识中生出新知 | 后台复盘 Fork，学习图谱，越用越懂你 |

---

## 核心特性

- 🔥 **真正的淬火闭环** — 每轮对话后自动复盘，提取记忆、创建技能，越用越懂你
- 🏞️ **完整记忆分层** — 短期缓存 → 长期 FILE_MEMORY → 用户画像 → 向量语义搜索
- ⚔️ **自进化技能系统** — 自动创建和优化技能，周期性策展维护
- 📜 **渐进式披露** — 技能元数据轻量索引 + 按需加载全文，Token 高效
- 🇨🇳 **中文原生** — 专为中文开发场景优化，内置中文开发技能
- 🏠 **本地优先** — 数据本地存储，完全自持；也可以选择云端托管
- 🔌 **多平台接入** — CLI / 企业微信 / 飞书 / 微信公众号
- 🧠 **子代理委派** — 并发子 Agent，任务分解与并行执行
- 📅 **定时任务** — Cron 调度，自动执行周期任务
- 🌐 **REST API** — FastAPI 多租户 API，JWT 认证，SSE 流式

---

## 快速开始

### 安装

```bash
# 方式一：一行命令
curl -fsSL https://devai.sh/install.sh | bash

# 方式二：pip
pip install devai-agent
```

### 配置 API Key

```bash
mkdir -p ~/.devai
cat > ~/.devai/.env << 'EOF'
# LLM Provider（DeepSeek / 通义千问 / Anthropic 兼容端点）
ANTHROPIC_API_KEY=sk-xxx
ANTHROPIC_BASE_URL=https://api.deepseek.com/v1

# JWT 密钥（生产必设）
DEVAI_JWT_SECRET=your-secret-key-at-least-32-chars
EOF
```

### 首次使用

```bash
# 进入交互模式
devai

# 单次任务
devai "帮我写一个 Python 的快速排序"

# 查看已淬炼的技能
devai skills

# 查看记忆之渊
devai memory

# 诊断环境
devai doctor
```

---

## 项目结构

```
cuiyuan/
├── cuiyuan/            # 淬渊核心
│   ├── agent/          # Agent 核心循环、系统提示词、工具执行（8 模块）
│   ├── memory/         # 记忆之渊：MemoryStore、MemoryProvider、MemoryManager（6 模块）
│   ├── skills/         # 技能淬炼：发现、管理、策展人（4 模块）
│   ├── learning/       # 淬火复盘：后台复盘 Fork、学习图谱（4 模块）
│   ├── tools/          # 工具锻造：注册表 + file_ops/terminal/mcp/delegate（10 模块）
│   ├── platforms/      # 平台适配：CLI/企微/飞书/公众号（7 模块）
│   ├── gateway/        # 消息网关：GatewayRunner、SessionManager（7 模块）
│   ├── auth/           # 认证：PairingStore (HMAC 时序安全)、CredentialPool（3 模块）
│   ├── cron/           # 定时任务：CronJobStore、CronScheduler（3 模块）
│   ├── api/            # REST API：FastAPI 多租户、JWT、SSE 流式（14 模块）
│   └── state.py        # SQLite + FTS5 会话存储
├── skills/             # 内置中文开发技能
├── tests/              # 测试套件
└── pyproject.toml
```

**规模**：71 个 Python 模块 · 7 个中文开发技能 · 7 个平台适配器

---

## 淬火闭环

```
用户输入 → Agent 推理/执行
  ↓
每轮完成后：
  ├─ 1. 淬火复盘 Fork → 判断是否需要更新记忆 / 淬炼技能
  ├─ 2. MemoryManager → 记忆沉入深渊（同步到外部 MemoryProvider）
  └─ 3. 周期性 Curator → 整理 / 归档 / 合并技能
  ↓
下次会话启动：
  ├─ 冻结记忆快照注入系统提示词
  └─ 技能索引按需加载
```

**越用越锋利，越用越懂你。**

---

## 配置

配置文件位于 `~/.devai/config/config.yaml`：

```yaml
agent:
  model: "deepseek:deepseek-chat"   # 格式: provider:model
  effort: "xhigh"                   # low | medium | high | xhigh
  max_iterations: 100

memory:
  memory_char_limit: 2200           # MEMORY.md 字符预算
  user_char_limit: 1375             # USER.md 字符预算
  vector:
    enabled: false                  # 向量语义搜索（可选）

skills:
  curator:
    enabled: true
    interval_hours: 168             # 技能策展周期（7 天）
    stale_after_days: 30            # 陈旧判定
    archive_after_days: 90          # 自动归档

platforms:
  - platform: cli
    enabled: true
  - platform: wecom                 # 企业微信
    enabled: false
  - platform: feishu                # 飞书
    enabled: false
  - platform: wechat_mp             # 微信公众号
    enabled: false

api:
  host: "0.0.0.0"
  port: 8000
  workers: 1                        # 小内存服务器建议 1-2
```

---

## 部署

### 本地开发

```bash
uv venv
uv pip install -e ".[all,dev]"
devai
```

### Docker

```bash
docker pull devai/devai-agent:latest
docker run -d \
  --name cuiyuan \
  -p 8000:8000 \
  -v ~/.devai:/root/.devai \
  -e ANTHROPIC_API_KEY=your-key \
  -e DEVAI_JWT_SECRET=your-secret \
  devai/devai-agent:latest
```

### REST API

```bash
uvicorn cuiyuan.api.app:app --host 0.0.0.0 --port 8000 --workers 1

# 健康检查
curl http://localhost:8000/api/health

# API 文档
# http://localhost:8000/api/docs

# Web Dashboard
# http://localhost:8000/dashboard/
```

---

## 文档

| 文档 | 说明 |
|------|------|
| [架构设计](docs/architecture.md) | 系统架构、淬火闭环、记忆系统、多平台网关 |
| [模块参考](docs/modules.md) | 72 个模块的完整参考 |
| [API 参考](docs/api.md) | 21 个 REST API 端点 |
| [部署指南](docs/deployment.md) | 本地、Docker、生产部署 |
| [开发者指南](docs/developer.md) | 扩展淬渊：添加工具、平台、技能 |
| [技能开发指南](docs/skills.md) | SKILL.md 格式规范、渐进式披露 |

---

## 常见问题

### 工具不调用怎么办？

当前架构下，建议在提问时明确指定工具名：
- "请用 **web_search** 搜索..."
- "请用 **weather** 查询..."
- "请用 **read_file** 读取..."

### 记忆存储在哪里？

`~/.devai/memories/` 目录：
- `MEMORY.md` — 项目记忆
- `USER.md` — 用户偏好

### 如何备份？

备份 `~/.devai/` 整个目录即可。

---

## 贡献

淬渊欢迎一切形式的淬炼与锻造：

| 类型 | 说明 |
|------|------|
| 🐛 Bug 修复 | 让淬渊更锋利 |
| ✨ 新功能 | 扩展淬渊的能力 |
| 📚 文档 | 让更多人懂得淬渊之道 |
| 🌐 翻译 | 传道于四海 |

---

## 许可证

[MIT](LICENSE) © 淬渊团队

---

<p align="center">
  <i>"不淬，不成器；不渊，不藏锋。"</i>
</p>

<p align="center">
  <b>淬渊 · Cuiyuan</b> — 每一次对话，都是一次淬火
</p>
