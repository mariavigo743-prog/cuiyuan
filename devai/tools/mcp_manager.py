"""MCP 客户端管理 — 懒加载单例，集成到工具执行。

从 config.yaml 的 ``mcp.servers`` 读取服务器配置，启动时连接，
把发现的工具合并到 agent 工具集，供 ``_execute_tool`` 路由调用。

配置示例 (config.yaml)::

    mcp:
      servers:
        filesystem:
          transport: stdio
          command: npx
          args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
        remote:
          transport: http
          url: "https://example.com/mcp"
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Optional

from devai.tools.mcp import MCPClient
from devai.utils import cfg_get, load_config

logger = logging.getLogger(__name__)

# 懒加载单例（避免 import 时连接）
_client: Optional[MCPClient] = None
_client_lock = threading.Lock()
_connect_task: Optional[asyncio.Task] = None


def _load_servers_config() -> dict:
    """从 config.yaml 读取 mcp.servers 配置。"""
    config = load_config()
    servers = cfg_get(config, "mcp.servers", {})
    if not isinstance(servers, dict):
        return {}
    return servers


def get_mcp_client() -> Optional[MCPClient]:
    """获取 MCP 客户端单例（懒创建 + 异步连接）。"""
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            servers = _load_servers_config()
            if not servers:
                logger.info("未配置 MCP 服务器（config.yaml 的 mcp.servers 为空）")
                return None
            _client = MCPClient(servers)
    return _client


async def ensure_connected() -> None:
    """确保 MCP 服务器已连接（幂等）。"""
    client = get_mcp_client()
    if client is None or client._tool_map:
        return
    try:
        await client.connect_all()
    except Exception as exc:
        logger.warning("MCP 连接失败: %s", exc)


async def get_mcp_tool_definitions() -> list[dict]:
    """返回 MCP 工具的 OpenAI 定义（连接后调用）。"""
    client = get_mcp_client()
    if client is None:
        return []
    await ensure_connected()
    return client.get_tool_definitions()


async def call_mcp_tool(full_name: str, args: dict) -> str:
    """调用 MCP 工具（转发到客户端）。"""
    client = get_mcp_client()
    if client is None:
        return '{"error": "MCP 未配置"}'
    await ensure_connected()
    return await client.call_tool(full_name, args)


def is_mcp_tool_name(name: str) -> bool:
    """判断工具名是否为 MCP 工具（server.tool 格式）。"""
    return "." in name


async def shutdown() -> None:
    """断开所有 MCP 连接（应用关闭时调用）。"""
    global _client, _connect_task
    if _client is not None:
        try:
            await _client.disconnect_all()
        except Exception:
            logger.debug("MCP 断开异常", exc_info=True)
    _client = None
    _connect_task = None
