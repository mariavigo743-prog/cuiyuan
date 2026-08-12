"""每日日记 API。

用户手写当天做了什么 → AI 给出总结与建议 → 把关键点记入长期记忆。

端点：
- ``GET    /api/v1/diary/``          最近日记列表
- ``GET    /api/v1/diary/{date}``    某天日记（无则返回空模板）
- ``PUT    /api/v1/diary/{date}``    保存手写内容（upsert）
- ``DELETE /api/v1/diary/{date}``    删除某天日记
- ``POST   /api/v1/diary/{date}/analyze``  AI 总结与建议 + 关键点记入记忆

日期一律 ``YYYY-MM-DD``（本地时区）。存储见 ``devai.diary.store.DiaryStore``。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.diary.store import DiaryStore
from devai.utils import get_diary_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/diary", tags=["diary"])


def _get_tenant_diary_store(tenant_id: str) -> DiaryStore:
    """获取租户的 DiaryStore（目录: ``<diary_dir>/tenants/<safe>/``）。"""
    from devai.api.store import APISessionStore

    safe = APISessionStore._sanitize_tenant_id(tenant_id)
    tenant_dir = get_diary_dir() / "tenants" / safe
    tenant_dir.mkdir(parents=True, exist_ok=True)
    return DiaryStore(tenant_dir)


# ── 请求模型 ──────────────────────────────────────────────────────────────────


class DiarySaveRequest(BaseModel):
    """保存日记内容。"""

    content: str = Field("", description="日记正文（markdown）")
    mood: str = Field("", description="心情标签（可选）")

    class Config:
        json_schema_extra = {"example": {"content": "今天完成了 X，明天计划 Y。", "mood": "充实"}}


# ── 工具 ──────────────────────────────────────────────────────────────────────


def _validate_date(date: str) -> str:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise HTTPException(status_code=400, detail=f"日期格式必须为 YYYY-MM-DD: {date!r}")
    return date


def _day_messages(tenant_id: str, date: str) -> list[dict]:
    """某天（本地时区）的会话消息，用于 AI 总结。"""
    try:
        from devai.api.deps import get_session_store

        s_store = get_session_store()
        convs = s_store.list_conversations(tenant_id, limit=200)
        out: list[dict] = []
        for c in convs:
            created = str(c.get("started_at") or "")[:10]
            if created == date:
                out.extend(s_store.get_messages(c.get("id", "")) or [])
        return out
    except Exception as exc:
        logger.debug("读取 %s 会话失败: %s", date, exc)
        return []


def _summarize_day_messages(messages: list[dict]) -> str:
    """把某天会话压缩成摘要输入（镜像 maintenance._build_today_summary）。"""
    lines: list[str] = []
    for m in messages[-40:]:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if len(content) > 300:
            content = content[:297] + "..."
        lines.append(f"[{role}] {content}")
    return "\n".join(lines)


DIARY_ANALYZE_PROMPT = """\
你是用户的日记助手。基于用户手写的日记和当天与 AI 的对话，输出三样东西：

1. summary — 一段简洁的中文总结：今天主要做了什么、有什么进展。
2. suggestions — 2~3 条具体、可执行的中文建议（改进点 / 明日计划 / 提醒），每条一句话。
3. key_points — 3~5 条值得长期记住的关键信息（具体事实：项目进展、重要决策、待办事项、
   学到的结论等），以便写入长期记忆供以后回忆。

## 用户今天手写的日记

{diary_content}

## 用户今天与 AI 的对话（摘要）

{conversation}

