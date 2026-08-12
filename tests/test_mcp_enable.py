"""MCP 启用/禁用机制测试 — 前端 MCP 管理页的后端支撑。

验证：
- _load_servers_config 按 mcp_enabled.json 过滤（缺失→全部；存在→只连 true）
- save_enabled_map 落盘
- GET /mcp/status 列出服务器状态
- PUT /mcp/enabled 切换 + 持久化 + 热重载
- 命令可用性检测
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.tools import mcp_manager  # noqa: E402

import devai.api.routes.mcp as mcp_mod  # noqa: E402
import devai.api.execution as exec_mod  # noqa: E402


def _config_with_servers(servers: dict) -> dict:
    return {"mcp": {"servers": servers}}


# ── 启用过滤逻辑 ────────────────────────────────────────────────────────────


def test_load_servers_all_when_no_enabled_file(monkeypatch, tmp_path):
    """无 mcp_enabled.json → 全部启用（向后兼容）。"""
    monkeypatch.setattr(mcp_manager, "get_devai_home", lambda: tmp_path)
    monkeypatch.setattr(
        mcp_manager, "load_config",
        lambda: _config_with_servers({"a": {"transport": "stdio"}, "b": {"transport": "stdio"}}),
    )
    assert set(mcp_manager._load_servers_config()) == {"a", "b"}


def test_load_servers_filters_by_enabled_file(monkeypatch, tmp_path):
    """mcp_enabled.json 只列 a → 只返回 a。"""
    (tmp_path / "mcp_enabled.json").write_text('{"a": true, "b": false}', encoding="utf-8")
    monkeypatch.setattr(mcp_manager, "get_devai_home", lambda: tmp_path)
    monkeypatch.setattr(
        mcp_manager, "load_config",
        lambda: _config_with_servers({"a": {}, "b": {}, "c": {}}),
    )
    assert set(mcp_manager._load_servers_config()) == {"a"}


def test_load_servers_disabled_excluded(monkeypatch, tmp_path):
    """全部 false → 不连接任何服务器。"""
    (tmp_path / "mcp_enabled.json").write_text('{"a": false}', encoding="utf-8")
    monkeypatch.setattr(mcp_manager, "get_devai_home", lambda: tmp_path)
    monkeypatch.setattr(
        mcp_manager, "load_config",
        lambda: _config_with_servers({"a": {}}),
    )
    assert set(mcp_manager._load_servers_config()) == set()


def test_enabled_map_empty_dict_means_all(monkeypatch, tmp_path):
    """空 dict → None（全部启用）。"""
    (tmp_path / "mcp_enabled.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mcp_manager, "get_devai_home", lambda: tmp_path)
    assert mcp_manager._enabled_server_map() is None


def test_save_enabled_map_writes_file(monkeypatch, tmp_path):
    """save_enabled_map 落盘到 mcp_enabled.json。"""
    monkeypatch.setattr(mcp_manager, "get_devai_home", lambda: tmp_path)
    mcp_manager.save_enabled_map({"a": True, "b": False})
    saved = json.loads((tmp_path / "mcp_enabled.json").read_text(encoding="utf-8"))
    assert saved == {"a": True, "b": False}


# ── 进程 PATH 合并（spawn 找到新装命令） ────────────────────────────────────


def test_ensure_persisted_path_merges_registry(monkeypatch):
    """_ensure_persisted_path 把注册表持久化 PATH 合并进进程 PATH（幂等）。"""
    monkeypatch.setattr(mcp_manager.os, "name", "nt")
    monkeypatch.setattr(
        "devai.api.routes.cua._persisted_paths",
        lambda: ["C:\\new\\bin", "C:\\SystemRoot"],
    )
    monkeypatch.setattr(mcp_manager.os.environ, "get", lambda k, d="": "C:\\old;%SystemRoot%" if k == "PATH" else d)
    mcp_manager._ensure_persisted_path()
    merged = mcp_manager.os.environ["PATH"]
    assert merged.startswith("C:\\new\\bin"), "新注册表目录应加在最前"
    assert "C:\\SystemRoot" in merged
    assert "C:\\old" in merged
    # 幂等：再跑一次不重复追加
    mcp_manager._ensure_persisted_path()
    assert merged.count("C:\\new\\bin") == 1


def test_ensure_persisted_path_non_windows_noop(monkeypatch):
    """非 Windows 平台不做合并。"""
    monkeypatch.setattr(mcp_manager.os, "name", "posix")
    orig = mcp_manager.os.environ.get("PATH", "")
    monkeypatch.setattr("devai.api.routes.cua._persisted_paths", lambda: ["/x/bin"])
    mcp_manager._ensure_persisted_path()
    assert mcp_manager.os.environ["PATH"] == orig


# ── 命令可用性 ──────────────────────────────────────────────────────────────


def test_command_available_path_and_bare(tmp_path, monkeypatch):
    """含路径的命令检查文件存在；裸命令走 which。"""
    exe = tmp_path / "cua-driver.exe"
    exe.write_bytes(b"")
    assert mcp_mod._command_available(str(exe)) is True
    assert mcp_mod._command_available(str(tmp_path / "missing.exe")) is False

    monkeypatch.setattr(mcp_mod.shutil, "which", lambda c: "C:/bin/npx.cmd")
    assert mcp_mod._command_available("npx") is True


def test_command_available_http_transport_true(monkeypatch):
    """http 传输无需本地命令 → available True。"""
    monkeypatch.setattr(mcp_manager, "_enabled_server_map", lambda: None)
    monkeypatch.setattr(mcp_manager, "get_active_tool_map", lambda: {})
    # transport=http 时跳过命令检测
    assert mcp_mod._server_status("http-server", {"transport": "http", "url": "https://x"})["available"] is True
    # stdio 且命令为空 → False
    assert mcp_mod._server_status("empty", {"transport": "stdio", "command": ""})["available"] is False


# ── API ─────────────────────────────────────────────────────────────────────


def test_status_endpoint(client, auth_headers, monkeypatch):
    """GET /mcp/status：列出服务器 + 状态字段。"""
    monkeypatch.setattr(
        mcp_mod, "_all_configured_servers",
        lambda: {"fs": {"transport": "stdio", "command": "npx", "args": ["-y", "x"]}},
    )
    monkeypatch.setattr(mcp_manager, "_enabled_server_map", lambda: {"fs": True})
    monkeypatch.setattr(mcp_manager, "get_active_tool_map", lambda: {"fs.read": ("fs", {})})
    monkeypatch.setattr(mcp_mod, "_command_available", lambda cmd: True)

    resp = client.get("/api/v1/mcp/status", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured_count"] == 1
    assert data["enabled_count"] == 1
    assert data["active_tool_count"] == 1
    s = data["servers"][0]
    assert s["name"] == "fs"
    assert s["enabled"] is True
    assert s["available"] is True
    assert s["connected"] is True
    assert s["connected_tools"] == 1


def test_set_enabled_persists_and_reloads(client, auth_headers, monkeypatch, tmp_path):
    """PUT /mcp/enabled：写盘 + 热重载（mock 掉真实 npx spawn）。"""
    monkeypatch.setattr(mcp_mod, "_all_configured_servers", lambda: {"fs": {"transport": "stdio"}})
    monkeypatch.setattr(mcp_manager, "get_devai_home", lambda: tmp_path)

    calls: list[str] = []

    async def fake_reset():
        calls.append("reset")

    async def fake_refresh():
        calls.append("refresh")
        return []

    monkeypatch.setattr(mcp_manager, "reset", fake_reset)
    monkeypatch.setattr(exec_mod, "rebuild_tools", lambda: [])
    monkeypatch.setattr(exec_mod, "refresh_tools_with_mcp", fake_refresh)

    resp = client.put("/api/v1/mcp/enabled", headers=auth_headers, json={"name": "fs", "enabled": False})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["enabled"] is False
    assert data["reloaded"] is True

    # 持久化
    saved = json.loads((tmp_path / "mcp_enabled.json").read_text(encoding="utf-8"))
    assert saved["fs"] is False
    assert "reset" in calls and "refresh" in calls, "应触发热重载"


def test_set_enabled_unknown_server_404(client, auth_headers, monkeypatch):
    """未配置的服务器名 → 404。"""
    monkeypatch.setattr(mcp_mod, "_all_configured_servers", lambda: {"fs": {}})
    resp = client.put("/api/v1/mcp/enabled", headers=auth_headers, json={"name": "nope", "enabled": True})
    assert resp.status_code == 404


def test_status_requires_auth(client):
    """未认证访问 /mcp/status → 401。"""
    resp = client.get("/api/v1/mcp/status")
    assert resp.status_code == 401
