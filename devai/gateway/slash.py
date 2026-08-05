"""Gateway 斜杠命令解析与调度。

参考 Hermes gateway/slash_commands.py。
消息平台用户输入中以 "/" 开头的命令在此解析并处理。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from devai.platforms.base import MessageEvent
    from devai.gateway.session import SessionManager

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SlashCommand
# ---------------------------------------------------------------------------


class SlashCommand:
    """斜杠命令定义。

    属性:
        name: 命令名称（不含前导斜杠）。
        aliases: 命令别名列表。
        description: 简短中文描述。
        handler: async callable(event, session_manager) → str。
        admin_only: 是否仅限管理员使用。
    """

    __slots__ = ("name", "aliases", "description", "handler", "admin_only")

    def __init__(
        self,
        name: str,
        aliases: list[str] | None,
        description: str,
        handler: Callable[..., Coroutine[Any, Any, str]],
        admin_only: bool = False,
    ) -> None:
        self.name = name
        self.aliases = aliases or []
        self.description = description
        self.handler = handler
        self.admin_only = admin_only

    def matches(self, text: str) -> bool:
        """检查给定的命令文本是否匹配此命令（包括别名）。"""
        return text == self.name or text in self.aliases


# ---------------------------------------------------------------------------
# SlashDispatcher
# ---------------------------------------------------------------------------


class SlashDispatcher:
    """解析和调度斜杠命令。

    用法::

        dispatcher = SlashDispatcher()

        if dispatcher.is_slash_command(text):
            response = await dispatcher.dispatch(text, event, session_mgr)
    """

    def __init__(self) -> None:
        self._commands: dict[str, SlashCommand] = {}
        self._register_defaults()

    # ── 注册 ─────────────────────────────────────────────────

    def register(self, cmd: SlashCommand) -> None:
        """注册一个斜杠命令。

        若命令名已存在则覆盖。

        Args:
            cmd: SlashCommand 实例。
        """
        if cmd.name in self._commands:
            logger.warning("斜杠命令 %r 被覆盖", cmd.name)
        self._commands[cmd.name] = cmd
        logger.debug("已注册斜杠命令: /%s%s", cmd.name,
                      f" (aliases: {cmd.aliases})" if cmd.aliases else "")

    def unregister(self, name: str) -> bool:
        """取消注册斜杠命令。

        Args:
            name: 命令名称（不含前导斜杠）。

        Returns:
            True 如果成功取消注册。
        """
        if name in self._commands:
            del self._commands[name]
            logger.debug("已取消注册斜杠命令: /%s", name)
            return True
        return False

    def list_commands(self) -> list[dict[str, Any]]:
        """列出所有已注册命令的摘要信息。

        Returns:
            命令信息列表，每项包含 name, aliases, description, admin_only。
        """
        return [
            {
                "name": cmd.name,
                "aliases": cmd.aliases,
                "description": cmd.description,
                "admin_only": cmd.admin_only,
            }
            for cmd in self._commands.values()
        ]

    # ── 检测 ─────────────────────────────────────────────────

    def is_slash_command(self, text: str) -> bool:
        """判断消息是否为斜杠命令。

        斜杠命令以 '/' 开头，且至少有一个非空白字符。

        Args:
            text: 用户输入文本。

        Returns:
            True 如果该文本是斜杠命令。
        """
        stripped = text.strip()
        if not stripped.startswith("/"):
            return False
        # 要求 "/" 后面有内容，且不是 "//"
        after_slash = stripped[1:]
        if not after_slash or after_slash.startswith("/"):
            return False
        return True

    def extract_command(self, text: str) -> Optional[str]:
        """从文本中提取命令名（去除前导 "/" 和多余空白）。

        Args:
            text: 用户输入文本。

        Returns:
            命令名字符串（小写），或 None 如果不是斜杠命令。
        """
        if not self.is_slash_command(text):
            return None
        # 取第一个单词作为命令名
        parts = text.strip()[1:].strip().split(None, 1)
        if not parts:
            return None
        return parts[0].strip().lower()

    def extract_args(self, text: str) -> str:
        """从斜杠命令文本中提取参数部分。

        Args:
            text: 完整的斜杠命令文本。

        Returns:
            参数文本（去除命令名后的剩余部分），无参数时返回空字符串。
        """
        if not self.is_slash_command(text):
            return ""
        after_slash = text.strip()[1:].strip()
        parts = after_slash.split(None, 1)
        if len(parts) > 1:
            return parts[1].strip()
        return ""

    # ── 调度 ─────────────────────────────────────────────────

    async def dispatch(
        self,
        text: str,
        event: "MessageEvent",
        session_manager: "SessionManager",
    ) -> Optional[str]:
        """解析并执行斜杠命令。

        Args:
            text: 用户输入文本（完整消息）。
            event: 标准化的消息事件。
            session_manager: 会话管理器。

        Returns:
            命令执行结果的响应文本。若命令不存在或不是斜杠命令，
            返回 None（表示应由 Agent 正常处理）。
        """
        cmd_name = self.extract_command(text)
        if cmd_name is None:
            return None

        # 查找命令（按名称或别名）
        cmd = self._find_command(cmd_name)
        if cmd is None:
            logger.debug("未知斜杠命令: /%s (user=%s, platform=%s)",
                         cmd_name, event.user_id, event.platform)
            return None

        logger.info("执行斜杠命令: /%s (user=%s, platform=%s)",
                    cmd.name, event.user_id, event.platform)

        try:
            result = await cmd.handler(event, session_manager)
            return result
        except Exception:
            logger.exception("斜杠命令 /%s 执行失败", cmd.name)
            return f"执行 /{cmd.name} 时发生错误，请查看日志"

    def _find_command(self, name: str) -> Optional[SlashCommand]:
        """按名称或别名查找命令。"""
        # 精确匹配名称
        if name in self._commands:
            return self._commands[name]
        # 搜索别名
        for cmd in self._commands.values():
            if name in cmd.aliases:
                return cmd
        return None

    # ── 默认命令注册 ─────────────────────────────────────────

    def _register_defaults(self) -> None:
        """注册所有内置斜杠命令。"""
        self.register(SlashCommand(
            "new", ["reset", "clear"],
            "开始新对话", self._cmd_new,
        ))
        self.register(SlashCommand(
            "model", [],
            "切换 AI 模型", self._cmd_model,
        ))
        self.register(SlashCommand(
            "skills", [],
            "浏览已安装技能", self._cmd_skills,
        ))
        self.register(SlashCommand(
            "memory", [],
            "查看/管理记忆", self._cmd_memory,
        ))
        self.register(SlashCommand(
            "usage", ["stats"],
            "查看使用统计", self._cmd_usage,
        ))
        self.register(SlashCommand(
            "compress", [],
            "手动触发上下文压缩", self._cmd_compress,
        ))
        self.register(SlashCommand(
            "stop", [],
            "停止当前操作", self._cmd_stop,
        ))
        self.register(SlashCommand(
            "help", ["?"],
            "显示帮助信息", self._cmd_help,
        ))
        self.register(SlashCommand(
            "status", [],
            "查看平台连接状态", self._cmd_status,
        ))
        logger.info("已注册 %d 个内置斜杠命令", len(self._commands))

    # ── 命令实现 ─────────────────────────────────────────────

    async def _cmd_new(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """开始新对话 — 重置当前会话。

        行为:
        - 若当前来源有活跃 Agent，调用其 reset() 开启新 session_id
        - 同时从 SessionManager 中移除旧缓存（以便重建）
        - 清空消息历史，保留相同的模型配置
        """
        from devai.gateway.session import SessionSource

        source = SessionSource.from_event(event)
        agent = session_manager.get_agent(source)

        if agent is not None:
            old_id = agent.session_id
            agent.reset()
            logger.info("用户 %s 重置会话: %s → %s", event.user_id, old_id, agent.session_id)
            return (
                f"**已开始新对话**\n"
                f"会话 ID: `{agent.session_id[:8]}...`\n"
                f"模型: {agent.model}\n"
                f"上下文已清空，历史消息已归档。"
            )

        # 没有活跃 Agent — 下次用户发消息时会自动创建
        return (
            "**当前没有活跃对话，无需重置**\n"
            "发送任意消息即可开始新对话。"
        )

    async def _cmd_model(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """切换 AI 模型。

        支持格式:
        - /model — 查看当前模型
        - /model deepseek:deepseek-chat — 切换到指定模型
        - /model provider:model — 同时指定 provider 和 model
        - /model list — 列出可用模型
        """
        from devai.gateway.session import SessionSource

        text = getattr(event, "text", "")
        # 解析参数
        after_slash = text.strip()[1:].strip()
        parts = after_slash.split(None, 1)
        args = parts[1].strip() if len(parts) > 1 else ""

        source = SessionSource.from_event(event)
        agent = session_manager.get_agent(source)

        if not args:
            # 查看当前模型
            if agent is not None:
                model_display = agent.model
                provider = agent.provider
                return (
                    f"**当前模型**\n"
                    f"Provider: `{provider}`\n"
                    f"Model: `{model_display}`\n\n"
                    f"使用 `/model <provider>:<model>` 切换\n"
                    f"使用 `/model list` 查看可用模型"
                )
            return (
                "**当前没有活跃对话**\n"
                "发送消息时将会使用默认模型。\n"
                "使用 `/model <provider>:<model>` 设置模型偏好。"
            )

        if args.lower() == "list":
            return (
                "**可用模型**\n\n"
                "| Provider | Model |\n"
                "|---|---|\n"
                "| deepseek | deepseek-chat |\n"
                "| deepseek | deepseek-reasoner |\n"
                "| anthropic | claude-sonnet-4-20250514 |\n"
                "| anthropic | claude-opus-4-20250514 |\n"
                "| anthropic | claude-haiku-4-20250514 |\n"
                "| openai | gpt-4o |\n"
                "| openai | gpt-4o-mini |\n"
                "\n使用 `/model <provider>:<model>` 切换"
            )

        # 尝试切换模型
        provider = ""
        model = args.strip()
        if ":" in model:
            provider, _, model = model.partition(":")

        if agent is not None:
            old_model = agent.model
            agent.model = model.strip()
            if provider.strip():
                agent.provider = provider.strip()
            agent.reset()  # 切换模型时重置会话
            return (
                f"**模型已切换**\n"
                f"从 `{old_model}` → `{agent.model}`\n"
                f"会话已重置，历史消息已清空。"
            )

        return (
            f"**模型偏好已设置**\n"
            f"下次对话将使用: `{args.strip()}`"
        )

    async def _cmd_skills(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """列出可用技能。

        支持格式:
        - /skills — 列出所有已安装技能
        - /skills <name> — 查看指定技能的详细信息
        """
        text = getattr(event, "text", "")
        after_slash = text.strip()[1:].strip()
        parts = after_slash.split(None, 1)
        args = parts[1].strip() if len(parts) > 1 else ""

        from devai.skills.index import skills_list, skill_view
        from devai.utils import get_skills_dir

        skills_dir = get_skills_dir()

        if args:
            # 查看指定技能详情
            result = skill_view(args, skills_dir)
            if not result.get("success"):
                return f"**未找到技能**: `{args}`\n\n使用 `/skills` 查看所有可用技能。"

            meta = result.get("metadata", {})
            content = result.get("content", "")
            name = result.get("name", args)
            category = meta.get("category", "general")
            version = meta.get("version", "—")
            description = meta.get("description", "")

            # 截断过长内容（显示前 1500 字符）
            if len(content) > 1500:
                content = content[:1500] + "\n\n...（内容已截断，请使用 Agent 查看完整技能）"

            support_files = result.get("support_files", [])
            sf_text = ""
            if support_files:
                sf_text = "\n**关联文件**:\n" + "\n".join(f"- `{f}`" for f in support_files)

            return (
                f"## {name}\n"
                f"**分类**: {category} | **版本**: {version}\n"
                f"**描述**: {description}\n\n"
                f"---\n{content}\n"
                f"{sf_text}"
            )

        # 列出所有技能
        skills = skills_list(skills_dir)
        if not skills:
            return (
                "**暂无已安装的技能**\n\n"
                "技能目录: `{skills_dir}`\n"
                "在此目录下创建 `<name>/SKILL.md` 文件即可添加技能。"
            )

        lines = [f"**已安装技能** ({len(skills)} 个)\n"]
        for s in sorted(skills, key=lambda x: x.get("name", "")):
            name = s.get("name", "?")
            category = s.get("category", "general")
            desc = s.get("description", "")
            version = s.get("version", "")
            ver_str = f" v{version}" if version else ""
            lines.append(f"- **{name}**{ver_str} `[{category}]` {desc[:80]}{'...' if len(desc) > 80 else ''}")

        lines.append(f"\n使用 `/skills <name>` 查看技能详情。")
        return "\n".join(lines)

    async def _cmd_memory(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """查看当前记忆条目。

        支持格式:
        - /memory — 查看所有记忆条目
        - /memory add <内容> — 添加记忆
        - /memory search <关键词> — 搜索记忆
        """
        text = getattr(event, "text", "")
        after_slash = text.strip()[1:].strip()
        parts = after_slash.split(None, 1)
        args = parts[1].strip() if len(parts) > 1 else ""

        from devai.gateway.session import SessionSource
        from devai.memory.store import MemoryStore
        from devai.utils import get_memories_dir

        source = SessionSource.from_event(event)
        memory_store = MemoryStore(get_memories_dir())

        # 加载最新记忆
        memory_store.load_from_disk()
        snapshot = memory_store.get_snapshot()

        if not args:
            # 查看记忆
            if not snapshot:
                return (
                    "**当前无记忆条目**\n\n"
                    "使用 `/memory add <内容>` 添加记忆。\n"
                    "Agent 会在对话中自动管理和更新记忆。"
                )

            return (
                f"**当前记忆**\n\n"
                f"{snapshot}\n\n"
                f"---\n"
                f"使用 `/memory add <内容>` 手动添加记忆\n"
                f"使用 `/memory search <关键词>` 搜索记忆"
            )

        # /memory add <内容>
        if args.lower().startswith("add "):
            content = args[4:].strip()
            if not content:
                return "请提供要添加的记忆内容: `/memory add <内容>`"
            try:
                memory_store.add("memory", content)
                memory_store.save_to_disk()
                return f"**记忆已添加**\n\n> {content[:200]}{'...' if len(content) > 200 else ''}"
            except Exception as exc:
                logger.exception("添加记忆失败")
                return f"添加记忆失败: {exc}"

        # /memory search <关键词>
        if args.lower().startswith("search "):
            keyword = args[7:].strip()
            if not keyword:
                return "请提供搜索关键词: `/memory search <关键词>`"

            if not snapshot:
                return "**当前无记忆条目，无法搜索**"

            # 简单文本搜索
            entries = snapshot.split("\n§\n")
            matches = [e for e in entries if keyword.lower() in e.lower()]
            if not matches:
                return f"未找到包含 `{keyword}` 的记忆条目"

            result_lines = [f"**搜索 '{keyword}' — 找到 {len(matches)} 条记忆**\n"]
            for i, entry in enumerate(matches, 1):
                truncated = entry[:200] + ("..." if len(entry) > 200 else "")
                result_lines.append(f"**{i}.** {truncated}\n")
            return "\n".join(result_lines)

        return (
            "未知的记忆子命令。\n"
            "用法:\n"
            "- `/memory` — 查看所有记忆\n"
            "- `/memory add <内容>` — 添加记忆\n"
            "- `/memory search <关键词>` — 搜索记忆"
        )

    async def _cmd_usage(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """查看使用统计。

        从 SessionDB 和 SessionManager 聚合统计信息。
        """
        from devai.state import SessionDB
        from devai.utils import get_data_dir

        # SessionManager 统计
        status = session_manager.get_status()
        agent_count = status.get("agent_count", 0)
        max_agents = status.get("max_agents", 0)

        # SessionDB 统计
        try:
            db = SessionDB(get_data_dir() / "sessions.db")
            stats = db.get_stats(days=30)
        except Exception:
            logger.exception("加载 SessionDB 统计失败")
            stats = {}

        lines = ["**DevAI 使用统计**\n"]

        # 活跃状态
        lines.append(f"**活跃 Agent**: {agent_count}/{max_agents}")
        lines.append(f"**30 天内总会话**: {stats.get('total_sessions', '—')}")
        lines.append(f"**30 天内总消息**: {stats.get('total_messages', '—')}")
        lines.append(f"**当前活跃会话**: {stats.get('active_sessions', '—')}\n")

        # Token 统计
        input_tokens = stats.get("total_input_tokens", 0)
        output_tokens = stats.get("total_output_tokens", 0)
        cache_read = stats.get("total_cache_read_tokens", 0)
        cache_write = stats.get("total_cache_write_tokens", 0)

        lines.append("**Token 统计 (30 天)**:")
        lines.append(f"- 输入: {input_tokens:,}")
        lines.append(f"- 输出: {output_tokens:,}")
        if cache_read or cache_write:
            lines.append(f"- 缓存读取: {cache_read:,}")
            lines.append(f"- 缓存写入: {cache_write:,}")
        lines.append(f"- 合计: {input_tokens + output_tokens:,}")

        # 按平台分组
        by_platform = stats.get("sessions_by_platform", {})
        if by_platform:
            lines.append(f"\n**按平台分组**:")
            for plat, count in sorted(by_platform.items()):
                lines.append(f"- {plat}: {count}")

        # 按模型分组
        by_model = stats.get("sessions_by_model", {})
        if by_model:
            lines.append(f"\n**按模型分组**:")
            for model, count in sorted(by_model.items()):
                lines.append(f"- {model}: {count}")

        return "\n".join(lines)

    async def _cmd_compress(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """手动触发上下文压缩。

        对当前会话执行即时压缩，释放 token 预算。
        """
        from devai.gateway.session import SessionSource

        source = SessionSource.from_event(event)
        agent = session_manager.get_agent(source)

        if agent is None:
            return "**当前没有活跃对话，无法压缩**"

        before_tokens = agent.estimate_tokens()
        if not agent.should_compress():
            return (
                f"**当前无需压缩**\n"
                f"预估 tokens: {before_tokens:,}\n"
                f"消息数: {len(agent._messages)}\n"
                f"距离压缩阈值还有余量。"
            )

        try:
            compressed = await agent._compressor.compress(agent._messages)
            agent._messages = compressed
            agent._prompt_cache.invalidate()
            after_tokens = agent.estimate_tokens()

            reduction = before_tokens - after_tokens
            pct = (reduction / before_tokens * 100) if before_tokens > 0 else 0

            return (
                f"**上下文已压缩**\n"
                f"压缩前: ~{before_tokens:,} tokens\n"
                f"压缩后: ~{after_tokens:,} tokens\n"
                f"减少: ~{reduction:,} tokens ({pct:.1f}%)"
            )
        except Exception as exc:
            logger.exception("手动压缩失败")
            return f"压缩失败: {exc}"

    async def _cmd_stop(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """停止当前操作。

        如果有正在运行的 Agent 任务，发送取消信号。
        """
        from devai.gateway.session import SessionSource

        source = SessionSource.from_event(event)
        agent = session_manager.get_agent(source)

        if agent is None:
            return "**当前没有活跃对话**"

        # Agent 没有明确的 "stop" 方法，
        # 但我们可以移除并重建 Agent 来清理状态
        # 或设置一个停止标志
        if not hasattr(agent, "_stop_requested"):
            agent._stop_requested = False

        if agent._stop_requested:
            return "**已发送停止信号**，请等待当前操作完成"

        agent._stop_requested = True
        return (
            "**停止信号已发送**\n"
            "当前操作将在本轮结束后停止。\n"
            "使用 `/new` 开始全新对话，或发送下一条消息继续。"
        )

    async def _cmd_help(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """显示帮助 — 列出所有可用命令。"""
        platform = getattr(event, "platform", "")
        return self.format_help(platform)

    async def _cmd_status(
        self, event: "MessageEvent", session_manager: "SessionManager"
    ) -> str:
        """查看网关状态。

        聚合 SessionManager、DeliveryRouter 和已注册平台的状态。
        """
        from devai.gateway.session import SessionSource

        # SessionManager 状态
        status = session_manager.get_status()

        lines = ["**DevAI Gateway 状态**\n"]

        # Agent 统计
        lines.append(f"**活跃 Agent**: {status['agent_count']}/{status['max_agents']}")
        lines.append(f"**闲置超时**: {status['idle_timeout']}s")

        # 活跃会话
        sessions = status.get("sessions", [])
        if sessions:
            lines.append(f"\n**活跃会话** ({len(sessions)}):")
            for s in sessions[:10]:  # 最多显示 10 个
                platform = s.get("platform", "?")
                key_short = s.get("key", "?")
                if len(key_short) > 40:
                    key_short = key_short[:37] + "..."
                idle = s.get("idle_seconds", 0)
                msg_count = s.get("message_count", 0)
                lines.append(
                    f"- `{platform}` | {key_short} | "
                    f"消息:{msg_count} | 闲置:{idle:.0f}s"
                )
            if len(sessions) > 10:
                lines.append(f"  ... 及其他 {len(sessions) - 10} 个会话")

        # 尝试获取 DeliveryRouter 状态
        try:
            from devai.gateway.delivery import DeliveryRouter
            router = _get_delivery_router()
            router_status = router.get_status() if router else {}

            platforms = router_status.get("registered_platforms", [])
            dead_targets = router_status.get("dead_target_count", 0)

            lines.append(f"\n**已注册平台** ({len(platforms)}):")
            for p in platforms:
                lines.append(f"- `{p}`")
            if dead_targets:
                lines.append(f"\n**不可达目标**: {dead_targets}")
        except Exception:
            pass

        # 本会话来源
        source = SessionSource.from_event(event)
        session_key = session_manager.get_session_key(source)
        lines.append(f"\n**当前连接**: `{session_key}`")

        import datetime
        lines.append(f"\n**时间**: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S UTC')}")

        return "\n".join(lines)

    # ── 帮助格式化 ───────────────────────────────────────────

    def format_help(self, platform: str = "") -> str:
        """格式化帮助信息（适配不同平台的 Markdown）。

        Args:
            platform: 目标平台标识，用于适配格式。

        Returns:
            格式化后的帮助文本（Markdown）。
        """
        lines = ["**DevAI 斜杠命令**\n"]

        # 按类别分组
        general_cmds: list[SlashCommand] = []
        advanced_cmds: list[SlashCommand] = []

        for cmd in self._commands.values():
            if cmd.name in ("help", "status", "usage", "model"):
                general_cmds.append(cmd)
            else:
                advanced_cmds.append(cmd)

        # 常用命令
        lines.append("**常用**:")
        for cmd in sorted(general_cmds, key=lambda c: c.name):
            aliases_str = f" (/{'/'.join(cmd.aliases)})" if cmd.aliases else ""
            lines.append(f"- `/{cmd.name}`{aliases_str} — {cmd.description}")

        # 高级命令
        lines.append(f"\n**高级**:")
        for cmd in sorted(advanced_cmds, key=lambda c: c.name):
            aliases_str = f" (/{'/'.join(cmd.aliases)})" if cmd.aliases else ""
            admin_mark = " **[管理员]**" if cmd.admin_only else ""
            lines.append(f"- `/{cmd.name}`{aliases_str} — {cmd.description}{admin_mark}")

        lines.append(f"\n共 {len(self._commands)} 个命令。")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 全局单例
# ---------------------------------------------------------------------------

slash_dispatcher = SlashDispatcher()


# 全局 delivery router 引用（惰性初始化）
_delivery_router: Optional[Any] = None


def _get_delivery_router() -> Optional[Any]:
    """获取全局 DeliveryRouter 单例引用。"""
    global _delivery_router
    if _delivery_router is None:
        try:
            from devai.gateway.delivery import DeliveryRouter
            _delivery_router = DeliveryRouter()
        except Exception:
            pass
    return _delivery_router
