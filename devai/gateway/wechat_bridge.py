"""微信消息 → 网页对话引擎的桥。

把微信收到的消息放进一个**独立的 DevAI 会话**（每个微信用户一个），
走 ``chat._chat_sync``（与网页对话完全相同的引擎：RAG / SOUL / 审批 /
记忆 / 上下文进度条 / KV 缓存优化全都有）。

会话标识：``metadata.source_platform='weixin'`` + ``source_chat_id=<微信 open_id>``。
审批模式默认 ``auto``（全自动放行高危工具，微信无人能点审批——与 CLI 本地可信一致；
网页用 auto 模式效果相同）。
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# 微信会话的 metadata 标记
_SOURCE_PLATFORM = "weixin"


def _conv_meta(conv: dict) -> dict:
    raw = conv.get("metadata") or ""
    if isinstance(raw, str):
        import json

        try:
            return json.loads(raw) or {}
        except (ValueError, TypeError):
            return {}
    return dict(raw or {})


def get_wechat_conversation(store, tenant_id: str, wechat_user_id: str) -> Optional[str]:
    """查找微信用户已存在的会话（source_platform=weixin + source_chat_id）。"""
    try:
        convs = store.list_conversations(tenant_id, limit=200)
    except Exception:
        return None
    for c in convs:
        meta = _conv_meta(c)
        if meta.get("source_platform") == _SOURCE_PLATFORM and meta.get("source_chat_id") == wechat_user_id:
            return c.get("id")
    return None


def get_or_create_wechat_conversation(
    store,
    tenant_id: str,
    wechat_user_id: str,
    *,
    approval_mode: str = "auto",
) -> str:
    """获取微信用户的会话；不存在则创建并标记 + 设审批模式。

    Args:
        store: APISessionStore。
        tenant_id: 微信消息归属的租户。
        wechat_user_id: 微信 open_id（@im.wechat）。
        approval_mode: 会话审批模式，默认 auto（微信无人点审批）。

    Returns:
        conv_id。
    """
    existing = get_wechat_conversation(store, tenant_id, wechat_user_id)
    if existing:
        return existing

    conv_id = store.create_conversation(
        tenant_id=tenant_id,
        user_id=wechat_user_id,
        title="微信对话",
    )
    # 标记微信来源（复用 update_metadata 合并写）
    try:
        db = store._get_db(tenant_id)
        db.update_metadata(conv_id, {
            "source_platform": _SOURCE_PLATFORM,
            "source_chat_id": wechat_user_id,
        })
    except Exception:
        logger.debug("标记微信会话来源失败", exc_info=True)
    # 审批模式 auto（微信无人点审批，防高危工具卡死）
    try:
        store.set_approval_mode(conv_id, approval_mode)
    except Exception:
        logger.debug("设微信会话审批模式失败", exc_info=True)
    logger.info("创建微信会话: conv=%s wechat_user=%s", conv_id, wechat_user_id)
    return conv_id


def load_wechat_history(store, conv_id: str) -> list[dict]:
    """加载微信会话多轮历史（复用 chat._load_history 的角色交替逻辑）。"""
    if not conv_id:
        return []
    try:
        from devai.api.routes.chat import _load_history

        return _load_history(store, conv_id)
    except Exception:
        return []
