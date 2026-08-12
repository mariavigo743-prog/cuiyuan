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
import json
import logging
import os
import threading
from typing import Any, Optional

from devai.tools.mcp import MCPClient
from devai.utils import cfg_get, get_devai_home, load_config

logger = logging.getLogger(__name__)

# 懒加载单例（避免 import 时连接）
_client: Optional[MCPClient] = None
_client_lock = threading.Lock()
_connect_task: Optional[asyncio.Task] = None

# 启用开关文件名：<devai_home>/mcp_enabled.json
ENABLED_FILE = "mcp_enabled.json"


def _enabled_file() -> Any:
    """mcp_enabled.json 的路径（与 config.yaml 同目录）。"""
    return get_devai_home() / ENABLED_FILE


def _enabled_server_map() -> Optional[dict[str, bool]]:
    """读取 MCP 启用开关。

    Returns:
        ``{server: bool}``（文件存在时），或 ``None``（文件缺失/为空 dict
        → 全部启用，向后兼容存量安装）。
    """
    try:
        path = _enabled_file()
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data:
            return None
        return {str(k): bool(v) for k, v in data.items()}
    except (json.JSONDecodeError, OSError):
        return None


def save_enabled_map(enabled: dict[str, bool]) -> None:
    """把启用开关写回 mcp_enabled.json（保留现有键）。"""
    path = _enabled_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(enabled, ensure_ascii=False, indent=2)
    from devai.utils import atomic_replace

    atomic_replace(path, content + "\n")


def _load_servers_config() -> dict:
    """从 config.yaml 读取 mcp.servers，再按启用开关过滤。"""
    config = load_config()
    servers = cfg_get(config, "mcp.servers", {})
    if not isinstance(servers, dict):
        return {}
    enabled_map = _enabled_server_map()
    if enabled_map is None:
        return servers  # 无开关 → 全部启用（向后兼容）
    return {name: cfg for name, cfg in servers.items() if enabled_map.get(name)}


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


def _ensure_persisted_path() -> None:
    """把注册表持久化的 User + Machine PATH 合并进进程环境。

    根因：服务进程可能是 cua-driver 等命令**安装之前**启动的，其
    ``os.environ["PATH"]`` 是旧的；注册表已更新但进程环境不刷新 →
    ``subprocess.Popen(["cua-driver", ...])`` 抛 FileNotFoundError →
    连接失败、工具不加载。检测（_command_available）用注册表回退能
    找到，但实际 spawn 用的是进程 PATH，造成"检测可用但连不上"。

    幂等：只追加缺失目录；Windows 专属，非 Windows 直接跳过。
    """
    if os.name != "nt":
        return
    try:
        from devai.api.routes.cua import _persisted_paths
    except Exception:
        return
    current = os.environ.get("PATH", "")
    current_set = {p for p in current.split(os.pathsep) if p}
    additions = [p for p in _persisted_paths() if p and p not in current_set]
    if additions:
        os.environ["PATH"] = os.pathsep.join([*additions, current])
        logger.info("已合并 %d 个注册表 PATH 目录到进程环境（MCP spawn 可用）", len(additions))


async def ensure_connected() -> None:
    """确保 MCP 服务器已连接（幂等）。"""
    _ensure_persisted_path()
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


# MCP 失败返回形状的启发式判定：MCPClient 层不抛异常，失败以字符串/字典体现。
_MCP_FAILURE_MARKERS = ("error calling mcp tool", "[mcp error]", '"iserror": true', '"iserror": true')


def _is_mcp_failure(result: str) -> bool:
    """MCP 调用结果是否失败（返回值形状判定，因为 MCPClient 从不抛异常）。"""
    if not result:
        return True
    lower = result.lower()
    return any(marker in lower for marker in _MCP_FAILURE_MARKERS)


async def call_mcp_tool(full_name: str, args: dict) -> str:
    """调用 MCP 工具（转发到客户端）。

    熔断保护：MCP 服务器连续失败时快速失败，不真调客户端。
    MCP 失败不抛异常（MCPClient 捕获并返回字符串），因此用返回值形状判定。
    """
    from devai.agent.circuit_breaker import CircuitOpenError, get_breaker

    _mcp_breaker = get_breaker("mcp")
    try:
        _mcp_breaker.before_call()
    except CircuitOpenError as e:
        logger.warning("MCP 熔断，跳过调用 %s: %s", full_name, e)
        return json.dumps({"error": f"MCP 服务熔断保护中，请稍后再试。{e}"}, ensure_ascii=False)

    client = get_mcp_client()
    if client is None:
        return '{"error": "MCP 未配置"}'
    await ensure_connected()
    result = await client.call_tool(full_name, args)
    if _is_mcp_failure(result):
        _mcp_breaker.record_failure()
    else:
        _mcp_breaker.record_success()
    return result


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


async def reset() -> None:
    """热重载入口：断开全部 MCP + 清空客户端单例。

    下一次 ``get_mcp_client()`` / ``refresh_tools_with_mcp()`` 会用新的
    ``mcp_enabled.json`` 过滤结果重建连接。启用/禁用切换后调用。
    """
    await shutdown()


def get_active_tool_map() -> dict[str, Any]:
    """返回当前已连接 MCP 客户端的工具映射（只读，不触发连接）。

    Returns:
        ``{full_name: (server_name, tool_def)}``，未连接时为空 dict。
    """
    client = _client
    if client is None:
        return {}
    return dict(getattr(client, "_tool_map", {}))
