---
name: fastapi-dev
description: FastAPI 开发全流程指南，涵盖项目结构设计、路由组织、依赖注入、Pydantic 模型、异步处理、pytest 测试、部署模式
version: 1.0.0
category: software-development
tags: [fastapi, python, async, pydantic, 微服务, pytest]
related_skills: [api-doc-gen, python-debug]
metadata:
  hermes:
    tags: [fastapi, python, async, pydantic, 微服务, pytest]
---

# FastAPI 开发指南 (FastAPI Dev)

## When to Use

当你使用 FastAPI 构建 Web API 或微服务时使用此技能。适用于：项目初始化、接口设计、数据校验、测试编写、生产部署。

## Instructions

### 1. 推荐项目结构

```
project/
├── app/
│   ├── __init__.py
│   ├── main.py              # FastAPI 应用入口
│   ├── config.py            # 配置（pydantic-settings）
│   ├── database.py          # 数据库连接管理
│   ├── dependencies.py      # 共享的 Depends 依赖
│   ├── routers/             # 路由模块
│   │   ├── __init__.py
│   │   ├── users.py
│   │   ├── orders.py
│   │   └── auth.py
│   ├── models/              # SQLAlchemy / SQLModel ORM 模型
│   │   └── user.py
│   ├── schemas/             # Pydantic 请求/响应模型
│   │   └── user.py
│   ├── services/            # 业务逻辑层
│   │   └── user_service.py
│   ├── repositories/        # 数据访问层（可选）
│   ├── middleware/           # 自定义中间件
│   │   └── request_id.py
│   └── utils/
├── tests/
│   ├── conftest.py          # 共享 fixtures
│   ├── test_users.py
│   └── test_orders.py
├── alembic/                 # 数据库迁移
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── .env
```

### 2. 路由设计

```python
# app/routers/users.py
from fastapi import APIRouter, Depends, HTTPException, Query, status

router = APIRouter(prefix="/users", tags=["用户管理"])

@router.get(
    "/",
    response_model=PaginatedResponse[UserOut],
    summary="获取用户列表",
    description="支持分页、搜索、状态筛选",
)
async def list_users(
    page: int = Query(1, ge=1, description="页码"),
    size: int = Query(20, ge=1, le=100, description="每页条数"),
    keyword: str | None = Query(None, description="用户名/手机号搜索"),
    status: UserStatus | None = Query(None, description="用户状态"),
    current_user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """分页查询用户列表。仅管理员可调用。"""
    service = UserService(db)
    result = await service.list_users(page, size, keyword, status)
    return result


@router.post(
    "/",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "用户名或手机号已存在"}},
)
async def create_user(
    data: UserCreate,
    db: AsyncSession = Depends(get_db),
) -> UserOut:
    """创建新用户。手机号和用户名全局唯一。"""
    service = UserService(db)
    user = await service.create_user(data)
    return user


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int = Path(..., ge=1),
    data: UserUpdate = Body(...),
    db: AsyncSession = Depends(get_db),
) -> UserOut:
    """部分更新用户信息。仅传入需要修改的字段。"""
    service = UserService(db)
    user = await service.get_or_404(user_id)
    return await service.update_user(user, data)
```

### 3. Pydantic 模型（V2 语法）

```python
# app/schemas/user.py
from pydantic import BaseModel, Field, field_validator, model_validator
from datetime import datetime
import re

class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")
    password: str = Field(..., min_length=8, max_length=128)
    phone: str = Field(..., pattern=r"^1[3-9]\d{9}$")
    email: str | None = Field(None, pattern=r"^[\w.-]+@[\w.-]+\.\w+$")

    @field_validator("username")
    @classmethod
    def username_not_reserved(cls, v: str) -> str:
        reserved = {"admin", "root", "system", "api", "test", "null"}
        if v.lower() in reserved:
            raise ValueError(f"用户名 '{v}' 是保留字")
        return v

    @model_validator(mode="after")
    def check_at_least_one_contact(self) -> "UserCreate":
        """手机号和邮箱至少填写一个"""
        if not self.phone and not self.email:
            raise ValueError("手机号和邮箱至少填写一项")
        return self

class UserOut(BaseModel):
    model_config = {"from_attributes": True}  # 允许从 ORM 对象构建

    id: int
    username: str
    phone: str
    email: str | None
    status: str
    created_at: datetime
    updated_at: datetime

class PaginatedResponse(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    size: int
    pages: int  # 总页数
```

### 4. 依赖注入

```python
# app/dependencies.py
from fastapi import Depends, HTTPException, Header, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import jwt

security = HTTPBearer()

async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    """解析 JWT Token 并返回当前用户。Token 无效或过期返回 401。"""
    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.SECRET_KEY,
            algorithms=["HS256"],
        )
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="Token 无效")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token 已过期")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token 无效")

    user = await db.get(User, int(user_id))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="用户不存在或已禁用")
    return user

async def get_current_admin(user: User = Depends(get_current_user)) -> User:
    """要求管理员角色。在 get_current_user 之后执行。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
```

