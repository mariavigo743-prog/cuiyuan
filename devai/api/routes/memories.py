"""Memories API — 记忆管理。

管理 DevAI 的两级记忆系统：
- ``memory``: Agent 私人笔记（技能、偏好、上下文）
- ``user``: 用户画像（偏好、习惯、个人信息）

所有操作通过 MemoryStore 执行，包含注入扫描保护。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from devai.api.deps import get_agent_pool, get_current_user
from devai.memory.store import MemoryStore
from devai.utils import get_memories_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/memories", tags=["memories"])


def _invalidate_pool_sysprompt(tenant_id: str) -> None:
    """记忆 / SOUL 变更 → 失效该租户的系统提示词缓存。

    记忆快照与 SOUL.md 都是系统提示词的输入，内容变更后缓存若不失效，
    agent 下一轮会继续用旧提示词（前缀缓存命中了但内容过时）。
    """
    try:
        get_agent_pool().invalidate_sysprompt(tenant_id)
    except Exception:
        logger.debug("记忆变更缓存失效失败 (tenant=%s)", tenant_id, exc_info=True)


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class MemoryEntry(BaseModel):
    """记忆条目。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型: memory 或 user")
    content: str = Field(..., min_length=1, max_length=10_000, description="内容文本")


class MemoryAddRequest(BaseModel):
    """添加记忆请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    content: str = Field(..., min_length=1, max_length=10_000, description="内容文本")


class MemoryReplaceRequest(BaseModel):
    """替换记忆请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    old_text: str = Field(..., min_length=1, max_length=10_000, description="要替换的原始文本")
    new_text: str = Field(..., min_length=1, max_length=10_000, description="新文本")


class MemoryRemoveRequest(BaseModel):
    """删除记忆请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    old_text: str = Field(..., min_length=1, max_length=10_000, description="要删除的文本")


class MemoryBatchRequest(BaseModel):
    """批量操作请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    operations: list[dict] = Field(..., min_length=1, max_length=50, description="操作列表")

    class Config:
        json_schema_extra = {
            "example": {
                "target": "memory",
                "operations": [
                    {"op": "add", "content": "用户偏好 Python"},
                    {"op": "replace", "old_text": "旧内容", "new_text": "新内容"},
                    {"op": "remove", "old_text": "要删除的内容"},
                ],
            },
        }


# ── 内部工具函数 ──────────────────────────────────────────────────────────────


