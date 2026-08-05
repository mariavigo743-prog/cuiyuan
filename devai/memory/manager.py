"""MemoryManager — 记忆编排器。

参考 Hermes agent/memory_manager.py 的设计：
  - 单例模式，管理 MemoryStore + 外部 MemoryProvider
  - 后台同步（daemon thread，不阻塞主循环）
  - <memory-context> 围栏注入
  - 流式擦洗状态机 (StreamingContextScrubber)
  - 技能脚手架剥离
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from .provider import MemoryProvider
from .store import MemoryStore

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 围栏标记常量
# ---------------------------------------------------------------------------
MEMORY_OPEN_TAG: str = "<memory-context>"
MEMORY_CLOSE_TAG: str = "</memory-context>"

# 匹配 <memory-context>...</memory-context> 块（含跨行）
_FENCE_RE: re.Pattern[str] = re.compile(
    re.escape(MEMORY_OPEN_TAG) + r".*?" + re.escape(MEMORY_CLOSE_TAG),
    re.DOTALL,
)

# 匹配技能脚手架标签 <skill name="..."> ... </skill>
_SKILL_SCAFFOLD_RE: re.Pattern[str] = re.compile(
    r"<skill[^>]*>.*?</skill>",
    re.DOTALL,
)


class StreamingContextScrubber:
    """流式记忆围栏擦洗器。

    处理 LLM 流式输出时 ``<memory-context>...</memory-context>`` 标签
    可能被 chunk 边界切分的场景。维护一个状态机将围栏内容从输出中剥离。

    使用方式::

        scrubber = StreamingContextScrubber()
        for chunk in stream:
            clean = scrubber.feed(chunk)
            if clean:
                yield clean
        tail = scrubber.flush()
        if tail:
            yield tail
    """

    # 状态机状态
    _STATE_NORMAL: int = 0  # 正常输出
    _STATE_INSIDE_OPEN: int = 1  # 正在匹配打开标签
    _STATE_INSIDE_FENCE: int = 2  # 在围栏内
    _STATE_INSIDE_CLOSE: int = 3  # 正在匹配关闭标签

    def __init__(self) -> None:
        self._state: int = self._STATE_NORMAL
        self._buffer: str = ""  # 累积待匹配文本
        self._open_index: int = 0  # 已匹配的打开标签字符数
        self._close_index: int = 0  # 已匹配的关闭标签字符数
        self._fence_depth: int = 0  # 嵌套围栏计数

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def feed(self, chunk: str) -> str:
        """喂入一个流式文本块，返回清洗后的可用文本。

        Args:
            chunk: 来自 LLM 的文本块。

        Returns:
            剥离 ``<memory-context>...</memory-context>`` 后的可用文本。
            可能返回空字符串。
        """
        if not chunk:
            return ""

        output_parts: list[str] = []
        i = 0
        n = len(chunk)

        while i < n:
            ch = chunk[i]

            if self._state == self._STATE_NORMAL:
                # 检查是否进入 memory-context 标签
                if ch == "<":
                    # 可能是标签开始
                    tag_matched = self._try_match_tag(
                        chunk, i, MEMORY_OPEN_TAG
                    )
                    if tag_matched:
                        # 先输出 buffer 中累积的正常文本
                        if self._buffer:
                            output_parts.append(self._buffer)
                            self._buffer = ""
                        i += len(MEMORY_OPEN_TAG)
                        self._state = self._STATE_INSIDE_FENCE
                        self._fence_depth += 1
                        continue
                    else:
                        # 也可能是关闭标签（嵌套场景）
                        tag_matched_close = self._try_match_tag(
                            chunk, i, MEMORY_CLOSE_TAG
                        )
                        if tag_matched_close and self._fence_depth > 0:
                            if self._buffer:
                                output_parts.append(self._buffer)
                                self._buffer = ""
                            i += len(MEMORY_CLOSE_TAG)
                            self._fence_depth -= 1
                            if self._fence_depth == 0:
                                self._state = self._STATE_NORMAL
                            continue

                # 普通字符：检查是否是部分标签开头
                if ch == "<" and self._could_be_tag_start(chunk, i):
                    # 可能是一个被 chunk 边界切分的标签，先缓冲
                    self._buffer += ch
                    self._state = self._STATE_INSIDE_OPEN
                    self._open_index = 1
                    i += 1
                    continue

                output_parts.append(ch)
                i += 1

            elif self._state == self._STATE_INSIDE_OPEN:
                # 累积可能形成标签的文本
                self._buffer += ch
                self._open_index += 1
                i += 1

                # 检查是否完全匹配打开标签
                if self._buffer.endswith(MEMORY_OPEN_TAG):
                    # 是完整的打开标签
                    self._buffer = ""
                    self._state = self._STATE_INSIDE_FENCE
                    self._fence_depth += 1
                    self._open_index = 0
                elif not self._could_be_partial_tag(self._buffer, MEMORY_OPEN_TAG):
                    # 不是标签，回退为普通文本
                    output_parts.append(self._buffer)
                    self._buffer = ""
                    self._state = self._STATE_NORMAL
                    self._open_index = 0

            elif self._state == self._STATE_INSIDE_FENCE:
                # 在围栏内，寻找 </memory-context>
                if ch == "<":
                    tag_matched = self._try_match_tag(
                        chunk, i, MEMORY_CLOSE_TAG
                    )
                    if tag_matched:
                        i += len(MEMORY_CLOSE_TAG)
                        self._fence_depth -= 1
                        if self._fence_depth == 0:
                            self._state = self._STATE_NORMAL
                        continue
                    # 检查嵌套打开
                    tag_matched_open = self._try_match_tag(
                        chunk, i, MEMORY_OPEN_TAG
                    )
                    if tag_matched_open:
                        i += len(MEMORY_OPEN_TAG)
                        self._fence_depth += 1
                        continue

                # 检查部分关闭标签
                if ch == "<" and self._could_be_partial_tag(
                    chunk[i:], MEMORY_CLOSE_TAG
                ):
                    self._buffer = ch
                    self._state = self._STATE_INSIDE_CLOSE
                    self._close_index = 1
                    i += 1
                    continue

                i += 1  # 在围栏内，丢弃所有内容

            elif self._state == self._STATE_INSIDE_CLOSE:
                self._buffer += ch
                self._close_index += 1
                i += 1

                if self._buffer.endswith(MEMORY_CLOSE_TAG):
                    self._buffer = ""
                    self._fence_depth -= 1
                    if self._fence_depth == 0:
                        self._state = self._STATE_NORMAL
                    else:
                        self._state = self._STATE_INSIDE_FENCE
                    self._close_index = 0
                elif not self._could_be_partial_tag(self._buffer, MEMORY_CLOSE_TAG):
                    # 不是关闭标签，回到围栏内状态
                    self._buffer = ""
                    self._state = self._STATE_INSIDE_FENCE
                    self._close_index = 0

        return "".join(output_parts)

    def flush(self) -> str:
        """流结束时的清理：输出 buffer 中残留的正常文本。

        Returns:
            残留文本。如果没有未完成的缓冲则返回空字符串。
        """
        if self._state == self._STATE_NORMAL and not self._buffer:
            return ""
        if self._state == self._STATE_INSIDE_OPEN:
            # 未完成的标签开头，按普通文本输出
            result = self._buffer
            self._buffer = ""
            self._state = self._STATE_NORMAL
            return result
        if self._state == self._STATE_INSIDE_FENCE:
            # 围栏未闭合，可能是截断，丢弃
            self._state = self._STATE_NORMAL
            return ""
        if self._state == self._STATE_INSIDE_CLOSE:
            # 未完成的关闭标签，丢弃在围栏内
            self._state = self._STATE_NORMAL
            self._buffer = ""
            return ""
        result = self._buffer
        self._buffer = ""
        self._state = self._STATE_NORMAL
        return result

    def reset(self) -> None:
        """重置状态机，准备处理新的流。"""
        self._state = self._STATE_NORMAL
        self._buffer = ""
        self._open_index = 0
        self._close_index = 0
        self._fence_depth = 0

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _try_match_tag(text: str, start: int, tag: str) -> bool:
        """检查 text 从 start 位置开始是否完全匹配 tag。"""
        end = start + len(tag)
        if end > len(text):
            return False
        return text[start:end] == tag

    @staticmethod
    def _could_be_tag_start(text: str, pos: int) -> bool:
        """检查 pos 处是否可能是标签开头（'<' 后跟字母或 '/'）。"""
        if pos + 1 >= len(text):
            return True  # 可能是被截断的标签
        next_ch = text[pos + 1]
        return next_ch.isalpha() or next_ch == "/"

    @staticmethod
    def _could_be_partial_tag(buffer: str, tag: str) -> bool:
        """检查 buffer 是否可能是 tag 的前缀部分。"""
        return tag.startswith(buffer) and len(buffer) < len(tag)


class MemoryManager:
    """记忆编排器 —— 管理 MemoryStore + 零或多个 MemoryProvider。

    单例模式（模块级实例），负责：
    - 在系统提示词中注入记忆上下文
    - 每轮对话前通过所有 Provider 进行预取
    - 每轮对话后异步同步到所有 Provider
    - 管理 Provider 生命周期

    Usage::

        manager = MemoryManager(home_dir=Path("~/.devai"))
        manager.load()                              # 加载 MemoryStore
        manager.add_provider(NativeVectorProvider())  # 添加可选 Provider
        system_prompt = manager.build_system_prompt()  # 获取系统提示词

        # 每轮对话
        context = await manager.prefetch_all(user_input)
        # ... LLM 调用 ...
        await manager.sync_all(user_input, assistant_response)

        # 关闭
        await manager.shutdown()
    """

    def __init__(self, home_dir: Path) -> None:
        self._home_dir = Path(home_dir)
        self._store = MemoryStore(
            home_dir=self._memory_dir,
        )
        self._providers: list[MemoryProvider] = []
        self._executor: Optional[ThreadPoolExecutor] = None
        self._lock = threading.Lock()
        self._initialized = False
        self._shutting_down = False

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------

    @property
    def store(self) -> MemoryStore:
        """底层的 MemoryStore 实例。"""
        return self._store

    @property
    def memory_dir(self) -> Path:
        """记忆存储目录。"""
        return self._memory_dir

    @property
    def _memory_dir(self) -> Path:
        return self._home_dir / "memory"

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def load(self) -> None:
        """加载 MemoryStore 从磁盘。"""
        self._store.load_from_disk()
        self._initialized = True
        logger.info("MemoryManager: MemoryStore 已从 %s 加载", self._memory_dir)

    def add_provider(self, provider: MemoryProvider) -> None:
        """注册一个外部 MemoryProvider。

        Args:
            provider: 实现了 MemoryProvider 接口的实例。
        """
        self._providers.append(provider)
        logger.info(
            "MemoryManager: 已注册 Provider %s", type(provider).__name__
        )

    def build_system_prompt(self) -> str:
        """构建包含记忆上下文的系统提示词。

        Returns:
            带有 ``<memory-context>`` 围栏的系统提示词文本。
            内容来自 MemoryStore 的快照。
        """
        if not self._initialized:
            self.load()

        prompt_parts: list[str] = []

        # 静态 Provider 块（会话级冻結）
        # 注意：此处为同步构造；异步 Provider 的 system_prompt_block
        # 应在 initialize 阶段预取并缓存。
        for provider in self._providers:
            try:
                # 使用缓存的系统提示词块
                cached = getattr(provider, "_cached_system_prompt_block", None)
                if cached:
                    prompt_parts.append(cached)
            except Exception:
                logger.debug("获取 Provider 系统提示词块时出错", exc_info=True)

        # MemoryStore 快照
        snapshot = self._store.get_snapshot()
        if snapshot:
            prompt_parts.append(snapshot)

        return "\n".join(prompt_parts)

    async def prefetch_all(self, query: str) -> str:
        """通过所有 Provider，根据用户输入预取相关记忆上下文。

        Args:
            query: 当前用户输入。

        Returns:
            所有 Provider 返回的合并记忆上下文，以 ``<memory-context>`` 围栏包裹。
        """
        if not query.strip():
            return ""

        contexts: list[str] = []
        for provider in self._providers:
            try:
                ctx = await provider.prefetch(query)
                if ctx and ctx.strip():
                    contexts.append(ctx.strip())
            except Exception:
                logger.warning(
                    "MemoryManager: Provider %s prefetch 失败",
                    type(provider).__name__,
                    exc_info=True,
                )

        if not contexts:
            return ""

        combined = "\n".join(contexts)
        return f"{MEMORY_OPEN_TAG}\n{combined}\n{MEMORY_CLOSE_TAG}"

    async def sync_all(self, user_msg: str, asst_msg: str) -> None:
        """异步同步本轮对话到所有外部 Provider。

        所有同步操作在后台线程池中执行，不阻塞主循环。

        Args:
            user_msg: 本轮用户消息。
            asst_msg: 本轮助手回复。
        """
        if not self._providers:
            return

        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="devai-mem-sync"
            )

        for provider in self._providers:
            try:
                self._executor.submit(
                    self._run_sync, provider, user_msg, asst_msg
                )
            except Exception:
                logger.warning(
                    "MemoryManager: 提交同步任务失败 (%s)",
                    type(provider).__name__,
                    exc_info=True,
                )

    async def initialize_providers(self) -> None:
        """初始化所有已注册的 Provider。

        在 Agent 启动时调用，用于连接数据库、加载模型等。
        同时缓存各 Provider 的 system_prompt_block。
        """
        for provider in self._providers:
            try:
                await provider.initialize()
                # 缓存系统提示词块
                block = await provider.system_prompt_block()
                setattr(provider, "_cached_system_prompt_block", block)
                logger.info(
                    "MemoryManager: Provider %s 已初始化",
                    type(provider).__name__,
                )
            except Exception:
                logger.error(
                    "MemoryManager: Provider %s 初始化失败",
                    type(provider).__name__,
                    exc_info=True,
                )

    async def get_all_tool_schemas(self) -> list[dict[str, Any]]:
        """收集所有 Provider 暴露的工具 schema。

        Returns:
            合并的工具 schema 列表。
        """
        schemas: list[dict[str, Any]] = []
        for provider in self._providers:
            try:
                provider_schemas = await provider.get_tool_schemas()
                schemas.extend(provider_schemas)
            except Exception:
                logger.warning(
                    "MemoryManager: 获取 Provider %s 工具 schema 失败",
                    type(provider).__name__,
                    exc_info=True,
                )
        return schemas

    async def handle_tool_call(
        self, tool_name: str, args: dict[str, Any]
    ) -> Optional[str]:
        """将工具调用分派到能够处理的 Provider。

        Args:
            tool_name: 工具名称。
            args: 工具参数。

        Returns:
            工具执行结果，如果没有 Provider 认领则返回 ``None``。
        """
        for provider in self._providers:
            try:
                result = await provider.handle_tool_call(tool_name, args)
                if result:
                    return result
            except NotImplementedError:
                continue
            except Exception:
                logger.warning(
                    "MemoryManager: Provider %s 处理工具调用 %s 失败",
                    type(provider).__name__,
                    tool_name,
                    exc_info=True,
                )
        return None

    async def shutdown(self) -> None:
        """优雅关闭所有 Provider 和后台线程池。"""
        if self._shutting_down:
            return
        self._shutting_down = True

        logger.info("MemoryManager: 正在关闭...")

        # 关闭所有 Provider
        for provider in self._providers:
            try:
                await provider.shutdown()
                logger.debug(
                    "MemoryManager: Provider %s 已关闭",
                    type(provider).__name__,
                )
            except Exception:
                logger.warning(
                    "MemoryManager: Provider %s 关闭时出错",
                    type(provider).__name__,
                    exc_info=True,
                )

        # 关闭线程池
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None

        # 写回 MemoryStore
        try:
            self._store.save_to_disk()
            logger.info("MemoryManager: MemoryStore 已保存到磁盘")
        except Exception:
            logger.warning("MemoryManager: MemoryStore 保存失败", exc_info=True)

        self._initialized = False
        logger.info("MemoryManager: 已完全关闭")

    # ------------------------------------------------------------------
    # 静态工具方法
    # ------------------------------------------------------------------

    @staticmethod
    def strip_memory_context(text: str) -> str:
        """从文本中移除所有 ``<memory-context>...</memory-context>`` 围栏块。

        Args:
            text: 可能包含记忆围栏的文本。

        Returns:
            剥离围栏后的文本。
        """
        return _FENCE_RE.sub("", text).strip()

    @staticmethod
    def strip_skill_scaffold(text: str) -> str:
        """从文本中移除技能脚手架标签。

        Args:
            text: 可能包含 ``<skill>...</skill>`` 标签的文本。

        Returns:
            剥离脚手架后的文本。
        """
        return _SKILL_SCAFFOLD_RE.sub("", text).strip()

    @staticmethod
    def new_scrubber() -> StreamingContextScrubber:
        """创建一个新的流式擦洗器实例。

        Returns:
            ``StreamingContextScrubber`` 实例。
        """
        return StreamingContextScrubber()

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _run_sync(self, provider: MemoryProvider, user_msg: str, asst_msg: str) -> None:
        """在线程池中运行的同步包装器。"""
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(provider.sync_turn(user_msg, asst_msg))
            finally:
                loop.close()
        except Exception:
            logger.debug(
                "MemoryManager: Provider %s 后台同步失败",
                type(provider).__name__,
                exc_info=True,
            )
