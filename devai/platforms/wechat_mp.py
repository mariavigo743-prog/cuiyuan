"""微信公众号 (WeChat MP) 平台适配器。

基于微信公众号被动回复 + 客服消息 API：
  - 接收消息：URL 验证 + XML 消息推送
  - 发送消息：被动回复 (5s 内) + 客服消息 (48h 内)
  - 支持文本、图文、模板消息

参考 Hermes gateway/platforms/weixin.py 消息处理模式。

配置:
  platforms:
    wechat_mp:
      enabled: true
      app_id: "wx..."
      app_secret: "..."
      token: "..."
      encoding_aes_key: ""    # 安全模式需要
      allowed_users: []
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import xml.etree.ElementTree as ET
from typing import Any, Optional

import httpx

from devai.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from devai.platforms.registry import platform_registry

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 微信公众号 API 端点
# ---------------------------------------------------------------------------

WECHAT_API_BASE = "https://api.weixin.qq.com/cgi-bin"
WECHAT_TOKEN_URL = f"{WECHAT_API_BASE}/token"
WECHAT_CUSTOM_SEND_URL = f"{WECHAT_API_BASE}/message/custom/send"
WECHAT_TEMPLATE_SEND_URL = f"{WECHAT_API_BASE}/message/template/send"
WECHAT_USER_INFO_URL = f"{WECHAT_API_BASE}/user/info"
WECHAT_MENU_CREATE_URL = f"{WECHAT_API_BASE}/menu/create"
WECHAT_MENU_DELETE_URL = f"{WECHAT_API_BASE}/menu/delete"
WECHAT_MATERIAL_ADD_URL = f"{WECHAT_API_BASE}/material/add_news"
WECHAT_MEDIA_UPLOAD_URL = f"{WECHAT_API_BASE}/media/upload"

# 消息类型
MSG_TYPE_TEXT = "text"
MSG_TYPE_IMAGE = "image"
MSG_TYPE_VOICE = "voice"
MSG_TYPE_VIDEO = "video"
MSG_TYPE_SHORTVIDEO = "shortvideo"
MSG_TYPE_LOCATION = "location"
MSG_TYPE_LINK = "link"
MSG_TYPE_EVENT = "event"

# 事件类型
EVENT_SUBSCRIBE = "subscribe"
EVENT_UNSUBSCRIBE = "unsubscribe"
EVENT_SCAN = "SCAN"
EVENT_LOCATION = "LOCATION"
EVENT_CLICK = "CLICK"
EVENT_VIEW = "VIEW"
EVENT_TEMPLATE_SEND_JOB_FINISH = "TEMPLATESENDJOBFINISH"


class WeChatSignature:
    """微信公众号签名验证工具。

    用于验证 URL 和消息签名的正确性。
    """

    @staticmethod
    def verify(token: str, signature: str, timestamp: str, nonce: str) -> bool:
        """验证微信公众号签名。

        1. 将 token, timestamp, nonce 按字典序排序
        2. 拼接后计算 SHA1
        3. 与 signature 比较

        Args:
            token: 公众号 Token。
            signature: 微信发送的签名。
            timestamp: 时间戳。
            nonce: 随机数。

        Returns:
            True 如果签名匹配。
        """
        params = sorted([token, timestamp, nonce])
        raw = "".join(params)
        computed = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        return computed == signature

    @staticmethod
    def generate_jsapi_signature(
        jsapi_ticket: str,
        noncestr: str,
        timestamp: str,
        url: str,
    ) -> str:
        """生成 JS-SDK 签名 (JS-API 签名)。

        用于网页中调用微信 JS-SDK。

        Args:
            jsapi_ticket: jsapi_ticket。
            noncestr: 随机字符串。
            timestamp: 时间戳。
            url: 当前网页 URL（不含 # 及之后部分）。

        Returns:
            SHA1 签名字符串。
        """
        raw = (
            f"jsapi_ticket={jsapi_ticket}"
            f"&noncestr={noncestr}"
            f"&timestamp={timestamp}"
            f"&url={url}"
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class WeChatMPAdapter(BasePlatformAdapter):
    """微信公众号适配器。

    特性:
      - URL 验证 + 签名校验
      - XML 被动回复 (5 秒内)
      - 客服消息主动推送 (48 小时内)
      - 模板消息
      - 图文消息 (news)
      - 消息去重
      - 用户 OpenID 访问控制

    Usage::

        adapter = WeChatMPAdapter(config)
        await adapter.connect()

        # HTTP 回调端点：
        # GET  -> adapter.verify_url_signature(signature, timestamp, nonce, echostr)
        # POST -> adapter.handle_callback(xml_body)
        #         返回 (passive_reply_xml, None) 或 (None, MessageEvent)

        await adapter.send_message("oXXXX...", "Hello!")
        await adapter.disconnect()
    """

    platform = "wechat_mp"
    MAX_MESSAGE_LENGTH = 2048
    supports_code_blocks = False
    supports_markdown = False
    splits_long_messages = True

    def __init__(self, config: dict) -> None:
        """初始化微信公众号适配器。

        Args:
            config: 包含 app_id, app_secret, token 等配置。
        """
        super().__init__(config)
        self.app_id: str = config.get("app_id", "")
        self.app_secret: str = config.get("app_secret", "")
        self.token: str = config.get("token", "")
        self.aes_key: str = config.get("encoding_aes_key", "")
        self.allowed_users: list[str] = config.get("allowed_users", [])
        self.dm_policy: str = config.get("dm_policy", "open")

        # HTTP 客户端
        self._http: Optional[httpx.AsyncClient] = None

        # Token 缓存
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0

        # 消息去重
        self._seen_msg_ids: set[str] = set()
        self._seen_msg_max: int = 10000

    # ══════════════════════════════════════════════════════════════════
    # 连接管理
    # ══════════════════════════════════════════════════════════════════

    async def _create_http_client(self) -> httpx.AsyncClient:
        """创建或返回共享的 HTTP 客户端。"""
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                limits=httpx.Limits(max_keepalive_connections=10),
                headers={
                    "User-Agent": "DevAI-WeChatMPAdapter/1.0",
                },
            )
        return self._http

    async def connect(self) -> bool:
        """获取 access_token 并初始化连接。

        Returns:
            True 表示连接成功。
        """
        if self._connected:
            return True

        try:
            await self._create_http_client()
            token = await self._get_access_token()
            if token:
                self._connected = True
                logger.info("微信公众号适配器已连接")
                return True
            else:
                logger.error("微信公众号适配器连接失败：无法获取 access_token")
                return False
        except Exception as exc:
            logger.error("微信公众号适配器连接失败: %s", exc)
            return False

    async def disconnect(self) -> None:
        """断开连接，释放资源。"""
        self._connected = False
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        logger.info("微信公众号适配器已断开")

    # ══════════════════════════════════════════════════════════════════
    # Token 管理
    # ══════════════════════════════════════════════════════════════════

    async def _get_access_token(self) -> str:
        """获取或刷新微信公众号 access_token。

        自动缓存并在过期前 5 分钟刷新。
        token 有效期通常为 7200 秒。

        Returns:
            有效的 access_token 字符串。

        Raises:
            RuntimeError: 获取 token 失败。
        """
        now = time.time()
        if self._access_token and now < (self._token_expires_at - 300):
            return self._access_token

        if not self.app_id or not self.app_secret:
            raise RuntimeError("缺少 app_id 或 app_secret，无法获取 access_token")

        http = await self._create_http_client()
        response = await http.get(
            WECHAT_TOKEN_URL,
            params={
                "grant_type": "client_credential",
                "appid": self.app_id,
                "secret": self.app_secret,
            },
        )
        response.raise_for_status()
        data = response.json()

        if "errcode" in data and data.get("errcode", 0) != 0:
            errcode = data["errcode"]
            errmsg = data.get("errmsg", "未知错误")
            raise RuntimeError(f"获取 access_token 失败: [{errcode}] {errmsg}")

        self._access_token = data["access_token"]
        expires_in = data.get("expires_in", 7200)
        self._token_expires_at = now + expires_in

        logger.debug("已刷新微信公众号 access_token，有效期 %d 秒", expires_in)
        return self._access_token

    # ══════════════════════════════════════════════════════════════════
    # URL 验证签名 (GET 回调)
    # ══════════════════════════════════════════════════════════════════

    def verify_url_signature(
        self,
        signature: str,
        timestamp: str,
        nonce: str,
        echostr: str = "",
    ) -> tuple[bool, str]:
        """验证微信公众号回调 URL。

        用于公众号后台配置服务器 URL 时的验证。

        Args:
            signature: 微信发送的签名。
            timestamp: 时间戳。
            nonce: 随机数。
            echostr: 随机字符串（GET 请求时存在）。

        Returns:
            (是否成功, echostr 原值或错误信息)。
        """
        if not self.token:
            return (False, "未配置 token")

        valid = WeChatSignature.verify(self.token, signature, timestamp, nonce)
        if valid:
            return (True, echostr)
        else:
            logger.warning("微信公众号签名验证失败")
            return (False, "签名验证失败")

    # ══════════════════════════════════════════════════════════════════
    # 消息接收与解析 (POST 回调)
    # ══════════════════════════════════════════════════════════════════

    def handle_callback(
        self,
        xml_body: str,
    ) -> tuple[Optional[str], Optional[MessageEvent]]:
        """处理微信公众号消息回调。

        解析 XML 消息并返回被动回复 XML 和标准事件。

        注意: 被动回复需在 5 秒内返回，超时后只能通过客服消息接口发送。

        Args:
            xml_body: 微信 POST 的 XML 请求体。

        Returns:
            (passive_reply_xml, event) 元组。
            - passive_reply_xml: 适合作为 HTTP 响应的 XML，无为 None
            - event: 标准化的 MessageEvent，无为 None
        """
        try:
            msg_dict = self._parse_xml_message(xml_body)
        except ET.ParseError as exc:
            logger.error("XML 解析失败: %s", exc)
            return (None, None)

        # 提取消息元数据
        msg_type = msg_dict.get("MsgType", "")
        from_user = msg_dict.get("FromUserName", "")
        to_user = msg_dict.get("ToUserName", "")
        msg_id = msg_dict.get("MsgId", "")
        create_time = msg_dict.get("CreateTime", "")

        # 去重检查
        if msg_id and msg_id in self._seen_msg_ids:
            logger.debug("忽略重复公众号消息: %s", msg_id)
            return (None, None)
        if msg_id:
            self._seen_msg_ids.add(msg_id)
            if len(self._seen_msg_ids) > self._seen_msg_max:
                to_remove = list(self._seen_msg_ids)[:len(self._seen_msg_ids) // 2]
                self._seen_msg_ids.difference_update(to_remove)

        # 处理事件消息
        if msg_type == MSG_TYPE_EVENT:
            return self._handle_event_message(msg_dict, from_user, to_user)

        # 处理普通消息
        return self._handle_normal_message(msg_dict, from_user, to_user)

    def _handle_event_message(
        self,
        msg_dict: dict,
        from_user: str,
        to_user: str,
    ) -> tuple[Optional[str], Optional[MessageEvent]]:
        """处理事件类型消息（关注、取消关注、菜单点击等）。

        Args:
            msg_dict: 解析后的消息字典。
            from_user: 发送方 OpenID。
            to_user: 公众号原始 ID。

        Returns:
            (passive_reply_xml, event) 元组。
        """
        event = msg_dict.get("Event", "").lower()
        event_key = msg_dict.get("EventKey", "")

        if event == EVENT_SUBSCRIBE:
            welcome = (
                "欢迎关注！我是 DevAI 智能助手。\n\n"
                "发送消息即可开始对话。"
            )
            reply_xml = self.build_passive_reply(to_user, from_user, welcome)
            event_obj = MessageEvent(
                text="/subscribe",
                platform="wechat_mp",
                chat_id=from_user,
                chat_type="dm",
                user_id=from_user,
                timestamp=msg_dict.get("CreateTime", ""),
            )
            return (reply_xml, event_obj)

        elif event == EVENT_UNSUBSCRIBE:
            event_obj = MessageEvent(
                text="/unsubscribe",
                platform="wechat_mp",
                chat_id=from_user,
                chat_type="dm",
                user_id=from_user,
            )
            return (None, event_obj)

        elif event == EVENT_CLICK:
            event_obj = MessageEvent(
                text=f"/menu_{event_key}",
                platform="wechat_mp",
                chat_id=from_user,
                chat_type="dm",
                user_id=from_user,
            )
            return (None, event_obj)

        elif event == EVENT_SCAN:
            event_obj = MessageEvent(
                text=f"/scan_{event_key}",
                platform="wechat_mp",
                chat_id=from_user,
                chat_type="dm",
                user_id=from_user,
            )
            return (None, event_obj)

        else:
            logger.debug("未处理的事件类型: %s", event)
            return (None, None)

    def _handle_normal_message(
        self,
        msg_dict: dict,
        from_user: str,
        to_user: str,
    ) -> tuple[Optional[str], Optional[MessageEvent]]:
        """处理普通消息（文本、图片、语音等）。

        Args:
            msg_dict: 解析后的消息字典。
            from_user: 发送方 OpenID。
            to_user: 公众号原始 ID。

        Returns:
            (passive_reply_xml, event) 元组。
        """
        msg_type = msg_dict.get("MsgType", "")
        msg_id = msg_dict.get("MsgId", "")

        # 访问控制
        if not self._is_authorized(from_user):
            logger.info("拒绝未授权公众号用户: %s", from_user)
            reply_xml = self.build_passive_reply(
                to_user, from_user, "抱歉，您暂无访问权限。"
            )
            return (reply_xml, None)

        # 提取消息内容
        if msg_type == MSG_TYPE_TEXT:
            text = msg_dict.get("Content", "")
        elif msg_type == MSG_TYPE_IMAGE:
            pic_url = msg_dict.get("PicUrl", "")
            media_id = msg_dict.get("MediaId", "")
            text = f"[图片消息]\nPicUrl: {pic_url}\nMediaId: {media_id}"
        elif msg_type == MSG_TYPE_VOICE:
            text = f"[语音消息] MediaId: {msg_dict.get('MediaId', '')}"
            # 如果有语音识别结果
            recognition = msg_dict.get("Recognition", "")
            if recognition:
                text = recognition
        elif msg_type == MSG_TYPE_VIDEO or msg_type == MSG_TYPE_SHORTVIDEO:
            text = f"[视频消息] MediaId: {msg_dict.get('MediaId', '')}"
        elif msg_type == MSG_TYPE_LOCATION:
            lat = msg_dict.get("Location_X", "")
            lng = msg_dict.get("Location_Y", "")
            label = msg_dict.get("Label", "")
            text = f"[位置: {label}] ({lat}, {lng})"
        elif msg_type == MSG_TYPE_LINK:
            title = msg_dict.get("Title", "")
            description = msg_dict.get("Description", "")
            url = msg_dict.get("Url", "")
            text = f"[链接: {title}]\n{description}\n{url}"
        else:
            text = f"[不支持的消息类型: {msg_type}]"

        # 构建标准事件
        event_obj = MessageEvent(
            text=text,
            platform="wechat_mp",
            chat_id=from_user,
            chat_type="dm",
            user_id=from_user,
            reply_to_message_id=msg_id,
            timestamp=msg_dict.get("CreateTime", ""),
        )

        return (None, event_obj)

    @staticmethod
    def _parse_xml_message(xml_str: str) -> dict[str, str]:
        """解析微信 XML 消息为字典。

        Args:
            xml_str: 微信 XML 消息字符串。

        Returns:
            解析后的消息字典。
        """
        root = ET.fromstring(xml_str)
        msg: dict[str, str] = {}
        for child in root:
            msg[child.tag] = child.text or ""
        return msg

    # ══════════════════════════════════════════════════════════════════
    # 被动回复 (5 秒内必须是返回给微信)
    # ══════════════════════════════════════════════════════════════════

    @staticmethod
    def build_passive_reply(
        to_user: str,
        from_user: str,
        content: str,
    ) -> str:
        """构建文本类型的被动回复 XML。

        注意: 消息中的特殊字符需要做 XML 转义处理。

        Args:
            to_user: 接收方（用户 OpenID）。
            from_user: 发送方（公众号原始 ID）。
            content: 回复文本内容。

        Returns:
            适合作为 HTTP 响应的 XML 字符串。
        """
        # 安全转义 XML 特殊字符
        safe_content = WeChatMPAdapter._xml_escape(content)
        create_time = int(time.time())

        xml = (
            "<xml>"
            f"<ToUserName><![CDATA[{to_user}]]></ToUserName>"
            f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
            f"<CreateTime>{create_time}</CreateTime>"
            f"<MsgType><![CDATA[text]]></MsgType>"
            f"<Content><![CDATA[{safe_content}]]></Content>"
            "</xml>"
        )
        return xml

    @staticmethod
    def build_passive_news_reply(
        to_user: str,
        from_user: str,
        articles: list[dict[str, str]],
    ) -> str:
        """构建图文类型的被动回复 XML。

        注意: 图文消息 ArticleCount 不能超过 8。

        Args:
            to_user: 接收方 OpenID。
            from_user: 发送方。
            articles: 文章列表，每项含 Title, Description, PicUrl, Url。

        Returns:
            被动回复 XML 字符串。
        """
        if len(articles) > 8:
            articles = articles[:8]

        article_count = len(articles)
        create_time = int(time.time())

        items_xml = ""
        for article in articles:
            safe_title = WeChatMPAdapter._xml_escape(article.get("Title", ""))
            safe_desc = WeChatMPAdapter._xml_escape(article.get("Description", ""))
            safe_pic = WeChatMPAdapter._xml_escape(article.get("PicUrl", ""))
            safe_url = WeChatMPAdapter._xml_escape(article.get("Url", ""))
            items_xml += (
                "<item>"
                f"<Title><![CDATA[{safe_title}]]></Title>"
                f"<Description><![CDATA[{safe_desc}]]></Description>"
                f"<PicUrl><![CDATA[{safe_pic}]]></PicUrl>"
                f"<Url><![CDATA[{safe_url}]]></Url>"
                "</item>"
            )

        xml = (
            "<xml>"
            f"<ToUserName><![CDATA[{to_user}]]></ToUserName>"
            f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
            f"<CreateTime>{create_time}</CreateTime>"
            f"<MsgType><![CDATA[news]]></MsgType>"
            f"<ArticleCount>{article_count}</ArticleCount>"
            "<Articles>"
            f"{items_xml}"
            "</Articles>"
            "</xml>"
        )
        return xml

    @staticmethod
    def build_empty_response() -> str:
        """构建空回复（微信要求返回 "success" 或不回复）。

        当不需要被动回复时返回此字符串。

        Returns:
             "success" 字符串。
        """
        return "success"

    @staticmethod
    def _xml_escape(text: str) -> str:
        """转义 XML 特殊字符。

        将 &, <, >, ", ' 替换为 XML 实体。

        Args:
            text: 原始文本。

        Returns:
            转义后的文本。
        """
        text = text.replace("&", "&amp;")
        text = text.replace("<", "&lt;")
        text = text.replace(">", "&gt;")
        text = text.replace('"', "&quot;")
        text = text.replace("'", "&apos;")
        return text

    # ══════════════════════════════════════════════════════════════════
    # 客服消息 (48h 内主动发送)
    # ══════════════════════════════════════════════════════════════════

    async def send_custom_message(
        self,
        openid: str,
        content: str,
        msg_type: str = "text",
    ) -> dict:
        """通过客服消息 API 向用户发送消息。

        注意: 客服消息只能在用户最后互动后的 48 小时内发送。

        Args:
            openid: 用户 OpenID。
            content: 消息内容。
            msg_type: 消息类型 (text / image / voice / video / music / news / mpnews / wxcard)。

        Returns:
            API 响应的字典，包含 errcode 字段。
        """
        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            if msg_type == "text":
                data = {
                    "touser": openid,
                    "msgtype": "text",
                    "text": {"content": content},
                }
            elif msg_type == "image":
                data = {
                    "touser": openid,
                    "msgtype": "image",
                    "image": {"media_id": content},
                }
            elif msg_type == "voice":
                data = {
                    "touser": openid,
                    "msgtype": "voice",
                    "voice": {"media_id": content},
                }
            elif msg_type == "video":
                data = {
                    "touser": openid,
                    "msgtype": "video",
                    "video": {
                        "media_id": content.get("media_id", ""),
                        "thumb_media_id": content.get("thumb_media_id", ""),
                        "title": content.get("title", ""),
                        "description": content.get("description", ""),
                    },
                }
            elif msg_type == "music":
                data = {
                    "touser": openid,
                    "msgtype": "music",
                    "music": {
                        "title": content.get("title", ""),
                        "description": content.get("description", ""),
                        "musicurl": content.get("musicurl", ""),
                        "hqmusicurl": content.get("hqmusicurl", ""),
                        "thumb_media_id": content.get("thumb_media_id", ""),
                    },
                }
            elif msg_type == "news":
                # 图文消息 (最多 8 条)
                articles = content if isinstance(content, list) else content.get("articles", [])
                if len(articles) > 8:
                    articles = articles[:8]
                data = {
                    "touser": openid,
                    "msgtype": "news",
                    "news": {"articles": articles},
                }
            else:
                return {"errcode": -1, "errmsg": f"不支持的消息类型: {msg_type}"}

            response = await http.post(
                WECHAT_CUSTOM_SEND_URL,
                params={"access_token": token},
                json=data,
            )
            response.raise_for_status()
            return response.json()

        except Exception as exc:
            logger.error("发送客服消息异常: %s", exc)
            return {"errcode": -1, "errmsg": str(exc)}

    async def send_message(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """发送消息到用户。

        默认使用客服消息接口（需要 48h 互动窗口）。

        Args:
            target: 用户 OpenID。
            content: 消息文本。
            reply_to: 忽略（微信公众号不支持回复到特定消息）。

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
                result = await self._send_custom_text(target, seg)
                results.append(result)
                if not result.success:
                    return result
                if len(segments) > 1:
                    await asyncio.sleep(0.5)
            return results[-1] if results else SendResult(success=True)

        return await self._send_custom_text(target, content)

    async def _send_custom_text(self, openid: str, content: str) -> SendResult:
        """发送客服文本消息。"""
        result = await self.send_custom_message(openid, content, msg_type="text")
        errcode = result.get("errcode", -1)

        if errcode == 0:
            return SendResult(success=True, message_id=result.get("msgid"))
        else:
            errmsg = result.get("errmsg", "未知错误")
            logger.warning("客服消息发送失败: [%d] %s", errcode, errmsg)

            return SendResult(
                success=False,
                error=f"[{errcode}] {errmsg}",
                error_kind=self._classify_error(errcode),
            )

    async def send_image(
        self,
        target: str,
        url: str,
        caption: str = "",
    ) -> SendResult:
        """发送图片消息（通过客服消息）。

        需要先上传图片为临时/永久素材，获取 media_id。

        Args:
            target: 用户 OpenID。
            url: 图片 URL。
            caption: 忽略（客服图片消息不支持 caption）。

        Returns:
            SendResult 包含发送结果。
        """
        try:
            # 微信客服图片消息需要 media_id，先下载再上传
            media_id = await self._upload_temp_media(url, "image")
            if not media_id:
                # 回退：发送文本链接
                await self._send_custom_text(target, f"[图片] {url}")
                return SendResult(success=True, error="已发送为文本链接")

            result = await self.send_custom_message(target, media_id, msg_type="image")
            errcode = result.get("errcode", -1)
            if errcode == 0:
                return SendResult(success=True)
            else:
                return SendResult(
                    success=False,
                    error=f"图片发送失败: [{errcode}] {result.get('errmsg', '')}",
                    error_kind="transient",
                )
        except Exception as exc:
            logger.error("发送微信公众号图片失败: %s", exc)
            return SendResult(success=False, error=str(exc), error_kind="transient")

    async def send_news(
        self,
        target: str,
        articles: list[dict[str, str]],
    ) -> SendResult:
        """发送图文消息（通过客服消息）。

        Args:
            target: 用户 OpenID。
            articles: 图文列表，每项包含 title, description, url, picurl。

        Returns:
            SendResult 包含发送结果。
        """
        if len(articles) > 8:
            articles = articles[:8]

        result = await self.send_custom_message(target, articles, msg_type="news")
        errcode = result.get("errcode", -1)

        if errcode == 0:
            return SendResult(success=True)
        else:
            return SendResult(
                success=False,
                error=f"图文发送失败: [{errcode}] {result.get('errmsg', '')}",
                error_kind="transient",
            )

    # ══════════════════════════════════════════════════════════════════
    # 模板消息
    # ══════════════════════════════════════════════════════════════════

    async def send_template_message(
        self,
        openid: str,
        template_id: str,
        data: dict,
        url: str = "",
        mini_program: Optional[dict] = None,
        color: str = "",
        emphasis_keyword: str = "",
    ) -> SendResult:
        """发送模板消息。

        模板消息用于向用户发送重要的服务通知，如任务完成提醒等。

        Args:
            openid: 接收者 OpenID。
            template_id: 模板 ID。
            data: 模板数据字典，键对应模板中的变量名，
                  值为 {"value": "...", "color": "#173177"}。
            url: 点击模板跳转的 URL（可选）。
            mini_program: 跳转小程序 {"appid": "...", "pagepath": "..."}（可选）。
            color: 模板内容字体颜色（默认值）。
            emphasis_keyword: 需要放大的关键词。

        Returns:
            SendResult 包含发送结果。
        """
        if not openid or not template_id:
            return SendResult(
                success=False,
                error="缺少 openid 或 template_id",
                error_kind="invalid_request",
            )

        # 格式化模板数据
        formatted_data: dict[str, dict] = {}
        for key, val in data.items():
            if isinstance(val, str):
                formatted_data[key] = {"value": val, "color": color or "#173177"}
            elif isinstance(val, dict):
                formatted_data[key] = {
                    "value": str(val.get("value", "")),
                    "color": val.get("color", color or "#173177"),
                }

        payload: dict[str, Any] = {
            "touser": openid,
            "template_id": template_id,
            "data": formatted_data,
        }

        if url:
            payload["url"] = url
        if mini_program:
            payload["miniprogram"] = mini_program
        if emphasis_keyword:
            payload["emphasis_keyword"] = emphasis_keyword

        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            response = await http.post(
                WECHAT_TEMPLATE_SEND_URL,
                params={"access_token": token},
                json=payload,
            )
            response.raise_for_status()
            result = response.json()

            errcode = result.get("errcode", -1)
            if errcode == 0:
                return SendResult(
                    success=True,
                    message_id=str(result.get("msgid", "")),
                )
            else:
                errmsg = result.get("errmsg", "未知错误")
                return SendResult(
                    success=False,
                    error=f"[{errcode}] {errmsg}",
                    error_kind=self._classify_error(errcode),
                )

        except Exception as exc:
            logger.error("发送模板消息异常: %s", exc)
            return SendResult(success=False, error=str(exc), error_kind="transient")

    # ══════════════════════════════════════════════════════════════════
    # 素材上传
    # ══════════════════════════════════════════════════════════════════

    async def _upload_temp_media(
        self,
        file_source: str,
        media_type: str,
    ) -> Optional[str]:
        """上传临时素材到微信服务器。

        临时素材 3 天后自动删除。

        Args:
            file_source: 文件 URL 或本地路径。
            media_type: 媒体类型 (image, voice, video, thumb)。

        Returns:
            media_id 字符串，或 None。
        """
        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            if file_source.startswith(("http://", "https://")):
                resp = await http.get(file_source)
                resp.raise_for_status()
                file_content = resp.content
                filename = file_source.rsplit("/", 1)[-1] or "file"
            else:
                import os
                if not os.path.isfile(file_source):
                    logger.error("文件不存在: %s", file_source)
                    return None
                with open(file_source, "rb") as f:
                    file_content = f.read()
                filename = os.path.basename(file_source)

            resp = await http.post(
                WECHAT_MEDIA_UPLOAD_URL,
                params={
                    "access_token": token,
                    "type": media_type,
                },
                files={"media": (filename, file_content)},
            )
            resp.raise_for_status()
            data = resp.json()

            if "media_id" in data:
                return data["media_id"]
            else:
                errmsg = data.get("errmsg", "未知错误")
                logger.error("上传临时素材失败: %s", errmsg)
                return None

        except Exception as exc:
            logger.error("上传临时素材异常: %s", exc)
            return None

    # ══════════════════════════════════════════════════════════════════
    # 用户信息
    # ══════════════════════════════════════════════════════════════════

    async def get_user_info(self, target: str) -> dict:
        """获取微信用户基本信息。

        Args:
            target: 用户 OpenID。

        Returns:
            用户信息字典。
        """
        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            resp = await http.get(
                WECHAT_USER_INFO_URL,
                params={
                    "access_token": token,
                    "openid": target,
                    "lang": "zh_CN",
                },
            )
            resp.raise_for_status()
            data = resp.json()

            if "openid" in data:
                return {
                    "chat_id": data.get("openid", target),
                    "name": data.get("nickname", target),
                    "type": "user",
                    "subscribe": data.get("subscribe", 0),
                    "subscribe_time": data.get("subscribe_time", 0),
                    "sex": data.get("sex", 0),
                    "language": data.get("language", ""),
                    "city": data.get("city", ""),
                    "province": data.get("province", ""),
                    "country": data.get("country", ""),
                    "headimgurl": data.get("headimgurl", ""),
                    "unionid": data.get("unionid", ""),
                    "remark": data.get("remark", ""),
                    "raw": data,
                }
            else:
                errmsg = data.get("errmsg", "未知错误")
                logger.warning("获取微信公众号用户信息失败: %s", errmsg)
                return {"chat_id": target, "name": target, "type": "unknown"}

        except Exception as exc:
            logger.error("获取微信公众号用户信息异常: %s", exc)
            return {"chat_id": target, "name": target, "type": "unknown"}

    # ══════════════════════════════════════════════════════════════════
    # 错误分类
    # ══════════════════════════════════════════════════════════════════

    @staticmethod
    def _classify_error(errcode: int) -> str:
        """根据微信错误码分类错误类型。"""
        if errcode in (45009, 45011, 45047):  # API 调用频率 / 客服消息 / 模板消息限制
            return "rate_limited"
        elif errcode in (40001, 40002, 40014, 41001, 42001):  # token 相关
            return "auth_error"
        elif errcode in (40003, 40004, 40005, 40006, 40007, 40008):
            return "invalid_request"
        elif errcode in (40013, 40125, 40164):  # appid 相关
            return "auth_error"
        elif errcode in (43004,):  # 需要关注
            return "forbidden"
        elif errcode == 0:
            return "ok"
        else:
            return "unknown"

    # ══════════════════════════════════════════════════════════════════
    # 访问控制
    # ══════════════════════════════════════════════════════════════════

    def _is_authorized(self, user_id: str) -> bool:
        """检查微信用户是否有权使用此 Bot。

        Args:
            user_id: 用户 OpenID。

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
                from devai.auth.pairing import is_paired
                return is_paired("wechat_mp", user_id)
            except ImportError:
                return False

        return True

    def set_allowed_users(self, users: list[str]) -> None:
        """更新允许用户列表。"""
        self.allowed_users = users

    # ══════════════════════════════════════════════════════════════════
    # 长消息分段
    # ══════════════════════════════════════════════════════════════════

    def _split_long_message(self, content: str) -> list[str]:
        """将超长消息分段为多个不超过 MAX_MESSAGE_LENGTH 的片段。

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

        # 微信公众号没有续接标记的约定，简单分段
        result: list[str] = []
        for i, seg in enumerate(segments):
            if len(segments) > 1:
                if i < len(segments) - 1:
                    seg = f"({i + 1}/{len(segments)}) {seg}\n\n[未完待续]"
                else:
                    seg = f"({i + 1}/{len(segments)}) {seg}"
            result.append(seg)

        return result

    # ══════════════════════════════════════════════════════════════════
    # 辅助方法
    # ══════════════════════════════════════════════════════════════════

    async def send_typing_indicator(self, target: str) -> None:
        """微信公众号 API 不支持"正在输入"指示器。"""
        pass

    def clear_message_cache(self) -> None:
        """清除消息去重缓存。"""
        self._seen_msg_ids.clear()

    async def get_menu(self) -> dict:
        """获取当前自定义菜单。

        Returns:
            菜单配置字典。
        """
        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            resp = await http.get(
                f"{WECHAT_API_BASE}/menu/get",
                params={"access_token": token},
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.error("获取菜单失败: %s", exc)
            return {"errcode": -1, "errmsg": str(exc)}

    async def create_menu(self, menu_config: dict) -> dict:
        """创建自定义菜单。

        Args:
            menu_config: 菜单配置字典。

        Returns:
            API 响应字典。
        """
        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            resp = await http.post(
                WECHAT_MENU_CREATE_URL,
                params={"access_token": token},
                json=menu_config,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("errcode") == 0:
                logger.info("微信公众号菜单创建成功")
            else:
                logger.warning("微信公众号菜单创建失败: %s", data.get("errmsg"))
            return data
        except Exception as exc:
            logger.error("创建菜单异常: %s", exc)
            return {"errcode": -1, "errmsg": str(exc)}

    async def delete_menu(self) -> dict:
        """删除自定义菜单。

        Returns:
            API 响应字典。
        """
        try:
            token = await self._get_access_token()
            http = await self._create_http_client()

            resp = await http.get(
                WECHAT_MENU_DELETE_URL,
                params={"access_token": token},
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.error("删除菜单异常: %s", exc)
            return {"errcode": -1, "errmsg": str(exc)}


# ---------------------------------------------------------------------------
# 注册到平台注册表
# ---------------------------------------------------------------------------

def register_wechat_mp() -> None:
    """注册微信公众号适配器到全局注册表。"""
    platform_registry.register("wechat_mp", WeChatMPAdapter)
    platform_registry.register("wechat", WeChatMPAdapter)  # 别名


# 模块加载时自动注册
register_wechat_mp()
