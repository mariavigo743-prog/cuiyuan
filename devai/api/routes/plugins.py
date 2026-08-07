"""插件 API — 安装 / 列出 / 详情 / 卸载 / 重载。

插件是用户自装的扩展包（技能 + Python 工具 + 钩子），全局资源：
- 工具 / 技能对所有租户可见（个人自托管部署的预期行为）
- 钩子按当前安装租户注册 / 清理

三种安装来源：
- ``zip``：multipart 上传 file（zip 字节流）
- ``url``：JSON body {source_type:"url", url} — zip 直链或 Git 仓库
- ``path``：JSON body {source_type:"path", path} — 服务器本地目录
  （默认禁用，需 ``DEVAI_PLUGIN_LOCAL_PATH_ALLOWED=1`` 才开放，避免被
  认证 API 用来读任意本地目录）
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Request, status

from devai.api.deps import get_current_user
from devai.plugins.errors import (
    PluginAlreadyInstalled,
    PluginConflict,
    PluginError,
    PluginManifestError,
    PluginNotFound,
    PluginUnsupportedSource,
)
from devai.plugins.manager import get_plugin_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/plugins", tags=["plugins"])

# 上传 zip 大小上限（对齐 chat 上传 20MB）
MAX_ZIP_SIZE = 20 * 1024 * 1024


def _map_error(exc: Exception) -> HTTPException:
    """把插件异常映射到 HTTP 状态码。"""
    if isinstance(exc, PluginAlreadyInstalled):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, PluginConflict):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, PluginNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, (PluginManifestError, PluginUnsupportedSource)):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    if isinstance(exc, PluginError):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))


async def _hot_reload_tools() -> None:
    """插件安装/卸载后重建全局 TOOLS 并重合并 MCP。

    rebuild_tools 是同步（快），refresh_tools_with_mcp 是 async（连接 MCP）。
    在 async handler 里直接 await 即可，不在已有事件循环里 asyncio.run。
    """
    try:
        from devai.api.execution import rebuild_tools, refresh_tools_with_mcp
        rebuild_tools()
        try:
            await refresh_tools_with_mcp()
        except Exception:
            logger.debug("安装后重合并 MCP 失败（无 MCP 配置时正常）", exc_info=True)
    except Exception:
        logger.exception("插件安装后工具热加载失败")


# ── 端点 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出已安装插件")
async def list_plugins(user: dict = Depends(get_current_user)):
    """列出所有已安装插件（全局资源）。"""
    mgr = get_plugin_manager()
    plugins = mgr.list()
    return {"plugins": plugins, "total": len(plugins)}


@router.get("/{name}", summary="插件详情")
async def plugin_detail(name: str, user: dict = Depends(get_current_user)):
    """获取插件详情（manifest + 已加载工具/技能/钩子）。"""
    mgr = get_plugin_manager()
    try:
        info = mgr.get_info(name)
    except PluginError as e:
        raise _map_error(e)
    return info


@router.post("/install", status_code=status.HTTP_201_CREATED, summary="安装插件")
async def install_plugin(request: Request, user: dict = Depends(get_current_user)):
    """安装插件。支持三种来源：
    - multipart 上传 ``file``（zip）
    - JSON ``{source_type:"url", url}``
    - JSON ``{source_type:"path", path}``（需 DEVAI_PLUGIN_LOCAL_PATH_ALLOWED=1）
    """
    mgr = get_plugin_manager()
    tenant_id: str = user["tenant_id"]
    ctype = request.headers.get("content-type", "").lower()

    from starlette.concurrency import run_in_threadpool

    try:
        if "multipart/form-data" in ctype:
            form = await request.form()
            f = form.get("file")
            if f is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "multipart 上传需要 file 字段（zip）")
            data = await f.read()
            if len(data) > MAX_ZIP_SIZE:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "插件 zip 超过 20MB")
            # 同步安装调用丢线程池：阻塞的 zip 解压/文件复制不卡事件循环
            result = await run_in_threadpool(mgr.install_from_zip_bytes, data, tenant_id=tenant_id)
        else:
            try:
                body = await request.json()
            except Exception:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "请求体必须是 JSON")
            source_type = str(body.get("source_type", "")).lower()
            if source_type == "url":
                url = str(body.get("url", "") or "")
                result = await run_in_threadpool(
                    mgr.install_from_url, url, tenant_id=tenant_id, force=bool(body.get("force")),
                )
            elif source_type == "path":
                if not os.environ.get("DEVAI_PLUGIN_LOCAL_PATH_ALLOWED") in ("1", "true", "yes"):
                    raise HTTPException(
                        status.HTTP_403_FORBIDDEN,
                        "API 安装本地路径已禁用；CLI 请用 `devai plugin install <path>`，"
                        "或设 DEVAI_PLUGIN_LOCAL_PATH_ALLOWED=1 开放",
                    )
                path = str(body.get("path", "") or "")
                result = await run_in_threadpool(
                    mgr.install_from_path, path, tenant_id=tenant_id, force=bool(body.get("force")),
                )
            else:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "source_type 必须是 url/path（zip 用 multipart 上传）")
    except PluginError as e:
        raise _map_error(e)

    await _hot_reload_tools()
    logger.info("用户 %s 安装插件 %s", user["user_id"], result["name"])
    return result


@router.delete("/{name}", summary="卸载插件")
async def uninstall_plugin(name: str, user: dict = Depends(get_current_user)):
    """卸载插件（清理技能、工具、钩子、目录）。"""
    from starlette.concurrency import run_in_threadpool

    mgr = get_plugin_manager()
    tenant_id: str = user["tenant_id"]
    try:
        result = await run_in_threadpool(mgr.uninstall, name, tenant_id=tenant_id)
    except PluginError as e:
        raise _map_error(e)
    await _hot_reload_tools()
    return result


@router.post("/{name}/reload", summary="重载插件工具")
async def reload_plugin(name: str, user: dict = Depends(get_current_user)):
    """编辑插件文件后重载其工具（免重启生效）。"""
    mgr = get_plugin_manager()
    if not mgr._dir(name).is_dir():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"插件 {name} 不存在")
    try:
        mgr.reload_all_tools()
    except PluginError as e:
        raise _map_error(e)
    await _hot_reload_tools()
    return {"success": True, "name": name}
