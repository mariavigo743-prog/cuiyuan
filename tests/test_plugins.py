"""插件系统测试：安装 / 工具注册 / 技能 / 钩子 / 卸载 / 安全防护。"""

from __future__ import annotations

import io
import zipfile

import pytest

from devai.plugins.errors import (
    PluginConflict,
    PluginManifestError,
    PluginNotFound,
    PluginUnsupportedSource,
)
from devai.plugins.manager import get_plugin_manager
from devai.tools.registry import registry
from devai.utils import get_plugins_dir, get_skills_dir


def make_plugin_zip() -> bytes:
    """构造最小插件包：plugin.yaml + SKILL.md + tools/sum_tool.py + hooks.yaml。"""
    buf = io.BytesIO()
    files = {
        "plugin.yaml": (
            "name: mycalc\nversion: 1.0.0\ndescription: 双数加法\n"
            "author: test\nlicense: MIT\nmin_devai_version: 0.1.0\n"
        ),
        "SKILL.md": (
            "---\nname: mycalc\ndescription: 双数加法专家\ncategory: coding\n---\n"
            "# Calculator\n使用 mycalc_sum 工具。\n"
        ),
        "tools/sum_tool.py": (
            "from devai.tools.registry import registry\n"
            "def _sum(args, agent=None):\n"
            "    return {'success': True, 'sum': args.get('a', 0) + args.get('b', 0)}\n"
            "registry.register('mycalc_sum', 'plugin', "
            "{'name':'mycalc_sum','description':'整数相加','parameters':"
            "{'type':'object','properties':{'a':{'type':'integer'},'b':{'type':'integer'}},"
            "'required':['a','b']}}, _sum)\n"
        ),
        "hooks.yaml": (
            "hooks:\n  - name: calc-notify\n    event: chat.end\n    action: log\n"
            "    config:\n      path: ~/.devai/hooks.log\n"
        ),
        "requirements.txt": "requests==2.31.0\n",
    }
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arc, data in files.items():
            zf.writestr(arc, data)
    return buf.getvalue()


@pytest.fixture()
def plugin_mgr():
    """清理插件环境，返回管理器。"""
    mgr = get_plugin_manager()
    for p in mgr.list():
        try:
            mgr.uninstall(p["name"])
        except PluginNotFound:
            pass
    registry.clear()
    # 重建内置工具（插件加载依赖 registry 快照）
    from devai.api.execution import _build_tool_definitions
    _build_tool_definitions()
    yield mgr
    for p in mgr.list():
        try:
            mgr.uninstall(p["name"])
        except PluginNotFound:
            pass
    registry.clear()


def test_install_lifecycle(plugin_mgr):
    """完整生命周期：安装 → 工具/技能/钩子生效 → 卸载清理。"""
    mgr = plugin_mgr

    # 安装
    result = mgr.install_from_zip_bytes(make_plugin_zip())
    assert result["success"] is True
    assert result["name"] == "mycalc"
    assert result["tools"] == ["mycalc_sum"]
    assert result["skill"] is True
    assert len(result["hooks"]) == 1
    assert "requests==2.31.0" in result["deps"]

    # 工具注册进 registry 且可执行（模拟 API 层 rebuild_tools 同步全局 TOOLS）
    assert "mycalc_sum" in registry.names()
    from devai.api.execution import TOOLS, _execute_tool, rebuild_tools
    rebuild_tools()
    assert any(d.get("function", {}).get("name") == "mycalc_sum" for d in TOOLS)

    import asyncio
    out = asyncio.run(_execute_tool("mycalc_sum", {"a": 2, "b": 3}))
    assert '"sum": 5' in out

    # 技能复制到全局目录
    assert (get_skills_dir() / "mycalc" / "SKILL.md").is_file()

    # 钩子带 source 标记
    from devai.hooks.store import get_hook_store
    store = get_hook_store()
    plugin_hooks = [h for h in store.list_hooks("default") if h.get("source") == "plugin:mycalc"]
    assert len(plugin_hooks) == 1

    # 重复安装 → PluginAlreadyInstalled
    from devai.plugins.errors import PluginAlreadyInstalled
    with pytest.raises(PluginAlreadyInstalled):
        mgr.install_from_zip_bytes(make_plugin_zip())

    # 卸载
    un = mgr.uninstall("mycalc")
    assert un["removed_tools"] == ["mycalc_sum"]
    assert un["removed_hooks"] == 1
    assert "mycalc_sum" not in registry.names()
    assert not (get_skills_dir() / "mycalc").exists()
    assert not (get_plugins_dir() / "mycalc").exists()
    assert not [h for h in store.list_hooks("default") if h.get("source") == "plugin:mycalc"]


