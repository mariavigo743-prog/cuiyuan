"""Skills API — 技能管理。

提供 DevAI 技能系统的 CRUD 和查看接口。
支持渐进式披露（Tier 1-3）：
- Tier 1: 技能列表 (name + description)
- Tier 2: 技能详情 (完整 SKILL.md 内容)
- Tier 3: 关联文件 (references, templates, scripts, assets)
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from devai.api.deps import get_agent_pool, get_current_user
from devai.skills import usage as skill_usage
from devai.skills.index import skills_list, skill_view
from devai.skills.manager import (
    create_skill,
    delete_skill,
    edit_skill,
    patch_skill,
    write_skill_file,
    remove_skill_file,
)
from devai.utils import get_skills_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/skills", tags=["skills"])


def _invalidate_sysprompt(tenant_id: str) -> None:
    """技能变更 → 失效该系统提示词缓存。

    技能索引是系统提示词的一部分（## 已安装技能），技能增删改后
    若缓存不失效，新技能对 agent 不可见。
    """
    try:
        get_agent_pool().invalidate_sysprompt(tenant_id)
    except Exception:
        logger.debug("技能变更缓存失效失败 (tenant=%s)", tenant_id, exc_info=True)


def _usage_path_for(tenant_id: str) -> Path:
    """返回租户技能的 usage.json 路径（B2 curator 依赖 usage 数据）。

    参考 Hermes tools/skill_usage.py：usage 侧车按技能根目录存放，
    记录 view/edit/patch/delete 行为，供 curator 判断 stale。
    """
    skills_dir = _get_tenant_skills_dir(tenant_id)
    return skills_dir / ".usage.json"


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class SkillCreateRequest(BaseModel):
    """创建技能的请求。"""

    name: str = Field(
        ...,
        min_length=3,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$",
        description="技能目录名（小写字母+数字+连字符）",
    )
    category: str = Field(..., min_length=1, max_length=50, description="技能分类")
    content: str = Field(..., min_length=1, max_length=500_000, description="SKILL.md 内容")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "python-code-review",
                "category": "coding",
                "content": "---\nname: python-code-review\ndescription: Python 代码审查专家\n---\n\n# Python Code Review\n你是一个 Python 代码审查专家...",
            },
        }


class SkillEditRequest(BaseModel):
    """全量编辑技能的请求。"""

    content: str = Field(..., min_length=1, max_length=500_000, description="新的完整 SKILL.md 内容")


class SkillPatchRequest(BaseModel):
    """局部编辑（查找替换）的请求。"""

    old_text: str = Field(..., min_length=1, max_length=50_000, description="要查找的文本")
    new_text: str = Field(..., min_length=1, max_length=50_000, description="替换后的文本")


class SkillFileWriteRequest(BaseModel):
    """写入技能关联文件的请求。"""

    subdir: str = Field(
        ...,
        pattern="^(references|templates|scripts|assets)$",
        description="子目录",
    )
    filename: str = Field(..., min_length=1, max_length=255, description="文件名")
    content: str = Field(..., max_length=5_000_000, description="文件内容")


class SkillInstallRequest(BaseModel):
    """安装技能的请求。"""

    name: str = Field("", min_length=0, max_length=200, description="技能名称（content 提供时必填；url 提供时可选，自动从 URL 推断）")
    category: str = Field("general", max_length=64, description="技能分类")
    content: str | None = Field(None, description="内联 SKILL.md 内容")
    url: str | None = Field(None, description="远程 raw URL（拉取 SKILL.md 内容）")


# ── 内部工具 ──────────────────────────────────────────────────────────────────


def _get_tenant_skills_dir(tenant_id: str) -> Path:
    """获取租户的技能目录。

    每个租户有独立的技能目录: ``<skills_dir>/tenants/<tenant_id>/``
    """
    from devai.api.store import APISessionStore

    safe_tenant = APISessionStore._sanitize_tenant_id(tenant_id)
    tenant_skills = get_skills_dir() / "tenants" / safe_tenant
    tenant_skills.mkdir(parents=True, exist_ok=True)
    return tenant_skills


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出可用技能（Tier 1）")
async def list_skills(
    user: dict = Depends(get_current_user),
):
    """列出当前租户的所有可用技能。

    Tier 1 渐进式披露：仅返回 name + description + category。
    不需要时不会加载完整 SKILL.md 内容。

    返回示例:
    ```json
    {
        "skills": [
            {"name": "python-code-review", "description": "Python 代码审查", "category": "coding"},
            ...
        ],
        "total": 5,
        "tenant_id": "acme-corp"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        # 合并：内置技能（项目级，所有租户共享）+ 租户自定义技能
        builtin_dir = get_skills_dir()
        all_skills: list[dict] = []
        seen: set[str] = set()
        for directory in (builtin_dir, skills_dir):
            try:
                for s in skills_list(directory):
                    if s["name"] not in seen:
                        seen.add(s["name"])
                        all_skills.append(s)
            except Exception:
                continue
    except Exception as e:
        logger.exception("获取技能列表失败 (tenant=%s)", tenant_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取技能列表失败: {e}",
        )

    return {
        "skills": all_skills,
        "total": len(all_skills),
        "tenant_id": tenant_id,
    }


@router.get("/{name}", summary="查看技能详情（Tier 2）")
async def view_skill(
    name: str,
    file: Optional[str] = Query(None, description="关联文件名（Tier 3）"),
    user: dict = Depends(get_current_user),
):
    """获取技能完整内容。

    - 不传 ``file``: Tier 2 — 返回完整 SKILL.md 内容和元数据
    - 传 ``file``: Tier 3 — 返回指定关联文件内容

    Tier 2 返回示例:
    ```json
    {
        "success": true,
        "name": "python-code-review",
        "content": "# Python Code Review...",
        "metadata": {"name": "...", "description": "...", "category": "coding"},
        "tier": 2,
        "support_files": ["references/api-design.md"]
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    # 内置技能与租户技能目录都尝试（内置技能对所有租户可见）
    try:
        result = skill_view(name, skills_dir, file_path=file)
        if not result.get("success"):
            result = skill_view(name, get_skills_dir(), file_path=file)
    except Exception as e:
        logger.exception("查看技能失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"查看技能失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "技能不存在"),
        )

    # usage 追踪：查看行为（B2 curator 的 stale 判断依据）
    try:
        skill_usage.bump_view(name, _usage_path_for(tenant_id))
    except Exception:
        logger.debug("技能 view 计数失败 (tenant=%s, name=%s)", tenant_id, name, exc_info=True)

    return result


