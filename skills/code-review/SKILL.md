---
name: code-review
description: 全面的代码审查技能，覆盖安全漏洞、性能瓶颈、代码规范、逻辑正确性等维度，提供面向中国开发者的实战审查流程
version: 1.0.0
category: software-development
tags: [代码审查, code-review, 安全, 性能, 最佳实践]
related_skills: []
metadata:
  hermes:
    tags: [代码审查, code-review, 安全, 性能, 最佳实践]
---

# 代码审查 (Code Review)

## When to Use

当你需要系统性地审查代码变更时使用此技能。适用于：PR/CR 评审、上线前安全检查、重构评估、技术债梳理。

## Instructions

### 审查清单

每条代码变更按以下五维度逐项审查，发现问题按 **P0（阻断）/ P1（重要）/ P2（建议）** 分级。

#### 1. 安全（Security）

| 检查项 | 说明 |
|--------|------|
| SQL 注入 | 检查是否使用了参数化查询或 ORM，严禁拼接 SQL 字符串 |
| XSS 防护 | 用户输入输出到 HTML/JS 时是否做了转义。模板引擎自动转义不等于安全，需确认 `|safe` / `v-html` 等标记的正确性 |
| 敏感信息泄露 | 日志/错误页面/API 响应中是否暴露了密码、Token、手机号、身份证号 |
| 权限校验 | 每个 API 端点是否有认证和授权检查，是否存在越权风险（用户 A 访问用户 B 的资源） |
| 文件上传 | 是否校验文件类型（白名单非黑名单）、大小限制、存储路径可控 |
| 依赖安全 | `pip freeze` / `npm audit` / `go mod tidy` 确认依赖版本，关注已知 CVE |
| SSRF | 用户提供的 URL 被服务端请求时是否限制了目标（内网 IP、metadata 端点） |
| 反序列化 | 是否使用了 `pickle`、`yaml.load`（非 `safe_load`）、Java 原生反序列化 |

P0 示例 —— 永远不要这样写：

```python
# 危险！SQL 注入
cursor.execute(f"SELECT * FROM users WHERE name = '{username}'")

# 安全写法
cursor.execute("SELECT * FROM users WHERE name = %s", (username,))
```

```python
# 危险！pickle 反序列化
user = pickle.loads(request.data)

# 改用 JSON
user_data = json.loads(request.data)
```

#### 2. 性能（Performance）

| 检查项 | 说明 |
|--------|------|
| N+1 查询 | ORM 懒加载在循环中触发多次查询。检查是否遗漏 `select_related` / `prefetch_related` / `joinedload` |
| 无索引查询 | 新增的 WHERE/JOIN 列是否有对应索引。大表 DDL 是否考虑在线变更 |
| 内存占用 | 批量操作是否按批次处理而非一次性加载全量数据。列表推导式 vs 生成器 |
| 缓存策略 | 高频读取不变数据是否添加缓存（Redis/本地缓存），并声明失效策略 |
| 连接管理 | 数据库/Redis/HTTP 连接是否正确回收。`async with` 上下文管理器的使用 |
| 循环内 I/O | 循环内是否有网络请求或数据库查询，是否可以批量或并发处理 |

P1 示例：

```python
# 危险！N+1 查询
orders = Order.objects.all()
for order in orders:
    print(order.customer.name)  # 每次循环触发一次 SQL

# 优化：一次查询
orders = Order.objects.select_related('customer').all()
```

```python
# 危险！一次性加载全部到内存
rows = list(cursor.fetchall())  # 100 万条数据 OOM

# 优化：批次处理
while rows := cursor.fetchmany(size=1000):
    process_batch(rows)
```

#### 3. 逻辑正确性（Correctness）

| 检查项 | 说明 |
|--------|------|
| 边界条件 | 空列表、空字符串、None、零值、负数、极大值 |
| 并发安全 | 共享状态是否加锁，事务隔离级别是否正确，是否存在竞态条件 |
| 错误处理 | 异常捕获粒度过粗（`except Exception`），吞异常未记录日志 |
| 幂等性 | 写操作重复执行是否安全。支付/扣库存接口尤其关键 |
| 数据类型 | 整数溢出、浮点精度（金额用 `Decimal`）、时区处理 |
| 条件覆盖 | if-else 分支是否遗漏情况，switch 是否有 default |

