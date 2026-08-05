"""CLI 平台适配器。

本地命令行界面 — 最基础的平台。
直接从 stdin 读取用户输入，向 stdout 写入 Agent 回复。
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Optional

from rich.console import Console
from rich.markdown import Markdown

from devai.platforms.base import BasePlatformAdapter, MessageEvent, SendResult

logger = logging.getLogger(__name__)

console = Console()


class CLIAdapter(BasePlatformAdapter):
    """CLI 平台适配器。

    直接读写标准输入输出，提供最基础的本地交互。
    支持多行消息读取和 Markdown 渲染输出。

    Usage::

        adapter = CLIAdapter({})
        await adapter.connect()
        event = await adapter.read_message()
        if event:
            await adapter.send_message(event.chat_id, "Hello!")
        await adapter.disconnect()
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._input_task: Optional[asyncio.Task] = None
        self._message_queue: asyncio.Queue[Optional[MessageEvent]] = asyncio.Queue()
        self._running = False

    # ── 连接管理 ──────────────────────────────────────────────

    async def connect(self) -> bool:
        """初始化 CLI 平台 — 启动异步输入读取。"""
        if self._connected:
            return True

        self._running = True
        self._connected = True
        logger.debug("CLI adapter connected")
        return True

    async def disconnect(self) -> None:
        """断开连接 — 停止输入读取循环。"""
        if not self._connected:
            return

        self._running = False
        self._connected = False

        # Signal the input queue to unblock any waiting readers
        try:
            self._message_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

        if self._input_task and not self._input_task.done():
            self._input_task.cancel()
            try:
                await self._input_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._input_task = None

        logger.debug("CLI adapter disconnected")

    # ── 消息发送 ──────────────────────────────────────────────

    async def send_message(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """向 CLI 输出一条消息。

        使用 rich.Markdown 渲染输出以提供良好的终端阅读体验。
        """
        try:
            if not content.strip():
                return SendResult(success=True, message_id=None)

            # Write a blank line before the response for visual separation
            sys.stdout.write("\n")
            sys.stdout.flush()

            # Render as Markdown
            md = Markdown(content.strip(), code_theme="monokai")
            console.print(md)

            # Flush to ensure output is visible immediately
            sys.stdout.flush()

            return SendResult(success=True, message_id=None)
        except Exception as exc:
            logger.error("CLI send_message failed: %s", exc)
            return SendResult(
                success=False,
                error=str(exc),
                error_kind="transient",
            )

    async def send_image(
        self, target: str, url: str, caption: str = ""
    ) -> SendResult:
        """CLI 不支持图片显示，输出文本链接。"""
        sys.stdout.write(f"\n[图片] {url}")
        if caption:
            sys.stdout.write(f"\n  {caption}")
        sys.stdout.write("\n")
        sys.stdout.flush()
        return SendResult(success=True)

    async def send_typing_indicator(self, target: str) -> None:
        """CLI 显示思考中的指示器。"""
        # In CLI mode, we don't show a separate typing indicator
        # — the spinner is handled by the Live display in cli.py
        pass

    async def get_user_info(self, target: str) -> dict:
        """返回本地用户信息。"""
        import getpass
        return {
            "chat_id": "cli-local",
            "name": getpass.getuser(),
            "type": "cli",
        }

    # ── 消息读取 ──────────────────────────────────────────────

    async def read_message(self) -> Optional[MessageEvent]:
        """从 stdin 异步读取一条用户消息。

        在后台启动输入读取任务，每次调用返回队列中的下一条消息。

        Returns:
            MessageEvent 或 None（如果队列已关闭）。
        """
        if self._input_task is None:
            self._input_task = asyncio.create_task(self._read_loop())

        return await self._message_queue.get()

    async def _read_loop(self) -> None:
        """后台循环：从 stdin 读取用户输入并放入队列。"""
        loop = asyncio.get_event_loop()

        try:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.styles import Style

            style = Style.from_dict({"prompt": "bold cyan"})
            pt_session = PromptSession(style=style)
            use_pt = True
        except ImportError:
            use_pt = False
            pt_session = None

        while self._running:
            try:
                if use_pt and pt_session is not None:
                    line = await loop.run_in_executor(
                        None,
                        lambda: pt_session.prompt([("class:prompt", "devai> ")]),
                    )
                else:
                    line = await loop.run_in_executor(
                        None,
                        lambda: sys.stdin.readline(),
                    )

                if not line:
                    # EOF
                    await self._message_queue.put(None)
                    break

                line = line.strip()
                if line:
                    event = MessageEvent(
                        text=line,
                        platform="cli",
                        chat_id="cli-local",
                        chat_type="dm",
                        user_id="cli-user",
                    )
                    await self._message_queue.put(event)

            except (EOFError, KeyboardInterrupt):
                await self._message_queue.put(None)
                break
            except Exception as exc:
                logger.warning("CLI input read error: %s", exc)
                continue

    # ── 便捷方法 ──────────────────────────────────────────────

    async def prompt(self, message: str = "") -> Optional[str]:
        """向用户显示一条提示并等待单行输入。

        Args:
            message: 可选的提示文本。

        Returns:
            用户输入的字符串，或 EOF 时返回 None。
        """
        if message:
            await self.send_message("", message)

        event = await self.read_message()
        if event is None:
            return None
        return event.text
