"""数据导出与备份 — 会话导出 / 租户数据打包。

个人 agent 的数据全在本地文件里，没有"带走"的能力会很不方便：
- 单个会话导出为 Markdown / JSON（分享、存档、二次分析）
- 一键备份租户全部数据为 zip（记忆、技能、知识库、会话、附件）

安全：备份**绝不包含** ``.env``（API key）和 ``auth/``（JWT 密钥）。
"""

from __future__ import annotations

import io
import json
import logging
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from devai.api.deps import get_current_user, get_session_store
from devai.api.store import APISessionStore
from devai.utils import get_data_dir, get_devai_home, get_memories_dir, get_skills_dir

logger = logging.getLogger(__name__)

router = APIRouter(tags=["export"])


def _conv_to_markdown(conv: dict, messages: list[dict]) -> str:
    """把会话转成 Markdown 文本。"""
    title = conv.get("title") or "未命名会话"
    created = conv.get("created_at") or ""
    lines = [
        f"# {title}",
        f"",
        f"> 会话 ID: {conv.get('id', '')}  |  创建于: {created}",
        f"",
        "---",
        "",
    ]
    for m in messages:
        role = m.get("role")
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            lines.append(f"## 👤 我\n\n{content}\n")
        elif role == "assistant":
            lines.append(f"## 🤖 DevAI\n\n{content}\n")
    return "\n".join(lines)


@router.get("/export/conversation/{conv_id}", summary="导出会话（Markdown / JSON）")
async def export_conversation(
    conv_id: str,
    format: str = Query("md", pattern="^(md|json)$"),
    user: dict = Depends(get_current_user),
):
    """把单个会话导出为 Markdown 或 JSON 文件下载。

    仅能导出当前租户的会话（跨租户访问返回 403）。
    """
    tenant_id: str = user["tenant_id"]
    store: APISessionStore = get_session_store()

    conv = store.get_conversation(conv_id)
    if not conv:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    conv_tenant = store._extract_tenant_from_conv(conv)
    if conv_tenant and conv_tenant != tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该会话")

    messages = store.get_messages(conv_id)

    if format == "json":
        payload = {
            "conversation": conv,
            "messages": messages,
            "exported_at": datetime.now(timezone.utc).isoformat(),
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"{conv.get('title') or 'conversation'}.json"
        media_type = "application/json"
    else:
        data = _conv_to_markdown(conv, messages).encode("utf-8")
        filename = f"{conv.get('title') or 'conversation'}.md"
        media_type = "text/markdown"

    # 文件名处理：HTTP header 只支持 latin-1（ASCII）。
    # - fallback: 纯 ASCII（中文/emoji 降级为下划线）
    # - filename*: RFC 5987 保留完整文件名（含中文）
    from urllib.parse import quote

    ascii_name = "".join(
        c if ord(c) < 128 and c not in '/\\:*?"<>|' else "_"
        for c in filename
    )[:120] or "download"
    encoded_name = quote(filename)

    return StreamingResponse(
        io.BytesIO(data),
        media_type=media_type,
        headers={
            "Content-Disposition":
                f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}',
        },
    )


def _collect_backup_sources(tenant_id: str) -> list[tuple[str, Path]]:
    """收集当前租户要备份的（归档路径, 磁盘路径）对。

    归档路径用相对结构，zip 里显示为 ``<devai_home>/...`` 子结构。
    """
    safe = APISessionStore._sanitize_tenant_id(tenant_id)
    home = get_devai_home()
    sources: list[tuple[str, Path]] = []

    # 租户会话 DB
    sources.append((f"data/api/tenants/{safe}/sessions.db", get_data_dir() / "api" / "tenants" / safe / "sessions.db"))

    # 租户记忆 / 技能 / 知识 / 附件目录
    mem_dir = get_memories_dir() / "tenants" / safe
    if mem_dir.is_dir():
        sources.append((f"memories/tenants/{safe}", mem_dir))
    skills_dir = get_skills_dir() / "tenants" / safe
    if skills_dir.is_dir():
        sources.append((f"skills/tenants/{safe}", skills_dir))
    kb_dir = get_data_dir() / "knowledge" / "tenants" / safe
    if kb_dir.is_dir():
        sources.append((f"data/knowledge/tenants/{safe}", kb_dir))
    uploads_dir = get_data_dir() / "uploads" / safe
    if uploads_dir.is_dir():
        sources.append((f"data/uploads/{safe}", uploads_dir))

    # 全局配置（不含密钥）: cron / hooks / bundles
    for name in ("cron", "hooks.json", "bundles.json"):
        p = home / name
        if p.is_file() or p.is_dir():
            sources.append((f"config/{name}", p))

    return sources


@router.post("/backup", summary="一键备份租户数据（zip）")
async def backup_data(user: dict = Depends(get_current_user)):
    """把当前租户的全部数据打包为 zip 下载。

    包含：会话、记忆、技能、知识库、附件，以及全局的 cron / hooks / bundles。
    不包含：``.env``（API key）、``auth/``（JWT 密钥）等敏感文件。
    """
    tenant_id: str = user["tenant_id"]
    sources = _collect_backup_sources(tenant_id)

    buf = io.BytesIO()
    skipped = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arc_name, src in sources:
            if src.is_file():
                try:
                    zf.write(src, arc_name)
                except (PermissionError, OSError) as e:
                    skipped += 1
                    logger.warning("备份跳过文件 %s: %s", src, e)
            elif src.is_dir():
                for f in src.rglob("*"):
                    if f.is_file():
                        try:
                            zf.write(f, f"{arc_name}/{f.relative_to(src)}")
                        except (PermissionError, OSError) as e:
                            skipped += 1
                            logger.warning("备份跳过文件 %s: %s", f, e)
    if skipped:
        logger.warning("备份完成，跳过 %d 个不可读文件", skipped)

    buf.seek(0)
    safe = APISessionStore._sanitize_tenant_id(tenant_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"devai_backup_{safe}_{stamp}.zip"

    logger.info("租户 %s 备份完成（%d 源）", tenant_id, len(sources))
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