只输出一个 JSON 对象，不要有其它文字：
{{"summary": "...", "suggestions": ["...", "..."], "key_points": ["...", "..."]}}
"""


def _parse_analyze_json(text: Optional[str]) -> dict[str, Any]:
    """从 LLM 输出中稳健解析 JSON（容忍围栏/前后缀文字）。"""
    if not text:
        return {}
    text = text.strip()
    # 去掉 ```json ... ``` 围栏
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    # 兜底：提取第一个 {...}
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            data = {}
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("summary", "suggestions", "key_points"):
        v = data.get(key)
        if isinstance(v, str):
            out[key] = v
        elif isinstance(v, list):
            out[key] = [str(x).strip() for x in v if str(x).strip()]
    return out


# ── 端点 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="最近日记列表")
async def list_diaries(
    limit: int = 30,
    user: dict = Depends(get_current_user),
):
    """最近日记（含内容摘要），按日期倒序。"""
    store = _get_tenant_diary_store(user["tenant_id"])
    return {
        "entries": store.list_recent(limit=max(1, min(limit, 200))),
        "tenant_id": user["tenant_id"],
    }


@router.get("/{date}", summary="读取某天日记")
async def get_diary(date: str, user: dict = Depends(get_current_user)):
    """某天日记；不存在返回空模板。"""
    _validate_date(date)
    store = _get_tenant_diary_store(user["tenant_id"])
    return store.get_or_empty(date)


@router.put("/{date}", summary="保存日记")
async def save_diary(
    date: str,
    body: DiarySaveRequest,
    user: dict = Depends(get_current_user),
):
    """保存（upsert）某天手写日记。"""
    _validate_date(date)
    store = _get_tenant_diary_store(user["tenant_id"])
    try:
        entry = store.upsert(date, {
            "content": (body.content or "").strip(),
            "mood": (body.mood or "").strip(),
        })
    except Exception as e:
        logger.exception("保存日记失败 (tenant=%s, date=%s)", user["tenant_id"], date)
        raise HTTPException(status_code=500, detail=f"保存日记失败: {e}")
    logger.info("用户 %s 保存日记 %s", user["user_id"], date)
    return {"success": True, "entry": entry}


@router.delete("/{date}", summary="删除某天日记")
async def delete_diary(date: str, user: dict = Depends(get_current_user)):
    """删除某天日记。"""
    _validate_date(date)
    store = _get_tenant_diary_store(user["tenant_id"])
    if not store.delete(date):
        raise HTTPException(status_code=404, detail="日记不存在")
    logger.info("用户 %s 删除日记 %s", user["user_id"], date)
    return {"success": True, "date": date}


@router.post("/{date}/analyze", summary="AI 总结与建议（关键点记入记忆）")
async def analyze_diary(date: str, user: dict = Depends(get_current_user)):
    """基于手写日记 + 当天会话，生成总结、建议，并把关键点记入长期记忆。

    Returns:
        {
          "summary": str,
          "suggestions": [str],
          "key_points": [str],
          "memory_added": int,   # 实际写入长期记忆的关键点条数
          "diary": {...}          # 更新后的完整日记条目
        }
    """
    _validate_date(date)
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_diary_store(tenant_id)

    entry = store.get_or_empty(date)
    diary_content = str(entry.get("content") or "").strip()
    messages = _day_messages(tenant_id, date)
    conversation = _summarize_day_messages(messages)

    if not diary_content and not conversation:
        raise HTTPException(
            status_code=400,
            detail="这一天还没有任何内容：请先写日记，或等有当天对话后再分析",
        )

    prompt = DIARY_ANALYZE_PROMPT.format(
        diary_content=diary_content or "（今天还没手写日记，只根据对话总结）",
        conversation=conversation or "（当天没有对话记录）",
    )

    try:
        from devai.memory.maintenance import _call_llm

        output = _call_llm(prompt)
    except Exception as exc:
        logger.exception("日记分析 LLM 调用失败 (tenant=%s, date=%s)", tenant_id, date)
        raise HTTPException(status_code=500, detail=f"AI 分析失败: {exc}")

    if not output:
        raise HTTPException(status_code=502, detail="AI 无输出，请稍后重试")

    result = _parse_analyze_json(output)
    summary = str(result.get("summary") or "").strip()
    suggestions = result.get("suggestions") or []
    key_points = result.get("key_points") or []
    if not summary and not key_points:
        logger.warning("日记分析输出无法解析 (tenant=%s): %s", tenant_id, output[:300])
        raise HTTPException(status_code=502, detail="AI 输出无法解析，请重试")

    # 更新日记：总结 + 建议 + 关键点
    store.upsert(date, {
        "ai_summary": summary,
        "suggestions": suggestions,
        "key_points": key_points,
        "analyzed_at": _now_iso(),
    })

    # 关键点记入长期记忆（source=diary）
    memory_added = _write_key_points_to_memory(tenant_id, key_points)

    return {
        "summary": summary,
        "suggestions": suggestions,
        "key_points": key_points,
        "memory_added": memory_added,
        "diary": store.get_or_empty(date),
    }


def _now_iso() -> str:
    from devai.cron.tz import local_now

    return local_now().isoformat()


def _write_key_points_to_memory(tenant_id: str, key_points: list[str]) -> int:
    """把关键点写入长期记忆（memory 类型），返回成功条数。"""
    added = 0
    if not key_points:
        return 0
    try:
        from devai.api.routes.memories import _get_memory_store

        memory_store = _get_memory_store(tenant_id)
        for kp in key_points:
            kp = str(kp).strip()
            if not kp:
                continue
            try:
                r = memory_store.add("memory", kp)
                if isinstance(r, str) and r.startswith("Error:"):
                    logger.warning("关键点写入记忆失败: %s", r)
                    continue
                added += 1
            except Exception as exc:
                logger.warning("关键点写入记忆异常: %s", exc)
    except Exception as exc:
        logger.warning("获取记忆 store 失败（跳过关键点落记忆）: %s", exc)
    return added