@router.post("/", status_code=status.HTTP_201_CREATED, summary="创建技能")
async def create_skill_endpoint(
    body: SkillCreateRequest,
    user: dict = Depends(get_current_user),
):
    """创建新的技能。

    自动生成 YAML frontmatter（如果 content 中未包含）。
    技能名称需符合 lowercase-hyphen 格式。
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        result = create_skill(
            name=body.name,
            category=body.category,
            content=body.content,
            skills_dir=skills_dir,
            agent_created=False,
        )
    except Exception as e:
        logger.exception("创建技能失败 (tenant=%s, name=%s)", tenant_id, body.name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"创建技能失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=result.get("error", "创建技能失败"),
        )

    logger.info("用户 %s 在租户 %s 创建了技能 %s", user["user_id"], tenant_id, body.name)
    _invalidate_sysprompt(tenant_id)
    return {
        "success": True,
        "name": body.name,
        "path": result.get("path"),
    }


@router.put("/{name}", summary="全量编辑技能")
async def edit_skill_endpoint(
    name: str,
    body: SkillEditRequest,
    user: dict = Depends(get_current_user),
):
    """全量重写 SKILL.md 内容。

    自动创建时间戳备份。
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        result = edit_skill(name, body.content, skills_dir)
    except Exception as e:
        logger.exception("编辑技能失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"编辑技能失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "编辑技能失败"),
        )

    logger.info("用户 %s 编辑了租户 %s 的技能 %s", user["user_id"], tenant_id, name)
    _invalidate_sysprompt(tenant_id)
    try:
        skill_usage.bump_edit(name, _usage_path_for(tenant_id))
    except Exception:
        logger.debug("技能 edit 计数失败", exc_info=True)
    return {
        "success": True,
        "name": name,
        "backup_path": result.get("backup_path"),
    }


