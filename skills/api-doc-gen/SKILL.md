---
name: api-doc-gen
description: API 文档生成最佳实践，涵盖 OpenAPI/Swagger 规范、Markdown 文档结构、请求/响应示例自动生成、认证说明模式
version: 1.0.0
category: software-development
tags: [api, documentation, openapi, swagger, 文档生成]
related_skills: [fastapi-dev, code-review]
metadata:
  hermes:
    tags: [api, documentation, openapi, swagger, 文档生成]
---

# API 文档生成 (API Doc Gen)

## When to Use

当你需要为 RESTful API 生成或编写面向开发者的文档时使用此技能。适用于：API 设计阶段的文档先行、已有接口的文档补充、SDK 文档生成。

## Instructions

### 1. 文档结构（面向读者的标准模板）

推荐每个 API 模块一个 Markdown 文件，按以下结构组织：

```
# 模块名称 API 文档

## 概述
- 基础 URL: https://api.example.com/v1
- 认证方式: Bearer Token / API Key
- 内容类型: application/json; charset=utf-8
- 时区: 所有时间字段使用 ISO 8601 (UTC)
- 分页: 游标分页，参数 cursor 和 limit

## 通用约定

### 请求头
| Header | 类型 | 必填 | 说明 |
|--------|------|------|------|
| Authorization | string | 是 | Bearer <token> |
| X-Request-Id | string | 否 | 请求追踪 ID，用于排查问题 |

### 响应格式
```json
{
  "code": 0,
  "message": "success",
  "data": { ... },
  "request_id": "req_abc123"
}
```

### 错误码
| code | 说明 |
|------|------|
| 0 | 成功 |
| 40001 | 参数校验失败 |
| 40100 | 未认证 |
| 40300 | 无权限 |
| 40400 | 资源不存在 |
| 42900 | 请求频率超限 |
| 50000 | 服务器内部错误 |

## 接口列表

### 1. 用户注册
// ... 见下方模板 ...
```

### 2. 单接口文档模板

```markdown
### POST /users/register — 用户注册

注册新用户账号。手机号和邮箱至少填写一项，用户名全局唯一。

**Endpoint:** `POST /v1/users/register`

**Request Body:**
| 字段 | 类型 | 必填 | 约束 | 说明 |
|------|------|------|------|------|
| username | string | 是 | 3-32 字符，字母数字下划线连字符 | 用户名 |
| password | string | 是 | 8-128 字符，含大小写+数字 | 密码 |
| phone | string | 条件 | ^1[3-9]\d{9}$ | 手机号（与邮箱二选一） |
| email | string | 条件 | RFC 5322 | 邮箱（与手机号二选一） |
| referral_code | string | 否 | 6 位字母数字 | 推荐码 |

**Request Example:**
```json
{
  "username": "zhangsan",
  "password": "MySecureP@ss1",
  "phone": "13800138000",
  "referral_code": "ABC123"
}
```

**Response (201):**
| 字段 | 类型 | 说明 |
|------|------|------|
| data.id | integer | 用户 ID |
| data.username | string | 用户名 |
| data.created_at | string | 注册时间 (ISO 8601) |

**Response Example:**
```json
{
  "code": 0,
  "message": "success",
  "data": {
    "id": 1042,
    "username": "zhangsan",
    "created_at": "2025-07-01T08:30:00Z"
  },
  "request_id": "req_a1b2c3d4"
}
```

**Error Responses:**
| HTTP | code | 说明 |
|------|------|------|
| 409 | 40010 | 用户名已存在 |
| 409 | 40011 | 手机号已被注册 |
| 422 | 40001 | 参数校验失败（密码长度不足等） |

**Error Example:**
```json
{
  "code": 40010,
  "message": "用户名 'zhangsan' 已存在，请更换",
  "data": null,
  "request_id": "req_a1b2c3d4"
}
```

**调用示例 (cURL):**
```bash
curl -X POST https://api.example.com/v1/users/register \
  -H "Content-Type: application/json" \
  -d '{
    "username": "zhangsan",
    "password": "MySecureP@ss1",
    "phone": "13800138000"
  }'
```

**调用示例 (Python):**
```python
import httpx

async with httpx.AsyncClient() as client:
    resp = await client.post(
        "https://api.example.com/v1/users/register",
        json={"username": "zhangsan", "password": "MySecureP@ss1", "phone": "13800138000"},
    )
    data = resp.json()
    if data["code"] == 0:
        print(f"注册成功，用户 ID: {data['data']['id']}")
    else:
        print(f"注册失败: {data['message']}")
```
```

### 3. 认证文档模式

