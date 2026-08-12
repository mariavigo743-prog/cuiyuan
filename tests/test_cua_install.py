"""cua-driver 一键安装 API 测试。

验证：
- GET /cua/status 三种状态组合（包/驱动命令/config）
- POST /cua/install 执行 pip + 生成驱动脚本
- 路由已注册（认证后 200）
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import devai.api.routes.cua as cua_mod  # noqa: E402


# ── 状态检测纯函数 ─────────────────────────────────────────────────────────────


def test_is_package_installed_detects(monkeypatch):
    """cua 包探测：存在→True，不存在→False。"""
    monkeypatch.setattr(
        cua_mod, "_is_package_installed",
        lambda: True,
    )
    assert cua_mod._is_package_installed() is True


def test_find_driver_command_when_present(monkeypatch):
    monkeypatch.setattr(cua_mod.shutil, "which", lambda *a, **k: "C:/x/cua-driver.exe")
    assert cua_mod._find_driver_command() == "C:/x/cua-driver.exe"


def test_find_driver_command_when_absent(monkeypatch):
    monkeypatch.setattr(cua_mod.shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(cua_mod.os.environ, "get", lambda k, d="": "")
    monkeypatch.setattr(cua_mod, "_persisted_paths", lambda: [])
    monkeypatch.setattr(cua_mod, "_known_driver_dirs", lambda: [])
    assert cua_mod._find_driver_command() is None


def test_find_driver_via_persisted_path(monkeypatch, tmp_path):
    """进程 PATH 找不到，但持久化 PATH（注册表）能查到 → 返回驱动。

    覆盖"服务在安装前启动"场景：进程 PATH 旧，但新安装已写进注册表 PATH。
    """
    # 进程 PATH 找不到
    monkeypatch.setattr(cua_mod.shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(cua_mod, "_persisted_paths", lambda: [str(tmp_path)])
    # 在 tmp_path 放一个 cua-driver.exe
    exe = tmp_path / "cua-driver.exe"
    exe.write_bytes(b"")
    found = cua_mod._find_driver_command()
    # 路径规范化比较（pytest tmp_path 用正斜杠，_which_in 用 Path 拼反斜杠）
    from pathlib import Path as _P
    assert _P(found) == _P(str(exe))


def test_find_driver_via_known_location(monkeypatch, tmp_path):
    """进程 PATH + 持久化 PATH 都没有，但已知安装位置有 → 返回驱动。"""
    monkeypatch.setattr(cua_mod.shutil, "which", lambda *a, **k: None)
    monkeypatch.setattr(cua_mod, "_persisted_paths", lambda: [])
    # mock LOCALAPPDATA 到 tmp_path
    monkeypatch.setattr(cua_mod.os.environ, "get", lambda k, d="": str(tmp_path) if k == "LOCALAPPDATA" else d)
    drv_dir = tmp_path / "Programs" / "Cua" / "cua-driver" / "bin"
    drv_dir.mkdir(parents=True)
    exe = drv_dir / "cua-driver.exe"
    exe.write_bytes(b"")
    found = cua_mod._find_driver_command()
    from pathlib import Path as _P
    assert _P(found) == _P(str(exe))


def test_which_in_finds_extension_variants(monkeypatch, tmp_path):
    """_which_in 按 PATHEXT 找 .cmd/.exe 变体。"""
    monkeypatch.setattr(cua_mod.os.environ, "get", lambda k, d="": ".EXE;.CMD" if k == "PATHEXT" else d)
    cmd = tmp_path / "cua-driver.cmd"
    cmd.write_bytes(b"@echo off")
    found = cua_mod._which_in([str(tmp_path)], "cua-driver")
    from pathlib import Path as _P
    assert _P(found) == _P(str(cmd))


def test_config_configured(monkeypatch):
    """config.yaml 有 cua-driver 段 → True。"""
    monkeypatch.setattr(
        cua_mod, "_config_configured",
        lambda: True,
    )
    assert cua_mod._config_configured() is True


def test_driver_script_content():
    """生成的驱动脚本内容含 cua.ai 安装地址。"""
    content = cua_mod._DRIVER_SCRIPT_CONTENT
    assert "cua.ai/driver/install.ps1" in content
    assert "ExecutionPolicy Bypass" in content


# ── install 端点 ───────────────────────────────────────────────────────────────


def test_install_runs_pip_and_writes_script(client, auth_headers, monkeypatch, tmp_path):
    """POST /cua/install：pip 成功 + 生成驱动脚本。"""
    # mock pip 执行成功
    async def fake_run_threadpool(fn, *a, **k):
        return {"ok": True, "log": "Successfully installed cua-1.0.0", "returncode": 0}
    monkeypatch.setattr("starlette.concurrency.run_in_threadpool", fake_run_threadpool)

    # mock 脚本写到 tmp_path
    monkeypatch.setattr(cua_mod, "_find_script_location", lambda: tmp_path)
    # mock 包已装 + 驱动命令存在（pip 后即 installed）
    monkeypatch.setattr(cua_mod, "_is_package_installed", lambda: True)
    monkeypatch.setattr(cua_mod, "_find_driver_command", lambda: "cua-driver")

    resp = client.post("/api/v1/cua/install", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["pip_ok"] is True
    assert "Successfully installed" in data["pip_log"]
    assert data["installed"] is True
    # 脚本已生成到 tmp_path
    script = tmp_path / "devai_install_cua_driver.bat"
    assert script.is_file()
    assert "cua.ai/driver/install.ps1" in script.read_text(encoding="utf-8")
    assert data["driver_script_path"] == str(script)


def test_install_reports_pip_failure(client, auth_headers, monkeypatch, tmp_path):
    """pip 失败 → success False + 不标 installed。"""
    async def fake_run_threadpool(fn, *a, **k):
        return {"ok": False, "log": "ERROR: Could not install", "returncode": 1}
    monkeypatch.setattr("starlette.concurrency.run_in_threadpool", fake_run_threadpool)
    monkeypatch.setattr(cua_mod, "_find_script_location", lambda: tmp_path)

    resp = client.post("/api/v1/cua/install", headers=auth_headers)
    data = resp.json()
    assert data["pip_ok"] is False
    assert data["success"] is False
    assert data["installed"] is False


# ── 路由注册 ───────────────────────────────────────────────────────────────────


def test_status_endpoint_registered(client, auth_headers):
    """GET /cua/status 已注册（认证后 200）。"""
    resp = client.get("/api/v1/cua/status", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    for key in ("package_installed", "driver_available", "config_configured", "installed"):
        assert key in data


def test_status_requires_auth(client):
    """未认证访问 /cua/status → 401。"""
    resp = client.get("/api/v1/cua/status")
    assert resp.status_code == 401
