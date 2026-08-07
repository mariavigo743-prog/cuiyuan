"""飞书 (Feishu / Lark) 平台适配器。

基于飞书开放平台：
  - 接收消息：事件订阅 (WebSocket 长连接 或 Webhook)
  - 发送消息：消息 API
  - 支持文本、Markdown、交互式卡片、图片、文件

参考 Hermes plugins/platforms/feishu/adapter.py。

配置:
  platforms:
    feishu:
      enabled: true
      app_id: "cli_..."
      app_secret: "..."
      verification_token: "..."
      allowed_users: []
      dm_policy: "allowlisted"
      enable_cards: true          # 启用交互式卡片
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from typing import Any, Optional

import httpx

from devai.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from devai.platforms.registry import platform_registry

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 飞书 API 端点
# ---------------------------------------------------------------------------

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
FEISHU_AUTH_URL = f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal"
FEISHU_WS_URL = f"{FEISHU_API_BASE}/event/v1/ws/connection/open"

# 消息相关
FEISHU_SEND_MSG_URL = f"{FEISHU_API_BASE}/im/v1/messages"
FEISHU_REPLY_MSG_URL = f"{FEISHU_API_BASE}/im/v1/messages/{{message_id}}/reply"
FEISHU_UPLOAD_IMAGE_URL = f"{FEISHU_API_BASE}/im/v1/images"
FEISHU_UPLOAD_FILE_URL = f"{FEISHU_API_BASE}/im/v1/files"

# 用户相关
FEISHU_USER_INFO_URL = f"{FEISHU_API_BASE}/contact/v3/users/{{user_id}}"
FEISHU_BATCH_USER_URL = f"{FEISHU_API_BASE}/contact/v3/users/batch"

# 卡片相关
FEISHU_CARD_BUILD_URL = f"{FEISHU_API_BASE}/im/v1/messages"
FEISHU_EPHEMERAL_URL = f"{FEISHU_API_BASE}/ephemeral/v1/send"

# 事件类型
EVENT_MESSAGE_RECEIVED = "im.message.receive_v1"
EVENT_MESSAGE_READ = "im.message.read_v1"
EVENT_APP_OPEN = "application.bot.app_open_v1"
EVENT_BOT_ADDED = "im.bot_added_v1"
EVENT_BOT_REMOVED = "im.bot_removed_v1"
EVENT_CARD_ACTION = "card.action.trigger"


class FeishuAdapter(BasePlatformAdapter):
    """飞书开放平台适配器。

    特性:
      - WebSocket 长连接事件订阅
      - 交互式卡片 (按钮、下拉菜单)
      - 消息卡片 (富文本、多列布局)
      - 消息去重 (按 message_id)
      - 长消息自动分段 / 文件模式
      - 用户允许列表访问控制

    Usage::

        adapter = FeishuAdapter(config)
        await adapter.connect()

        # 事件处理
        def on_event(event: MessageEvent):
            print(f"收到消息: {event.text}")

        adapter.set_event_handler(on_event)
        # 默认在后台监听 WebSocket，调用 send_message 主动发送
        await adapter.send_message("ou_xxx", "Hello!")
        await adapter.disconnect()
    """

    platform = "feishu"
    MAX_MESSAGE_LENGTH = 4000
    supports_code_blocks = True
    supports_markdown = True
    splits_long_messages = True

    def __init__(self, config: dict) -> None:
        """初始化飞书适配器。

        Args:
            config: 包含 app_id, app_secret, verification_token 等配置。
        """
        super().__init__(config)
        self.app_id: str = config.get("app_id", "")
        self.app_secret: str = config.get("app_secret", "")
        self.verification_token: str = config.get("verification_token", "")
        self.allowed_users: list[str] = config.get("allowed_users", [])
        self.dm_policy: str = config.get("dm_policy", "allowlisted")
        self.enable_cards: bool = config.get("enable_cards", True)

        # HTTP 客户端
        self._http: Optional[httpx.AsyncClient] = None

        # Token 缓存
        self._tenant_access_token: Optional[str] = None
        self._token_expires_at: float = 0

        # WebSocket
        self._ws: Optional[Any] = None
        self._ws_url: Optional[str] = None
        self._ws_task: Optional[asyncio.Task] = None
        self._ws_reconnect_delay: float = 1.0
        self._ws_max_reconnect_delay: float = 60.0

        # 官方 SDK 长连接（lark-oapi ws.Client）—— 正确端点 /callback/ws/endpoint，
        # 取代手写的 /event/v1/ws/connection/open（404）。SDK 内部处理 protobuf
        # 帧、ping、自动重连。start() 是阻塞的，放独立线程跑。
        self._ws_client: Optional[Any] = None
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_ready: threading.Event = threading.Event()

        # 事件处理
        self._event_handler: Optional[Any] = None
        self._event_queue: asyncio.Queue[MessageEvent] = asyncio.Queue(maxsize=1000)

        # 消息去重
        self._seen_msg_ids: set[str] = set()
        self._seen_msg_max: int = 10000

        # 重试配置
        self._max_retries: int = 3
        self._retry_base_delay: float = 1.0

    # ══════════════════════════════════════════════════════════════════
    # 连接管理
    # ══════════════════════════════════════════════════════════════════

    async def _create_http_client(self) -> httpx.AsyncClient:
        """创建或返回共享的 HTTP 客户端。"""
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                limits=httpx.Limits(max_keepalive_connections=20),
                headers={
                    "User-Agent": "DevAI-FeishuAdapter/1.0",
                },
            )
        return self._http

    async def connect(self) -> bool:
        """获取 tenant_access_token，建立飞书长连接（官方 SDK ws.Client）。

        Returns:
            True 表示连接成功。
        """
        if self._connected:
            return True

        # 已有 SDK 线程在跑（重连中）：复用，不新建（避免重复连接占配额）
        if self._ws_thread and self._ws_thread.is_alive():
            self._connected = self._ws_ready.is_set()
            return self._connected

        try:
            await self._create_http_client()

            # 获取 token（发消息需要）
            token = await self._get_tenant_access_token()
            if not token:
                logger.error("飞书适配器连接失败：无法获取 tenant_access_token")
                return False

            # 官方 SDK 长连接。lark-oapi 必须在非 async 上下文预先 import
            # （runner.py 顶层已预热），此处拿到的是已缓存模块。
            import lark_oapi as lark

            def _on_event(data: Any) -> None:
                """SDK 同步回调（在 SDK 线程）→ 复用 async _handle_event。"""
                try:
                    event_dict = getattr(data, "event", None) or {}
                    if event_dict:
                        coro = self._handle_event(event_dict)
                        from lark_oapi.ws import client as _ws_mod
                        asyncio.run_coroutine_threadsafe(coro, _ws_mod.loop)
                except Exception:
                    logger.debug("飞书 SDK 事件处理失败", exc_info=True)

            # 同时注册 p1/p2 两个 schema 的处理器：飞书新应用默认推送 v2 事件
            # （payload 带 schema+header，event_key=p2.im.message.receive_v1），
            # 旧应用用 v1（event_key=p1...）。只注册 p1 会报
            # "processor not found, type: im.message.receive_v1"。
            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p1_customized_event("im.message.receive_v1", _on_event)
                .register_p2_customized_event("im.message.receive_v1", _on_event)
                .build()
            )
            client = lark.ws.Client(
                self.app_id,
                self.app_secret,
                event_handler=handler,
                auto_reconnect=True,
            )
            self._ws_client = client
            self._ws_ready.clear()

            # start() 阻塞（内部 run_until_complete），放独立线程
            self._ws_thread = threading.Thread(
                target=self._run_sdk_client, args=(client,), daemon=True,
                name="feishu-ws-sdk",
            )
            self._ws_thread.start()

            # 等待首次连接成功（SDK 内部 _conn 建立）。至多 15 秒。
            for _ in range(30):
                if getattr(client, "_conn", None) is not None:
                    self._connected = True
                    self._ws_ready.set()
                    logger.info("飞书适配器已连接 (WebSocket 长连接)")
                    return True
                time.sleep(0.5)

            logger.warning(
                "飞书适配器连接超时（SDK 后台仍会重连）。凭据: app_id=%s",
                self.app_id[:8],
            )
            self._connected = True  # 乐观：SDK 自动重连，事件到达即工作
            return True

        except Exception as exc:
            logger.error("飞书适配器连接失败: %s", exc)
            return False

    def _run_sdk_client(self, client: Any) -> None:
        """后台线程跑 SDK start()（含自动重连）。"""
        try:
            client.start()
        except Exception as exc:
            # disconnect() 停 loop 时 start() 会抛 "Event loop stopped"，属正常关闭
            if not self._ws_ready.is_set() and not self._connected:
                logger.debug("飞书 SDK 长连接线程正常退出: %s", exc)
            else:
                logger.error("飞书 SDK 长连接线程退出: %s", exc)

    async def disconnect(self) -> None:
        """断开连接，停止 SDK 长连接线程并释放资源。"""
        self._connected = False
        self._ws_ready.clear()

        # 停止 SDK 长连接：关闭连接并停掉其 event loop
        if self._ws_client is not None:
            try:
                from lark_oapi.ws import client as _ws_mod
                cli = self._ws_client
                if getattr(cli, "_conn", None) is not None:
                    asyncio.run_coroutine_threadsafe(
                        cli._disconnect(), _ws_mod.loop,
                    ).result(timeout=5)
                _ws_mod.loop.call_soon_threadsafe(_ws_mod.loop.stop)
            except Exception:
                logger.debug("停止飞书 SDK 连接时出错", exc_info=True)
            self._ws_client = None

        if self._ws_thread and self._ws_thread.is_alive():
            self._ws_thread.join(timeout=5)
            self._ws_thread = None

        # 关闭 HTTP 客户端
        if self._http is not None:
            await self._http.aclose()
            self._http = None

        logger.info("飞书适配器已断开")

    # ══════════════════════════════════════════════════════════════════
    # Token 管理
    # ══════════════════════════════════════════════════════════════════

    async def _get_tenant_access_token(self) -> str:
        """获取或刷新飞书 tenant_access_token。

        自动缓存并在过期前 30 分钟刷新。
        飞书 token 有效期通常为 2 小时 (7200 秒)。

        Returns:
            有效的 tenant_access_token。

        Raises:
            RuntimeError: 获取 token 失败。
        """
        now = time.time()
        # 提前 30 分钟刷新
        if self._tenant_access_token and now < (self._token_expires_at - 1800):
            return self._tenant_access_token

        if not self.app_id or not self.app_secret:
            raise RuntimeError("缺少 app_id 或 app_secret，无法获取 tenant_access_token")

        http = await self._create_http_client()
        response = await http.post(
            FEISHU_AUTH_URL,
            json={
                "app_id": self.app_id,
                "app_secret": self.app_secret,
            },
        )
        response.raise_for_status()
        data = response.json()

        code = data.get("code", -1)
        if code != 0:
            msg = data.get("msg", "未知错误")
            raise RuntimeError(f"获取 tenant_access_token 失败: [{code}] {msg}")

        self._tenant_access_token = data["tenant_access_token"]
        # 默认 7200 秒
        expire = data.get("expire", 7200)
        self._token_expires_at = now + expire

        logger.debug("已刷新 tenant_access_token，有效期 %d 秒", expire)
        return self._tenant_access_token

    # ══════════════════════════════════════════════════════════════════
    # WebSocket 连接与事件监听
    # ══════════════════════════════════════════════════════════════════

    async def _get_ws_connection_url(self) -> Optional[str]:
        """获取飞书 WebSocket 长连接地址。

        Returns:
            WebSocket URL 或 None。
        """
        try:
            token = await self._get_tenant_access_token()
            http = await self._create_http_client()

            response = await http.post(
                FEISHU_WS_URL,
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            data = response.json()

            code = data.get("code", -1)
            if code != 0:
                logger.warning(
                    "获取 WebSocket 连接地址失败: [%d] %s",
                    code, data.get("msg", "未知错误"),
                )
                return None

            ws_url = data.get("data", {}).get("url", "")
            if not ws_url:
                logger.warning("WebSocket 响应中缺少 URL")
                return None

            return ws_url

        except Exception as exc:
            logger.warning("获取 WebSocket URL 失败: %s", exc)
            return None

    async def _ws_listen(self) -> None:
        """WebSocket 长连接事件监听循环。

        包含自动重连和指数退避。
        飞书 WebSocket 协议使用 Protocol Buffers (protobuf) 或 JSON。
        为简化实现，这里使用 JSON 模式（如果可用）。
        """
        try:
            import websockets
        except ImportError:
            logger.error(
                "飞书 WebSocket 监听需要 'websockets' 库。\n"
                "请运行: pip install websockets"
            )
            return

        reconnect_delay = self._ws_reconnect_delay

        while self._connected:
            try:
                if not self._ws_url:
                    self._ws_url = await self._get_ws_connection_url()
                    if not self._ws_url:
                        await asyncio.sleep(5)
                        continue

                logger.info("正在连接飞书 WebSocket: %s", self._ws_url[:80])

                async with websockets.connect(
                    self._ws_url,
                    ping_interval=30,
                    ping_timeout=10,
                    close_timeout=10,
                    max_size=2 ** 23,  # 8MB
                ) as ws:
                    self._ws = ws
                    reconnect_delay = self._ws_reconnect_delay  # 重置退避
                    logger.info("飞书 WebSocket 已连接")

                    async for raw_message in ws:
                        if not self._connected:
                            break
                        try:
                            await self._handle_ws_message(raw_message)
                        except Exception as exc:
                            logger.error("处理 WebSocket 消息异常: %s", exc)

            except asyncio.CancelledError:
                break
            except websockets.ConnectionClosed as exc:
                logger.warning("飞书 WebSocket 连接关闭: code=%s", exc.code)
            except Exception as exc:
                logger.error("飞书 WebSocket 连接异常: %s", exc)

            # 重连逻辑
            if self._connected:
                logger.info(
                    "飞书 WebSocket 将在 %.1f 秒后重连...", reconnect_delay
                )
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(
                    reconnect_delay * 2,
                    self._ws_max_reconnect_delay,
                )

        logger.info("飞书 WebSocket 监听已停止")

    async def _handle_ws_message(self, raw_message: Any) -> None:
        """处理 WebSocket 接收到的消息。

        Args:
            raw_message: 原始消息（bytes 或 str）。
        """
        if isinstance(raw_message, bytes):
            message_str = raw_message.decode("utf-8")
        else:
            message_str = raw_message

        try:
            data = json.loads(message_str)
        except json.JSONDecodeError:
            logger.warning("无法解析 WebSocket 消息 JSON: %s...", message_str[:200])
            return

        # 飞书 WebSocket 框架消息
        ws_type = data.get("type", "")
        if ws_type == "message":
            # 这是业务事件
            event_data = data.get("data", {})
            await self._handle_event(event_data)
        elif ws_type == "ping":
            # 飞书 WebSocket 心跳
            await self._send_ws_pong()
        else:
            logger.debug("未处理的 WebSocket 消息类型: %s", ws_type)

    async def _send_ws_pong(self) -> None:
        """发送 WebSocket pong 响应。"""
        if self._ws is not None:
            try:
                await self._ws.send(json.dumps({"type": "pong"}))
            except Exception:
                pass

    def set_event_handler(self, handler: Any) -> None:
        """设置事件处理器。

        当收到新消息时调用 handler(event: MessageEvent)。

        Args:
            handler: 可调用对象，接收 MessageEvent 参数。
        """
        self._event_handler = handler

    # ══════════════════════════════════════════════════════════════════
    # 事件处理 (Webhook 模式下由外部 HTTP 服务调用)
    # ══════════════════════════════════════════════════════════════════

    def verify_webhook(self, body: dict) -> bool:
        """验证飞书 Webhook 回调 URL (应用事件订阅 URL 验证)。

        飞书在配置事件订阅 URL 时会发送 challenge 请求。

        Args:
            body: 请求体 JSON。

        Returns:
            True 如果验证通过。
        """
        if not self.verification_token:
            logger.warning("未配置 verification_token，跳过 Webhook 验证")
            return True

        token = body.get("token", "")
        challenge_type = body.get("type", "")

        if challenge_type == "url_verification":
            if token == self.verification_token:
                logger.info("飞书 URL 验证成功")
                return True
            else:
                logger.warning("飞书 URL 验证失败: token 不匹配")
                return False

        # 非验证请求，默认通过
        return True

    def get_challenge_response(self, body: dict) -> dict:
        """获取 URL 验证的 challenge 响应。

        Args:
            body: 请求体 JSON。

        Returns:
            challenge 响应字典。
        """
        return {"challenge": body.get("challenge", "")}

    async def handle_webhook_event(self, body: dict) -> Optional[MessageEvent]:
        """处理飞书 Webhook 推送的事件。

        在 webhook 模式下，由外部 HTTP 服务器调用此方法。

        Args:
            body: 飞书推送的事件 JSON。

        Returns:
            标准化的 MessageEvent 或 None。
        """
        # 飞书事件格式:
        # {
        #   "schema": "2.0",
        #   "header": {"event_id": "...", "event_type": "..."},
        #   "event": {...}
        # }
        header = body.get("header", {})
        event = body.get("event", {})
        event_type = header.get("event_type", "")

        if event_type == EVENT_MESSAGE_RECEIVED:
            return await self._handle_event(event)
        elif event_type == EVENT_CARD_ACTION:
            return self._handle_card_action(event)

        return None

    async def _handle_event(self, event: dict) -> Optional[MessageEvent]:
        """处理飞书事件（消息、按钮点击等）。

        Args:
            event: 飞书事件数据。

        Returns:
            标准化的 MessageEvent 或 None。
        """
        # 飞书消息事件结构:
        # {
        #   "sender": {"sender_id": {"open_id": "..."}},
        #   "message": {
        #     "message_id": "...",
        #     "chat_id": "...",
        #     "chat_type": "p2p" | "group",
        #     "message_type": "text",
        #     "content": "{...}"  # JSON 字符串
        #   }
        # }
        message = event.get("message", {})
        if not message:
            return None

        msg_id = message.get("message_id", "")

        # 去重检查
        if msg_id and msg_id in self._seen_msg_ids:
            logger.debug("忽略重复飞书消息: %s", msg_id)
            return None
        if msg_id:
            self._seen_msg_ids.add(msg_id)
            if len(self._seen_msg_ids) > self._seen_msg_max:
                to_remove = list(self._seen_msg_ids)[:len(self._seen_msg_ids) // 2]
                self._seen_msg_ids.difference_update(to_remove)

        # 提取发送者信息
        sender = event.get("sender", {})
        sender_id = ""
        sender_id_type = ""
        if "sender_id" in sender:
            sid = sender["sender_id"]
            sender_id = sid.get("open_id", "") or sid.get("user_id", "") or sid.get("union_id", "")
            sender_id_type = "open_id" if "open_id" in sid else "user_id"

        # 权限检查
        if not self._is_authorized(sender_id):
            logger.info("拒绝飞书未授权用户: %s", sender_id)
            return None

        # 聊天类型
        chat_type_map = {"p2p": "dm", "group": "group", "topic_group": "channel"}
        chat_type = chat_type_map.get(message.get("chat_type", "p2p"), "dm")

        # 提取消息文本
        msg_type = message.get("message_type", "text")
        text = self._extract_message_text(msg_type, message.get("content", "{}"))

        if not text and msg_type not in ("image", "file", "audio"):
            return None

        # 构建标准事件
        event_obj = MessageEvent(
            text=text,
            platform="feishu",
            chat_id=message.get("chat_id", sender_id),
            chat_type=chat_type,
            user_id=sender_id,
            user_name="",
            reply_to_message_id=message.get("root_id") or message.get("parent_id"),
            media_urls=self._extract_media_urls(message),
            timestamp=str(message.get("create_time", "")),
        )

        # 投递到事件队列
        try:
            self._event_queue.put_nowait(event_obj)
        except asyncio.QueueFull:
            logger.warning("事件队列已满，丢弃事件")

        # 调用外部处理器
        if self._event_handler:
            try:
                if asyncio.iscoroutinefunction(self._event_handler):
                    await self._event_handler(event_obj)
                else:
                    self._event_handler(event_obj)
            except Exception as exc:
                logger.error("事件处理器异常: %s", exc)

        return event_obj

    def _handle_card_action(self, event: dict) -> Optional[MessageEvent]:
        """处理飞书卡片交互事件。

        Args:
            event: 卡片 action 事件数据。

        Returns:
            包含操作数据的 MessageEvent，text 字段为 JSON 编码的操作信息。
        """
        action = event.get("action", {})
        action_value = action.get("value", {}) or action.get("option", "")

        operator = event.get("operator", {})
        operator_id = ""
        if isinstance(operator, dict):
            oid = operator.get("operator_id", {})
            if isinstance(oid, dict):
                operator_id = oid.get("open_id", "") or oid.get("user_id", "")

        # 构建卡片事件描述
        card_data = {
            "type": "card_action",
            "action": action.get("tag", ""),
            "value": action_value,
            "operator": operator_id,
            "context": event.get("context", ""),
        }

        return MessageEvent(
            text=json.dumps(card_data, ensure_ascii=False),
            platform="feishu",
            chat_id=operator_id,
            chat_type="dm",
            user_id=operator_id,
            timestamp=str(int(time.time() * 1000)),
        )

    @staticmethod
    def _extract_message_text(msg_type: str, content_str: str) -> str:
        """从飞书消息内容中提取文本。

        Args:
            msg_type: 消息类型 (text, post, image, etc.)。
            content_str: JSON 字符串格式的消息内容。

        Returns:
            提取的文本。
        """
        try:
            content = json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            return content_str

        if msg_type == "text":
            return content.get("text", "")
        elif msg_type == "post":
            # 解析富文本消息
            post = content.get("content", {})
            if isinstance(post, str):
                try:
                    post = json.loads(post)
                except (json.JSONDecodeError, TypeError):
                    return post
            return FeishuAdapter._flatten_post_content(post)
        elif msg_type == "image":
            image_key = content.get("image_key", "")
            return f"[图片: {image_key}]"
        elif msg_type == "file":
            file_key = content.get("file_key", "")
            file_name = content.get("file_name", "")
            return f"[文件: {file_name} ({file_key})]"
        elif msg_type == "audio":
            return "[语音消息]"
        elif msg_type == "media":
            return "[媒体消息]"
        elif msg_type == "sticker":
            return "[表情]"

        return ""

    @staticmethod
    def _flatten_post_content(post: dict) -> str:
        """展开飞书富文本消息为纯文本。

        Args:
            post: 飞书 post 内容字典。

        Returns:
            纯文本字符串。
        """
        parts: list[str] = []

        # post 结构: {"zh_cn": {"title": "...", "content": [[...], ...]}}
        for lang in ("zh_cn", "en_us", "ja_jp"):
            lang_content = post.get(lang, {})
            if isinstance(lang_content, dict):
                # 标题
                title = lang_content.get("title", "")
                if title:
                    parts.append(title)

                # 内容段落
                content_blocks = lang_content.get("content", [])
                if isinstance(content_blocks, list):
                    for block in content_blocks:
                        if isinstance(block, list):
                            for element in block:
                                if isinstance(element, dict):
                                    tag = element.get("tag", "")
                                    if tag == "text":
                                        parts.append(element.get("text", ""))
                                    elif tag == "a":
                                        parts.append(element.get("text", ""))
                                    elif tag == "at":
                                        user_name = element.get("user_name", "")
                                        parts.append(f"@{user_name}")
                                    elif tag == "img":
                                        parts.append("[图片]")
                                elif isinstance(element, str):
                                    parts.append(element)

        return "\n".join(parts) if parts else ""

    @staticmethod
    def _extract_media_urls(message: dict) -> list[str]:
        """从飞书消息中提取媒体 URL 列表。"""
        urls: list[str] = []
        try:
            content_str = message.get("content", "{}")
            content = json.loads(content_str) if isinstance(content_str, str) else content_str

            if isinstance(content, dict):
                image_key = content.get("image_key", "")
                if image_key:
                    urls.append(f"feishu://image/{image_key}")
                file_key = content.get("file_key", "")
                if file_key:
                    urls.append(f"feishu://file/{file_key}")
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass

        return urls

    async def read_event(self) -> Optional[MessageEvent]:
        """从事件队列中读取一条消息事件（非阻塞）。

        Returns:
            MessageEvent 或 None（队列为空）。
        """
        try:
            return self._event_queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    async def wait_event(self, timeout: Optional[float] = None) -> Optional[MessageEvent]:
        """等待一条消息事件（阻塞）。

        Args:
            timeout: 超时时间（秒），None 表示无限等待。

        Returns:
            MessageEvent 或 None（超时）。
        """
        try:
            if timeout is not None:
                return await asyncio.wait_for(self._event_queue.get(), timeout=timeout)
            return await self._event_queue.get()
        except asyncio.TimeoutError:
            return None

    # ══════════════════════════════════════════════════════════════════
    # 消息发送
    # ══════════════════════════════════════════════════════════════════

    async def send_message(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """发送文本消息。

        飞书文本消息内容是 JSON 字符串格式。

        Args:
            target: 接收者 (open_id, user_id, chat_id, 或 email)。
            content: 消息文本。
            reply_to: 被回复的消息 ID，None 表示发送新消息。

        Returns:
            SendResult 包含发送结果。
        """
        if not content.strip():
            return SendResult(success=True, message_id=None)

        # 长消息分段
        if len(content) > self.MAX_MESSAGE_LENGTH and self.splits_long_messages:
            segments = self._split_long_message(content)
            results: list[SendResult] = []
            for seg in segments:
                result = await self._send_text(target, seg, reply_to)
                results.append(result)
                if not result.success:
                    return result
                if len(segments) > 1:
                    await asyncio.sleep(0.3)
                # 后续片段不应作为 reply
                reply_to = None
            return results[-1] if results else SendResult(success=True)

        return await self._send_text(target, content, reply_to)

    async def _send_text(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """发送单条文本消息。"""
        body = {
            "receive_id": target,
            "msg_type": "text",
            "content": json.dumps({"text": content}, ensure_ascii=False),
        }
        # 飞书 /im/v1/messages 必须带 receive_id_type，否则报错
        params = {"receive_id_type": self._guess_receive_id_type(target)}

        if reply_to:
            return await self._api_post(
                FEISHU_REPLY_MSG_URL.format(message_id=reply_to),
                body,
            )
        else:
            return await self._api_post(FEISHU_SEND_MSG_URL, body, params=params)

    async def send_markdown_message(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """发送 Markdown 格式消息。

        飞书支持的 Markdown 语法与标准 Markdown 类似，但有部分差异。

        Args:
            target: 接收者。
            content: Markdown 文本。
            reply_to: 被回复的消息 ID。

        Returns:
            SendResult 包含发送结果。
        """
        feishu_md = self._feishu_markdown(content)

        if len(feishu_md) > self.MAX_MESSAGE_LENGTH and self.splits_long_messages:
            segments = self._split_long_message(feishu_md)
            results: list[SendResult] = []
            for seg in segments:
                result = await self._send_markdown_single(target, seg, reply_to)
                results.append(result)
                if not result.success:
                    return result
                if len(segments) > 1:
                    await asyncio.sleep(0.3)
                reply_to = None
            return results[-1] if results else SendResult(success=True)

        return await self._send_markdown_single(target, feishu_md, reply_to)

    async def _send_markdown_single(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """发送单条 Markdown 消息。"""
        # 飞书使用 post 类型的富文本消息，但有 markdown 子类型
        # 实际 API 使用 "interactive" 消息类型中的 markdown 元素
        card = {
            "config": {"wide_screen_mode": True},
            "elements": [
                {
                    "tag": "markdown",
                    "content": content,
                }
            ],
        }

        body = {
            "receive_id": target,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }
        params = {"receive_id_type": self._guess_receive_id_type(target)}

        if reply_to:
            return await self._api_post(
                FEISHU_REPLY_MSG_URL.format(message_id=reply_to),
                body,
            )
        else:
            return await self._api_post(FEISHU_SEND_MSG_URL, body, params=params)

    async def send_card(
        self,
        target: str,
        card: dict,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """发送交互式卡片消息。

        Args:
            target: 接收者。
            card: 飞书消息卡片 JSON (https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/card-components)。
            reply_to: 被回复的消息 ID。

        Returns:
            SendResult 包含发送结果。
        """
        if not self.enable_cards:
            return SendResult(success=False, error="卡片功能已禁用", error_kind="disabled")

        body = {
            "receive_id": target,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }
        params = {"receive_id_type": self._guess_receive_id_type(target)}

        if reply_to:
            return await self._api_post(
                FEISHU_REPLY_MSG_URL.format(message_id=reply_to),
                body,
            )
        else:
            return await self._api_post(FEISHU_SEND_MSG_URL, body, params=params)

    async def send_image(
        self,
        target: str,
        url: str,
        caption: str = "",
    ) -> SendResult:
        """发送图片消息。

        需要先上传图片获取 image_key。

        Args:
            target: 接收者。
            url: 图片 URL 或本地文件路径。
            caption: 图片说明（忽略，飞书不支持直接 caption）。

        Returns:
            SendResult 包含发送结果。
        """
        try:
            image_key = await self._upload_image(url)
            if not image_key:
                await self._send_text(target, f"[图片] {url}")
                return SendResult(success=True, error="已发送为文本链接")

            body = {
                "receive_id": target,
                "msg_type": "image",
                "content": json.dumps({"image_key": image_key}, ensure_ascii=False),
            }
            params = {"receive_id_type": self._guess_receive_id_type(target)}
            return await self._api_post(FEISHU_SEND_MSG_URL, body, params=params)

        except Exception as exc:
            logger.error("发送飞书图片失败: %s", exc)
            return SendResult(success=False, error=str(exc), error_kind="transient")

    async def send_file(
        self,
        target: str,
        file_path: str,
        file_type: str = "stream",
    ) -> SendResult:
        """发送文件消息。

        Args:
            target: 接收者。
            file_path: 本地文件路径或文件 URL。
            file_type: 文件类型 (stream, 飞书内部使用)。

        Returns:
            SendResult 包含发送结果。
        """
        try:
            file_key = await self._upload_file(file_path)
            if not file_key:
                return SendResult(success=False, error="文件上传失败")

            import os
            filename = os.path.basename(file_path) if not file_path.startswith("http") else "file"

            body = {
                "receive_id": target,
                "msg_type": "file",
                "content": json.dumps(
                    {"file_key": file_key, "file_name": filename},
                    ensure_ascii=False,
                ),
            }
            return await self._api_post(FEISHU_SEND_MSG_URL, body)

        except Exception as exc:
            logger.error("发送飞书文件失败: %s", exc)
            return SendResult(success=False, error=str(exc), error_kind="transient")

    async def send_typing_indicator(self, target: str) -> None:
        """飞书不支持"正在输入"指示器，使用 "" 消息模拟。"""
        logger.debug("飞书不支持 typing indicator")

    # ══════════════════════════════════════════════════════════════════
    # 素材上传
    # ══════════════════════════════════════════════════════════════════

    async def _upload_image(self, source: str) -> Optional[str]:
        """上传图片到飞书，返回 image_key。

        Args:
            source: 图片 URL 或本地路径。

        Returns:
            image_key 字符串，或 None。
        """
        try:
            token = await self._get_tenant_access_token()
            http = await self._create_http_client()

            if source.startswith(("http://", "https://")):
                resp = await http.get(source)
                resp.raise_for_status()
                image_data = resp.content
                filename = source.rsplit("/", 1)[-1] or "image.png"
            else:
                import os
                if not os.path.isfile(source):
                    logger.error("图片文件不存在: %s", source)
                    return None
                with open(source, "rb") as f:
                    image_data = f.read()
                filename = os.path.basename(source)

            resp = await http.post(
                FEISHU_UPLOAD_IMAGE_URL,
                headers={"Authorization": f"Bearer {token}"},
                files={"image": (filename, image_data)},
                # 必须使用 multipart/form-data
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("code") == 0:
                return data.get("data", {}).get("image_key")
            else:
                logger.error("上传飞书图片失败: [%d] %s", data.get("code"), data.get("msg"))
                return None

        except Exception as exc:
            logger.error("上传飞书图片异常: %s", exc)
            return None

    async def _upload_file(self, source: str) -> Optional[str]:
        """上传文件到飞书，返回 file_key。

        Args:
            source: 文件 URL 或本地路径。

        Returns:
            file_key 字符串，或 None。
        """
        try:
            token = await self._get_tenant_access_token()
            http = await self._create_http_client()

            import os

            if source.startswith(("http://", "https://")):
                resp = await http.get(source)
                resp.raise_for_status()
                file_data = resp.content
                filename = source.rsplit("/", 1)[-1] or "file"
            else:
                if not os.path.isfile(source):
                    logger.error("文件不存在: %s", source)
                    return None
                with open(source, "rb") as f:
                    file_data = f.read()
                filename = os.path.basename(source)

            # 确定 file_type
            ext = os.path.splitext(filename)[1].lower()
            type_map = {
                ".pdf": "pdf",
                ".doc": "doc",
                ".docx": "docx",
                ".xls": "xls",
                ".xlsx": "xlsx",
                ".ppt": "pptx",
                ".pptx": "pptx",
                ".zip": "zip",
                ".png": "image",
                ".jpg": "image",
                ".jpeg": "image",
                ".gif": "image",
                ".mp4": "media",
                ".mp3": "media",
            }
            file_type = type_map.get(ext, "stream")

            resp = await http.post(
                FEISHU_UPLOAD_FILE_URL,
                headers={"Authorization": f"Bearer {token}"},
                files={
                    "file": (filename, file_data),
                    "file_type": (None, file_type),
                },
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("code") == 0:
                return data.get("data", {}).get("file_key")
            else:
                logger.error("上传飞书文件失败: [%d] %s", data.get("code"), data.get("msg"))
                return None

        except Exception as exc:
            logger.error("上传飞书文件异常: %s", exc)
            return None

    # ══════════════════════════════════════════════════════════════════
    # API 调用基础设施
    # ══════════════════════════════════════════════════════════════════

    def _guess_receive_id_type(self, target: str) -> str:
        """根据接收者 ID 前缀推断飞书 receive_id_type。

        飞书 /im/v1/messages 发送接口必须传 ``receive_id_type`` query 参数，
        缺失会返回错误。ID 前缀约定：``oc_``=chat_id，``ou_``=open_id，
        ``ui_``=user_id，其余默认 open_id。
        """
        if not target:
            return "open_id"
        if target.startswith("oc_"):
            return "chat_id"
        if target.startswith("ou_"):
            return "open_id"
        if target.startswith("ui_"):
            return "user_id"
        return "open_id"

    async def _api_post(
        self,
        url: str,
        payload: dict,
        max_retries: Optional[int] = None,
        params: Optional[dict] = None,
    ) -> SendResult:
        """向飞书 API 发送 POST 请求。

        Args:
            url: API 地址。
            payload: 请求体。
            max_retries: 最大重试次数。
            params: 可选 query 参数（如 receive_id_type）。

        Returns:
            SendResult 结果。
        """
        if max_retries is None:
            max_retries = self._max_retries

        last_error: Optional[str] = None

        for attempt in range(max_retries):
            try:
                token = await self._get_tenant_access_token()
                http = await self._create_http_client()

                response = await http.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                    params=params,
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()

                code = data.get("code", -1)
                if code == 0:
                    msg_id = None
                    msg_data = data.get("data", {})
                    if isinstance(msg_data, dict):
                        msg_id = msg_data.get("message_id")
                    return SendResult(success=True, message_id=msg_id)
                else:
                    errmsg = data.get("msg", "未知错误")
                    logger.warning(
                        "飞书 API 错误 [%d]: %s (attempt %d/%d)",
                        code, errmsg, attempt + 1, max_retries,
                    )

                    # 判断是否可重试
                    if code in (99991663,):  # tenant_access_token 无效
                        self._tenant_access_token = None
                        self._token_expires_at = 0
                        last_error = f"[{code}] {errmsg}"
                        await asyncio.sleep(1 * (attempt + 1))
                        continue
                    elif code in (99991400,):  # 请求频率限制
                        last_error = f"[{code}] {errmsg}"
                        logger.warning("飞书 API 频率限制，等待后重试")
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    elif code in (500, 502, 503, 504):  # 服务端错误
                        last_error = f"[{code}] {errmsg}"
                        await asyncio.sleep(2 * (attempt + 1))
                        continue
                    else:
                        return SendResult(
                            success=False,
                            error=f"[{code}] {errmsg}",
                            error_kind=self._classify_error(code),
                        )

            except httpx.TimeoutException as exc:
                last_error = f"请求超时: {exc}"
                logger.warning("飞书 API 超时 (attempt %d/%d)", attempt + 1, max_retries)
                await asyncio.sleep(2 * (attempt + 1))
            except httpx.HTTPStatusError as exc:
                last_error = f"HTTP {exc.response.status_code}: {exc}"
                if exc.response.status_code >= 500:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                return SendResult(success=False, error=last_error, error_kind="transient")
            except Exception as exc:
                last_error = str(exc)
                logger.error("飞书 API 请求异常: %s", exc)
                await asyncio.sleep(1 * (attempt + 1))

        return SendResult(
            success=False,
            error=last_error or "未知错误",
            error_kind="transient",
        )

    @staticmethod
    def _classify_error(code: int) -> str:
        """根据飞书错误码分类错误类型。"""
        if code == 99991400:
            return "rate_limited"
        elif code in (99991663, 99991664, 99991665, 99991666):
            return "auth_error"
        elif code in (99991671, 99991672, 99991673):
            return "forbidden"
        elif code == 0:
            return "ok"
        else:
            return "unknown"

    # ══════════════════════════════════════════════════════════════════
    # 交互式卡片
    # ══════════════════════════════════════════════════════════════════

    def build_approval_card(
        self,
        command: str,
        description: str,
        session_id: str,
    ) -> dict:
        """构建危险命令批准卡片。

        包含"批准"和"拒绝"两个按钮。

        Args:
            command: 待执行的命令。
            description: 命令说明。
            session_id: 会话 ID。

        Returns:
            飞书消息卡片 JSON。
        """
        header_color = "red"  # 危险操作用红色

        card = {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": "危险命令审批",
                },
                "template": header_color,
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"**会话:** {session_id}\n\n**命令:**\n```\n{command}\n```\n\n{description}",
                    },
                },
                {
                    "tag": "hr",
                },
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {
                                "tag": "plain_text",
                                "content": "批准",
                            },
                            "type": "primary",
                            "value": json.dumps({
                                "action": "approve",
                                "session_id": session_id,
                                "command": command,
                            }),
                        },
                        {
                            "tag": "button",
                            "text": {
                                "tag": "plain_text",
                                "content": "拒绝",
                            },
                            "type": "danger",
                            "value": json.dumps({
                                "action": "reject",
                                "session_id": session_id,
                                "command": command,
                            }),
                        },
                    ],
                },
            ],
        }
        return card

    def build_clarify_card(
        self,
        question: str,
        options: list[str],
        session_id: str,
    ) -> dict:
        """构建多选澄清卡片。

        Args:
            question: 需要澄清的问题。
            options: 可选答案列表。
            session_id: 会话 ID。

        Returns:
            飞书消息卡片 JSON。
        """
        # 使用 select 或 overflow 下拉菜单
        actions = []
        for i, option in enumerate(options):
            actions.append({
                "tag": "button",
                "text": {
                    "tag": "plain_text",
                    "content": option[:40],  # 按钮文本限制长度
                },
                "type": "default",
                "value": json.dumps({
                    "action": "clarify_answer",
                    "session_id": session_id,
                    "answer": option,
                    "index": i,
                }),
            })

        # 如果选项太多，使用 overflow 下拉菜单
        if len(options) > 3:
            option_items = [
                {
                    "tag": "option",
                    "text": {"tag": "plain_text", "content": opt[:40]},
                    "value": json.dumps({
                        "action": "clarify_answer",
                        "session_id": session_id,
                        "answer": opt,
                    }),
                }
                for opt in options
            ]
            card = {
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": "需要澄清",
                    },
                    "template": "blue",
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": f"**{question}**\n\n请从下拉菜单中选择:",
                        },
                    },
                    {
                        "tag": "action",
                        "actions": [
                            {
                                "tag": "overflow",
                                "options": option_items,
                                "value": json.dumps({
                                    "action": "clarify",
                                    "session_id": session_id,
                                }),
                            }
                        ],
                    },
                ],
            }
        else:
            card = {
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": "需要澄清",
                    },
                    "template": "blue",
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": f"**{question}**",
                        },
                    },
                    {
                        "tag": "action",
                        "actions": actions,
                    },
                ],
            }

        return card

    def build_info_card(
        self,
        title: str,
        sections: list[dict[str, str]],
        color: str = "blue",
    ) -> dict:
        """构建通用信息卡片。

        Args:
            title: 卡片标题。
            sections: 内容区域列表，每项为 {"label": "...", "value": "..."}。
            color: 卡片头部颜色。

        Returns:
            飞书消息卡片 JSON。
        """
        elements: list[dict] = []

        for section in sections:
            elements.append({
                "tag": "div",
                "fields": [
                    {
                        "is_short": True,
                        "text": {
                            "tag": "lark_md",
                            "content": f"**{section.get('label', '')}**",
                        },
                    },
                    {
                        "is_short": True,
                        "text": {
                            "tag": "lark_md",
                            "content": section.get("value", ""),
                        },
                    },
                ],
            })

        return {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": title,
                },
                "template": color,
            },
            "elements": elements,
        }

    # ══════════════════════════════════════════════════════════════════
    # 用户信息
    # ══════════════════════════════════════════════════════════════════

    async def get_user_info(self, target: str) -> dict:
        """获取飞书用户信息。

        Args:
            target: 用户 ID (open_id / user_id / union_id)。

        Returns:
            用户信息字典。
        """
        try:
            token = await self._get_tenant_access_token()
            http = await self._create_http_client()

            resp = await http.get(
                FEISHU_USER_INFO_URL.format(user_id=target),
                headers={"Authorization": f"Bearer {token}"},
                params={"user_id_type": "open_id"},
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("code") == 0:
                user = data.get("data", {}).get("user", {})
                return {
                    "chat_id": target,
                    "name": user.get("name", target),
                    "type": "user",
                    "avatar": user.get("avatar", {}).get("avatar_origin", ""),
                    "email": user.get("email", ""),
                    "mobile": user.get("mobile", ""),
                    "department_ids": user.get("department_ids", []),
                    "employee_no": user.get("employee_no", ""),
                    "raw": user,
                }
            else:
                logger.warning("获取飞书用户信息失败: [%d] %s", data.get("code"), data.get("msg"))
                return {"chat_id": target, "name": target, "type": "unknown"}

        except Exception as exc:
            logger.error("获取飞书用户信息异常: %s", exc)
            return {"chat_id": target, "name": target, "type": "unknown"}

    async def batch_get_user_info(self, user_ids: list[str]) -> list[dict]:
        """批量获取飞书用户信息。

        Args:
            user_ids: 用户 ID 列表。

        Returns:
            用户信息列表。
        """
        if not user_ids:
            return []

        try:
            token = await self._get_tenant_access_token()
            http = await self._create_http_client()

            resp = await http.post(
                FEISHU_BATCH_USER_URL,
                headers={"Authorization": f"Bearer {token}"},
                params={"user_id_type": "open_id"},
                json={"user_ids": user_ids},
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("code") == 0:
                items = data.get("data", {}).get("items", [])
                results: list[dict] = []
                for item in items:
                    results.append({
                        "chat_id": item.get("open_id", ""),
                        "name": item.get("name", ""),
                        "type": "user",
                        "avatar": item.get("avatar", {}).get("avatar_origin", ""),
                        "email": item.get("email", ""),
                        "raw": item,
                    })
                return results
            else:
                logger.warning("批量获取用户信息失败: [%d] %s", data.get("code"), data.get("msg"))
                return []

        except Exception as exc:
            logger.error("批量获取用户信息异常: %s", exc)
            return []

    # ══════════════════════════════════════════════════════════════════
    # 访问控制
    # ══════════════════════════════════════════════════════════════════

    def _is_authorized(self, user_id: str) -> bool:
        """检查飞书用户是否有权使用此 Bot。

        Args:
            user_id: 用户标识。

        Returns:
            True 如果用户被授权。
        """
        policy = self.dm_policy.lower()

        if policy == "disabled":
            return False
        elif policy == "open":
            return True
        elif policy == "allowlisted":
            if not self.allowed_users:
                return True
            return user_id in self.allowed_users
        elif policy == "paired":
            try:
                from devai.auth.pairing import PairingStore
                from devai.utils import get_auth_dir
                return PairingStore(get_auth_dir()).is_approved("feishu", user_id)
            except Exception:
                logger.warning("配对检查异常，默认拒绝", exc_info=True)
                return False

        return True

    def set_allowed_users(self, users: list[str]) -> None:
        """更新允许用户列表。"""
        self.allowed_users = users

    # ══════════════════════════════════════════════════════════════════
    # Markdown 转换
    # ══════════════════════════════════════════════════════════════════

    def _feishu_markdown(self, content: str) -> str:
        """将通用 Markdown 转换为飞书支持的 Markdown 子集。

        飞书支持的语法:
          - **加粗**
          - *斜体*
          - ~~删除线~~
          - [text](url) 链接
          - `行内代码`
          - ```代码块```
          - @用户名
          - <at id=open_id>name</at> @ 提及
          - 有序/无序列表

        不支持的语法:
          - HTML 标签
          - 表格
          - 图片 (需用 image 消息单独发送)
          - 脚注
          - Emoji 简码 (用 Unicode emoji 替代)

        Args:
            content: 原始 Markdown 文本。

        Returns:
            飞书兼容的 Markdown。
        """
        import re

        md = content

        # HTML 标签转换为纯文本
        md = re.sub(r"<br\s*/?>", "\n", md)

        # 移除不支持的 HTML 标签，保留内部文本
        md = re.sub(r"</?(?:div|span|p|h[1-6]|table|tr|td|th|thead|tbody)[^>]*>", "", md)

        # 图片语法转为链接
        md = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", r"[图片: \1](\2)", md)

        # 表格转换为文本列表
        # (简化处理: 表格内容保留，分隔符移除)

        # Emoji 简码建议使用 Unicode
        # 不在此转换，由用户自行使用 Unicode

        return md

    # ══════════════════════════════════════════════════════════════════
    # 长消息分段
    # ══════════════════════════════════════════════════════════════════

    def _split_long_message(self, content: str) -> list[str]:
        """将超长消息分段为多个片段。

        Args:
            content: 原始消息文本。

        Returns:
            分片列表。
        """
        max_len = self.MAX_MESSAGE_LENGTH

        if len(content) <= max_len:
            return [content]

        segments: list[str] = []
        paragraphs = content.split("\n\n")
        current = ""

        for para in paragraphs:
            if len(current) + len(para) + 2 <= max_len:
                if current:
                    current += "\n\n" + para
                else:
                    current = para
            else:
                if current:
                    segments.append(current)

                if len(para) <= max_len:
                    current = para
                else:
                    lines = para.split("\n")
                    current = ""
                    for line in lines:
                        if len(current) + len(line) + 1 <= max_len:
                            if current:
                                current += "\n" + line
                            else:
                                current = line
                        else:
                            if current:
                                segments.append(current)
                            if len(line) <= max_len:
                                current = line
                            else:
                                for i in range(0, len(line), max_len):
                                    segments.append(line[i:i + max_len])
                                current = ""

        if current:
            segments.append(current)

        if not segments:
            for i in range(0, len(content), max_len):
                segments.append(content[i:i + max_len])

        # 添加分段标记
        result: list[str] = []
        for i, seg in enumerate(segments):
            if i > 0:
                seg = f"... (续 {i + 1}/{len(segments)})\n{seg}"
            if i < len(segments) - 1:
                seg = f"{seg}\n\n(未完待续 {i + 1}/{len(segments)})"
            result.append(seg)

        return result

    # ══════════════════════════════════════════════════════════════════
    # 辅助方法
    # ══════════════════════════════════════════════════════════════════

    def clear_message_cache(self) -> None:
        """清除消息去重缓存。"""
        self._seen_msg_ids.clear()

    async def health_check(self) -> dict:
        """检查飞书 API 连接健康状态。

        Returns:
            健康检查结果字典。
        """
        try:
            token = await self._get_tenant_access_token()
            return {
                "status": "healthy",
                "platform": "feishu",
                "app_id": self.app_id[:8] + "..." if self.app_id else "none",
                "connected": self._connected,
                "ws_active": self._ws is not None and not getattr(self._ws, "close_code", None),
                "token_valid": bool(token),
            }
        except Exception as exc:
            return {
                "status": "unhealthy",
                "platform": "feishu",
                "error": str(exc),
                "connected": self._connected,
            }


# ---------------------------------------------------------------------------
# 注册到平台注册表
# ---------------------------------------------------------------------------

def register_feishu() -> None:
    """注册飞书适配器到全局注册表。"""
    platform_registry.register("feishu", FeishuAdapter)
    platform_registry.register("lark", FeishuAdapter)  # 别名 (Lark 国际版)


# 模块加载时自动注册
register_feishu()
