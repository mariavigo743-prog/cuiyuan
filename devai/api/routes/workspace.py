"""工作区文件浏览器 API。

供前端侧栏文件树浏览 agent 操作的文件。工作区根 = 项目根目录
（server 进程 cwd，即 agent 默认读写目录）。

- ``GET /api/v1/workspace/tree?path=`` — 列出目录（一层，前端懒加载子树）
- ``GET /api/v1/workspace/file?path=`` — 读取文本文件（预览用）

安全：
- 拒绝路径穿越（resolve 后必须在工作区内）
- 只读浏览，不提供写操作（写交给 agent 工具）
- 忽略隐藏目录 / 常见大目录（.git/.venv/node_modules）
"""

from __future__ import annotations

import logging
import os
import string
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workspace", tags=["workspace"])

# 工作区根：server 进程 cwd（= agent 的 bash/read_file 默认目录）
WORKSPACE_ROOT = Path.cwd().resolve()

# 忽略的目录（不展示在文件树，避免 .git/.venv 撑爆）
_IGNORED_DIRS = {
    ".git", ".venv", "venv", "env", "node_modules", "__pycache__",
    ".idea", ".vscode", ".pytest_cache", "dist", "build", ".eggs",
    "htmlcov", ".devai",
}

# 预览读取上限（字节）
_MAX_PREVIEW_BYTES = 200_000


def _workspace_root_for(user: dict) -> Path:
    """当前会话的工作目录根。

    Claude Code 式工作文件夹：会话设了 workspace_dir → 用该目录为根；
    否则回退进程 cwd。从会话 metadata.workspace_dir 读取（由 set-root 写入）。
    """
    try:
        from devai.api.deps import get_session_store

        conv_id = (user or {}).get("conversation_id", "")
        if conv_id:
            store = get_session_store()
            conv = store.get_conversation(conv_id)
            ws = store.get_conversation_workspace_dir(conv) if conv else None
            if ws:
                p = Path(ws).expanduser().resolve()
                if p.is_dir():
                    return p
    except Exception:
        pass
    return WORKSPACE_ROOT


def _safe_resolve(path: str, root: Optional[Path] = None) -> Path:
    """解析路径并确保在指定根内（防路径穿越）。"""
    base = root or WORKSPACE_ROOT
    target = (base / path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise HTTPException(status_code=400, detail="路径超出工作区")
    return target


@router.get("/tree", summary="列出工作区目录")
async def list_tree(
    path: str = Query("", description="相对路径，空=工作区根"),
    user: dict = Depends(get_current_user),
):
    """列出指定目录的一层内容（前端懒加载）。

    Returns:
        ``{"path", "entries": [{"name", "type", "path", "size", "mtime"}, ...]}``
        type ∈ dir / file。
    """
    root = _workspace_root_for(user)
    target = _safe_resolve(path, root)
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="目录不存在")

    entries = []
    try:
        for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
            # 跳过隐藏文件和忽略目录
            if child.name.startswith(".") and child.name not in (".env.example",):
                continue
            if child.is_dir() and child.name in _IGNORED_DIRS:
                continue
            rel = str(child.relative_to(root)).replace("\\", "/")
            if child.is_dir():
                entries.append({"name": child.name, "type": "dir", "path": rel, "size": 0})
            else:
                try:
                    size = child.stat().st_size
                except OSError:
                    size = 0
                entries.append({
                    "name": child.name, "type": "file", "path": rel,
                    "size": size, "size_fmt": _fmt_size(size),
                })
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"读取目录失败: {e}")

    return {"path": path, "root": str(root), "entries": entries}


@router.get("/file", summary="读取工作区文本文件")
async def read_file(
    path: str = Query(..., description="相对路径"),
    user: dict = Depends(get_current_user),
):
    """读取文本文件内容（预览，最多 200K 字节）。

    Returns:
        ``{"path", "name", "content", "truncated"}``
    """
    root = _workspace_root_for(user)
    target = _safe_resolve(path, root)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    try:
        data = target.read_bytes()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"读取文件失败: {e}")

    # 二进制检测：含 NUL 字节视为二进制
    if b"\x00" in data[:4096]:
        return {"path": path, "name": target.name, "content": None, "binary": True, "truncated": False}

    truncated = len(data) > _MAX_PREVIEW_BYTES
    try:
        content = data[:_MAX_PREVIEW_BYTES].decode("utf-8", errors="replace")
    except Exception:
        content = ""

    return {
        "path": path,
        "name": target.name,
        "content": content,
        "binary": False,
        "truncated": truncated,
        "size": len(data),
    }