def _get_memory_store(tenant_id: str) -> MemoryStore:
    """获取租户的 MemoryStore 实例。

    每个租户有独立的记忆目录: ``<memories_dir>/tenants/<tenant_id>/``

    Args:
        tenant_id: 租户 ID。

    Returns:
        MemoryStore 实例（已挂元数据侧车）。
    """
    from devai.api.store import APISessionStore
    from devai.memory.meta import MemoryMetaStore

    safe_tenant = APISessionStore._sanitize_tenant_id(tenant_id)
    tenant_memories_dir = get_memories_dir() / "tenants" / safe_tenant
    tenant_memories_dir.mkdir(parents=True, exist_ok=True)

    meta_store = MemoryMetaStore(tenant_memories_dir)
    store = MemoryStore(home_dir=tenant_memories_dir, meta_store=meta_store)
    store.load_from_disk()
    # 记忆是系统提示词的输入 → 任何写操作后失效该租户的系统提示词缓存。
    # 这里的 store 是 API 侧独立实例（不同于 pool 的缓存实例），
    # 必须显式挂回调，否则前端手动改记忆后 agent 下一轮看不到更新。
    store.set_change_callback(lambda: _invalidate_pool_sysprompt(tenant_id))
    return store


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出记忆条目")
async def list_memories(
    target: Optional[str] = Query(None, pattern="^(memory|user)$", description="过滤类型"),
    user: dict = Depends(get_current_user),
):
    """获取当前租户的所有记忆条目。

    返回 ``memory_entries``（Agent 记忆）和 ``user_entries``（用户画像）。
    可通过 ``target`` 参数过滤。

    响应示例:
    ```json
    {
        "memory": ["用户偏好 Python", "项目使用 FastAPI"],
        "user": ["用户名: Alice", "角色: 后端开发者"],
        "tenant_id": "acme-corp"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    result: dict = {"tenant_id": tenant_id}

    if target is None or target == "memory":
        result["memory"] = list(memory_store.memory_entries)
    if target is None or target == "user":
        result["user"] = list(memory_store.user_entries)

    # 统计
    result["memory_count"] = len(memory_store.memory_entries)
    result["user_count"] = len(memory_store.user_entries)

    return result


@router.post("/", summary="添加记忆条目")
async def add_memory(
    body: MemoryAddRequest,
    user: dict = Depends(get_current_user),
):
    """向指定存储添加一条新笔记。

    自动扫描潜在的提示注入模式，危险内容将被拒绝写入。

    请求体:
    ```json
    {
        "target": "memory",
        "content": "用户偏好使用 FastAPI 框架"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    try:
        result_msg = memory_store.add(body.target, body.content)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # 检查是否为错误响应
    if result_msg.startswith("Error:"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    # 持久化
    memory_store.save_to_disk()

    logger.info("用户 %s 在租户 %s 添加了 %s 记忆", user["user_id"], tenant_id, body.target)
    return {"success": True, "message": result_msg, "target": body.target}


@router.put("/", summary="替换记忆条目")
async def replace_memory(
    body: MemoryReplaceRequest,
    user: dict = Depends(get_current_user),
):
    """替换指定存储中的某条完整笔记。

    需要提供 old_text 以及完全匹配的所有文本（精确匹配）。
    新文本也会经过注入扫描。

    请求体:
    ```json
    {
        "target": "memory",
        "old_text": "用户偏好 Python",
        "new_text": "用户偏好 Python 3.11+"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    try:
        result_msg = memory_store.replace(body.target, body.old_text, body.new_text)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if result_msg.startswith("Error:"):
        if "未找到" in result_msg:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    memory_store.save_to_disk()

    logger.info("用户 %s 替换了租户 %s 的 %s 记忆", user["user_id"], tenant_id, body.target)
    return {"success": True, "message": result_msg, "target": body.target}


@router.delete("/", summary="删除记忆条目")
async def remove_memory(
    body: MemoryRemoveRequest,
    user: dict = Depends(get_current_user),
):
    """从指定存储中删除某条完整笔记。

    需要提供完全匹配的条目文本（精确匹配）。

    请求体:
    ```json
    {
        "target": "memory",
        "old_text": "用户偏好 Python"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    try:
        result_msg = memory_store.remove(body.target, body.old_text)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if result_msg.startswith("Error:"):
        if "未找到" in result_msg:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    memory_store.save_to_disk()

    logger.info("用户 %s 从租户 %s 删除了 %s 记忆", user["user_id"], tenant_id, body.target)
    return {"success": True, "message": result_msg, "target": body.target}


@router.post("/batch", summary="批量操作记忆")
async def batch_memory(
    body: MemoryBatchRequest,
    user: dict = Depends(get_current_user),
):
    """批量执行记忆操作，all-or-nothing 语义。

    所有操作要么全部成功，要么全部回滚（不写磁盘）。

    请求体:
    ```json
    {
        "target": "memory",
        "operations": [
            {"op": "add", "content": "新记忆 1"},
            {"op": "replace", "old_text": "旧记忆", "new_text": "新记忆"},
            {"op": "remove", "old_text": "要删除的记忆"}
        ]
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    if not body.operations:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="operations 不能为空",
        )

    try:
        result_msg = memory_store.apply_batch(body.target, body.operations)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if result_msg.startswith("Error:"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    memory_store.save_to_disk()

    logger.info(
        "用户 %s 在租户 %s 批量操作了 %d 条 %s 记忆",
        user["user_id"], tenant_id, len(body.operations), body.target,
    )
    return {
        "success": True,
        "message": result_msg,
        "target": body.target,
        "operations_count": len(body.operations),
    }


# ── 记忆仪表盘 / 元数据 ──────────────────────────────────────────────────────


class MemoryMetaEditRequest(BaseModel):
    """编辑记忆元数据请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    index: int = Field(..., ge=0, description="条目索引")
    content: Optional[str] = Field(None, min_length=1, max_length=10_000, description="新内容")
    weight: Optional[int] = Field(None, ge=1, le=5, description="权重 1-5")
    pinned: Optional[bool] = Field(None, description="是否固定（永不过期）")


@router.get("/dashboard", summary="记忆仪表盘（含元数据）")
async def memory_dashboard(
    user: dict = Depends(get_current_user),
):
    """返回带元数据的记忆列表，供仪表盘可视化。

    每条包含: ``content`` / ``weight`` / ``pinned`` / ``cold`` /
    ``created_at`` / ``last_accessed_at`` / ``source``。
    另有维护状态（上次整理时间）与待确认冲突数。
    """
    tenant_id: str = user["tenant_id"]
    store = _get_memory_store(tenant_id)
    meta = getattr(store, "_meta_store", None)

    def _enrich(target: str, entries: list[str]) -> list[dict]:
        if meta is None:
            return [{"content": e, "index": i, "weight": 3, "pinned": False, "cold": False,
                     "created_at": "", "last_accessed_at": "", "source": "manual"}
                    for i, e in enumerate(entries)]
        # 热度排序（热在前，冷在后），但保留原始列表索引供编辑/删除定位
        ranked = meta.rank_entries(target, entries)
        meta_map = meta.list(target)
        # 原始 content → 索引 映射
        idx_map = {e.strip(): i for i, e in enumerate(entries)}
        out = []
        for r in ranked:
            m = meta_map.get(r["content"].strip(), {})
            out.append({
                "content": r["content"],
                "index": idx_map.get(r["content"].strip(), 0),
                "weight": r["weight"],
                "pinned": r["pinned"],
                "cold": r["cold"],
                "created_at": m.get("created_at", ""),
                "last_accessed_at": m.get("last_accessed_at", ""),
                "source": m.get("source", "manual"),
            })
        return out

    # 维护状态 + 冲突数
    status = {"running": False, "date": "", "summary": "未启动"}
    try:
        from devai.memory.maintenance import maintenance_status, load_conflicts
        status = maintenance_status()
    except Exception:
        pass
    try:
        conflicts = load_conflicts(tenant_id)
        pending_conflicts = [c for c in conflicts if not c.get("resolved", False)]
    except Exception:
        pending_conflicts = []

    return {
        "tenant_id": tenant_id,
        "memory": _enrich("memory", store.memory_entries),
        "user": _enrich("user", store.user_entries),
        "memory_count": len(store.memory_entries),
        "user_count": len(store.user_entries),
        "maintenance": status,
        "pending_conflicts": len(pending_conflicts),
    }


@router.patch("/", summary="编辑记忆（内容/权重/固定）")
async def edit_memory_meta(
    body: MemoryMetaEditRequest,
    user: dict = Depends(get_current_user),
):
    """编辑一条记忆的内容或元数据。

    - ``content``: 替换条目内容
    - ``weight``: 调整权重（1-5，影响排序）
    - ``pinned``: 固定（冷记忆不降权）或取消固定
    """
    tenant_id: str = user["tenant_id"]
    store = _get_memory_store(tenant_id)
    meta = getattr(store, "_meta_store", None)

    entries = store.memory_entries if body.target == "memory" else store.user_entries
    if body.index >= len(entries):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="记忆条目不存在")

    old_text = entries[body.index]

    # 更新内容
    if body.content is not None and body.content.strip() and body.content != old_text:
        result = store.replace(body.target, old_text, body.content)
        if result.startswith("Error:"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result)
        store.save_to_disk()
        # 迁移元数据
        if meta is not None:
            m = meta.get(body.target, old_text)
            if m:
                meta.remove(body.target, old_text)
                meta.ensure(body.target, body.content.strip(), source=m.get("source", "manual"))
                if m.get("pinned"):
                    meta.set_pinned(body.target, body.content.strip(), True)
                meta.set_weight(body.target, body.content.strip(), m.get("weight", 3))

    # 更新权重 / 固定
    if meta is not None:
        current = body.content if body.content and body.content.strip() else old_text
        if body.weight is not None:
            meta.set_weight(body.target, current, body.weight)
        if body.pinned is not None:
            meta.set_pinned(body.target, current, body.pinned)

    return {"success": True, "target": body.target, "index": body.index}


# ── 记忆整理 / 冲突 ────────────────────────────────────────────────────────────


@router.get("/maintenance", summary="记忆维护状态")
async def memory_maintenance_status(user: dict = Depends(get_current_user)):
    """获取记忆维护线程状态（上次整理时间 / 摘要）。"""
    from devai.memory.maintenance import maintenance_status
    return maintenance_status()


@router.post("/consolidate", summary="立即触发每日记忆整理")
async def trigger_consolidation(user: dict = Depends(get_current_user)):
    """手动触发一次记忆整理（正常情况下每日 2 点自动运行）。

    分析当天对话 → 提炼长期记忆 → 检测冲突。返回本次整理结果。
    """
    from devai.memory.maintenance import consolidate_tenant

    tenant_id: str = user["tenant_id"]
    result = await asyncio.to_thread(consolidate_tenant, tenant_id)
    return {"success": True, "tenant_id": tenant_id, **result}


@router.get("/conflicts", summary="列出待确认的记忆冲突")
async def list_conflicts(user: dict = Depends(get_current_user)):
    """列出当前租户所有未解决的记忆冲突。

    每日整理发现"新事实与已有记忆矛盾"时，不会直接覆盖，而是
    记录到这里等用户确认。
    """
    from devai.memory.maintenance import load_conflicts

    tenant_id: str = user["tenant_id"]
    conflicts = [c for c in load_conflicts(tenant_id) if not c.get("resolved", False)]
    return {"conflicts": conflicts, "count": len(conflicts)}


class ConflictResolveRequest(BaseModel):
    """解决记忆冲突请求。"""

    action: str = Field(..., pattern="^(keep_new|keep_existing|skip)$", description="解决方式")


@router.post("/conflicts/{conflict_id}/resolve", summary="解决一个记忆冲突")
async def resolve_conflict(
    conflict_id: str,
    body: ConflictResolveRequest,
    user: dict = Depends(get_current_user),
):
    """确认如何解决一个记忆冲突。

    - ``keep_new``: 用新事实替换已有记忆
    - ``keep_existing``: 保留已有记忆，忽略新事实
    - ``skip``: 仅关闭冲突记录，不改记忆
    """
    from devai.memory.maintenance import load_conflicts, save_conflicts

    tenant_id: str = user["tenant_id"]
    conflicts = load_conflicts(tenant_id)
    target = next((c for c in conflicts if c.get("id") == conflict_id), None)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="冲突不存在")

    target["resolved"] = True
    target["resolved_action"] = body.action
    target["resolved_at"] = datetime.now(timezone.utc).isoformat()

    # 根据解决方式执行记忆操作
    store = _get_memory_store(tenant_id)
    if body.action == "keep_new":
        existing = target.get("existing_memory", "")
        new_fact = target.get("new_fact", "")
        if existing and new_fact:
            # 在 memory 中找旧记忆替换；找不到就忽略
            entries = store.memory_entries
            idx = next((i for i, e in enumerate(entries) if e.strip() == existing.strip()), None)
            if idx is not None:
                store.replace("memory", entries[idx], new_fact)
                store.save_to_disk()
                meta = getattr(store, "_meta_store", None)
                if meta is not None:
                    meta.remove("memory", entries[idx])
                    meta.ensure("memory", new_fact, source="consolidation")
    elif body.action == "keep_existing":
        # 什么都不用改，保留已有记忆
        pass

    save_conflicts(tenant_id, conflicts)
    logger.info("用户 %s 解决冲突 %s (%s)", user["user_id"], conflict_id, body.action)
    return {"success": True, "conflict_id": conflict_id, "action": body.action}


# ── SOUL.md（用户灵魂文件）────────────────────────────────────────────────────
# 类似 Hermes 的 soul.md：用户可编辑的"身份/人格/风格"设定文件。
# 与 USER.md（自动沉淀的用户画像条目）不同，SOUL.md 是**用户主动撰写**的
# 稳定人格设定，注入 system prompt 最前部（身份区，利于前缀缓存命中）。


class SoulRequest(BaseModel):
    """SOUL.md 保存请求。"""

    content: str = Field(..., description="SOUL.md 全文内容")


def _get_soul_path(tenant_id: str) -> Path:
    """返回租户的 SOUL.md 路径（确保目录存在）。"""
    from devai.api.store import APISessionStore

    safe_tenant = APISessionStore._sanitize_tenant_id(tenant_id)
    tenant_dir = get_memories_dir() / "tenants" / safe_tenant
    tenant_dir.mkdir(parents=True, exist_ok=True)
    return tenant_dir / "SOUL.md"


@router.get("/soul", summary="读取 SOUL.md（用户灵魂设定）")
async def get_soul(
    user: dict = Depends(get_current_user),
) -> dict:
    """读取当前租户的 SOUL.md 内容。

    - 未创建时返回空内容（``content: ""``）。
    - ``exists`` 标记是否已存在，``char_count`` 为字符数。
    """
    tenant_id: str = user["tenant_id"]
    path = _get_soul_path(tenant_id)
    content = ""
    exists = path.is_file()
    if exists:
        try:
            content = path.read_text(encoding="utf-8")
        except Exception:
            logger.warning("SOUL.md 读取失败 (path=%s)", path, exc_info=True)
            content = ""
    return {"content": content, "exists": exists, "char_count": len(content)}


@router.put("/soul", summary="保存 SOUL.md（用户灵魂设定）")
async def save_soul(
    body: SoulRequest,
    user: dict = Depends(get_current_user),
) -> dict:
    """保存当前租户的 SOUL.md 全文（原子写 + 上限保护 + 注入扫描）。"""
    tenant_id: str = user["tenant_id"]
    content = body.content

    # 上限保护：避免写入超大文件拖慢 system prompt 构建
    MAX_SOUL_CHARS = 8000
    if len(content) > MAX_SOUL_CHARS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"SOUL.md 过长（{len(content)} 字符），上限 {MAX_SOUL_CHARS}",
        )

    # 提示词注入防线：SOUL.md 注入 system prompt 最前部（身份区），
    # 虽是用户主动写，但保存时仍扫描——防止被诱导粘贴恶意内容进人格区。
    from devai.security.prompt_guard import scan_injection

    inj_hit = scan_injection(content)
    if inj_hit:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"内容检测到疑似提示注入模式 ({inj_hit})，已拒绝保存",
        )

    path = _get_soul_path(tenant_id)
    try:
        # 原子写（tempfile + os.replace），与 MemoryStore 一致
        import os
        import tempfile

        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    except Exception as e:
        logger.warning("SOUL.md 保存失败 (path=%s): %s", path, e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"保存失败: {e}")

    logger.info("用户 %s 保存 SOUL.md (%d 字符)", user["user_id"], len(content))
    _invalidate_pool_sysprompt(tenant_id)
    return {"success": True, "char_count": len(content)}