**控制依赖缓存的生命周期：**

```python
# 默认：同一请求内缓存（use_cache=True）
# 每次在同一请求中调用 get_current_user() 返回同一对象

# 禁用缓存：每次 Depends 都重新执行
async def request_id():
    return str(uuid.uuid4())

@app.get("/items")
async def items(x_id: str = Depends(request_id, use_cache=False)):
    ...
```

### 5. 异步最佳实践

```python
# ✅ 正确：使用 async 引擎和连接池
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

engine = create_async_engine(
    settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://"),
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,          # 连接前检测有效性
    pool_recycle=3600,           # 每小时回收连接
)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise

# ✅ 正确：并发调用外部服务
import asyncio
import httpx

async def fetch_user_orders(user_id: int) -> dict:
    async with httpx.AsyncClient() as client:
        user_task = client.get(f"http://user-service/users/{user_id}")
        orders_task = client.get(f"http://order-service/orders?user_id={user_id}")
        user_resp, orders_resp = await asyncio.gather(user_task, orders_task)
        return {"user": user_resp.json(), "orders": orders_resp.json()}

# ❌ 错误：在 async 路由中调用同步阻塞函数
# 会导致事件循环阻塞，所有请求排队等待
# 解决：使用 run_in_executor 或改用异步库
import concurrent.futures
result = await asyncio.get_event_loop().run_in_executor(
    None, sync_blocking_function, arg1, arg2
)
```

### 6. 测试

```python
# tests/conftest.py
import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app

@pytest.fixture
async def client():
    """异步测试客户端"""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

# tests/test_users.py
@pytest.mark.anyio
async def test_create_user_success(client: AsyncClient, db_session):
    """创建用户 - 正常流程"""
    response = await client.post("/users/", json={
        "username": "zhangsan",
        "password": "SecurePass123",
        "phone": "13800138000",
    })
    assert response.status_code == 201
    data = response.json()
    assert data["username"] == "zhangsan"
    assert "password" not in data  # 响应不应包含密码

@pytest.mark.anyio
async def test_create_user_duplicate_username(client: AsyncClient, existing_user):
    """创建用户 - 用户名重复返回 409"""
    response = await client.post("/users/", json={
        "username": existing_user.username,
        "password": "AnotherPass123",
        "phone": "13900139000",
    })
    assert response.status_code == 409
    assert "已存在" in response.json()["detail"]

@pytest.mark.anyio
async def test_unauthenticated_access(client: AsyncClient):
    """未登录访问受保护接口返回 401"""
    response = await client.get("/users/me")
    assert response.status_code == 401
```

### 7. 生产部署

```dockerfile
# Dockerfile（多阶段构建）
FROM python:3.12-slim AS builder
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install uv && uv sync --frozen --no-dev

FROM python:3.12-slim
WORKDIR /app
COPY --from=builder /app/.venv .venv
COPY app/ ./app/
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
```

**关键部署检查清单：**
- [ ] 关闭 debug 模式（`debug=False`）
- [ ] Gunicorn + Uvicorn workers（`gunicorn -w 4 -k uvicorn.workers.UvicornWorker`）
- [ ] 反向代理（Nginx/Caddy）处理静态文件、限流、TLS 终止
- [ ] 健康检查端点（`/health`）+ Readiness 端点（`/ready`）
- [ ] `shutdown` 事件中优雅关闭数据库连接和后台任务
- [ ] Sentry / Prometheus + Grafana 监控集成

## Examples

### 示例：文件上传接口

```python
from fastapi import UploadFile, File
import aiofiles
import hashlib
from pathlib import Path

UPLOAD_DIR = Path("./uploads")
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
MAX_SIZE = 10 * 1024 * 1024  # 10MB

@router.post("/upload", response_model=FileOut)
async def upload_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    # 1. 类型校验（白名单）
    if file.content_type not in ALLOWED_TYPES:
        raise HTTPException(400, f"不支持的文件类型: {file.content_type}")

    # 2. 安全文件名
    ext = Path(file.filename).suffix.lstrip(".")
    safe_name = f"{hashlib.sha256(file.filename.encode()).hexdigest()[:16]}.{ext}"

    # 3. 流式写入（不将整个文件加载到内存）
    file_path = UPLOAD_DIR / safe_name
    async with aiofiles.open(file_path, "wb") as f:
        size = 0
        while chunk := await file.read(8192):
            size += len(chunk)
            if size > MAX_SIZE:
                await file_path.unlink(missing_ok=True)
                raise HTTPException(413, "文件大小超过 10MB 限制")
            await f.write(chunk)

    return {"filename": file.filename, "path": str(file_path), "size": size}
```