def _fmt_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


# ── 会话工作目录（Claude Code 式工作文件夹） ─────────────────────────────────


class WorkspaceRootBody(BaseModel):
    """设置会话工作目录的请求。"""

    path: str = Field(..., min_length=1, description="工作目录绝对路径")
    conversation_id: str = Field(..., min_length=1, description="会话 ID")


@router.post("/set-root", summary="设置会话工作目录")
async def set_workspace_root(
    body: WorkspaceRootBody,
    user: dict = Depends(get_current_user),
):
    """把会话的工作目录设为指定文件夹（Claude Code 式）。

    后续该会话内：workspace 树/文件预览根、read_file/write_file 相对路径、
    bash 默认目录都基于此目录。持久化到会话 metadata.workspace_dir。

    Args:
        body.path: 目标目录绝对路径（必须存在）。
        body.conversation_id: 会话 ID。

    Returns:
        ``{"success", "root", "conversation_id"}``
    """
    p = Path(body.path).expanduser().resolve()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {p}")

    try:
        from devai.api.deps import get_session_store

        store = get_session_store()
        conv = store.get_conversation(body.conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        ok = store.set_conversation_workspace_dir(body.conversation_id, str(p))
        if not ok:
            raise HTTPException(status_code=500, detail="保存工作目录失败")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"设置工作目录失败: {e}")

    # 同步状态栏会话级 cwd（让 agent 的工具相对路径立刻生效）
    try:
        from devai.agent.status_bar import status_bar
        status_bar.set_cwd(body.conversation_id, str(p))
    except Exception:
        pass

    logger.info("会话 %s 工作目录 → %s", body.conversation_id, p)
    return {"success": True, "root": str(p), "conversation_id": body.conversation_id}


@router.get("/root", summary="读取会话工作目录")
async def get_workspace_root(
    conversation_id: str = Query(..., description="会话 ID"),
    user: dict = Depends(get_current_user),
):
    """读取会话当前工作目录（未设置返回进程 cwd）。"""
    root = _workspace_root_for({**user, "conversation_id": conversation_id})
    return {"root": str(root), "conversation_id": conversation_id}


# ── 工作目录选择器（会话内浏览任意磁盘目录挑文件夹） ──────────────────────────


@router.get("/drives", summary="列出可用磁盘盘符")
async def list_drives(user: dict = Depends(get_current_user)):
    """Windows 返回可用盘符（C:/、D:/…），POSIX 返回根目录 /。"""
    if os.name == "nt":
        drives = [f"{c}:/" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
    else:
        drives = ["/"]
    return {"drives": drives}


@router.get("/fs-tree", summary="列出任意目录（工作目录选择器）")
async def fs_tree(
    path: str = Query("", description="绝对路径，空=根/盘符选择"),
    user: dict = Depends(get_current_user),
):
    """列出指定绝对目录的一层内容（供会话内工作目录选择器浏览）。

    与 /tree 不同，这里不限制在工作区内——允许浏览任意目录以便用户
    挑一个会话工作目录。仅只读列出，忽略隐藏目录与常见大目录。
    """
    if not path:
        return {"path": "", "entries": []}
    target = Path(path).expanduser().resolve()
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="目录不存在")

    entries = []
    try:
        for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
            if child.name.startswith("."):
                continue
            if child.is_dir() and child.name in _IGNORED_DIRS:
                continue
            if child.is_dir():
                entries.append({"name": child.name, "type": "dir", "path": str(child)})
            else:
                try:
                    size = child.stat().st_size
                except OSError:
                    size = 0
                entries.append({
                    "name": child.name, "type": "file", "path": str(child),
                    "size": size, "size_fmt": _fmt_size(size),
                })
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"读取目录失败: {e}")

    return {"path": str(target), "entries": entries}
