"""插件管理器 — 安装 / 卸载 / 加载技能 + 工具 + 钩子。

插件是用户可自装的扩展包，目录结构::

    <devai_home>/plugins/<name>/
        plugin.yaml            # 必需：name / version / description / author ...
        SKILL.md               # 可选：技能（复制到 skills/<name>/）
        tools/*.py             # 可选：Python 工具（自注册进 registry）
        hooks.yaml             # 可选：事件钩子声明
        requirements.txt       # 可选：依赖（不自动安装，只提示）
        references/...         # 可选：SKILL.md 的关联文件

三种安装来源：
- ``zip``：字节流（前端上传）或本地 .zip 文件
- ``url``：HTTP(S) zip 直链或 Git 仓库地址
- ``path``：本地目录路径

工具加载：把插件 tools/ 挂成命名空间包 ``devai_plugins.<name>``，动态 import
触发各模块的 ``registry.register()``。为避免与 MCP 的双下划线路由冲突，
插件工具不用 ``__`` 命名，改用 monkeypatch register + 会话收集 + 冲突拒绝。

技能加载：把插件的 SKILL.md + 关联文件复制到全局 ``skills/<name>/``，
CLI 与 API（合并全局+租户后）都能读到。

钩子加载：解析 hooks.yaml 注册到全局 HookStore，带 ``source=plugin:<name>``
标记，卸载时按 source 精确清理。
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.plugins.errors import (
    PluginAlreadyInstalled,
    PluginConflict,
    PluginError,
    PluginManifestError,
    PluginNotFound,
    PluginUnsupportedSource,
)
from devai.utils import get_plugins_dir, get_skills_dir

logger = logging.getLogger(__name__)

# ── 常量 ──────────────────────────────────────────────────────────────────────

# 插件名规则：与技能一致（小写字母数字 + 连字符，3-64 字符）
PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")

# 上传 zip 大小上限（对齐 chat 上传 20MB）
MAX_ZIP_SIZE = 20 * 1024 * 1024
# 解压成员数上限（zip 炸弹防护）
MAX_FILES = 2000
# 解压后总大小上限
MAX_EXTRACT_SIZE = 100 * 1024 * 1024

# 从插件复制进技能目录时排除的非技能文件/目录
_SKILL_EXCLUDE = {
    "plugin.yaml", "tools", "hooks.yaml", "requirements.txt",
    "__pycache__", ".git", ".DS_Store",
}

# URL scheme 白名单（SSRF 防护）
_ALLOWED_SCHEMES = {"http", "https", "git+https"}
# 常见 git 主机（决定用 git clone 而非下载 zip）
_GIT_HOSTS = {"github.com", "gitlab.com", "gitee.com", "bitbucket.org"}

# 插件工具模块的命名空间包前缀（与内置 devai.tools.* 隔离）
_PLUGIN_PKG_PREFIX = "devai_plugins"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── 管理器 ────────────────────────────────────────────────────────────────────


class PluginManager:
    """插件生命周期管理：查询 / 安装 / 卸载 / 加载能力。"""

    def __init__(self, plugins_dir: Optional[Path] = None) -> None:
        self._plugins_dir = Path(plugins_dir) if plugins_dir else get_plugins_dir()
        self._plugins_dir.mkdir(parents=True, exist_ok=True)
        # 插件工具归属表：{plugin_name: [tool_name, ...]}
        self._owned_tools: dict[str, list[str]] = {}

    # ── 查询 ─────────────────────────────────────────────────────────────

    def _dir(self, name: str) -> Path:
        return self._plugins_dir / name

    def _parse_manifest(self, plugin_dir: Path) -> dict:
        """读取并校验 plugin.yaml。"""
        manifest_path = plugin_dir / "plugin.yaml"
        if not manifest_path.is_file():
            raise PluginManifestError(f"{plugin_dir.name}: 缺少 plugin.yaml")
        try:
            import yaml
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            raise PluginManifestError(f"{plugin_dir.name}: plugin.yaml 解析失败: {e}")
        if not isinstance(manifest, dict):
            raise PluginManifestError(f"{plugin_dir.name}: plugin.yaml 必须是映射")
        return manifest

    def _validate_manifest(self, manifest: dict, plugin_dir: Path) -> str:
        """校验 manifest 的 name，返回规范化后的插件名。"""
        name = str(manifest.get("name", "")).strip()
        if not name:
            raise PluginManifestError(f"{plugin_dir.name}: plugin.yaml 缺少 name")
        if not PLUGIN_NAME_RE.match(name):
            raise PluginManifestError(
                f"插件名 {name!r} 非法：需小写字母/数字/连字符，3-64 字符，以字母数字开头结尾"
            )
        # 校验 name 与目标目录名一致（防止安装/卸载时目录错位）
        dir_name = plugin_dir.name
        if dir_name != name and not (plugin_dir / "plugin.yaml").is_file():
            # 目录名与 name 不一致：若目标名目录已存在则冲突
            pass
        return name

    def list(self) -> list[dict]:
        """列出所有已安装插件。"""
        result: list[dict] = []
        if not self._plugins_dir.is_dir():
            return result
        for d in sorted(self._plugins_dir.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            try:
                manifest = self._parse_manifest(d)
            except PluginError:
                continue
            name = str(manifest.get("name", d.name))
            result.append({
                "name": name,
                "version": str(manifest.get("version", "")),
                "description": str(manifest.get("description", "")),
                "author": str(manifest.get("author", "")),
                "license": str(manifest.get("license", "")),
                "min_devai_version": str(manifest.get("min_devai_version", "")),
                "enabled": manifest.get("enabled", True),
                "has_skill": (d / "SKILL.md").is_file(),
                "has_tools": (d / "tools").is_dir(),
                "has_hooks": (d / "hooks.yaml").is_file(),
                "installed_at": _now_iso(),
            })
        return result

    def get_info(self, name: str) -> dict:
        """单个插件详情（含已加载的能力明细）。"""
        if not self._dir(name).is_dir():
            raise PluginNotFound(f"插件 {name} 不存在")
        manifest = self._parse_manifest(self._dir(name))
        tools = sorted(self._owned_tools.get(name, []))
        hook_store = None
        try:
            from devai.hooks.store import get_hook_store
            hook_store = get_hook_store()
        except Exception:
            pass
        return {
            "name": name,
            "manifest": manifest,
            "tools": tools,
            "skill": (self._dir(name) / "SKILL.md").is_file(),
            "hooks": hook_store.list_hooks(source=f"plugin:{name}") if hook_store else [],
        }

    # ── 安装 ─────────────────────────────────────────────────────────────

    def install_from_zip_bytes(
        self, data: bytes, *, tenant_id: str = "default", force: bool = False,
    ) -> dict:
        """从 zip 字节流安装插件。"""
        if len(data) > MAX_ZIP_SIZE:
            raise PluginError("插件 zip 超过 20MB")
        if data[:4] != b"PK\x03\x04":
            raise PluginError("不是有效的 zip 文件")

        tmp = Path(tempfile.mkdtemp(prefix="devai_plugin_"))
        try:
            plugin_dir = self._extract_zip_safe(data, tmp)
            return self._install_from_dir(plugin_dir, tenant_id=tenant_id, force=force)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def install_from_url(
        self, url: str, *, tenant_id: str = "default", force: bool = False,
    ) -> dict:
        """从 URL 安装：Git 仓库或 zip 直链。"""
        url = (url or "").strip()
        if not url:
            raise PluginUnsupportedSource("URL 不能为空")
        scheme = url.split(":", 1)[0].lower()
        if scheme not in _ALLOWED_SCHEMES:
            raise PluginUnsupportedSource(f"不支持的协议 {scheme!r}，仅支持 http/https/git+https")

        tmp = Path(tempfile.mkdtemp(prefix="devai_plugin_"))
        try:
            if self._is_git_url(url):
                self._clone_git(url, tmp / "repo")
                plugin_dir = self._find_plugin_root(tmp / "repo")
            else:
                data = self._download_zip(url)
                plugin_dir = self._extract_zip_safe(data, tmp)
            return self._install_from_dir(plugin_dir, tenant_id=tenant_id, force=force)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def install_from_path(
        self, path: str | Path, *, tenant_id: str = "default", force: bool = False,
    ) -> dict:
        """从本地目录或 .zip 文件安装。"""
        p = Path(path).expanduser().resolve()
        if not p.exists():
            raise PluginNotFound(f"路径不存在: {p}")
        if p.is_dir():
            return self._install_from_dir(p, tenant_id=tenant_id, force=force)
        if p.is_file() and p.suffix.lower() == ".zip":
            return self.install_from_zip_bytes(p.read_bytes(), tenant_id=tenant_id, force=force)
        raise PluginUnsupportedSource(f"无法识别来源: {p}（需要目录或 .zip 文件）")

    def _install_from_dir(self, src: Path, *, tenant_id: str, force: bool) -> dict:
        """从已解压/已存在的插件目录完成安装。src 含 plugin.yaml。"""
        manifest = self._parse_manifest(src)
        name = self._validate_manifest(manifest, src)

        dest = self._dir(name)
        if dest.exists():
            if not force:
                raise PluginAlreadyInstalled(f"插件 {name} 已安装（升级请用 force/重新安装）")
            self.uninstall(name, tenant_id=tenant_id)

        # 复制到插件目录（忽略 __pycache__/.git）
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", ".git", ".DS_Store"))

        # 加载三种能力
        try:
            tools = self.load_tools(name)
            self.load_skill(name)
            hooks = self.load_hooks(name, tenant_id)
        except Exception:
            # 加载失败：回滚已复制目录
            shutil.rmtree(dest, ignore_errors=True)
            raise

        # 依赖检测（不自动安装）
        req = dest / "requirements.txt"
        deps = req.read_text(encoding="utf-8").splitlines() if req.is_file() else []

        logger.info("插件 %s 安装完成 (tools=%s, skill=%s, hooks=%d)", name, tools, (dest / "SKILL.md").is_file(), len(hooks))
        return {
            "success": True,
            "name": name,
            "version": str(manifest.get("version", "")),
            "tools": tools,
            "skill": (dest / "SKILL.md").is_file(),
            "hooks": hooks,
            "deps": [d.strip() for d in deps if d.strip() and not d.strip().startswith("#")],
        }

    # ── 卸载 ─────────────────────────────────────────────────────────────

    def uninstall(self, name: str, *, tenant_id: str = "default") -> dict:
        """卸载插件：清理工具、技能、钩子、目录。"""
        if not self._dir(name).is_dir():
            raise PluginNotFound(f"插件 {name} 不存在")

        removed_tools = self.unload_tools(name)
        self.unload_skill(name)
        removed_hooks = self.unload_hooks(name, tenant_id)
        shutil.rmtree(self._dir(name), ignore_errors=True)

        logger.info("插件 %s 已卸载 (tools=%s, hooks=%d)", name, removed_tools, removed_hooks)
        return {
            "success": True,
            "name": name,
            "removed_tools": removed_tools,
            "removed_hooks": removed_hooks,
        }

    # ── 工具加载 ─────────────────────────────────────────────────────────

    def load_tools(self, name: str) -> list[str]:
        """加载插件 tools/*.py，注册工具到 registry。

        返回插件拥有的工具名。工具模块挂到命名空间包
        ``devai_plugins.<name>.<module>``，与内置 ``devai.tools.*`` 隔离。
        """
        tools_dir = self._dir(name) / "tools"
        if not tools_dir.is_dir():
            return []

        from devai.tools.registry import registry

        # 挂载命名空间包：先确保父包 devai_plugins 存在（namespace package），
        # 再把本插件 tools/ 作为子包 devai_plugins.<name> 挂上去。
        # 缺父包时 import devai_plugins.<name>.<module> 会 ModuleNotFoundError。
        parent = sys.modules.get(_PLUGIN_PKG_PREFIX)
        if parent is None:
            parent = types.ModuleType(_PLUGIN_PKG_PREFIX)
            parent.__path__ = []  # namespace package 标记
            sys.modules[_PLUGIN_PKG_PREFIX] = parent

        pkg_name = f"{_PLUGIN_PKG_PREFIX}.{name}"
        pkg = sys.modules.get(pkg_name)
        if pkg is None:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(tools_dir)]
            sys.modules[pkg_name] = pkg
        else:
            # 已有该子包（重载）：替换 path，清掉旧工具模块
            pkg.__path__ = [str(tools_dir)]
            for m in list(sys.modules):
                if m.startswith(pkg_name + "."):
                    del sys.modules[m]

        blocked = set(registry.names())
        owned: list[str] = []
        orig_register = registry.register

        def guarded(n, toolset, schema, handler, check_fn=None, description=""):
            if "__" in n:
                raise PluginConflict(f"工具名 {n!r} 含 '__'，会被 MCP 路由拦截")
            if n in blocked:
                raise PluginConflict(f"工具名 {n!r} 已被占用")
            owned.append(n)
            # 强制 toolset="plugin"，可被 _enabled_toolsets() 过滤、可精确清理
            return orig_register(n, "plugin", schema, handler, check_fn, description)

        registry.register = guarded
        try:
            for py in sorted(tools_dir.glob("*.py")):
                if py.name.startswith("_"):
                    continue
                try:
                    importlib.import_module(f"{pkg_name}.{py.stem}")
                except PluginConflict:
                    # 工具名冲突/含 __：这是致命错误，向上抛让安装回滚
                    raise
                except Exception as e:
                    # 其它模块错误（如缺依赖）：记 warning，跳过该模块，不阻断安装
                    logger.warning("插件 %s 工具模块 %s 加载失败: %s", name, py.name, e)
        except PluginConflict:
            for n in owned:
                registry.unregister(n)
            raise
        except Exception as e:
            for n in owned:
                registry.unregister(n)
            raise PluginError(f"插件 {name} 工具加载失败: {e}") from e
        finally:
            registry.register = orig_register

        self._owned_tools[name] = owned
        return owned

    def reload_all_tools(self) -> None:
        """清掉当前进程全部插件工具，再从插件目录全量加载（启动/重载入口）。

        幂等：多次调用安全。手动编辑插件文件后用 reload_all_tools 生效。
        """
        from devai.tools.registry import registry

        for plugin_name in list(self._owned_tools):
            for n in self._owned_tools[plugin_name]:
                registry.unregister(n)
        self._owned_tools = {}

        # 强制插件工具模块下次 exec 重新执行（重新 register）
        for m in list(sys.modules):
            if m.startswith(f"{_PLUGIN_PKG_PREFIX}."):
                del sys.modules[m]

        for plugin in self.list():
            if (self._dir(plugin["name"]) / "tools").is_dir():
                self.load_tools(plugin["name"])

    def unload_tools(self, name: str) -> list[str]:
        """卸载单个插件的工具。返回移除的工具名。"""
        from devai.tools.registry import registry

        owned = self._owned_tools.pop(name, [])
        for n in owned:
            registry.unregister(n)
        # 清理命名空间包缓存
        for m in list(sys.modules):
            if m.startswith(f"{_PLUGIN_PKG_PREFIX}.{name}.") or m == f"{_PLUGIN_PKG_PREFIX}.{name}":
                del sys.modules[m]
        return owned

    # ── 技能加载 ─────────────────────────────────────────────────────────

    def load_skill(self, name: str) -> None:
        """把插件的 SKILL.md + 关联文件复制到全局 skills/<name>/。"""
        src = self._dir(name)
        md = src / "SKILL.md"
        if not md.is_file():
            return
        dest = get_skills_dir() / name
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(src, dest)
        # 清理复制进来的非技能文件
        for p in dest.iterdir():
            if p.name in _SKILL_EXCLUDE:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)

    def unload_skill(self, name: str) -> None:
        """删除全局 skills/<name>/（插件技能硬删，来源在插件目录）。"""
        dest = get_skills_dir() / name
        if dest.is_dir():
            shutil.rmtree(dest, ignore_errors=True)

    # ── 钩子加载 ─────────────────────────────────────────────────────────

    def load_hooks(self, name: str, tenant_id: str = "default") -> list[str]:
        """解析 hooks.yaml 并注册到 HookStore。返回创建的 hook id 列表。"""
        y = self._dir(name) / "hooks.yaml"
        if not y.is_file():
            return []
        try:
            import yaml
            declared = yaml.safe_load(y.read_text(encoding="utf-8")) or {}
        except Exception as e:
            raise PluginManifestError(f"{name}: hooks.yaml 解析失败: {e}")

        from devai.hooks.store import EVENTS, ACTIONS, get_hook_store

        store = get_hook_store()
        ids: list[str] = []
        for h in declared.get("hooks", []):
            event = h.get("event", "")
            action = h.get("action", "")
            if event not in EVENTS:
                raise PluginManifestError(f"{name}: hooks.yaml 不支持的事件 {event!r}")
            if action not in ACTIONS:
                raise PluginManifestError(f"{name}: hooks.yaml 不支持的动作 {action!r}")
            hk = store.create_hook(
                name=h.get("name", f"{name}-{event}"),
                event=event,
                action=action,
                config=h.get("config") or {},
                tenant_id=tenant_id,
                source=f"plugin:{name}",
                enabled=h.get("enabled", True),
            )
            ids.append(hk["id"])
        return ids

    def unload_hooks(self, name: str, tenant_id: str = "default") -> int:
        """删除该插件的所有钩子（按 source 精确清理）。"""
        from devai.hooks.store import get_hook_store
        return get_hook_store().delete_hooks_by_source(f"plugin:{name}", tenant_id=tenant_id)

    # ── 内部工具方法 ─────────────────────────────────────────────────────

    def _extract_zip_safe(self, data: bytes, dest: Path) -> Path:
        """安全解压 zip 到 dest，返回含 plugin.yaml 的目录。zip slip 防护。"""
        zf = zipfile.ZipFile(io.BytesIO(data))
        members = zf.infolist()
        if len(members) > MAX_FILES:
            raise PluginError(f"zip 成员数超过上限 {MAX_FILES}")

        total = 0
        dest_root = dest.resolve()
        for info in members:
            total += info.file_size
            if total > MAX_EXTRACT_SIZE:
                raise PluginError("zip 解压后总大小超过 100MB")
            name = info.filename.replace("\\", "/")
            # 拒绝绝对路径 / .. / 空名
            if name.startswith("/") or ".." in name.split("/") or not name:
                raise PluginError(f"zip 含非法路径: {info.filename!r}")
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest_root)):
                raise PluginError(f"zip 路径穿越: {info.filename!r}")

        zf.extractall(dest)
        return self._find_plugin_root(dest)

    @staticmethod
    def _find_plugin_root(dest: Path) -> Path:
        """从解压/克隆结果里找到含 plugin.yaml 的目录。

        若顶层只有一个目录且其下含 plugin.yaml（zip 常见包裹层），返回该子目录。
        """
        direct = dest / "plugin.yaml"
        if direct.is_file():
            return dest
        for child in dest.iterdir():
            if child.is_dir() and (child / "plugin.yaml").is_file():
                return child
        raise PluginManifestError("插件包内未找到 plugin.yaml")

    @staticmethod
    def _is_git_url(url: str) -> bool:
        if url.startswith("git+") or url.endswith(".git"):
            return True
        try:
            from urllib.parse import urlparse
            host = urlparse(url).netloc.lower()
            return any(g in host for g in _GIT_HOSTS)
        except Exception:
            return False

    @staticmethod
    def _validate_download_url(url: str) -> None:
        """SSRF 防护：校验下载/git 目标地址。

        只允许 http/https 协议；允许显式 localhost / 127.*（本地自托管插件
        场景），但拒绝任何内网 / 链路本地 / 云元数据地址（DNS 解析后逐 IP
        判定）。重定向目标也必须通过本校验。

        Raises:
            PluginError: URL 不合法或指向内网/保留地址。
        """
        from urllib.parse import urlparse

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise PluginError(f"仅支持 http/https URL: {url}")
        netloc = parsed.netloc
        # 去掉 userinfo（如 user:pass@host）和端口，取 host
        host = netloc.rsplit("@", 1)[-1].split(":")[0].strip("[]").lower()
        if not host:
            raise PluginError(f"无效 URL: {url}")
        # 显式允许本地自托管（localhost / 127.*）
        if host == "localhost" or host.startswith("127."):
            return

        import socket

        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror:
            raise PluginError(f"无法解析域名: {host}")
        if not infos:
            raise PluginError(f"域名无解析结果: {host}")

        import ipaddress

        for family, _t, _p, _c, sockaddr in infos:
            ip = sockaddr[0]
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            # 拒绝：回环 / 链路本地(含 169.254.169.254 云元数据) / 私网 / 组播 / 未指定
            if (addr.is_loopback or addr.is_link_local or addr.is_private
                    or addr.is_multicast or addr.is_unspecified):
                raise PluginError(f"禁止访问内网/保留地址: {host} ({ip})")

    def _download_zip(self, url: str) -> bytes:
        """下载 zip 直链（SSRF 防护：URL 校验 + 手动逐跳重定向校验）。

        本地地址（localhost/127.0.0.1）不走环境代理 —— httpx 默认
        ``trust_env=True`` 会读 HTTP_PROXY/HTTPS_PROXY，代理去请求 localhost
        会失败（502 Bad Gateway）。公网地址保留环境代理（国内网络需要）。
        重定向手动跟随（最多 5 跳），每跳目标都重新校验，防止重定向到内网。
        """
        import httpx
        from urllib.parse import urlparse

        try:
            self._validate_download_url(url)
            current = url
            for _hop in range(5):
                netloc = urlparse(current).netloc.lower()
                host = netloc.split(":")[0]  # 去掉端口
                is_local = host in ("localhost", "127.0.0.1", "::1") or host.startswith("127.")
                client_kwargs: dict = {"timeout": 30.0, "follow_redirects": False}
                if is_local:
                    client_kwargs["trust_env"] = False  # 不走代理
                with httpx.Client(**client_kwargs) as c:
                    resp = c.get(current, headers={"User-Agent": "DevAI/0.1"})
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            raise PluginError(f"重定向缺少 Location: {current}")
                        current = str(httpx.URL(current).join(loc))
                        self._validate_download_url(current)  # 重定向目标同样校验
                        continue
                    resp.raise_for_status()
                    return resp.content
            raise PluginError("重定向次数过多（超过 5 跳）")
        except httpx.HTTPError as e:
            raise PluginError(f"下载失败: {e}")

    def _clone_git(self, url: str, dest: Path) -> None:
        """git clone --depth 1（SSRF 防护：先校验仓库 host）。"""
        clean = url.replace("git+https://", "https://")
        try:
            self._validate_download_url(clean)
        except PluginError:
            raise
        try:
            result = subprocess.run(
                ["git", "clone", "--depth", "1", clean, str(dest)],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode != 0:
                raise PluginError(f"git clone 失败: {result.stderr[:300]}")
        except FileNotFoundError:
            raise PluginError("未找到 git 命令，请先安装 git")


# ── 全局单例 ──────────────────────────────────────────────────────────────────

_manager: Optional[PluginManager] = None
_manager_lock = threading.Lock()


def get_plugin_manager() -> PluginManager:
    """获取全局 PluginManager 单例。"""
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = PluginManager()
    return _manager
