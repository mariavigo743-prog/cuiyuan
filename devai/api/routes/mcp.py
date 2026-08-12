"""MCP 服务器管理 API — 前端"MCP 服务"页面。

提供：
- ``GET /mcp/status`` — 列出 config.yaml 配置的所有 MCP 服务器，
  每个含启用状态 / 命令可用性 / 当前连接状态
- ``PUT /mcp/enabled`` — 切换某服务器启用/禁用，持久化到
  ``<devai_home>/mcp_enabled.json``，并热重载（不重启即可生效）

**为什么需要启用开关**：config.yaml 的 ``mcp.servers`` 定义的服务器在启动时
全部连接（可能拖慢启动、暴露不想要的工具）。用户可在前端逐台开关，
未启用的服务器不连接、其工具不进入 agent 工具集。
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from devai.api.deps import get_current_user
from devai.tools import mcp_manager
from devai.utils import cfg_get, load_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mcp", tags=["mcp"])


def _all_configured_servers() -> dict[str, dict[str, Any]]:
    """config.yaml 里配置的全部服务器（含禁用项，供前端开启）。"""
    config = load_config()
    servers = cfg_get(config, "mcp.servers", {})
    if not isinstance(servers, dict):
        return {}
    return dict(servers)


def _command_available(command: str) -> bool:
    """stdio 命令是否可解析（不执行）。

    - 含路径分隔符 → 检查文件存在（或可 which）
    - 裸命令名 → shutil.which（Windows 下含 PATHEXT）
    - http/sse 传输 → 无需本地命令
    """
    if not command:
        return False
    if os.sep in command or (os.altsep and os.altsep in command):
        p = Path(command).expanduser()
        if p.is_file():
            return True
        # 带扩展名但路径不存在 → 交给 which 兜底
        return shutil.which(command) is not None
    # 裸命令名：进程 PATH → 注册表持久化 PATH（覆盖"安装后服务未重启"的旧 PATH，
    # 与 cua.py 的 _find_driver_command 三层检测保持一致，避免两处状态矛盾）
    if shutil.which(command):
        return True
    try:
        from devai.api.routes.cua import _persisted_paths, _which_in

        if _which_in(_persisted_paths(), command):
            return True
    except Exception:
        pass
    return False


def _server_status(name: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """组装单个服务器的状态。"""
    transport = str(cfg.get("transport", "stdio"))
    command = str(cfg.get("command", ""))
    args = cfg.get("args", []) or []
    enabled_map = mcp_manager._enabled_server_map()
    enabled = True if enabled_map is None else bool(enabled_map.get(name))

    # 当前连接状态（只读检查，不触发连接）
    tool_map = mcp_manager.get_active_tool_map()
    prefix = f"{name}."
    connected_tools = sum(1 for k in tool_map if k.startswith(prefix))

    return {
        "name": name,
        "enabled": enabled,
        "transport": transport,
        "command": command,
        "args": args if isinstance(args, list) else [args],
        "available": _command_available(command) if transport in ("stdio", "command") else True,
        "connected": connected_tools > 0,
        "connected_tools": connected_tools,
    }


@router.get("/status", summary="列出 MCP 服务器状态")
async def mcp_status(user: dict = Depends(get_current_user)):
    """列出所有 MCP 服务器（含禁用项）及启用/可用/连接状态。"""
    servers = _all_configured_servers()
    statuses = [_server_status(name, cfg) for name, cfg in servers.items()]
    tool_map = mcp_manager.get_active_tool_map()
    return {
        "servers": statuses,
        "configured_count": len(statuses),
        "enabled_count": sum(1 for s in statuses if s["enabled"]),
        "active_tool_count": len(tool_map),
    }


class MCPEnabledRequest(BaseModel):
    name: str
    enabled: bool


@router.put("/enabled", summary="切换 MCP 服务器启用/禁用（热重载）")
async def mcp_set_enabled(body: MCPEnabledRequest, user: dict = Depends(get_current_user)):
    """启用/禁用某服务器，持久化到 mcp_enabled.json，并热重载工具集。"""
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")

    configured = _all_configured_servers()
    if name not in configured:
        raise HTTPException(status_code=404, detail=f"服务器 '{name}' 未在 config.yaml 中配置")

    # 1. 持久化（保留其他服务器原值）
    enabled_map = dict(mcp_manager._enabled_server_map() or {})
    enabled_map[name] = bool(body.enabled)
    mcp_manager.save_enabled_map(enabled_map)

    # 2. 热重载：断开重连 + 重建工具集（rebuild 清空旧 MCP 工具，
    #    refresh 用过滤后的服务器重新合并）
    from devai.api.execution import rebuild_tools, refresh_tools_with_mcp

    import asyncio

    try:
        await mcp_manager.reset()
        rebuild_tools()
        try:
            await asyncio.wait_for(refresh_tools_with_mcp(), timeout=60)
        except asyncio.TimeoutError:
            logger.warning("MCP 热重载超时（60s），工具集可能不完整")
        except Exception:
            logger.debug("MCP 热重载合并失败（无 MCP 配置时正常）", exc_info=True)
    except Exception:
        logger.exception("MCP 热重载失败")

    return {
        "ok": True,
        "name": name,
        "enabled": bool(body.enabled),
        "reloaded": True,
    }
