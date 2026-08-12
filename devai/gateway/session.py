"""Session Manager — 管理和路由多平台会话。

参考 Hermes gateway/session.py 的设计：
  - SessionSource: 消息来源描述
  - build_session_key: 确定性会话键构建
  - SessionManager: 会话生命周期 + Agent 缓存
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from devai.agent.loop import AIAgent

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SessionSource
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionSource:
    """描述消息来源的完整路由信息。

    每个字段的组合唯一标识一个会话范围。
    用于在不同粒度下路由消息到正确的 Agent 实例。

    ``chat_type`` 取值：
    - ``"dm"`` — 一对一私聊
    - ``"group"`` — 群组聊天
    - ``"channel"`` — 频道/广播
    - ``"thread"`` — 讨论串
    """

    platform: str
    chat_id: str
    chat_type: str = "dm"
    user_id: str = ""
    user_name: str = ""
    thread_id: Optional[str] = None
    scope_id: Optional[str] = None   # 群组/频道 scope
    profile: str = "default"

    def to_dict(self) -> dict:
        """序列化为字典。"""
        return {
            "platform": self.platform,
            "chat_id": self.chat_id,
            "chat_type": self.chat_type,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "thread_id": self.thread_id,
            "scope_id": self.scope_id,
            "profile": self.profile,
        }

    @classmethod
    def from_event(cls, event: Any) -> "SessionSource":
        """从 ``MessageEvent`` 构造 ``SessionSource``。

        Args:
            event: 一个具有 ``platform``, ``chat_id``, ``chat_type``,
                   ``user_id``, ``user_name``, ``thread_id`` 属性的对象。

        Returns:
            新的 SessionSource 实例。
        """
        return cls(
            platform=getattr(event, "platform", "unknown"),
            chat_id=getattr(event, "chat_id", ""),
            chat_type=getattr(event, "chat_type", "dm"),
            user_id=getattr(event, "user_id", ""),
            user_name=getattr(event, "user_name", ""),
            thread_id=getattr(event, "thread_id", None),
        )


# ---------------------------------------------------------------------------
# SessionManager
# ---------------------------------------------------------------------------


class SessionManager:
    """管理 Agent 会话的生命周期和缓存。

    功能：
    - 按 ``SessionSource`` 确定性键缓存 Agent 实例
    - 同一会话的后续消息复用同一 Agent（保持上下文）
    - 闲置 Agent 自动逐出
    - 线程安全的读写操作

    Usage::

        mgr = SessionManager(max_agents=128, idle_timeout=3600)
        source = SessionSource(platform="wecom", chat_id="user-001", ...)
        agent = mgr.get_or_create_agent(source)
    """

    def __init__(self, max_agents: int = 128, idle_timeout: int = 3600) -> None:
        """初始化 SessionManager。

        Args:
            max_agents: 最大同时活跃的 Agent 实例数。
            idle_timeout: 闲置超时秒数，超时后 Agent 可被逐出。
        """
        self._agents: dict[str, "AIAgent"] = {}
        self._sessions: dict[str, dict] = {}
        self._max_agents = max_agents
        self._idle_timeout = idle_timeout
        self._lock = threading.Lock()
        logger.info(
            "SessionManager 已初始化 (max_agents=%d, idle_timeout=%ds)",
            max_agents, idle_timeout,
        )

    # ── 会话键构建 ──────────────────────────────────────────

    def get_session_key(self, source: SessionSource) -> str:
        """构建确定性会话键。

        根据 ``chat_type`` 决定隔离粒度：
        - dm: ``{platform}:dm:{chat_id}:{user_id}[:{profile}]``
        - group: ``{platform}:group:{chat_id}[:{profile}]``
        - thread: ``{platform}:thread:{chat_id}:{thread_id}[:{profile}]``
        - channel: ``{platform}:channel:{chat_id}[:{profile}]``

        Args:
            source: 消息来源描述。

        Returns:
            确定性的会话键字符串。
        """
        platform = source.platform.strip().lower() or "unknown"
        profile = source.profile.strip() if source.profile else "default"

        if source.chat_type == "group":
            chat_id = source.chat_id.strip() or source.scope_id or "unknown"
            return f"{platform}:group:{chat_id}:{profile}"

        if source.chat_type == "thread":
            chat_id = source.chat_id.strip() or "unknown"
            thread_id = source.thread_id or "unknown"
            return f"{platform}:thread:{chat_id}:{thread_id}:{profile}"

        if source.chat_type == "channel":
            chat_id = source.chat_id.strip() or source.scope_id or "unknown"
            return f"{platform}:channel:{chat_id}:{profile}"

        # 默认：dm
        chat_id = source.chat_id.strip() or source.user_id.strip() or "unknown"
        user_id = source.user_id.strip() or "unknown"
        return f"{platform}:dm:{chat_id}:{user_id}:{profile}"

    # ── Agent 获取 / 创建 ───────────────────────────────────

    def get_or_create_agent(self, source: SessionSource, **kwargs: Any) -> "AIAgent":
        """为 ``SessionSource`` 获取或创建 Agent 实例。

        若会话键对应的 Agent 已存在，直接返回缓存实例。
        否则创建新的 ``AIAgent`` 并缓存。

        Args:
            source: 消息来源描述。
            **kwargs: 传递给 ``AIAgent`` 构造函数的额外参数
                      （如 ``model``, ``provider``, ``api_key``）。

        Returns:
            ``AIAgent`` 实例。

        Raises:
            RuntimeError: Agent 数量已达上限且无法逐出闲置实例。
        """
        from devai.agent.loop import AIAgent

        session_key = self.get_session_key(source)

        with self._lock:
            # 命中缓存
            if session_key in self._agents:
                agent = self._agents[session_key]
                self._touch(session_key)
                logger.debug("使用缓存的 Agent: %s", session_key)
                return agent

            # 数量检查 + 逐出
            if len(self._agents) >= self._max_agents:
                evicted = self.evict_idle_agents()
                if len(self._agents) >= self._max_agents and evicted == 0:
                    raise RuntimeError(
                        f"Agent 数量已达上限 ({self._max_agents})，无法创建新会话"
                    )

            # 创建新 Agent
            model = kwargs.pop("model", "")
            provider = kwargs.pop("provider", "")
            # 解析 "provider:model" 格式
            if not provider and model and ":" in model:
                provider, _, model = model.partition(":")

            agent = AIAgent(
                model=model or "deepseek:deepseek-v4-flash",
                provider=provider or "deepseek",
                platform=source.platform,
                **kwargs,
            )

            self._agents[session_key] = agent
            self._sessions[session_key] = {
                "source": source.to_dict(),
                "created_at": time.time(),
                "last_active": time.time(),
                "message_count": 0,
            }

            logger.info(
                "新建 Agent 会话: %s (platform=%s, chat_type=%s, agent_count=%d)",
                session_key, source.platform, source.chat_type, len(self._agents),
            )
            return agent

    # ── 会话记录 ────────────────────────────────────────────

    def record_message(self, source: SessionSource) -> None:
        """记录该会话收到一条消息（更新活跃时间戳和计数）。

        Args:
            source: 消息来源描述。
        """
        session_key = self.get_session_key(source)
        with self._lock:
            if session_key in self._sessions:
                self._sessions[session_key]["last_active"] = time.time()
                self._sessions[session_key]["message_count"] += 1

    def _touch(self, session_key: str) -> None:
        """更新会话最后活跃时间（内部，调用方需持有锁）。"""
        if session_key in self._sessions:
            self._sessions[session_key]["last_active"] = time.time()

    # ── 逐出 / 清理 ─────────────────────────────────────────

    def evict_idle_agents(self) -> int:
        """逐出闲置过久的 Agent 实例。

        闲置超过 ``idle_timeout`` 秒的 Agent 将被移除并释放资源。

        Returns:
            逐出的 Agent 数量。
        """
        now = time.time()
        idle_keys: list[str] = []

        with self._lock:
            for key, session in self._sessions.items():
                last_active = session.get("last_active", 0)
                if now - last_active >= self._idle_timeout:
                    idle_keys.append(key)

            for key in idle_keys:
                self._remove_agent(key)

        if idle_keys:
            logger.info("已逐出 %d 个闲置 Agent 会话", len(idle_keys))
        return len(idle_keys)

    def remove_agent(self, source: SessionSource) -> bool:
        """主动移除指定来源的 Agent 会话。

        Args:
            source: 消息来源描述。

        Returns:
            ``True`` 如果会话存在并被移除。
        """
        session_key = self.get_session_key(source)
        with self._lock:
            if session_key in self._agents:
                self._remove_agent(session_key)
                logger.info("已移除 Agent 会话: %s", session_key)
                return True
        return False

    def _remove_agent(self, session_key: str) -> None:
        """内部清理方法（调用方需持有锁）。"""
        if session_key in self._agents:
            agent = self._agents.pop(session_key)
            # 尝试重置 agent 以释放上下文
            try:
                agent.reset()
            except Exception:
                logger.debug("Agent reset 失败: %s", session_key, exc_info=True)
        self._sessions.pop(session_key, None)

    # ── 查询 ────────────────────────────────────────────────

    def get_agent(self, source: SessionSource) -> Optional["AIAgent"]:
        """获取指定来源的 Agent（不创建新的）。

        Args:
            source: 消息来源描述。

        Returns:
            ``AIAgent`` 实例，不存在时返回 ``None``。
        """
        session_key = self.get_session_key(source)
        return self._agents.get(session_key)

    def has_session(self, source: SessionSource) -> bool:
        """检查指定来源是否有活跃会话。

        Args:
            source: 消息来源描述。

        Returns:
            ``True`` 如果存在活跃会话。
        """
        return self.get_session_key(source) in self._agents

    def get_session_info(self, source: SessionSource) -> Optional[dict]:
        """获取会话元数据。

        Args:
            source: 消息来源描述。

        Returns:
            会话信息字典，不存在时返回 ``None``。
        """
        session_key = self.get_session_key(source)
        info = self._sessions.get(session_key)
        if info is None:
            return None
        return dict(info)

    # ── 状态 ────────────────────────────────────────────────

    def get_status(self) -> dict:
        """返回所有活跃会话的状态摘要。

        Returns:
            状态字典，包含：
            - ``agent_count``: 活跃 Agent 数量
            - ``max_agents``: 最大 Agent 数量
            - ``idle_timeout``: 闲置超时秒数
            - ``sessions``: 每个会话的简要信息列表
        """
        with self._lock:
            now = time.time()
            sessions: list[dict] = []
            for key, info in self._sessions.items():
                last_active = info.get("last_active", 0)
                sessions.append({
                    "key": key,
                    "platform": info.get("source", {}).get("platform", ""),
                    "chat_type": info.get("source", {}).get("chat_type", ""),
                    "message_count": info.get("message_count", 0),
                    "idle_seconds": round(now - last_active, 1) if last_active else 0,
                })

            return {
                "agent_count": len(self._agents),
                "max_agents": self._max_agents,
                "idle_timeout": self._idle_timeout,
                "sessions": sessions,
            }

    def shutdown(self) -> None:
        """关闭所有会话，清除全部 Agent 缓存。

        应在网关关闭时调用。
        """
        with self._lock:
            count = len(self._agents)
            for key in list(self._agents.keys()):
                self._remove_agent(key)
        logger.info("SessionManager 已关闭 (清除了 %d 个会话)", count)
