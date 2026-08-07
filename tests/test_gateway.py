"""Gateway 消息管道测试 — 适配器事件队列 → _handle_message 桥接。

关键修复点：runner._adapter_message_loop 对非 CLI 平台原本只是 sleep 占位，
飞书 WebSocket 收到的事件从未进入 agent 处理。修复后消费适配器的
``_event_queue`` 并把事件送入 ``_handle_message``。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_message_loop_consumes_event_queue(monkeypatch):
    """适配器 _event_queue 中的事件被消费并送入 _handle_message。"""
    from devai.gateway.runner import GatewayRunner
    from devai.gateway.config import GatewayConfig, PlatformConfig
    from devai.platforms.base import MessageEvent

    # 假适配器：带 _event_queue（模拟飞书 WebSocket 事件通道）。
    # asyncio.Queue 必须在运行中的事件循环里创建，否则绑定错 loop。
    class FakeAdapter:
        def __init__(self):
            self._event_queue: asyncio.Queue = asyncio.Queue()
            self.config = {}
            self._connected = True

        async def connect(self) -> bool:
            return True

        async def disconnect(self) -> None:
            pass

        async def send_message(self, target, content, reply_to=None):
            return type("SR", (), {"success": True})()

    cfg = GatewayConfig(platforms=[PlatformConfig(platform="fake", enabled=True)])
    runner = GatewayRunner(cfg)

    # 替换 _handle_message 为记录器
    received: list[MessageEvent] = []

    async def fake_handle(event):
        received.append(event)

    runner._handle_message = fake_handle  # type: ignore[method-assign]

    async def run():
        adapter = FakeAdapter()
        runner._adapters = {"fake": adapter}
        runner._running = True  # 模拟 start() 已运行（否则消息循环直接退出）
        # 放一个事件进队列
        evt = MessageEvent(
            text="你好飞书",
            platform="feishu",
            chat_id="oc_123",
            user_id="ou_123",
        )
        adapter._event_queue.put_nowait(evt)
        # 启动消息循环任务，跑一小段后取消
        task = asyncio.create_task(runner._adapter_message_loop("fake", adapter))
        await asyncio.sleep(0.3)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())

    assert len(received) == 1, "事件队列中的消息没有被送入 _handle_message"
    assert received[0].text == "你好飞书"
    assert received[0].platform == "feishu"


def test_cli_gateway_config_overrides_enabled():
    """命令行 --platforms 覆盖 config.yaml 的 enabled 状态。"""
    from devai.gateway.config import GatewayConfig, PlatformConfig

    # 模拟 config.yaml 里 feishu disabled、wecom disabled
    cfg = GatewayConfig(platforms=[
        PlatformConfig(platform="feishu", enabled=False),
        PlatformConfig(platform="wecom", enabled=False),
    ])
    enabled = ["feishu"]
    enabled_set = {p.strip().lower() for p in enabled}
    for pc in cfg.platforms:
        pc.enabled = pc.platform in enabled_set

    assert cfg.enabled_platforms() == [pc for pc in cfg.platforms if pc.platform == "feishu"]
    assert [p.platform for p in cfg.enabled_platforms()] == ["feishu"]


def test_feishu_paired_policy_no_crash(monkeypatch, tmp_path):
    """dm_policy=paired 时调用 PairingStore.is_approved（修复 is_paired 不存在）。"""
    from devai.platforms.feishu import FeishuAdapter

    adapter = FeishuAdapter({"app_id": "cli_x", "app_secret": "s", "dm_policy": "paired"})
    # 未授权用户应返回 False（PairingStore 为空），而不是抛 ImportError
    assert adapter._is_authorized("ou_unknown_user") is False
