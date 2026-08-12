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
from devai.api.routes import audit, auth, budget, bundles, chat, conversations, cron, cua, diary, eval, export, guardian, hooks, knowledge, mcp, memories, notifications, plugins, settings, skills, stats, traces, weixin, workspace

logger = logging.getLogger(__name__)

# 审批清理线程（daemon，shutdown 时由进程结束兜底）
_approval_cleaner_thread = None


def _start_approval_cleaner(interval: int = 120) -> None:
    """启动后台线程定期回收过期的审批请求。

    审批条目在客户端断连（CancelledError）时由 finally 清理，
    但兜底清理防止任何遗漏路径导致注册表无限增长。
    """
    import threading

    global _approval_cleaner_thread
    if _approval_cleaner_thread is not None and _approval_cleaner_thread.is_alive():
        return

    def _run() -> None:
        from devai.tools.approval import cleanup_expired

        while True:
            time.sleep(interval)
            try:
                cleaned = cleanup_expired(max_age=300)
                if cleaned:
                    logger.info("审批清理线程回收 %d 个过期条目", cleaned)
            except Exception:
                logger.debug("审批清理异常", exc_info=True)

    _approval_cleaner_thread = threading.Thread(
        target=_run, name="approval-cleaner", daemon=True,
    )
    _approval_cleaner_thread.start()
    logger.info("审批清理线程已启动 (interval=%ds)", interval)


# ── 生命周期管理 ──────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理。

    startup: 初始化连接池、启动 cron 调度器。
    shutdown: 优雅关闭所有连接。
    """
    # Startup
    logger.info("DevAI API 启动中 (version=0.1.0)...")

    # 启动 cron 调度器（后台线程）——注入真实 executor，否则定时任务永远执行失败
    try:
        from devai.cron.scheduler import start_scheduler

        def _cron_executor(job: dict) -> str:
            """定时任务执行器：用 litellm 引擎跑任务 prompt，返回结果文本。

            同步签名（scheduler 同步调用 executor），内部在独立线程跑异步引擎
            （避免 "asyncio.run cannot be called from a running event loop"——
            手动 run 端点是 async，调度器 tick 是普通线程，两种上下文都要兼容）。
            """
            import asyncio
            import threading

            from devai.agent.litellm_engine import litellm_chat_stream

            prompt = job.get("prompt", "")
            if not prompt:
                return "[无提示词]"

            async def _run() -> str:
                parts: list[str] = []
                async for kind, data in litellm_chat_stream(
                    system_prompt="你是一个定时任务执行器。请完成以下任务并输出结果。",
                    user_message=prompt,
                    max_tool_rounds=10,
                ):
                    if kind == "text" and data.get("content"):
                        parts.append(data["content"])
                return "".join(parts).strip()

            result_box: list[str] = []

            def _thread() -> None:
                try:
                    result_box.append(asyncio.run(_run()))
                except Exception as e:
                    logger.exception("定时任务执行失败 (job=%s)", job.get("id"))
                    result_box.append(f"[执行失败: {e}]")

            t = threading.Thread(target=_thread, daemon=True)
            t.start()
            t.join(timeout=300)  # 最长 5 分钟
            if t.is_alive():
                return "[执行超时]"
            return result_box[0] if result_box else "[无结果]"

        start_scheduler(executor=_cron_executor)
        logger.info("Cron 调度器已启动（executor 已注入）")
    except Exception:
        logger.exception("Cron 调度器启动失败")

    # 启动记忆维护线程（每日自动整理 + 冲突检测 + 过期降权）
    try:
        from devai.memory.maintenance import start_maintenance
        start_maintenance()
        logger.info("记忆维护线程已启动")
    except Exception:
        logger.exception("记忆维护线程启动失败")

    # 启动每日日记提醒线程（当天未写日记 → 顶栏通知）
    try:
        from devai.diary.reminder import start_diary_reminder
        start_diary_reminder()
        logger.info("每日日记提醒线程已启动")
    except Exception:
        logger.exception("每日日记提醒线程启动失败")

    # 启动守护监控线程（事件驱动：磁盘/进程/URL/关键词）
    try:
        from devai.guardian import start_guardian
        start_guardian()
        logger.info("守护监控线程已启动")
    except Exception:
        logger.exception("守护监控线程启动失败")

    # 启动技能 curator 线程（长期未用技能自动归档到 .archive/，参考 Hermes curator）
    try:
        from devai.skills.curator import start_curator
        start_curator()
        logger.info("技能 curator 线程已启动")
    except Exception:
        logger.exception("技能 curator 线程启动失败")

    # 启动审批过期清理线程（客户端断连/超时未清理的审批条目定期回收）
    try:
        _start_approval_cleaner()
    except Exception:
        logger.exception("审批清理线程启动失败")

    # 连接 MCP 服务器并把工具合并进 agent 工具集
    try:
        from devai.api.execution import refresh_tools_with_mcp
        await refresh_tools_with_mcp()
    except Exception:
        logger.exception("MCP 初始化失败")

    yield
    # Shutdown
    logger.info("DevAI API 正在关闭...")
    try:
        from devai.cron.scheduler import get_scheduler
        get_scheduler().stop()
    except Exception:
        pass
    try:
        from devai.memory.maintenance import stop_maintenance
        stop_maintenance()
    except Exception:
        pass
    try:
        from devai.skills.curator import stop_curator
        stop_curator()
    except Exception:
        pass
    try:
        from devai.guardian import stop_guardian
        stop_guardian()
    except Exception:
        pass
    try:
        from devai.tools.mcp_manager import shutdown as mcp_shutdown
        await mcp_shutdown()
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
    app.include_router(bundles.router, prefix="/api/v1")
    app.include_router(hooks.router, prefix="/api/v1")
    app.include_router(cron.router, prefix="/api/v1")
    app.include_router(knowledge.router, prefix="/api/v1")
    app.include_router(export.router, prefix="/api/v1")
    app.include_router(audit.router, prefix="/api/v1")
    app.include_router(budget.router, prefix="/api/v1")
    app.include_router(cua.router, prefix="/api/v1")
    app.include_router(diary.router, prefix="/api/v1")
    app.include_router(guardian.router, prefix="/api/v1")
    app.include_router(mcp.router, prefix="/api/v1")
    app.include_router(plugins.router, prefix="/api/v1")
    app.include_router(settings.router, prefix="/api/v1")
    app.include_router(stats.router, prefix="/api/v1")
    app.include_router(traces.router, prefix="/api/v1")
    app.include_router(eval.router, prefix="/api/v1")
    app.include_router(workspace.router, prefix="/api/v1")
    app.include_router(weixin.router, prefix="/api/v1")
    app.include_router(notifications.router, prefix="/api/v1")

    # ── 静态文件 (Dashboard) ─────────────────────────────────────────────────
    from fastapi.staticfiles import StaticFiles
    from pathlib import Path

    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/dashboard", StaticFiles(directory=str(static_dir), html=True), name="dashboard")

    # ── 截图目录 (/screenshots) — see_screen 工具截屏保存处，前端可渲染缩略图
    import os as _os
    screenshots_dir = Path(_os.environ.get("DEVAI_SCREENSHOTS_DIR", "") or (Path.home() / ".devai" / "screenshots"))
    try:
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        app.mount("/screenshots", StaticFiles(directory=str(screenshots_dir)), name="screenshots")
    except OSError:
        pass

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
