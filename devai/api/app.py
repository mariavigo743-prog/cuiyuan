"""FastAPI 应用工厂 — DevAI SaaS 多租户 API。

基于 Claude Agent SDK 官方多租户模式（五层隔离）。
提供完整的 REST API：聊天、会话、记忆、技能、定时任务。
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from devai.api.middleware import AuthMiddleware, TenantIsolationMiddleware
from devai.api.routes import auth, chat, conversations, cron, knowledge, memories, skills

logger = logging.getLogger(__name__)


# ── 生命周期管理 ──────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理。

    startup: 初始化连接池、启动 cron 调度器。
    shutdown: 优雅关闭所有连接。
    """
    # Startup
    logger.info("DevAI API 启动中 (version=0.1.0)...")

    # 启动 cron 调度器（后台线程）
    try:
        from devai.cron.scheduler import start_scheduler
        start_scheduler()
        logger.info("Cron 调度器已启动")
    except Exception:
        logger.exception("Cron 调度器启动失败")

    yield
    # Shutdown
    logger.info("DevAI API 正在关闭...")
    try:
        from devai.cron.scheduler import get_scheduler
        get_scheduler().stop()
    except Exception:
        pass
    try:
        from devai.api.deps import _agent_pool, _session_store

        if _agent_pool is not None:
            _agent_pool.shutdown()
        if _session_store is not None:
            _session_store.close_all()
    except Exception:
        logger.exception("关闭资源时出错")
    logger.info("DevAI API 已关闭")


# ── 全局异常处理 ──────────────────────────────────────────────────────────────


async def validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """处理请求验证异常（Pydantic ValidationError）。"""
    from fastapi.exceptions import RequestValidationError

    if isinstance(exc, RequestValidationError):
        errors = []
        for error in exc.errors():
            errors.append({
                "field": ".".join(str(loc) for loc in error["loc"]),
                "message": error["msg"],
                "type": error["type"],
            })
        return JSONResponse(
            status_code=422,
            content={
                "detail": "请求参数验证失败",
                "errors": errors,
            },
        )

    # 通用异常
    logger.exception("未处理的异常: %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "内部服务器错误",
            "error_code": "internal_error",
        },
    )


# ── 应用工厂 ──────────────────────────────────────────────────────────────────


def create_app() -> FastAPI:
    """创建 FastAPI 应用实例。

    配置:
    - 加载 ~/.devai/.env 环境变量
    - CORS 中间件
    - 认证中间件（JWT）
    - 租户隔离中间件
    - API 路由
    - 健康检查端点
    - 全局异常处理

    Returns:
        配置完成的 FastAPI 应用实例。
    """
    # 无论以何种方式启动（python -m devai.api / uvicorn app:app / 容器），
    # 都在创建应用时加载 ~/.devai/.env，确保 JWT 密钥和 Qwen 配置就绪。
    from devai.utils import load_dotenv

    load_dotenv()

    app = FastAPI(
        title="DevAI API",
        description="面向中文开发者的可自部署个人 AI 助手 API — 多租户 SaaS 架构",
        version="0.1.0",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    # ── CORS 中间件（最外层）─────────────────────────────────────────────────
    # 从环境变量读取允许的源，生产环境必须设置
    # 格式：逗号分隔的 URL 列表，如 "http://localhost:8000,https://your-domain.com"
    import os

    allowed_origins_str = os.environ.get("DEVAI_CORS_ORIGINS", "")
    if allowed_origins_str:
        allowed_origins = [origin.strip() for origin in allowed_origins_str.split(",") if origin.strip()]
    else:
        # 开发环境默认允许 localhost
        allowed_origins = ["http://localhost:8000", "http://localhost:3000", "http://127.0.0.1:8000"]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
        expose_headers=["X-Request-Id", "X-Conversation-Id"],
        max_age=86400,  # 预检请求结果缓存 24 小时
    )

    # ── 自定义中间件（按添加顺序由内到外执行）─────────────────────────────────
    # TenantIsolationMiddleware 在 AuthMiddleware 之后执行，
    # 因此可以读取 request.state.user 中的租户信息
    app.add_middleware(TenantIsolationMiddleware)
    app.add_middleware(AuthMiddleware)

    # ── 路由注册 ──────────────────────────────────────────────────────────────
    app.include_router(auth.router, prefix="/api/v1")
    app.include_router(chat.router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    app.include_router(memories.router, prefix="/api/v1")
    app.include_router(skills.router, prefix="/api/v1")
    app.include_router(cron.router, prefix="/api/v1")
    app.include_router(knowledge.router, prefix="/api/v1")

    # ── 静态文件 (Dashboard) ─────────────────────────────────────────────────
    from fastapi.staticfiles import StaticFiles
    from pathlib import Path

    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/dashboard", StaticFiles(directory=str(static_dir), html=True), name="dashboard")

    # ── 异常处理 ──────────────────────────────────────────────────────────────
    from fastapi.exceptions import RequestValidationError

    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, validation_exception_handler)

    # ── 健康检查 ──────────────────────────────────────────────────────────────

    @app.get("/api/health", tags=["system"])
    async def health_check(request: Request):
        """健康检查端点。

        内网访问返回详细信息，外网只返回基本状态。

        Returns:
            内网：``{"status": "ok", "version": "...", "timestamp": "..."}``
            外网：``{"status": "ok"}``
        """
        from datetime import datetime, timezone

        client_host = request.client.host if request.client else "unknown"

        # 内网地址才返回详细信息
        is_internal = client_host in ["127.0.0.1", "::1", "localhost"]

        response = {"status": "ok"}

        if is_internal:
            response.update({
                "version": "0.1.0",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

        return response

    # ── 根路径 ────────────────────────────────────────────────────────────────

    @app.get("/", tags=["system"])
    async def root():
        """API 根路径 —— 重定向到文档。"""
        return {
            "name": "DevAI API",
            "version": "0.1.0",
            "docs": "/api/docs",
            "health": "/api/health",
        }

    # ── 请求日志中间件 ────────────────────────────────────────────────────────

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        """记录每个请求的基本信息（用于审计和问题排查）。"""
        import time

        start_time = time.time()

        # 生成请求 ID
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id

        # 记录请求信息
        client_host = request.client.host if request.client else "unknown"
        logger.info(
            "[%s] %s %s | client=%s | path=%s",
            request_id[:8],
            request.method,
            request.url.path,
            client_host,
            request.url.path,
        )

        try:
            response = await call_next(request)
            duration = time.time() - start_time

            # 记录响应信息
            logger.info(
                "[%s] %s %s | status=%d | duration=%.3fs",
                request_id[:8],
                request.method,
                request.url.path,
                response.status_code,
                duration,
            )

            # 添加请求 ID 到响应头
            response.headers["X-Request-Id"] = request_id

            return response

        except Exception as e:
            duration = time.time() - start_time
            logger.error(
                "[%s] %s %s | error=%s | duration=%.3fs",
                request_id[:8],
                request.method,
                request.url.path,
                str(e),
                duration,
                exc_info=True,
            )
            raise

    return app


# ── 模块级 app 实例（供 uvicorn 直接引用）─────────────────────────────────────


app: FastAPI = create_app()
