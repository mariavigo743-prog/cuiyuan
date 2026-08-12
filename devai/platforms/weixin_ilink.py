"""微信 iLink Bot API 适配器 — 个人微信聊天（对齐 Hermes gateway/platforms/weixin.py）。

通过腾讯官方 iLink Bot API（``https://ilinkai.weixin.qq.com``）连接个人微信机器人：

- 扫码登录（``qr_login``）拿 ``account_id`` + ``bot_token``
- ``getupdates`` long-poll 拉取消息（游标 ``get_updates_buf`` 持久化）
- ``sendmessage`` 发送文本/媒体（每条回复回显对方最新 ``context_token``）
- 图片/语音/文件走 CDN（AES-128-ECB 解密）

设计：
- 继承 ``devai.platforms.base.BasePlatformAdapter``（connect/disconnect/send_message）
- 收消息放 ``self._event_queue``（``asyncio.Queue``），由 ``GatewayRunner._adapter_message_loop`` 消费
- 媒体下载后拼进 ``event.text``（``[微信图片: <path>]``），DevAI ``AIAgent.run(text)`` 只吃字符串

参考：``C:/Users/LEGION/AppData/Local/hermes/hermes-agent/gateway/platforms/weixin.py``
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import secrets
import struct
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)

from devai.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from devai.utils import get_devai_home, atomic_replace, load_json, save_json

try:
    import aiohttp

    AIOHTTP_AVAILABLE = True
except ImportError:  # pragma: no cover
    aiohttp = None
    AIOHTTP_AVAILABLE = False

try:
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    CRYPTO_AVAILABLE = True
except ImportError:  # pragma: no cover
    default_backend = None
    Cipher = None
    algorithms = None
    modes = None
    CRYPTO_AVAILABLE = False

# ── iLink API 常量 ────────────────────────────────────────────────────────

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
WEIXIN_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_APP_ID = "bot"
CHANNEL_VERSION = "2.2.0"
ILINK_APP_CLIENT_VERSION = (2 << 16) | (2 << 8) | 0

EP_GET_UPDATES = "ilink/bot/getupdates"
EP_SEND_MESSAGE = "ilink/bot/sendmessage"
EP_SEND_TYPING = "ilink/bot/sendtyping"
EP_GET_CONFIG = "ilink/bot/getconfig"
EP_GET_UPLOAD_URL = "ilink/bot/getuploadurl"
EP_GET_BOT_QR = "ilink/bot/get_bot_qrcode"
EP_GET_QR_STATUS = "ilink/bot/get_qrcode_status"

LONG_POLL_TIMEOUT_MS = 35_000
API_TIMEOUT_MS = 15_000
CONFIG_TIMEOUT_MS = 10_000
QR_TIMEOUT_MS = 35_000

MAX_CONSECUTIVE_FAILURES = 3
RETRY_DELAY_SECONDS = 2
BACKOFF_DELAY_SECONDS = 30
SESSION_EXPIRED_ERRCODE = -14
RATE_LIMIT_ERRCODE = -2

# 消息 item 类型
ITEM_TEXT = 1
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5
MSG_TYPE_BOT = 2
MSG_STATE_FINISH = 2

_WEIXIN_CDN_ALLOWLIST = frozenset({
    "novac2c.cdn.weixin.qq.com",
    "ilinkai.weixin.qq.com",
    "liteapp.weixin.qq.com",
})


def check_weixin_requirements() -> bool:
    """检查运行微信适配器所需的依赖。"""
    return AIOHTTP_AVAILABLE and CRYPTO_AVAILABLE


# ── 纯辅助函数（可单测） ─────────────────────────────────────────────────


def _safe_id(value: Optional[str], keep: int = 8) -> str:
    v = str(value or "")
    return v if len(v) <= keep else f"{v[:keep]}…"


# 当前进程内 live 的微信 adapter 实例（connect 注册、disconnect 移除），
# 供 API 路由查询连接状态。
_LIVE_ADAPTERS: Dict[str, "WeixinILinkAdapter"] = {}


def get_live_adapter(account_id: str = "") -> Optional["WeixinILinkAdapter"]:
    """按 account_id 查当前进程内已连接的微信 adapter（空则任一）。"""
    if not _LIVE_ADAPTERS:
        return None
    if account_id:
        return _LIVE_ADAPTERS.get(account_id)
    return next(iter(_LIVE_ADAPTERS.values()))


def live_adapter_status() -> Optional[dict]:
    """当前进程内微信连接的摘要（供状态 API）。"""
    for adapter in _LIVE_ADAPTERS.values():
        return {
            "connected": adapter.is_connected,
            "account_id": adapter._account_id,
            "fatal_error": getattr(adapter, "fatal_error", None),
        }
    return None


def _random_wechat_uin() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(11))


def _base_info() -> Dict[str, Any]:
    return {"channel_version": CHANNEL_VERSION}


def _headers(token: Optional[str], body: str) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Content-Length": str(len(body.encode("utf-8"))),
        "X-WECHAT-UIN": _random_wechat_uin(),
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _is_stale_session_ret(ret: Optional[int], errcode: Optional[int], errmsg: Optional[str]) -> bool:
    """iLink ret=-2/errcode=-2 且 errmsg='unknown error' 是 stale-session（同 -14）。"""
    if ret != RATE_LIMIT_ERRCODE and errcode != RATE_LIMIT_ERRCODE:
        return False
    return (errmsg or "").lower() == "unknown error"


def _parse_aes_key(aes_key_b64: str) -> bytes:
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        text = decoded.decode("ascii", errors="ignore")
        if text and all(ch in "0123456789abcdefABCDEF" for ch in text):
            return bytes.fromhex(text)
    raise ValueError(f"unexpected aes_key format ({len(decoded)} decoded bytes)")


def _aes128_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography is required for media decryption")
    cipher = Cipher(algorithms.AES(key), modes.ECB(), backend=default_backend())
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    if not padded:
        return padded
    pad_len = padded[-1]
    if 1 <= pad_len <= 16 and padded.endswith(bytes([pad_len]) * pad_len):
        return padded[:-pad_len]
    return padded


def _cdn_download_url(cdn_base_url: str, encrypted_query_param: str) -> str:
    return (
        f"{cdn_base_url.rstrip('/')}/download"
        f"?encrypted_query_param={quote(encrypted_query_param, safe='')}"
    )


def _assert_weixin_cdn_url(url: str) -> None:
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
    except Exception as exc:
        raise ValueError(f"Unparseable media URL: {url!r}") from exc
    if scheme not in {"http", "https"}:
        raise ValueError(f"Media URL has disallowed scheme {scheme!r}")
    if host not in _WEIXIN_CDN_ALLOWLIST:
        raise ValueError(f"Media URL host not allowed: {host!r}")


def _media_reference(item: Dict[str, Any], key: str) -> Dict[str, Any]:
    return (item.get(key) or {}).get("media") or {}


def _mime_from_filename(filename: str) -> str:
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _guess_chat_type(message: Dict[str, Any], account_id: str) -> Tuple[str, str]:
    room_id = str(message.get("room_id") or message.get("chat_room_id") or "").strip()
    to_user_id = str(message.get("to_user_id") or "").strip()
    is_group = bool(room_id) or (
        to_user_id and account_id and to_user_id != account_id and message.get("msg_type") == 1
    )
    if is_group:
        return "group", room_id or to_user_id or str(message.get("from_user_id") or "")
    return "dm", str(message.get("from_user_id") or "")


def _extract_text(item_list: List[Dict[str, Any]]) -> str:
    """从 item_list 提取文本（含引用媒体/引用的文本前缀）。"""
    for item in item_list:
        if item.get("type") == ITEM_TEXT:
            text = str((item.get("text_item") or {}).get("text") or "")
            ref = item.get("ref_msg") or {}
            ref_item = ref.get("message_item") or {}
            ref_type = ref_item.get("type")
            if ref_type in {ITEM_IMAGE, ITEM_VIDEO, ITEM_FILE, ITEM_VOICE}:
                title = ref.get("title") or ""
                prefix = f"[引用媒体: {title}]\n" if title else "[引用媒体]\n"
                return f"{prefix}{text}".strip()
            if ref_item:
                parts: List[str] = []
                if ref.get("title"):
                    parts.append(str(ref["title"]))
                ref_text = _extract_text([ref_item])
                if ref_text:
                    parts.append(ref_text)
                if parts:
                    return f"[引用: {' | '.join(parts)}]\n{text}".strip()
            return text
    for item in item_list:
        if item.get("type") == ITEM_VOICE:
            voice_text = str((item.get("voice_item") or {}).get("text") or "")
            if voice_text:
                return voice_text
    return ""


def _message_type_icon(item_type: int) -> str:
    return {
        ITEM_IMAGE: "图片",
        ITEM_VOICE: "语音",
        ITEM_VIDEO: "视频",
        ITEM_FILE: "文件",
    }.get(item_type, "媒体")


# ── 凭据 / 游标 / context_token 持久化 ─────────────────────────────────────

def _weixin_dir() -> Path:
    d = get_devai_home() / "weixin"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _accounts_dir() -> Path:
    d = _weixin_dir() / "accounts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_weixin_account(account_id: str, token: str, base_url: str, user_id: str = "") -> None:
    save_json(
        _accounts_dir() / f"{account_id}.json",
        {
            "account_id": account_id,
            "token": token,
            "base_url": base_url,
            "user_id": user_id,
            "saved_at": _now_iso(),
        },
    )


def load_weixin_account(account_id: str) -> Optional[Dict[str, Any]]:
    data = load_json(_accounts_dir() / f"{account_id}.json")
    if isinstance(data, dict):
        return data
    return None


def _now_iso() -> str:
    from devai.cron.tz import local_now

    return local_now().isoformat()


def _sync_buf_path(account_id: str) -> Path:
    return _weixin_dir() / f"sync_buf_{account_id}.json"


def _load_sync_buf(account_id: str) -> str:
    data = load_json(_sync_buf_path(account_id))
    if isinstance(data, dict):
        return str(data.get("get_updates_buf") or "")
    return ""


def _save_sync_buf(account_id: str, sync_buf: str) -> None:
    save_json(_sync_buf_path(account_id), {"get_updates_buf": sync_buf})


class ContextTokenStore:
    """按 account_id+user_id 缓存最新 context_token（发送回复时回显）。"""

    def __init__(self, home_dir: Optional[Path] = None) -> None:
        self._dir = Path(home_dir or _weixin_dir())
        self._dir.mkdir(parents=True, exist_ok=True)
        self._cache: Dict[str, str] = {}

    def _path(self, account_id: str) -> Path:
        return self._dir / f"context_tokens_{account_id}.json"

    def _key(self, account_id: str, user_id: str) -> str:
        return f"{account_id}::{user_id}"

    def restore(self, account_id: str) -> None:
        data = load_json(self._path(account_id))
        if isinstance(data, dict):
            self._cache.update({str(k): str(v) for k, v in data.items()})

    def get(self, account_id: str, user_id: str) -> Optional[str]:
        return self._cache.get(self._key(account_id, user_id))

    def set(self, account_id: str, user_id: str, token: str) -> None:
        self._cache[self._key(account_id, user_id)] = token
        save_json(self._path(account_id), self._cache)


# ── 媒体缓存 ──────────────────────────────────────────────────────────────

def _media_cache_dir() -> Path:
    d = get_devai_home() / "cache" / "weixin"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_bytes(data: bytes, ext: str) -> str:
    name = f"{time.strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
    p = _media_cache_dir() / name
    p.write_bytes(data)
    return str(p)


async def _download_bytes(
    session: "aiohttp.ClientSession",
    *,
    url: str,
    timeout_seconds: float = 60.0,
) -> bytes:
    """下载 CDN 媒体（用 asyncio.wait_for 包装超时，勿用 aiohttp ClientTimeout）。"""
    async def _do_download() -> bytes:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.read()

    return await asyncio.wait_for(_do_download(), timeout=timeout_seconds)


async def _download_and_decrypt_media(
    session: "aiohttp.ClientSession",
    *,
    cdn_base_url: str,
    encrypted_query_param: Optional[str],
    aes_key_b64: Optional[str],
    full_url: Optional[str],
    timeout_seconds: float,
) -> bytes:
    if encrypted_query_param:
        raw = await _download_bytes(
            session,
            url=_cdn_download_url(cdn_base_url, encrypted_query_param),
            timeout_seconds=timeout_seconds,
        )
    elif full_url:
        _assert_weixin_cdn_url(full_url)
        raw = await _download_bytes(session, url=full_url, timeout_seconds=timeout_seconds)
    else:
        raise RuntimeError("media item had neither encrypt_query_param nor full_url")
    if aes_key_b64:
        raw = _aes128_ecb_decrypt(raw, _parse_aes_key(aes_key_b64))
    return raw


# ── iLink HTTP 客户端（模块级，便于单测） ─────────────────────────────────

async def _api_get(
    session: "aiohttp.ClientSession",
    *,
    base_url: str,
    endpoint: str,
    timeout_ms: int,
) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}/{endpoint}"
    headers = {
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": str(ILINK_APP_CLIENT_VERSION),
    }

    async def _do() -> Dict[str, Any]:
        async with session.get(url, headers=headers) as response:
            raw = await response.text()
            if not response.ok:
                raise RuntimeError(f"iLink GET {endpoint} HTTP {response.status}: {raw[:200]}")
            return json.loads(raw)

    return await asyncio.wait_for(_do(), timeout=timeout_ms / 1000)


async def _api_post(
    session: "aiohttp.ClientSession",
    *,
    base_url: str,
    endpoint: str,
    payload: Dict[str, Any],
    token: Optional[str],
    timeout_ms: int,
) -> Dict[str, Any]:
    body = json.dumps({**payload, "base_info": _base_info()}, ensure_ascii=False)
    url = f"{base_url.rstrip('/')}/{endpoint}"

    async def _do() -> Dict[str, Any]:
        async with session.post(url, data=body, headers=_headers(token, body)) as response:
            raw = await response.text()
            if not response.ok:
                raise RuntimeError(f"iLink POST {endpoint} HTTP {response.status}: {raw[:200]}")
            return json.loads(raw)

    return await asyncio.wait_for(_do(), timeout=timeout_ms / 1000)


async def _get_updates(
    session: "aiohttp.ClientSession",
    *,
    base_url: str,
    token: str,
    sync_buf: str,
    timeout_ms: int,
) -> Dict[str, Any]:
    try:
        return await _api_post(
            session,
            base_url=base_url,
            endpoint=EP_GET_UPDATES,
            payload={"get_updates_buf": sync_buf},
            token=token,
            timeout_ms=timeout_ms,
        )
    except asyncio.TimeoutError:
        return {"ret": 0, "msgs": [], "get_updates_buf": sync_buf}


def _build_send_message_payload(
    *,
    to: str,
    text: str,
    context_token: Optional[str],
    client_id: str,
) -> Dict[str, Any]:
    """构造 sendmessage 的 msg 载荷（可单测）。"""
    message: Dict[str, Any] = {
        "from_user_id": "",
        "to_user_id": to,
        "client_id": client_id,
        "message_type": MSG_TYPE_BOT,
        "message_state": MSG_STATE_FINISH,
        "item_list": [{"type": ITEM_TEXT, "text_item": {"text": text}}],
    }
    if context_token:
        message["context_token"] = context_token
    return {"msg": message}


async def _send_message(
    session: "aiohttp.ClientSession",
    *,
    base_url: str,
    token: str,
    to: str,
    text: str,
    context_token: Optional[str],
    client_id: str,
) -> Dict[str, Any]:
    """发送一条文本消息，返回原始响应（含 errcode 供调用方分类）。"""
    if not text or not text.strip():
        raise ValueError("_send_message: text must not be empty")
    return await _api_post(
        session,
        base_url=base_url,
        endpoint=EP_SEND_MESSAGE,
        payload=_build_send_message_payload(
            to=to, text=text, context_token=context_token, client_id=client_id,
        ),
        token=token,
        timeout_ms=API_TIMEOUT_MS,
    )


# ── Adapter ───────────────────────────────────────────────────────────────


class WeixinILinkAdapter(BasePlatformAdapter):
    """微信个人号 iLink Bot API 适配器。"""

    MAX_MESSAGE_LENGTH = 2000
    splits_long_messages = True

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        settings = config.get("settings") if isinstance(config, dict) else None
        extra = settings if isinstance(settings, dict) else config

        self._account_id = str(extra.get("account_id") or os.getenv("WEIXIN_ACCOUNT_ID", "")).strip()
        self._token = str(extra.get("token") or os.getenv("WEIXIN_TOKEN", "")).strip()
        self._base_url = str(
            extra.get("base_url") or os.getenv("WEIXIN_BASE_URL", ILINK_BASE_URL)
        ).strip().rstrip("/")
        self._cdn_base_url = str(
            extra.get("cdn_base_url") or os.getenv("WEIXIN_CDN_BASE_URL", WEIXIN_CDN_BASE_URL)
        ).strip().rstrip("/")

        # 授权策略（对齐 Hermes）：dm_policy=allowlist → 仅白名单用户
        self._dm_policy = str(extra.get("dm_policy") or os.getenv("WEIXIN_DM_POLICY", "allowlist")).strip().lower()
        allowed = extra.get("allowed_users") or os.getenv("WEIXIN_ALLOWED_USERS", "")
        self._allowed_users = [u.strip() for u in str(allowed).split(",") if u.strip()]
        self._group_policy = str(extra.get("group_policy") or os.getenv("WEIXIN_GROUP_POLICY", "disabled")).strip().lower()

        # 若 config 无 token，尝试从已保存账号凭据恢复
        if self._account_id and not self._token:
            persisted = load_weixin_account(self._account_id)
            if persisted:
                self._token = str(persisted.get("token") or "").strip()
                self._base_url = str(persisted.get("base_url") or self._base_url).strip().rstrip("/")

        self._token_store = ContextTokenStore()
        self._poll_session: Optional[aiohttp.ClientSession] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._event_queue: asyncio.Queue[MessageEvent] = asyncio.Queue(maxsize=1000)
        self._running = False
        self._fatal_error: Optional[str] = None

    # ── 配置 ──

    @property
    def name(self) -> str:
        return "weixin"

    # ── 生命周期 ──

    async def connect(self) -> bool:
        if not check_weixin_requirements():
            self._fatal_error = "weixin_missing_dependency: aiohttp and cryptography are required"
            logger.warning("[%s] %s", self.name, self._fatal_error)
            return False
        if not self._token:
            self._fatal_error = "weixin_missing_token: WEIXIN_TOKEN is required (run devai gateway wechat-login)"
            logger.warning("[%s] %s", self.name, self._fatal_error)
            return False
        if not self._account_id:
            self._fatal_error = "weixin_missing_account: WEIXIN_ACCOUNT_ID is required"
            logger.warning("[%s] %s", self.name, self._fatal_error)
            return False

        if not AIOHTTP_AVAILABLE:
            return False
        self._poll_session = aiohttp.ClientSession(trust_env=True)
        self._token_store.restore(self._account_id)
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop(), name="weixin-poll")
        self._connected = True
        _LIVE_ADAPTERS[self._account_id] = self
        logger.info(
            "[%s] Connected account=%s base=%s",
            self.name, _safe_id(self._account_id), self._base_url,
        )
        return True

    async def disconnect(self) -> None:
        self._running = False
        _LIVE_ADAPTERS.pop(self._account_id, None)
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self._poll_task = None
        if self._poll_session and not self._poll_session.closed:
            await self._poll_session.close()
        self._poll_session = None
        self._connected = False

    @property
    def fatal_error(self) -> Optional[str]:
        return self._fatal_error

    # ── 收消息 ──

    async def _poll_loop(self) -> None:
        assert self._poll_session is not None
        sync_buf = _load_sync_buf(self._account_id)
        timeout_ms = LONG_POLL_TIMEOUT_MS
        consecutive_failures = 0

        while self._running:
            try:
                response = await _get_updates(
                    self._poll_session,
                    base_url=self._base_url,
                    token=self._token,
                    sync_buf=sync_buf,
                    timeout_ms=timeout_ms,
                )
                suggested = response.get("longpolling_timeout_ms")
                if isinstance(suggested, int) and suggested > 0:
                    timeout_ms = suggested

                ret = response.get("ret", 0)
                errcode = response.get("errcode", 0)
                if ret not in {0, None} or errcode not in {0, None}:
                    if (
                        ret == SESSION_EXPIRED_ERRCODE
                        or errcode == SESSION_EXPIRED_ERRCODE
                        or _is_stale_session_ret(ret, errcode, response.get("errmsg"))
                    ):
                        logger.error("[%s] Session expired; pausing for 600s", self.name)
                        await asyncio.sleep(600)
                        consecutive_failures = 0
                        continue
                    consecutive_failures += 1
                    logger.warning(
                        "[%s] getUpdates failed ret=%s errcode=%s errmsg=%s (%d/%d)",
                        self.name, ret, errcode, response.get("errmsg", ""),
                        consecutive_failures, MAX_CONSECUTIVE_FAILURES,
                    )
                    await asyncio.sleep(
                        BACKOFF_DELAY_SECONDS if consecutive_failures >= MAX_CONSECUTIVE_FAILURES else RETRY_DELAY_SECONDS
                    )
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        consecutive_failures = 0
                    continue

                consecutive_failures = 0
                new_buf = str(response.get("get_updates_buf") or "")
                if new_buf:
                    sync_buf = new_buf
                    _save_sync_buf(self._account_id, sync_buf)

                for message in response.get("msgs") or []:
                    asyncio.create_task(self._process_message_safe(message))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                consecutive_failures += 1
                logger.error("[%s] poll error (%d/%d): %s", self.name, consecutive_failures, MAX_CONSECUTIVE_FAILURES, exc)
                await asyncio.sleep(
                    BACKOFF_DELAY_SECONDS if consecutive_failures >= MAX_CONSECUTIVE_FAILURES else RETRY_DELAY_SECONDS
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    consecutive_failures = 0

    async def _process_message_safe(self, message: Dict[str, Any]) -> None:
        try:
            await self._process_message(message)
        except Exception as exc:
            logger.error("[%s] unhandled inbound error from=%s: %s",
                         self.name, _safe_id(message.get("from_user_id")), exc, exc_info=True)

    def _is_dm_intake_allowed(self, sender_id: str) -> bool:
        if self._dm_policy == "allow_all":
            return True
        if self._dm_policy == "allowlist":
            return not self._allowed_users or sender_id in self._allowed_users
        return False  # pairing 模式默认不允许（未实现配对）

    async def _process_message(self, message: Dict[str, Any]) -> None:
        sender_id = str(message.get("from_user_id") or "").strip()
        if not sender_id or sender_id == self._account_id:
            return

        chat_type, effective_chat_id = _guess_chat_type(message, self._account_id)
        if chat_type == "group":
            if self._group_policy == "disabled":
                return
        elif not self._is_dm_intake_allowed(sender_id):
            logger.debug("[%s] dm intake not allowed for %s", self.name, _safe_id(sender_id))
            return

        context_token = str(message.get("context_token") or "").strip()
        if context_token:
            self._token_store.set(self._account_id, sender_id, context_token)

        item_list = message.get("item_list") or []
        text = _extract_text(item_list)

        media_paths: List[str] = []
        media_labels: List[str] = []
        for item in item_list:
            await self._collect_media(item, media_paths, media_labels)

        if not text and not media_paths:
            return

        # 媒体 → 文本占位符（DevAI agent 只吃文本，用 vision/read 工具读本地文件）
        text_parts = []
        if media_labels:
            text_parts.extend(media_labels)
        if text:
            text_parts.append(text)
        event_text = "\n".join(text_parts)

        event = MessageEvent(
            text=event_text,
            platform=self.name,
            chat_id=effective_chat_id,
            chat_type=chat_type,
            user_id=sender_id,
            user_name=sender_id,
            media_urls=media_paths,
        )
        logger.info(
            "[%s] inbound from=%s type=%s media=%d text_len=%d",
            self.name, _safe_id(sender_id), chat_type, len(media_paths), len(event_text),
        )
        try:
            self._event_queue.put_nowait(event)
        except asyncio.QueueFull:
            logger.warning("[%s] event queue full; dropping message from %s", self.name, _safe_id(sender_id))

    async def _collect_media(
        self,
        item: Dict[str, Any],
        media_paths: List[str],
        media_labels: List[str],
    ) -> None:
        item_type = item.get("type")
        try:
            if item_type == ITEM_IMAGE:
                media = _media_reference(item, "image_item")
                aes_b64 = (
                    str((item.get("image_item") or {}).get("aeskey") or "")
                )
                if aes_b64 and len(aes_b64) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in aes_b64):
                    aes_b64 = base64.b64encode(bytes.fromhex(aes_b64)).decode("ascii")
                aes_b64 = aes_b64 or media.get("aes_key")
                data = await _download_and_decrypt_media(
                    self._poll_session, cdn_base_url=self._cdn_base_url,
                    encrypted_query_param=media.get("encrypt_query_param"),
                    aes_key_b64=aes_b64,
                    full_url=media.get("full_url"),
                    timeout_seconds=30.0,
                )
                path = _cache_bytes(data, ".jpg")
                media_paths.append(path)
                media_labels.append(f"[微信图片: {path}]")
            elif item_type == ITEM_VOICE:
                voice_item = item.get("voice_item") or {}
                if voice_item.get("text"):
                    return
                media = voice_item.get("media") or {}
                data = await _download_and_decrypt_media(
                    self._poll_session, cdn_base_url=self._cdn_base_url,
                    encrypted_query_param=media.get("encrypt_query_param"),
                    aes_key_b64=media.get("aes_key"),
                    full_url=media.get("full_url"),
                    timeout_seconds=60.0,
                )
                path = _cache_bytes(data, ".silk")
                media_paths.append(path)
                media_labels.append(f"[微信语音: {path}]")
            elif item_type in (ITEM_VIDEO, ITEM_FILE):
                key = "video_item" if item_type == ITEM_VIDEO else "file_item"
                file_item = item.get(key) or {}
                media = file_item.get("media") or {}
                filename = str(file_item.get("file_name") or f"media{item_type}.bin")
                ext = Path(filename).suffix or ".bin"
                data = await _download_and_decrypt_media(
                    self._poll_session, cdn_base_url=self._cdn_base_url,
                    encrypted_query_param=media.get("encrypt_query_param"),
                    aes_key_b64=media.get("aes_key"),
                    full_url=media.get("full_url"),
                    timeout_seconds=120.0 if item_type == ITEM_VIDEO else 60.0,
                )
                path = _cache_bytes(data, ext)
                media_paths.append(path)
                media_labels.append(f"[微信{_message_type_icon(item_type)}: {path}]")
        except Exception as exc:
            logger.warning("[%s] media download failed type=%s: %s", self.name, item_type, exc)

    # ── 发消息 ──

    def _split_long_message(self, content: str) -> List[str]:
        return [
            content[i:i + self.MAX_MESSAGE_LENGTH]
            for i in range(0, len(content), self.MAX_MESSAGE_LENGTH)
        ]

    async def send_message(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        if not content or not content.strip():
            return SendResult(success=True)
        if not self._poll_session:
            return SendResult(success=False, error="adapter not connected", error_kind="transient")
        if self._fatal_error:
            return SendResult(success=False, error=self._fatal_error, error_kind="unknown")

        segments = self._split_long_message(content)
        context_token = self._token_store.get(self._account_id, target)
        last: SendResult = SendResult(success=True)
        for i, seg in enumerate(segments):
            last = await self._send_text_chunk(target, seg, context_token)
            if not last.success:
                return last
            if len(segments) > 1:
                await asyncio.sleep(1.5)
        return last

    async def _send_text_chunk(
        self,
        target: str,
        chunk: str,
        context_token: Optional[str],
    ) -> SendResult:
        retried_without_token = False
        for attempt in range(4):
            try:
                resp = await _send_message(
                    self._poll_session,
                    base_url=self._base_url,
                    token=self._token,
                    to=target,
                    text=chunk,
                    context_token=context_token,
                    client_id=f"{int(time.time()*1000)}-{uuid.uuid4().hex[:6]}",
                )
                ret = resp.get("ret")
                errcode = resp.get("errcode")
                if (ret is not None and ret != 0) or (errcode is not None and errcode != 0):
                    is_expired = (
                        ret == SESSION_EXPIRED_ERRCODE
                        or errcode == SESSION_EXPIRED_ERRCODE
                        or _is_stale_session_ret(ret, errcode, resp.get("errmsg"))
                    )
                    if is_expired and not retried_without_token and context_token:
                        retried_without_token = True
                        context_token = None
                        self._token_store.set(self._account_id, target, "")
                        logger.warning("[%s] session expired for %s; retrying without context_token",
                                       self.name, _safe_id(target))
                        continue
                    if ret == RATE_LIMIT_ERRCODE or errcode == RATE_LIMIT_ERRCODE:
                        await asyncio.sleep(3.0)
                        logger.warning("[%s] rate limited for %s; backing off", self.name, _safe_id(target))
                        continue
                    errmsg = resp.get("errmsg") or resp.get("msg") or "unknown error"
                    return SendResult(
                        success=False,
                        error=f"iLink sendmessage error: ret={ret} errcode={errcode} errmsg={errmsg}",
                        error_kind="unknown",
                    )
                return SendResult(success=True, message_id=str(resp.get("message_id") or ""))
            except Exception as exc:
                if attempt >= 3:
                    return SendResult(success=False, error=str(exc), error_kind="transient")
                await asyncio.sleep(1.0 * (attempt + 1))
        return SendResult(success=False, error="send failed after retries", error_kind="transient")

    async def send_typing_indicator(self, target: str) -> None:
        """微信不支持 typing 指示器（iLink typing 需 ticket，v1 跳过）。"""
        pass

    async def get_user_info(self, target: str) -> dict:
        return {"chat_id": target, "name": target, "type": "unknown"}


# ── 扫码登录 ─────────────────────────────────────────────────────────────


async def qr_login(
    *,
    bot_type: str = "3",
    timeout_seconds: int = 480,
) -> Optional[Dict[str, str]]:
    """交互式 iLink 扫码登录。

    终端打印二维码（或降级打印 URL），轮询状态直到 confirmed，
    成功后保存账号凭据并返回。

    Returns:
        ``{"account_id", "token", "base_url", "user_id"}`` 或 ``None``。
    """
    if not AIOHTTP_AVAILABLE:
        raise RuntimeError("aiohttp is required for Weixin QR login")

    async with aiohttp.ClientSession(trust_env=True) as session:
        try:
            qr_resp = await _api_get(
                session, base_url=ILINK_BASE_URL,
                endpoint=f"{EP_GET_BOT_QR}?bot_type={bot_type}",
                timeout_ms=QR_TIMEOUT_MS,
            )
        except Exception as exc:
            logger.error("weixin: failed to fetch QR code: %s", exc)
            return None

        qrcode_value = str(qr_resp.get("qrcode") or "")
        qrcode_url = str(qr_resp.get("qrcode_img_content") or "")
        if not qrcode_value:
            logger.error("weixin: QR response missing qrcode")
            return None

        qr_scan_data = qrcode_url if qrcode_url else qrcode_value

        print("\n请使用微信扫描以下二维码：")
        if qrcode_url:
            print(qrcode_url)
        try:
            import qrcode as _qrcode

            qr = _qrcode.QRCode()
            qr.add_data(qr_scan_data)
            qr.make(fit=True)
            qr.print_ascii(invert=True)
        except Exception as _qr_exc:
            print(f"（终端二维码渲染失败: {_qr_exc}，请直接打开上面的链接扫码）")

        deadline = time.monotonic() + timeout_seconds
        current_base_url = ILINK_BASE_URL
        refresh_count = 0

        while time.monotonic() < deadline:
            try:
                status_resp = await _api_get(
                    session,
                    base_url=current_base_url,
                    endpoint=f"{EP_GET_QR_STATUS}?qrcode={qrcode_value}",
                    timeout_ms=QR_TIMEOUT_MS,
                )
            except asyncio.TimeoutError:
                await asyncio.sleep(1)
                continue
            except Exception as exc:
                logger.warning("weixin: QR poll error: %s", exc)
                await asyncio.sleep(1)
                continue

            status = str(status_resp.get("status") or "wait")
            if status == "wait":
                print(".", end="", flush=True)
            elif status == "scaned":
                print("\n已扫码，请在微信里确认...")
            elif status == "scaned_but_redirect":
                redirect_host = str(status_resp.get("redirect_host") or "")
                if redirect_host:
                    current_base_url = f"https://{redirect_host}"
            elif status == "expired":
                refresh_count += 1
                if refresh_count > 3:
                    print("\n二维码多次过期，请重新执行登录。")
                    return None
                print(f"\n二维码已过期，正在刷新... ({refresh_count}/3)")
                try:
                    qr_resp = await _api_get(
                        session, base_url=ILINK_BASE_URL,
                        endpoint=f"{EP_GET_BOT_QR}?bot_type={bot_type}",
                        timeout_ms=QR_TIMEOUT_MS,
                    )
                    qrcode_value = str(qr_resp.get("qrcode") or "")
                    qrcode_url = str(qr_resp.get("qrcode_img_content") or "")
                    qr_scan_data = qrcode_url if qrcode_url else qrcode_value
                    if qrcode_url:
                        print(qrcode_url)
                except Exception as exc:
                    logger.error("weixin: QR refresh failed: %s", exc)
                    return None
            elif status == "confirmed":
                account_id = str(status_resp.get("ilink_bot_id") or "")
                token = str(status_resp.get("bot_token") or "")
                base_url = str(status_resp.get("baseurl") or ILINK_BASE_URL)
                user_id = str(status_resp.get("ilink_user_id") or "")
                if not account_id or not token:
                    logger.error("weixin: QR confirmed but credential payload was incomplete")
                    return None
                save_weixin_account(account_id, token, base_url, user_id)
                print(f"\n微信连接成功，account_id={account_id}")
                return {
                    "account_id": account_id,
                    "token": token,
                    "base_url": base_url,
                    "user_id": user_id,
                }
            await asyncio.sleep(1)

        print("\n微信登录超时。")
        return None
