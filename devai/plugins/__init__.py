"""插件系统 — 技能 + Python 工具 + 钩子的一体化扩展包。

用户可自装插件：一个目录（或 zip 包）含 ``plugin.yaml`` 清单 + 可选
``SKILL.md``（技能）+ 可选 ``tools/*.py``（Python 工具，注册进 agent 工具集）
+ 可选 ``hooks.yaml``（事件钩子）。安装到 ``<devai_home>/plugins/<name>/``。
"""

from devai.plugins.manager import (
    PluginManager,
    get_plugin_manager,
)

__all__ = ["PluginManager", "get_plugin_manager"]