@router.patch("/{name}", summary="局部编辑技能")
async def patch_skill_endpoint(
    name: str,
    body: SkillPatchRequest,
    user: dict = Depends(get_current_user),
):
    """在 SKILL.md 中查找并替换文本。

    先尝试精确匹配，失败后回退到空白字符标准化后的模糊匹配。
    自动创建备份。
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        result = patch_skill(name, body.old_text, body.new_text, skills_dir)
    except Exception as e:
        logger.exception("局部编辑技能失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"局部编辑技能失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "局部编辑技能失败"),
        )

    logger.info("用户 %s 局部编辑了租户 %s 的技能 %s", user["user_id"], tenant_id, name)
    _invalidate_sysprompt(tenant_id)
    try:
        skill_usage.bump_patch(name, _usage_path_for(tenant_id))
    except Exception:
        logger.debug("技能 patch 计数失败", exc_info=True)
    return {"success": True, "name": name}


@router.delete("/{name}", summary="归档技能")
async def delete_skill_endpoint(
    name: str,
    user: dict = Depends(get_current_user),
):
    """归档技能（不硬删除）。

    技能被移动到 .archive 目录，保留时间戳文件名。
    可通过 absorbed_into 参数标记合并目标。
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        result = delete_skill(name, skills_dir)
    except Exception as e:
        logger.exception("归档技能失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"归档技能失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "归档技能失败"),
        )

    logger.info("用户 %s 归档了租户 %s 的技能 %s", user["user_id"], tenant_id, name)
    _invalidate_sysprompt(tenant_id)
    try:
        skill_usage.mark_archived(name, _usage_path_for(tenant_id))
    except Exception:
        logger.debug("技能 archive 计数失败", exc_info=True)
    return {
        "success": True,
        "name": name,
        "archived_path": result.get("archived_path"),
    }


@router.post("/{name}/files", summary="写入技能关联文件")
async def write_support_file(
    name: str,
    body: SkillFileWriteRequest,
    user: dict = Depends(get_current_user),
):
    """向技能添加或覆盖关联文件。

    支持子目录: references, templates, scripts, assets。
    包含路径遍历防护。
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        result = write_skill_file(
            name=name,
            subdir=body.subdir,
            filename=body.filename,
            content=body.content,
            skills_dir=skills_dir,
        )
    except Exception as e:
        logger.exception("写入技能文件失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"写入技能文件失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.get("error", "写入文件失败"),
        )

    _invalidate_sysprompt(tenant_id)
    return {"success": True, "path": result.get("path")}


@router.delete("/{name}/files", summary="删除技能关联文件")
async def delete_support_file(
    name: str,
    subdir: str = Query(..., pattern="^(references|templates|scripts|assets)$"),
    filename: str = Query(..., min_length=1, max_length=255),
    user: dict = Depends(get_current_user),
):
    """删除技能的关联文件。

    自动清理空的父目录。
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    try:
        result = remove_skill_file(name, subdir, filename, skills_dir)
    except Exception as e:
        logger.exception("删除技能文件失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除技能文件失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("error", "删除文件失败"),
        )

    _invalidate_sysprompt(tenant_id)
    return {"success": True, "removed_path": result.get("removed_path")}


@router.post("/install", summary="安装技能")
async def install_skill(
    body: SkillInstallRequest,
    user: dict = Depends(get_current_user),
):
    """安装技能 — 从内联内容或 URL 创建新技能。

    支持两种方式:
    - ``content`` 字段非空: 用内联 Markdown 内容创建技能
    - ``url`` 字段非空: 从远程 URL 拉取 SKILL.md 内容后创建
      （仅支持 raw 文本 URL，不支持 Git clone）
    """
    tenant_id: str = user["tenant_id"]
    skills_dir = _get_tenant_skills_dir(tenant_id)

    name = body.name.strip()
    category = (body.category or "general").strip()
    content = (body.content or "").strip()

    # 从 URL 拉取内容
    if not content and body.url:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as c:
                r = await c.get(body.url)
                r.raise_for_status()
                content = r.text
            if not name:
                name = body.url.rstrip("/").rsplit("/", 1)[-1]
                if name.endswith(".md"):
                    name = name[:-3]
        except Exception as e:
            logger.exception("URL 拉取失败: %s", body.url)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"从 URL 拉取技能内容失败: {e}",
            )

    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请提供 content（内联内容）或 url（远程地址）",
        )

    # 创建技能
    try:
        result = create_skill(name, category, content, skills_dir)
    except Exception as e:
        logger.exception("安装技能失败 (tenant=%s, name=%s)", tenant_id, name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"安装技能失败: {e}",
        )

    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.get("error", "安装失败"),
        )

    logger.info("用户 %s 在租户 %s 安装了技能 %s", user["user_id"], tenant_id, name)
    _invalidate_sysprompt(tenant_id)
    return {"success": True, "name": name, "path": result.get("path", "")}
