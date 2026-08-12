"""会话内工作目录选择器测试（drives + fs-tree 端点）。

覆盖：盘符列表 / 任意目录浏览（列 dir+file、忽略隐藏与常见大目录）/
非目录报 404 / 空路径返回空。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.api.routes import workspace as ws_mod  # noqa: E402


def _user():
    return {"conversation_id": "picker-test"}


def test_list_drives_nonempty():
    """drives 返回非空盘符列表（Windows 至少 C:/，POSIX 至少 /）。"""
    res = asyncio.run(ws_mod.list_drives(_user()))
    assert "drives" in res and isinstance(res["drives"], list) and res["drives"]
    if sys.platform == "win32":
        assert any(":" in d for d in res["drives"]), res
    else:
        assert "/" in res["drives"], res


def test_fs_tree_lists_dirs_and_files(tmp_path):
    """fs-tree 列出目录与文件，路径为绝对路径。"""
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    res = asyncio.run(ws_mod.fs_tree(str(tmp_path), _user()))
    entries = res["entries"]
    types = {(e["name"], e["type"]) for e in entries}
    assert ("sub", "dir") in types, entries
    assert ("a.txt", "file") in types, entries
    # 绝对路径
    assert all(Path(e["path"]).is_absolute() for e in entries), entries
    assert res["path"] == str(tmp_path)


def test_fs_tree_ignores_hidden_and_big_dirs(tmp_path):
    """隐藏目录与 _IGNORED_DIRS 中的常见大目录不展示。"""
    for name in (".hidden", ".git", "node_modules", "__pycache__"):
        (tmp_path / name).mkdir()
    res = asyncio.run(ws_mod.fs_tree(str(tmp_path), _user()))
    names = [e["name"] for e in res["entries"]]
    assert ".hidden" not in names and ".git" not in names, names
    assert "node_modules" not in names and "__pycache__" not in names, names


def test_fs_tree_empty_path_returns_empty():
    """空路径（选择器打开首屏）返回空 entries。"""
    res = asyncio.run(ws_mod.fs_tree("", _user()))
    assert res == {"path": "", "entries": []}


def test_fs_tree_non_dir_raises_404(tmp_path):
    """非目录（文件/不存在路径）→ HTTPException 404。"""
    f = tmp_path / "a.txt"
    f.write_text("hi", encoding="utf-8")

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e1:
        asyncio.run(ws_mod.fs_tree(str(f), _user()))
    assert e1.value.status_code == 404

    with pytest.raises(HTTPException) as e2:
        asyncio.run(ws_mod.fs_tree(str(tmp_path / "missing"), _user()))
    assert e2.value.status_code == 404
