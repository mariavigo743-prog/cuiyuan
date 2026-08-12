"""Gateway Runner — 多平台消息网关主进程。

参考 Hermes gateway/run.py 的架构：
  - 加载 GatewayConfig (config.yaml)
  - 遍历启用的平台 → 实例化 PlatformAdapter
  - adapter.connect() → asyncio 事件循环
  - 消息流：PlatformAdapter → MessageEvent → Agent → send
  - 优雅关闭信号处理
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from typing import Any, Optional

from devai.gateway.config import GatewayConfig
from devai.gateway.delivery import DeliveryRouter, DeliveryTarget
from devai.gateway.session import SessionManager, SessionSource
from devai.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from devai.platforms.registry import PlatformRegistry, platform_registry

logger = logging.getLogger(__name__)

# 预热 lark_oapi（飞书长连接 SDK）。必须在非 async 上下文加载：
# SDK 模块顶层用 asyncio.get_event_loop() 创建全局 loop，若在 async 函数
# 里 import 会把该 loop 绑定到当前 running loop，随后子线程 start() 会崩溃
# 或 import 本身卡死。这里在模块加载（sync 阶段）提前 import 一次。
try:
    import lark_oapi  # noqa: F401
except ImportError:
    logger.warning("lark-oapi 未安装，飞书平台不可用（pip install lark-oapi）")

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 适配器连接/重连延迟（秒）
_RECONNECT_DELAY = 5.0
_RECONNECT_MAX_RETRIES = 10
# 消息处理超时（秒）
_MESSAGE_HANDLE_TIMEOUT = 300.0
# 健康检查间隔（秒）
_HEALTH_CHECK_INTERVAL = 60.0


# ---------------------------------------------------------------------------
# GatewayRunner
# ---------------------------------------------------------------------------


class GatewayRunner:
    """多平台消息网关主进程。

    管理平台适配器生命周期、消息处理和 Agent 会话路由。
    支持优雅关闭和多平台并发运行。

    Usage::

        runner = GatewayRunner(config)
        await runner.start()

        # 或使用便捷函数:
        start_gateway()
    """

    def __init__(
        self,
        config: Optional[GatewayConfig] = None,
        *,
        registry: Optional[PlatformRegistry] = None,
    ) -> None:
        """初始化 GatewayRunner。

        Args:
            config: 网关配置。若为 ``None``，从 ``config.yaml`` 加载。
            registry: 平台注册表。若为 ``None``，使用全局 ``platform_registry``。
        """
        self.config = config or GatewayConfig.load()
        self._registry = registry or platform_registry
        self._adapters: dict[str, BasePlatformAdapter] = {}
        self._running = False
        self._session_manager = SessionManager(
            max_agents=self.config.max_concurrent_sessions,
            idle_timeout=self.config.session_idle_timeout,
        )
        self._delivery_router = DeliveryRouter()
        self._started_at: Optional[float] = None
        self._message_count: int = 0
        self._error_count: int = 0

        # 后台任务引用
        self._health_task: Optional[asyncio.Task] = None
        self._adapter_tasks: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """启动所有已启用的平台适配器并进入主循环。

        执行步骤：
        1. 注册内置适配器 + 发现插件
        2. 遍历启用的平台，实例化适配器
        3. 为每个适配器调用 ``connect()``
        4. 注册信号处理器（SIGINT/SIGTERM）
        5. 启动健康检查后台任务
        6. 启动消息监听循环

        Raises:
            RuntimeError: 没有已启用的平台。
        """
        if self._running:
            logger.warning("Gateway 已在运行中")
            return

        logger.info("正在启动 DevAI Gateway...")

        # 1. 注册内置适配器并发现插件
        self._registry.register_builtins()
        plugins_dir = None
        from devai.utils import get_devai_home
        plugins_path = get_devai_home() / "plugins"
        if plugins_path.is_dir():
            plugins_dir = plugins_path
        self._registry.discover_plugins(plugins_dir)

        # 2. 加载平台配置并实例化适配器
        enabled_platforms = self.config.enabled_platforms()
        if not enabled_platforms:
            raise RuntimeError(
                "没有已启用的平台。请在 config.yaml 的 platforms 段中启用至少一个平台。"
            )

        for pc in enabled_platforms:
            adapter_cfg = dict(pc.settings)
            # 注入平台名，供适配器识
            adapter_cfg["platform"] = pc.platform
            adapter_cfg["type"] = pc.platform

            adapter = self._registry.instantiate(pc.platform, adapter_cfg)
            if adapter is None:
                logger.error(
                    "无法实例化平台适配器 %s（未注册或初始化失败）", pc.platform,
                )
                continue

            self._adapters[pc.platform] = adapter
            self._delivery_router.register_adapter(adapter)

        if not self._adapters:
            raise RuntimeError(
                "没有成功初始化任何平台适配器。请检查配置和可用的插件。"
            )

        logger.info("已初始化 %d 个平台适配器", len(self._adapters))

        # 3. 连接所有适配器
        await self._connect_all()

        # 4. 安装信号处理器
        self._install_signal_handlers()

        # 5. 启动健康检查
        self._health_task = asyncio.create_task(self._health_check_loop())

        # 6. 更新状态
        self._running = True
        self._started_at = time.time()

        logger.info(
            "DevAI Gateway 启动完成 (%d 个平台, model=%s)",
            len(self._adapters),
            f"{self.config.agent_provider}:{self.config.agent_model}" if self.config.agent_model else "default",
        )

        # 7. 启动消息监听循环（每个适配器独立）
        await self._run_message_loops()

    async def stop(self) -> None:
        """优雅关闭所有适配器。

        顺序：
        1. 停止消息监听
        2. 取消健康检查
        3. 断开所有适配器
        4. 清理会话
        """
        if not self._running:
            return

        logger.info("正在关闭 DevAI Gateway...")
        self._running = False

        # 取消后台任务
        if self._health_task and not self._health_task.done():
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug("健康检查任务取消失败", exc_info=True)

        # 取消消息监听任务
        for platform, task in list(self._adapter_tasks.items()):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.debug("平台 %s 的消息监听任务取消失败", platform, exc_info=True)
        self._adapter_tasks.clear()

        # 断开所有适配器
        await self._disconnect_all()

        # 清理会话
        self._session_manager.shutdown()

        logger.info("DevAI Gateway 已关闭")

    # ------------------------------------------------------------------
    # Adapter 生命周期
    # ------------------------------------------------------------------

    async def _connect_all(self) -> None:
        """连接所有适配器，带重试逻辑。"""
        for platform, adapter in self._adapters.items():
            await self._connect_adapter(platform, adapter)

    async def _connect_adapter(self, platform: str, adapter: BasePlatformAdapter) -> bool:
        """连接单个适配器，带指数退避重试。

        Args:
            platform: 平台标识符。
            adapter: 适配器实例。

        Returns:
            ``True`` 如果连接成功。
        """
        retries = 0
        while retries < _RECONNECT_MAX_RETRIES:
            try:
                success = await adapter.connect()
                if success:
                    logger.info("平台 %s 连接成功", platform)
                    return True

                retries += 1
                delay = _RECONNECT_DELAY * (2 ** (retries - 1))
                logger.warning(
                    "平台 %s 连接失败 (attempt %d/%d)，%0.1fs 后重试...",
                    platform, retries, _RECONNECT_MAX_RETRIES, delay,
                )
                await asyncio.sleep(delay)

            except Exception:
                retries += 1
                delay = _RECONNECT_DELAY * (2 ** (retries - 1))
                logger.exception(
                    "平台 %s 连接异常 (attempt %d/%d)，%0.1fs 后重试...",
                    platform, retries, _RECONNECT_MAX_RETRIES, delay,
                )
                await asyncio.sleep(delay)

        logger.error("平台 %s 连接失败，已达最大重试次数 (%d)", platform, _RECONNECT_MAX_RETRIES)
        return False

    async def _disconnect_all(self) -> None:
        """断开所有适配器连接。"""
        for platform, adapter in self._adapters.items():
            try:
                await adapter.disconnect()
                logger.info("平台 %s 已断开", platform)
            except Exception:
                logger.exception("平台 %s 断开时出错", platform)

    # ------------------------------------------------------------------
    # 消息处理管道
    # ------------------------------------------------------------------

    async def _run_message_loops(self) -> None:
        """启动所有平台的消息监听循环。

        每个平台的监听由独立的后台任务运行。
        CLI 平台需要特殊处理（轮询），其他平台由其自己的事件驱动。
        """
        # 为每个适配器创建消息监听任务
        for platform, adapter in self._adapters.items():
            task = asyncio.create_task(
                self._adapter_message_loop(platform, adapter),
                name=f"msg-loop-{platform}",
            )
            self._adapter_tasks[platform] = task

        # 等待所有任务完成（被 cancel 时结束）
        tasks = list(self._adapter_tasks.values())
        if tasks:
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_EXCEPTION,
            )
            for t in done:
                exc = t.exception()
                if exc:
                    logger.error("消息循环异常退出: %s", exc)

    async def _adapter_message_loop(self, platform: str, adapter: BasePlatformAdapter) -> None:
        """单个平台的消息监听循环。

        对于 CLI 适配器，使用轮询方式。
        对于其他适配器，此方法作为占位符（消息由适配器自身驱动）。
        实际实现中，适配器通过回调或队列向 Gateway 提供消息。

        Args:
            platform: 平台标识符。
            adapter: 平台适配器实例。
        """
        # CLI 平台使用轮询模式
        if platform == "cli":
            await self._cli_message_loop(adapter)
            return

        # 其他平台：优先消费适配器的入站事件队列（如飞书 WebSocket 长连接
        # 把收到的消息放进 ``_event_queue``）。适配器的事件驱动架构在后台
        # 接收消息，本循环消费队列并送入 ``_handle_message`` 处理。
        queue = getattr(adapter, "_event_queue", None)
        if queue is not None:
            while self._running:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if event is not None:
                        await self._handle_message(event)
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    break
                except Exception:
                    logger.exception("消费平台 %s 事件队列时出错", platform)
                    await asyncio.sleep(0.1)
            return

        # 无事件队列的适配器（wechat/wecom 被动 webhook 模式）：保持任务存活，
        # 由外部 HTTP 服务器调用适配器方法。Gateway 关闭时（self._running = False）结束。
        while self._running:
            await asyncio.sleep(1.0)

    async def _cli_message_loop(self, adapter: BasePlatformAdapter) -> None:
        """CLI 平台消息轮询循环。

        持续从 stdin 读取消息并送入处理管道。

        Args:
            adapter: CLIAdapter 实例。
        """
        if not hasattr(adapter, "read_message"):
            logger.warning("CLI 适配器不支持 read_message()")
            return

        while self._running:
            try:
                event: Optional[MessageEvent] = await adapter.read_message()
                if event is None:
                    # EOF — 停止
                    logger.info("CLI 输入结束 (EOF)")
                    break

                await self._handle_message(event)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("CLI 消息处理异常")
                await asyncio.sleep(0.1)

    async def _handle_message(self, event: MessageEvent) -> None:
        """处理入站消息：认证 → Agent → 发送响应。

        处理流程：
        1. 认证检查（授权用户列表）
        2. 构建 ``SessionSource``
        3. 获取或创建 Agent 实例
        4. 运行 Agent 对话循环，收集输出
        5. 通过 ``DeliveryRouter`` 发送响应

        Args:
            event: 标准化消息事件。
        """
        self._message_count += 1

        try:
            # 1. 构建会话来源
            source = SessionSource.from_event(event)
            session_key = self._session_manager.get_session_key(source)
            logger.info(
                "[%s] 收到消息: platform=%s from=%s len=%d",
                session_key, event.platform, event.user_name or event.user_id,
                len(event.text),
            )

            # 2. 认证检查
            if not self._authorize(event):
                await self._send_reply(
                    source, adapter=None,
                    content="未授权。请先完成配对认证后使用。\n"
                            "发送 `devai pair` 获取配对代码。",
                )
                return

            # 2.5 微信消息：走网页对话引擎（_chat_sync），与网页完全一致
            # （RAG/SOUL/审批/记忆/KV 缓存）。其他平台仍走 agent.run()。
            if event.platform == "weixin":
                await self._handle_weixin(event, source)
                return

            # 3. 获取 Agent
            try:
                agent = self._session_manager.get_or_create_agent(
                    source,
                    model=f"{self.config.agent_provider}:{self.config.agent_model}" if self.config.agent_model else "",
                    provider=self.config.agent_provider,
                )
            except RuntimeError as exc:
                logger.error("无法创建 Agent: %s", exc)
                await self._send_reply(source, adapter=None, content=f"服务繁忙，请稍后重试。\n错误：{exc}")
                return

            self._session_manager.record_message(source)

            # 4. 运行 Agent
            response_parts: list[str] = []
            tool_names: set[str] = set()

            async with asyncio.timeout(_MESSAGE_HANDLE_TIMEOUT):
                async for chunk in agent.run(event.text):
                    if chunk:
                        response_parts.append(chunk)
                        # 提取工具调用名
                        if "调用工具" in chunk:
                            import re
                            m = re.search(r"`([^`]+)`", chunk)
                            if m:
                                tool_names.add(m.group(1))

            response_text = "".join(response_parts)

            # 5. 发送响应
            if response_text.strip():
                await self._send_reply(source, adapter=None, content=response_text)

            logger.info(
                "[%s] 处理完成: output_chars=%d tools=%s",
                session_key, len(response_text), sorted(tool_names),
            )

        except asyncio.TimeoutError:
            self._error_count += 1
            logger.error(
                "[%s] 消息处理超时 (%.0fs)",
                self._session_manager.get_session_key(SessionSource.from_event(event)),
                _MESSAGE_HANDLE_TIMEOUT,
            )
            await self._send_reply(
                SessionSource.from_event(event), adapter=None,
                content="处理超时，请简化您的问题后重试。",
            )
        except Exception:
            self._error_count += 1
            logger.exception("消息处理异常")
            # 尝试发错误回复
            try:
                await self._send_reply(
                    SessionSource.from_event(event), adapter=None,
                    content="处理您的消息时出错，请稍后重试。",
                )
            except Exception:
                pass

    async def _handle_weixin(self, event: MessageEvent, source: SessionSource) -> None:
        """微信消息走网页对话引擎（_chat_sync），与网页完全一致。

        每个微信用户一个独立会话（metadata 标记 source_platform=weixin），
        复用 chat._chat_sync：RAG / SOUL / 审批(auto) / 记忆 / KV 缓存全都有。
        回复经 DeliveryRouter 发回微信。
        """
        try:
            from devai.api.deps import get_agent_pool, get_session_store
            from devai.api.routes.chat import _chat_sync
            from devai.gateway.wechat_bridge import (
                get_or_create_wechat_conversation,
                load_wechat_history,
            )

            store = get_session_store()
            pool = get_agent_pool()
            tenant_id = str(self.config.get_platform("weixin").settings.get("tenant_id") or "default") \
                if self.config.get_platform("weixin") else "default"

            conv_id = get_or_create_wechat_conversation(store, tenant_id, event.user_id)
            history = load_wechat_history(store, conv_id)

            logger.info("[%s] 微信 → 网页引擎 (conv=%s, len=%d)",
                        source.user_id or source.chat_id, conv_id, len(event.text))
            resp = await _chat_sync(
                pool, store, tenant_id,
                user_id=event.user_id,
                conv_id=conv_id,
                message=event.text,
                history=history,
            )
            # ChatResponse 字段是 response（非 message）
            reply = getattr(resp, "response", "") or ""
            if not reply.strip():
                # 空回复说明对话没产出文本——记录 warning 而非静默发"已处理"（防掩盖 bug）
                logger.warning("[%s] 微信对话无文本输出（conv=%s）", source.user_id or source.chat_id, conv_id)
                reply = "（这条没有生成文字回复）"
            await self._send_reply(source, adapter=None, content=reply)
            logger.info("[%s] 微信回复完成 (chars=%d)", source.user_id or source.chat_id, len(reply))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error_count += 1
            logger.exception("微信对话处理异常")
            try:
                await self._send_reply(
                    source, adapter=None,
                    content=f"处理出错，请稍后重试：{str(exc)[:150]}",
                )
            except Exception:
                pass

    def _authorize(self, event: MessageEvent) -> bool:
        """检查消息来源是否已被授权。

        当前实现：CLI 平台自动授权；其他平台检查 PairingStore。

        Args:
            event: 消息事件。

        Returns:
            ``True`` 如果已授权。
        """
        if event.platform == "cli":
            return True

        # 检查配对授权
        try:
            from devai.auth.pairing import PairingStore
            from devai.utils import get_auth_dir

            store = PairingStore(get_auth_dir())
            if store.is_approved(event.platform, event.user_id):
                return True
            # 首次引导：仅当显式开启 DEVAI_GATEWAY_OPEN_FIRST=1 时，该平台
            # 尚无任何已批准用户才放行（自部署开箱即用）。
            # **默认 fail-closed** —— 否则公开部署的 bot 会被陌生人触发。
            import os as _os
            if _os.environ.get("DEVAI_GATEWAY_OPEN_FIRST", "").strip().lower() in ("1", "true", "yes"):
                if not store.list_approved(event.platform):
                    logger.info(
                        "网关首次引导放行 (platform=%s, user=%s)，"
                        "已开启 DEVAI_GATEWAY_OPEN_FIRST",
                        event.platform, event.user_id,
                    )
                    return True
            return False
        except Exception:
            # fail-closed：授权检查异常时拒绝，防止绕过
            logger.warning("配对检查异常，拒绝访问 (platform=%s, user=%s)",
                           event.platform, event.user_id, exc_info=True)
            return False

    async def _send_reply(
        self,
        source: SessionSource,
        adapter: Optional[BasePlatformAdapter],
        content: str,
        reply_to: Optional[str] = None,
    ) -> dict:
        """向消息来源发送响应。

        优先通过本地 adapter 发送；若无，使用 DeliveryRouter。

        Args:
            source: 消息来源描述。
            adapter: 直接使用的适配器（可选）。
            content: 响应文本。
            reply_to: 被回复的消息 ID。

        Returns:
            发送结果字典。
        """
        if adapter is not None:
            try:
                result = await adapter.send_message(
                    target=source.chat_id or source.user_id,
                    content=content,
                    reply_to=reply_to,
                )
                return {
                    "success": result.success,
                    "platform": source.platform,
                    "target": source.chat_id,
                    "message_id": result.message_id,
                    "error": result.error,
                }
            except Exception as exc:
                logger.exception("直接发送失败: %s", source.platform)
                return {
                    "success": False,
                    "platform": source.platform,
                    "target": source.chat_id,
                    "message_id": None,
                    "error": str(exc),
                }

        # 通过 DeliveryRouter 发送
        target = DeliveryTarget(
            platform=source.platform,
            chat_id=source.chat_id,
        )
        return await self._delivery_router.deliver(
            target=target,
            content=content,
            reply_to=reply_to,
        )

    # ------------------------------------------------------------------
    # 信号处理
    # ------------------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        """安装 SIGINT 和 SIGTERM 的优雅关闭处理器。"""
        loop = asyncio.get_event_loop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(
                    sig,
                    lambda s=sig: asyncio.create_task(self._signal_handler(s)),
                )
                logger.debug("已注册信号处理器: %s", sig.name)
            except (NotImplementedError, RuntimeError):
                # Windows 不支持 add_signal_handler
                logger.debug("信号处理器不可用（Windows 环境）")

    async def _signal_handler(self, sig: signal.Signals) -> None:
        """信号处理回调。

        Args:
            sig: 收到的信号。
        """
        logger.info("收到信号 %s，开始优雅关闭...", sig.name)
        await self.stop()

    # ------------------------------------------------------------------
    # 健康检查
    # ------------------------------------------------------------------

    async def _health_check_loop(self) -> None:
        """后台健康检查循环。

        定期检查所有适配器的连接状态，记录异常状态。
        """
        while self._running:
            try:
                status = self.get_status()
                unhealthy = [
                    p for p, s in status.get("adapters", {}).items()
                    if not s.get("connected", False)
                ]
                if unhealthy:
                    logger.warning("健康检查: %d 个平台连接异常: %s", len(unhealthy), unhealthy)
                else:
                    logger.debug(
                        "健康检查 OK: %d platforms, %d sessions, %d messages",
                        status.get("adapter_count", 0),
                        status.get("session_count", 0),
                        self._message_count,
                    )
            except Exception:
                logger.debug("健康检查异常", exc_info=True)

            await asyncio.sleep(_HEALTH_CHECK_INTERVAL)

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------

    def get_status(self) -> dict:
        """返回所有适配器的连接状态和运行统计。

        Returns:
            状态字典，包含：
            - ``running``: Gateway 是否正在运行
            - ``uptime_seconds``: 运行时长
            - ``adapter_count``: 适配器总数
            - ``session_count``: 活跃会话数
            - ``message_count``: 已处理消息数
            - ``error_count``: 错误数
            - ``adapters``: 每个适配器的连接状态
            - ``config``: 配置摘要
            - ``delivery``: 交付路由状态
            - ``registry``: 注册表状态
        """
        adapters_status = {}
        for platform, adapter in self._adapters.items():
            adapters_status[platform] = {
                "connected": adapter.is_connected,
                "type": type(adapter).__name__,
            }

        uptime = (time.time() - self._started_at) if self._started_at else 0

        return {
            "running": self._running,
            "uptime_seconds": round(uptime, 1),
            "adapter_count": len(self._adapters),
            "session_count": self._session_manager.get_status().get("agent_count", 0),
            "message_count": self._message_count,
            "error_count": self._error_count,
            "adapters": adapters_status,
            "config": self.config.to_dict(),
            "delivery": self._delivery_router.get_status(),
            "registry": self._registry.get_status(),
        }

    def is_running(self) -> bool:
        """检查 Gateway 是否正在运行。

        Returns:
            ``True`` 如果 Gateway 正在运行。
        """
        return self._running

    @property
    def session_manager(self) -> SessionManager:
        """返回内部的 ``SessionManager`` 实例。"""
        return self._session_manager

    @property
    def delivery_router(self) -> DeliveryRouter:
        """返回内部的 ``DeliveryRouter`` 实例。"""
        return self._delivery_router


# ---------------------------------------------------------------------------
# 便捷入口
# ---------------------------------------------------------------------------


def start_gateway(config: Optional[GatewayConfig] = None) -> None:
    """便捷入口点，同步启动 Gateway。

    等价于 CLI 命令 ``devai gateway start``。

    Args:
        config: 可选的网关配置。若为 ``None``，自动加载。
    """
    runner = GatewayRunner(config)

    try:
        asyncio.run(runner.start())
    except KeyboardInterrupt:
        logger.info("收到中断信号，正在关闭...")
    except RuntimeError as exc:
        logger.error("Gateway 启动失败: %s", exc)
        raise SystemExit(1) from exc
    finally:
        if runner.is_running():
            try:
                asyncio.run(runner.stop())
            except Exception:
                pass
