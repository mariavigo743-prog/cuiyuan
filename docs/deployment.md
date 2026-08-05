# DevAI 部署指南

## 目录

1. [环境要求](#环境要求)
2. [本地开发环境搭建](#本地开发环境搭建)
3. [配置文件详解](#配置文件详解)
4. [环境变量参考](#环境变量参考)
5. [启动 CLI](#启动-cli)
6. [启动 API 服务器](#启动-api-服务器)
7. [启动 Gateway](#启动-gateway)
8. [Docker 部署](#docker-部署)
9. [生产环境检查清单](#生产环境检查清单)
10. [故障排除](#故障排除)

---

## 环境要求

### 最低要求

| 组件 | 版本/规格 |
|------|----------|
| Python | 3.11+ |
| 操作系统 | Linux / macOS / Windows 10+ |
| 内存 | 最少 512 MB (推荐 2 GB+) |
| 磁盘 | 最少 200 MB (向量索引额外需要 500 MB+) |
| 包管理器 | `uv` (推荐) 或 `pip` (>=24.0) |

### LLM API 访问

| Provider | 需要 |
|----------|------|
| Anthropic (Claude) | `ANTHROPIC_API_KEY` |
| DeepSeek | `ANTHROPIC_API_KEY` (兼容端点) + `ANTHROPIC_BASE_URL` |
| 其他兼容 Provider | `ANTHROPIC_API_KEY` + provider 自定义 `ANTHROPIC_BASE_URL` |

---

## 本地开发环境搭建

### 方式一：使用 uv (推荐)

```bash
# 克隆仓库
git clone https://github.com/devai-cc/devai-agent.git
cd devai-agent

# 创建虚拟环境并安装
uv venv
uv pip install -e ".[all,dev]"

# 安装向量搜索支持（可选）
uv pip install -e ".[vector]"
```

### 方式二：使用 pip

```bash
# 创建虚拟环境
python -m venv .venv
source .venv/bin/activate  # Linux/macOS
# .venv\Scripts\activate   # Windows

# 安装
pip install -e ".[all,dev]"
```

### 方式三：直接安装发布版

```bash
pip install devai-agent
# 或一行命令
curl -fsSL https://devai.sh/install.sh | bash
```

### 验证安装

```bash
# 确认 CLI 可用
devai --help

# 确认 API 服务可启动
python -m devai.api --help
```

---

## 配置文件详解

DevAI 从 `~/.devai/config/config.yaml` 加载配置（可通过 `DEVAI_CONFIG` 环境变量覆盖路径）。

### 完整 config.yaml 结构

```yaml
# ── Agent 核心配置 ──────────────────────────────────────
agent:
  model: "deepseek:deepseek-chat"   # 格式: provider:model
  provider: ""                       # 自动从 model 解析
  effort: "xhigh"                    # 努力级别: low | medium | high | xhigh
  max_iterations: 100                # 最大对话轮数

# ── 上下文管理 ──────────────────────────────────────────
context:
  session_idle_timeout: 3600         # 会话闲置超时 (秒)
  compress_threshold: 0.75           # 上下文压缩阈值 (75% 即 128K * 0.75 = 96K tokens)
  protect_first_n: 3                 # 压缩时保护头部消息数
  protect_last_n: 6                  # 压缩时保护尾部消息数
  context_length: 128000             # 上下文窗口长度

# ── 记忆系统 ────────────────────────────────────────────
memory:
  char_limit: 2200                   # MEMORY.md 字符预算
  user_char_limit: 1375              # USER.md 字符预算
  vector:
    enabled: false                   # 是否启用语义搜索
    model: "paraphrase-multilingual-MiniLM-L12-v2"
    top_k: 5                         # 每次检索返回条数
    min_similarity: 0.3              # 最低相似度阈值

# ── 技能系统 ────────────────────────────────────────────
skills:
  auto_discover: true                # 是否自动发现技能
  curator_interval: 7                # Curator 运行间隔 (天)
  stale_days: 30                     # 技能陈旧判定天数

# ── 平台配置 ────────────────────────────────────────────
# 新格式 (推荐)：
platforms:
  - platform: cli                    # CLI 平台
    enabled: true                    # 默认启用
    settings: {}

  - platform: wecom                  # 企业微信
    enabled: false
    settings:
      corp_id: "${WECOM_CORP_ID}"
      secret: "${WECOM_SECRET}"
      token: "${WECOM_TOKEN}"
      encoding_aes_key: "${WECOM_ENCODING_AES_KEY}"

  - platform: feishu                  # 飞书
    enabled: false
    settings:
      app_id: "${FEISHU_APP_ID}"
      app_secret: "${FEISHU_APP_SECRET}"
      verification_token: "${FEISHU_VERIFICATION_TOKEN}"

  - platform: wechat_mp               # 微信公众号
    enabled: false
    settings:
      appid: "${WECHAT_MP_APPID}"
      appsecret: "${WECHAT_MP_APPSECRET}"
      token: "${WECHAT_MP_TOKEN}"

# 旧格式 (兼容)：
# platforms:
#   enabled: [cli, wecom]
#   wecom:
#     corp_id: "..."

# ── 认证配置 ────────────────────────────────────────────
auth:
  access_policy: "paired"             # disabled | allowlisted | paired | open
  allowed_users:                      # allowlisted/paired 策略的用户白名单
    - "user-001"
    - "user-002"
  admin_users:                        # 管理员列表 (所有策略均通过)
    - "admin_user_id"

# ── 定时任务 ────────────────────────────────────────────
cron:
  enabled: false                      # 是否启用定时任务调度器
  tick_interval: 30                   # 调度器检查间隔 (秒)
  default_delivery: "origin"          # 默认输出交付目标

# ── 委托配置 ────────────────────────────────────────────
delegation:
  max_concurrent_children: 128        # 最大并发子 Agent 数

# ── API 配置 ────────────────────────────────────────────
api:
  host: "0.0.0.0"
  port: 8000
  workers: 4                          # uvicorn workers 数
  cors_origins: ["*"]                 # CORS 允许的域
  jwt_secret: "${DEVAI_JWT_SECRET}"   # JWT 签名密钥 (生产必设!)
  access_token_expire: 60             # 分钟
  refresh_token_expire: 30            # 天

# ── 平台提示词 (定制不同平台的 Agent 行为) ──────────────
platform_hints:
  wecom: "你在企业微信中服务，回复简洁，适配移动端阅读"
  feishu: "你在飞书中服务，可以使用飞书卡片和富文本"
```

### 配置文件加载优先级

1. `$DEVAI_CONFIG` 环境变量指定的路径
2. `<config_dir>/config.yaml` (即 `~/.devai/config/config.yaml`)
3. `<devai_home>/config.yaml` (即 `~/.devai/config.yaml`)

### 环境变量展开

配置文件中支持 `${VAR}` 和 `${VAR:-default}` 语法：

```yaml
platforms:
  - platform: wecom
    settings:
      corp_id: "${WECOM_CORP_ID}"           # 从环境变量读取
      timeout: "${WECOM_TIMEOUT:-30}"       # 默认 30
```

---

## 环境变量参考

### 核心环境变量

| 变量名 | 必填 | 默认值 | 说明 |
|--------|------|--------|------|
| `ANTHROPIC_API_KEY` | 是(*) | — | LLM API 密钥 |
| `ANTHROPIC_BASE_URL` | 否 | — | 自定义 API 端点 (如 DeepSeek) |
| `DEVAI_HOME` | 否 | `~/.devai` | DevAI 数据主目录 |
| `DEVAI_CONFIG` | 否 | — | 配置文件路径 (覆盖默认) |
| `DEVAI_ENV` | 否 | — | 运行环境: `dev` / `prod` |

### 认证相关

| 变量名 | 必填 | 默认值 | 说明 |
|--------|------|--------|------|
| `DEVAI_JWT_SECRET` | 生产必设 | 随机生成 | JWT 签名密钥 (HS256) |
| `DEVAI_API_KEY_SALT` | 否 | 内置固定值 | API Key 哈希盐值 |

### 平台适配器

| 变量名 | 对应的平台 | 说明 |
|--------|-----------|------|
| `WECOM_CORP_ID` | 企业微信 | 企业 ID |
| `WECOM_SECRET` | 企业微信 | 应用 Secret |
| `WECOM_TOKEN` | 企业微信 | 回调验证 Token |
| `WECOM_ENCODING_AES_KEY` | 企业微信 | 消息加解密密钥 |
| `FEISHU_APP_ID` | 飞书 | 应用 ID |
| `FEISHU_APP_SECRET` | 飞书 | 应用 Secret |
| `WECHAT_MP_APPID` | 微信公众号 | AppID |
| `WECHAT_MP_APPSECRET` | 微信公众号 | AppSecret |
| `WECHAT_MP_TOKEN` | 微信公众号 | 服务器验证 Token |

### .env 文件示例

```bash
# ── LLM API ───────────────────────────
ANTHROPIC_API_KEY=sk-ant-api03-xxxxxxxxxxxxx
# 使用 DeepSeek 时设置:
# ANTHROPIC_BASE_URL=https://api.deepseek.com/v1

# ── DevAI 配置 ────────────────────────
DEVAI_HOME=~/.devai
DEVAI_ENV=dev

# ── JWT 密钥 (生产环境必设!) ───────────
DEVAI_JWT_SECRET=your-random-secret-at-least-32-chars

# ── 平台适配器密钥 ──────────────────────
WECOM_CORP_ID=ww1234567890abcdef
WECOM_SECRET=your-wecom-secret
FEISHU_APP_ID=cli_xxxxxxxxxxxxx
FEISHU_APP_SECRET=your-feishu-secret
```

---

## 启动 CLI

### 交互模式

```bash
devai
```

进入交互式对话界面，支持：
- 多行输入
- 历史记录 (上下箭头)
- Rich Markdown 渲染输出
- Ctrl+C 中断

### 单次任务模式

```bash
devai "帮我写一个 Python 的快速排序函数"
devai "分析 src/main.py 中的内存泄漏"
devai "用 pytest 为 utils.py 写单元测试"
```

### CLI 子命令

```bash
devai skills              # 查看已安装技能
devai memory              # 查看/管理记忆
devai gateway start       # 启动多平台消息网关
devai gateway status      # 查看网关状态
devai config show         # 显示当前配置
devai --help              # 显示所有可用命令
```

### 指定模型

```bash
devai --model deepseek:deepseek-chat "你的问题"
devai --model anthropic:claude-sonnet-4-20250514 "你的问题"
```

---

## 启动 API 服务器

### 方式一：Python 模块

```bash
python -m devai.api
```

### 方式二：uvicorn 直接启动

```bash
uvicorn devai.api.app:app --host 0.0.0.0 --port 8000 --workers 4
```

### 方式三：生产级 Gunicorn + Uvicorn

```bash
gunicorn devai.api.app:app \
  --workers 4 \
  --worker-class uvicorn.workers.UvicornWorker \
  --bind 0.0.0.0:8000 \
  --timeout 300 \
  --access-logfile - \
  --error-logfile -
```

### 启动后验证

```bash
# 健康检查
curl http://localhost:8000/api/health

# 查看 API 文档
# 浏览器打开: http://localhost:8000/api/docs

# 访问 Web Dashboard
# 浏览器打开: http://localhost:8000/dashboard/
```

### 开发模式 (热重载)

```bash
uvicorn devai.api.app:app --reload --host 0.0.0.0 --port 8000
```

---

## 启动 Gateway

多平台消息网关用于同时连接 CLI、企业微信、飞书、微信公众号等多个消息平台。

### 命令行启动

```bash
# 启动所有已启用的平台
devai gateway start

# 指定配置文件
devai gateway start --config /path/to/config.yaml

# 查看状态
devai gateway status
```

### 启用平台

在 `config.yaml` 中启用所需平台：

```yaml
platforms:
  - platform: cli
    enabled: true

  - platform: wecom
    enabled: true
    settings:
      corp_id: "${WECOM_CORP_ID}"
      secret: "${WECOM_SECRET}"
      # ...

  - platform: feishu
    enabled: true
    settings:
      app_id: "${FEISHU_APP_ID}"
      app_secret: "${FEISHU_APP_SECRET}"
      # ...
```

### 程序化启动

```python
from devai.gateway import GatewayRunner, start_gateway

# 方式一: 便捷函数
start_gateway()

# 方式二: 编程控制
runner = GatewayRunner()
await runner.start()
# ... 运行中 ...
await runner.stop()
```

---

## Docker 部署

### 使用预构建镜像

```bash
docker pull devai/devai-agent:latest
docker run -d \
  --name devai \
  -p 8000:8000 \
  -v ~/.devai:/root/.devai \
  -e ANTHROPIC_API_KEY=your-key \
  -e DEVAI_JWT_SECRET=your-secret \
  devai/devai-agent:latest
```

### 多阶段 Dockerfile

```dockerfile
# ──── 构建阶段 ────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /app

# 安装 uv 用于快速依赖解析
RUN pip install --no-cache-dir uv

# 复制依赖文件
COPY pyproject.toml ./

# 安装依赖到虚拟环境
RUN uv venv /app/.venv && \
    uv pip install --no-cache -e ".[all]"

# ──── 运行阶段 ────────────────────────────────────────
FROM python:3.12-slim

WORKDIR /app

# 创建非 root 用户
RUN useradd --create-home --shell /bin/bash devai

# 从构建阶段复制虚拟环境
COPY --from=builder /app/.venv /app/.venv

# 复制应用代码
COPY devai/ ./devai/
COPY skills/ ./skills/
COPY pyproject.toml ./

# 设置环境
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    DEVAI_HOME=/home/devai/.devai

# 创建数据目录
RUN mkdir -p /home/devai/.devai && chown -R devai:devai /home/devai/.devai

# 切换到非 root 用户
USER devai

# 暴露 API 端口
EXPOSE 8000

# 健康检查
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import httpx; httpx.get('http://localhost:8000/api/health').raise_for_status()"

# 默认启动 API 服务器
CMD ["uvicorn", "devai.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
```

### Docker Compose

```yaml
# docker-compose.yml
version: "3.9"

services:
  devai-api:
    build:
      context: .
      dockerfile: Dockerfile
    ports:
      - "8000:8000"
    volumes:
      - devai_data:/home/devai/.devai
    environment:
      - ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}
      - DEVAI_JWT_SECRET=${DEVAI_JWT_SECRET:-change-me-in-production}
      - DEVAI_ENV=prod
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/api/health"]
      interval: 30s
      timeout: 5s
      retries: 3

  devai-gateway:
    build:
      context: .
      dockerfile: Dockerfile
    command: ["python", "-m", "devai", "gateway", "start"]
    volumes:
      - devai_data:/home/devai/.devai
      - ./config.yaml:/home/devai/.devai/config/config.yaml:ro
    environment:
      - ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}
      - WECOM_CORP_ID=${WECOM_CORP_ID:-}
      - WECOM_SECRET=${WECOM_SECRET:-}
    restart: unless-stopped

volumes:
  devai_data:
```

---

## 生产环境检查清单

### 安全

- [ ] `DEVAI_JWT_SECRET` 已设置为随机强密钥 (至少 32 字符)，不是默认值
- [ ] `ANTHROPIC_API_KEY` 通过环境变量注入，不硬编码在代码或配置文件中
- [ ] API 服务器不直接暴露在公网（前端使用 Nginx/Caddy 反向代理 + TLS 终止）
- [ ] Gateway 的 `auth.access_policy` 设置为 `paired` 或 `allowlisted`，不是 `open`
- [ ] `admin_users` 列表已配置具体的用户 ID，不依赖 `admin_` 前缀约定
- [ ] 数据库文件权限为 600（仅文件所有者可读写）
- [ ] `.env` 文件权限为 600，已加入 `.gitignore`
- [ ] 定期审查 PairingStore 中的待处理和已批准用户列表

### 监控与可观测性

- [ ] 应用日志输出到 stdout/stderr，由容器编排平台或日志采集器收集
- [ ] 配置了健康检查端点监控 (`/api/health`)，集成到负载均衡器
- [ ] 关键指标（API 请求延迟、错误率、Agent 并发数）接入 Prometheus/Grafana
- [ ] 配置了 Sentry 或其他异常追踪服务捕获未处理异常
- [ ] 数据库定期 VACUUM（可通过 cron 调度 `devai maintenance vacuum`）

### 备份

- [ ] `~/.devai/` 目录整体加入备份计划 (每日至少一次)
- [ ] 关键文件的备份列表:
  - `~/.devai/data/` — 会话数据库
  - `~/.devai/memories/` — 记忆文件
  - `~/.devai/skills/` — 技能目录
  - `~/.devai/cron/` — 定时任务定义
  - `~/.devai/auth/` — 认证数据
  - `~/.devai/config/config.yaml` — 配置文件
- [ ] 备份保留策略: 最近 7 天每日, 最近 4 周每周, 最近 12 月每月

### 性能

- [ ] API 服务器 workers 数设置为 `(2 * CPU cores) + 1`
- [ ] AgentPool `MAX_AGENTS` 根据内存调整 (每个 Agent ~ 50-200 MB)
- [ ] 定期检查并清理过期会话和消息（SQLite WAL 文件大小监控）
- [ ] 向量索引启用时，确认 Sentence Transformers 模型已预热加载
- [ ] 使用 Nginx 反向代理时设置 `X-Accel-Buffering: no` 用于 SSE 流式端点
- [ ] 设置合理的 Nginx 配置:
  ```nginx
  location /api/v1/chat/ {
      proxy_pass http://devai:8000;
      proxy_buffering off;              # SSE 必须关闭缓冲
      proxy_cache off;
      proxy_read_timeout 600s;          # 长连接超时
      proxy_set_header X-Accel-Buffering no;
  }
  ```

---

## 故障排除

### 问题：`ModuleNotFoundError: No module named 'claude_agent_sdk'`

**原因：** claude-agent-sdk 未安装。

**解决：**
```bash
uv pip install claude-agent-sdk
# 或
pip install claude-agent-sdk>=0.1.0
```

### 问题：启动 API 时 `ImportError: No module named 'jose'`

**原因：** 未安装 API 依赖。

**解决：**
```bash
uv pip install -e ".[api]"
```

### 问题：向量搜索不工作，日志显示 `sentence-transformers 不可用`

**原因：** 未安装向量可选依赖。

**解决：**
```bash
uv pip install -e ".[vector]"
```

如果不需要语义搜索，这是正常行为——NativeVectorProvider 会自动降级。

### 问题：`sqlite3.OperationalError: no such module: fts5`

**原因：** Python 使用的 SQLite 编译时未启用 FTS5 扩展。这通常发生在 macOS 系统自带的 SQLite 上。

**解决：**
```bash
# macOS
brew install sqlite3
# 然后重新安装 Python 或使用 LD_LIBRARY_PATH 指向新 SQLite

# 或者使用 pysqlite3-binary
pip install pysqlite3-binary
# 在代码中: import pysqlite3; sys.modules['sqlite3'] = pysqlite3
```

### 问题：JWT Token 总是 "已过期"

**原因：** 未设置 `DEVAI_JWT_SECRET`，服务器重启后密钥改变导致所有旧 Token 失效。

**解决：**
```bash
# 设置固定密钥
export DEVAI_JWT_SECRET="your-random-at-least-32-character-string"
```

### 问题：企业微信/飞书消息收不到

**排查步骤：**

1. 确认配置文件中的 `enabled: true`
2. 检查平台密钥是否正确设置（环境变量或配置文件）
3. 查看 Gateway 日志中的平台连接状态
4. 发送 `/status` 命令查看网关状态
5. 确认 Webhook URL 已正确配置到平台后台
6. 检查网络连通性（企业微信/飞书 API 需要外网访问）

### 问题：磁盘使用持续增长

**原因：** SQLite WAL 文件、会话数据、定时任务输出累积。

**解决：**
```bash
# 手动维护
python -c "
from devai.state import SessionDB
from devai.utils import get_data_dir
db = SessionDB(get_data_dir() / 'api' / 'tenants' / 'default' / 'sessions.db')
db.vacuum()
"

# 清理旧定时任务输出
curl -X POST "http://localhost:8000/api/v1/cron/{job_id}/outputs/prune?keep=50" \
  -H "Authorization: Bearer <token>"
```

### 问题：Agent 响应中出现 `<memory-context>` 标签

**原因：** 流式擦洗器未能正确剥离记忆上下文围栏（可能是 LLM 输出格式不符预期）。

**影响：** 仅影响显示，不影响功能。`MemoryManager.strip_memory_context()` 可用于后处理。

### 问题：`Error: 检测到外部漂移` 错误

**原因：** MEMORY.md 或 USER.md 被外部工具（编辑器、git 等）修改。

**解决：** 系统已自动创建 `.bak` 备份。重新启动 DevAI 即可自动重新加载。