def test_zip_slip_rejected(plugin_mgr):
    """zip 路径穿越必须拒绝。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.py", "print('evil')\n")
        zf.writestr("plugin.yaml", "name: evil\n")
    with pytest.raises(Exception):
        plugin_mgr.install_from_zip_bytes(buf.getvalue())


def test_url_scheme_ssrf(plugin_mgr):
    """URL 安装拒绝非 http/https/git+https scheme。"""
    with pytest.raises(PluginUnsupportedSource):
        plugin_mgr.install_from_url("file:///etc/passwd")


def test_manifest_missing(plugin_mgr):
    """缺 plugin.yaml 的 zip 拒绝安装。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("README.md", "no manifest")
    with pytest.raises(PluginManifestError):
        plugin_mgr.install_from_zip_bytes(buf.getvalue())


def test_bad_plugin_name(plugin_mgr):
    """非法插件名拒绝安装。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.yaml", "name: Bad Name!\n")
        zf.writestr("SKILL.md", "# x\n")
    with pytest.raises(PluginManifestError):
        plugin_mgr.install_from_zip_bytes(buf.getvalue())


def test_tool_name_conflict(plugin_mgr):
    """插件工具名与既有工具冲突时报 PluginConflict。"""
    # 先注册一个同名内置工具
    registry.register(
        "taken_name", "core",
        {"name": "taken_name", "description": "existing", "parameters": {"type": "object", "properties": {}}},
        lambda args: "x",
    )
    buf = io.BytesIO()
    files = {
        "plugin.yaml": "name: conflictplug\n",
        "tools/conflict.py": (
            "from devai.tools.registry import registry\n"
            "def _h(args): return 'x'\n"
            "registry.register('taken_name', 'plugin', "
            "{'name':'taken_name','description':'dup','parameters':{'type':'object','properties':{}}}, _h)\n"
        ),
    }
    with zipfile.ZipFile(buf, "w") as zf:
        for arc, data in files.items():
            zf.writestr(arc, data)
    with pytest.raises(PluginConflict):
        plugin_mgr.install_from_zip_bytes(buf.getvalue())


def test_double_underscore_rejected(plugin_mgr):
    """插件工具名含 __ 会被 MCP 路由拦截，必须拒绝。"""
    buf = io.BytesIO()
    files = {
        "plugin.yaml": "name: dupdump\n",
        "tools/bad.py": (
            "from devai.tools.registry import registry\n"
            "def _h(args): return 'x'\n"
            "registry.register('bad__tool', 'plugin', "
            "{'name':'bad__tool','description':'bad','parameters':{'type':'object','properties':{}}}, _h)\n"
        ),
    }
    with zipfile.ZipFile(buf, "w") as zf:
        for arc, data in files.items():
            zf.writestr(arc, data)
    with pytest.raises(PluginConflict):
        plugin_mgr.install_from_zip_bytes(buf.getvalue())


def test_reload_all_tools_idempotent(plugin_mgr):
    """reload_all_tools 幂等，多次调用不重复注册。"""
    mgr = plugin_mgr
    mgr.install_from_zip_bytes(make_plugin_zip())
    count_before = len(registry.names())
    mgr.reload_all_tools()
    count_after = len(registry.names())
    assert count_before == count_after
    assert "mycalc_sum" in registry.names()