P0 示例：

```python
# 危险！浮点数计算金额
price = 0.1 + 0.2  # 0.30000000000000004

# 安全：使用 Decimal
from decimal import Decimal
price = Decimal('0.1') + Decimal('0.2')  # 0.3
```

```python
# 危险！吞异常不记录
try:
    process_order(order)
except Exception:
    pass

# 至少记录日志
import logging
logger = logging.getLogger(__name__)
try:
    process_order(order)
except Exception:
    logger.exception("订单处理失败 order_id=%s", order.id)
    raise
```

#### 4. 代码规范（Code Style）

| 检查项 | 说明 |
|--------|------|
| 命名 | 变量/函数/类命名是否语义明确。中文拼音命名 P2，单字母无意义变量名 P1 |
| 函数长度 | 超过 80 行的函数建议拆分，超过 200 行 P1 |
| 圈复杂度 | 嵌套 if 超过 4 层建议重构（卫语句、策略模式、提前返回） |
| 魔法数字 | 未命名的数字常量 P2。使用枚举或常量定义 |
| 重复代码 | 同一逻辑出现 3 次以上 P1，考虑抽取 |
| 注释质量 | 注释解释「为什么」而非「做什么」。代码即文档，过时注释比无注释更危险 |

#### 5. 可维护性（Maintainability）

| 检查项 | 说明 |
|--------|------|
| 测试覆盖 | 核心逻辑是否有单元测试，关键路径是否有集成测试 |
| 配置分离 | 硬编码的环境变量/密钥/连接字符串 P1，应从配置中心或环境变量注入 |
| 向后兼容 | API/数据库 schema 变更是否有兼容策略（如新增列设默认值、废弃字段保留一个版本） |
| 日志充足 | 关键操作是否记录了 INFO 日志，异常是否记录了完整的上下文（堆栈+入参） |
| 文档同步 | 接口变更是否同步更新了 API 文档和变更日志 |

### 输出格式

审查结论使用以下结构化格式：

```
## 审查结论

- 审查人：[姓名/ID]
- 审查时间：[时间]
- 总体评价：[通过 / 需修改 / 拒绝]
- 严重问题数：P0: X, P1: X, P2: X

### P0 阻断性问题
1. [文件:行号] 问题描述 → 修复建议（代码示例）

### P1 重要问题
1. [文件:行号] 问题描述 → 修复建议

### P2 优化建议
1. [文件:行号] 建议内容

### 优秀实践（值得推广）
- [文件:行号] 亮点描述
```

## Examples

### 示例：审查一个用户注册接口

```python
# 待审查代码
@app.post("/register")
async def register(username: str, password: str, phone: str):
    # 1. 检查用户是否存在
    existing = await db.fetch_one(
        f"SELECT id FROM users WHERE username='{username}'"
    )
    if existing:
        return {"error": "用户名已存在"}

    # 2. 创建用户
    hashed = hashlib.md5(password.encode()).hexdigest()
    user_id = await db.execute(
        f"INSERT INTO users (username, password, phone) "
        f"VALUES ('{username}', '{hashed}', '{phone}')"
    )
    return {"user_id": user_id}
```

审查结论：

```
### P0 阻断性问题
1. [register.py:4] SQL 注入风险：username 直接拼接到 SQL 中，应使用参数化查询
   修复：await db.fetch_one("SELECT id FROM users WHERE username=$1", username)
2. [register.py:10] 密码安全：MD5 不应用于密码哈希，改用 bcrypt/argon2
   修复：hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt())
3. [register.py:11] SQL 注入风险：INSERT 语句同样存在拼接问题
4. [register.py:7] 信息泄露：接口返回了数据库内部错误，外部可探测用户是否存在。建议返回统一错误信息
5. [register.py:13] 日志缺失：未记录手机号到日志中（违反个人信息保护法）

### P1 重要问题
1. [register.py:2] 缺少输入校验：password 最小长度、phone 格式校验缺失
2. [register.py:3] 性能：新用户查询与创建之间缺少唯一约束，高并发下可能重复创建

### P2 优化建议
1. [register.py] 建议使用 Pydantic 模型定义请求参数，而非裸参数
2. [register.py] 用户创建后应发送注册成功事件而非直接返回
```