```markdown
## 认证

### 获取 Access Token

**Endpoint:** `POST /v1/auth/token`

使用客户端凭证获取短期访问令牌。Token 有效期 2 小时，过期后使用 refresh_token 续期。

**Request:**
```json
{
  "grant_type": "password",
  "username": "13800138000",
  "password": "MySecureP@ss1"
}
```

**Response:**
```json
{
  "code": 0,
  "data": {
    "access_token": "eyJhbGciOiJIUzI1NiIs...",
    "token_type": "Bearer",
    "expires_in": 7200,
    "refresh_token": "r8c7b6a5d4e3f2..."
  }
}
```

### 使用 Token

在后续请求的 Header 中携带：
```
Authorization: Bearer eyJhbGciOiJIUzI1NiIs...
```

### 刷新 Token

**Endpoint:** `POST /v1/auth/refresh`

Token 过期前使用 refresh_token 续期，避免用户重新登录。
```

### 4. OpenAPI / Swagger 最佳实践

**FastAPI 自动生成增强：**

```python
from fastapi import FastAPI
from pydantic import BaseModel, Field

app = FastAPI(
    title="电商平台 API",
    description="""
## 概述

本 API 提供电商平台的核心功能，包括用户管理、商品浏览、订单处理。

## 认证

所有接口（除登录/注册外）需要在 Header 中携带：
```
Authorization: Bearer <你的 access_token>
```

Token 通过 `/v1/auth/token` 获取，有效期 2 小时。

## 限流

| 接口类型 | 限制 |
|---------|------|
| 读接口 | 1000 次/分钟 |
| 写接口 | 100 次/分钟 |
| 登录接口 | 10 次/分钟（同 IP） |
    """,
    version="1.0.0",
    docs_url="/docs",           # Swagger UI
    redoc_url="/redoc",         # ReDoc
    openapi_tags=[
        {"name": "用户管理", "description": "用户注册、登录、信息管理"},
        {"name": "商品管理", "description": "商品 CRUD、分类、搜索"},
        {"name": "订单管理", "description": "下单、支付、退款、物流"},
    ],
    responses={
        401: {"description": "未认证 —— Token 缺失、无效或已过期"},
        403: {"description": "无权限 —— 当前用户无此操作权限"},
        429: {"description": "请求频率超限 —— 请稍后重试"},
        500: {"description": "服务器内部错误 —— 请联系技术支持"},
    },
)

@app.post("/orders/", tags=["订单管理"],
    summary="创建订单",
    description="从购物车生成订单。库存检查通过后锁定商品，15 分钟内未支付自动释放库存。",
)
async def create_order(data: OrderCreate):
    ...
```

### 5. 文档质量检查清单

- [ ] 每个接口有明确的 Endpoint 和 HTTP Method
- [ ] 每个参数标注了必填/可选、类型、约束条件
- [ ] 提供了正常请求/响应的完整 JSON 示例
- [ ] 每个接口列举了可能的错误码及其含义
- [ ] 提供了至少一种语言的代码调用示例（cURL + Python/JS 至少一种）
- [ ] 认证机制有独立的章节说明（获取 Token、使用方式、续期、注销）
- [ ] 分页方式统一且明确说明
- [ ] 枚举值有完整的可选值列表
- [ ] 时间格式和时区明确声明
- [ ] 破坏性变更在文档顶部显著标注

## Examples

### 示例：带幂等性保证的支付接口文档

```markdown
### POST /orders/{id}/pay — 发起支付

对指定订单发起支付。同一订单可使用相同的 `idempotency_key` 重复调用，
多次调用仅执行一次扣款，避免网络重试导致重复支付。

**Idempotency-Key:** 必填 Header，客户端生成的唯一 UUID，有效期 24 小时。

**Endpoint:** `POST /v1/orders/{order_id}/pay`

**Path Parameters:**
| 参数 | 类型 | 说明 |
|------|------|------|
| order_id | integer | 订单 ID（22 位，前 8 位为日期） |

**Request Headers:**
| Header | 类型 | 必填 | 说明 |
|--------|------|------|------|
| Authorization | string | 是 | Bearer <token> |
| Idempotency-Key | string | 是 | UUID v4，重复请求安全 |

**Response (200 — 支付成功):**
```json
{
  "code": 0,
  "data": {
    "transaction_id": "txn_20250701_00042",
    "order_id": 20250701000000000042,
    "amount": "99.00",
    "paid_at": "2025-07-01T08:35:12Z"
  }
}
```

**调用示例 (Python):**
```python
import uuid

key = str(uuid.uuid4())  # 客户端生成，同一笔支付复用
headers = {
    "Authorization": f"Bearer {token}",
    "Idempotency-Key": key,
}
# 网络超时可安全重试
resp = httpx.post(
    f"https://api.example.com/v1/orders/{order_id}/pay",
    headers=headers,
    timeout=10,
)
```
```
