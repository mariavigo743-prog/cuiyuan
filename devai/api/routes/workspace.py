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
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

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


def _safe_resolve(path: str) -> Path:
    """解析路径并确保在工作区内（防路径穿越）。"""
    target = (WORKSPACE_ROOT / path).resolve()
    try:
        target.relative_to(WORKSPACE_ROOT)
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
    target = _safe_resolve(path)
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
            rel = str(child.relative_to(WORKSPACE_ROOT)).replace("\\", "/")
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

    return {"path": path, "root": str(WORKSPACE_ROOT), "entries": entries}


@router.get("/file", summary="读取工作区文本文件")
async def read_file(
    path: str = Query(..., description="相对路径"),
    user: dict = Depends(get_current_user),
):
    """读取文本文件内容（预览，最多 200K 字节）。

    Returns:
        ``{"path", "name", "content", "truncated"}``
    """
    target = _safe_resolve(path)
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
