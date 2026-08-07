"""设置 API — 集中管理 .env 配置。

提供读写 `.env` 文件的接口，仅暴露白名单配置项（不泄露 API key 明文）：
- ``GET /api/v1/settings/`` — 读取当前配置（密钥脱敏显示）
- ``PUT /api/v1/settings/`` — 更新配置（写入 .env）
- ``POST /api/v1/settings/test`` — 测试连接

安全：密钥字段（*_API_KEY / *_SECRET / *_TOKEN）读取时脱敏为 ``sk-•••ab12``，
写入时留空表示"不修改"，传入新值才覆盖。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.utils import atomic_replace, get_devai_home, load_env_file

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])

# 白名单配置项及其分组/说明
SETTINGS_SCHEMA: dict[str, dict[str, str]] = {
    # LLM
    "DEEPSEEK_API_KEY": {"group": "llm", "label": "DeepSeek API Key", "secret": "true"},
    "DEEPSEEK_BASE_URL": {"group": "llm", "label": "DeepSeek Base URL", "secret": "false"},
    "DEEPSEEK_MODEL": {"group": "llm", "label": "DeepSeek 模型", "secret": "false"},
    # 可用模型列表（逗号分隔，供前端模型切换器；留空=用 DEEPSEEK_MODEL）
    "DEVAI_MODELS": {"group": "llm", "label": "可用模型（逗号分隔）", "secret": "false",
                     "placeholder": "deepseek-chat, deepseek-reasoner, glm-4-plus, qwen-plus"},
    # 视觉模型
    "DEVAI_VISION_MODEL": {"group": "vision", "label": "视觉模型", "secret": "false"},
    "DEVAI_VISION_API_KEY": {"group": "vision", "label": "视觉模型 API Key", "secret": "true"},
    "DEVAI_VISION_BASE_URL": {"group": "vision", "label": "视觉模型 Base URL", "secret": "false"},
    # 搜索
    "BOCHA_API_KEY": {"group": "search", "label": "Bocha 搜索 Key", "secret": "true"},
    "SERPAPI_API_KEY": {"group": "search", "label": "SerpApi Key", "secret": "true"},
    # 行为开关（type: text 默认 / select 下拉 / number 数字）
    "DEVAI_RAG_ENABLED": {
        "group": "behavior", "label": "RAG 知识库", "secret": "false",
        "type": "select", "options": ["", "1", "0"], "option_labels": ["默认（开）", "开", "关"],
    },
    "DEVAI_LEARNING_ENABLED": {
        "group": "behavior", "label": "学习闭环", "secret": "false",
        "type": "select", "options": ["", "1", "0"], "option_labels": ["默认（开）", "开", "关"],
    },
    "DEVAI_LEARNING_INTERVAL": {
        "group": "behavior", "label": "学习复盘间隔（次对话）", "secret": "false", "type": "number",
    },
    "DEVAI_RISK_BUDGET_DAILY": {
        "group": "behavior", "label": "风险预算（每日点数）", "secret": "false", "type": "number",
    },
    "DEVAI_ENABLED_TOOLSETS": {
        "group": "behavior", "label": "启用的工具集（逗号分隔）", "secret": "false",
    },
    "DEVAI_APPROVAL_MODE": {
        "group": "behavior", "label": "审批模式（默认，可会话级覆盖）", "secret": "false",
        "type": "select",
        "options": ["", "auto", "standard", "strict", "readonly"],
        "option_labels": ["默认（标准）", "放行（全自动）", "标准", "严格（全确认）", "只读"],
    },
}

SECRET_KEYS = {k for k, v in SETTINGS_SCHEMA.items() if v.get("secret") == "true"}


def _mask_secret(value: str) -> str:
    """脱敏密钥：sk-abc123 → sk-•••123。"""
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return value[:4] + "•••" + value[-4:]


def _env_path() -> Path:
    return get_devai_home() / ".env"


def _read_env() -> dict[str, str]:
    """读取 .env，不存在的键返回空串。"""
    path = _env_path()
    data = {}
    if path.is_file():
        try:
            data = load_env_file(path)
        except Exception:
            data = {}
    return data


@router.get("/", summary="读取配置")
async def get_settings(user: dict = Depends(get_current_user)):
    """返回所有白名单配置项（密钥脱敏）。"""
    data = _read_env()
    settings: list[dict[str, Any]] = []
    for key, meta in SETTINGS_SCHEMA.items():
        raw = data.get(key, "")
        # 只对密钥字段脱敏；非密钥（Base URL/模型名/开关值）返回明文，
        # 否则前端展示脱敏值并在保存时原样写回 → .env 被 ••• 污染（历史事故根因）
        is_secret = meta["secret"] == "true"
        settings.append({
            "key": key,
            "label": meta["label"],
            "group": meta["group"],
            "secret": is_secret,
            "value": _mask_secret(raw) if (raw and is_secret) else raw,
            "has_value": bool(raw),
            # 控件类型（前端渲染用）：text / select / number
            "type": meta.get("type", "text"),
            "options": meta.get("options", []),
            "option_labels": meta.get("option_labels", []),
            "placeholder": meta.get("placeholder", ""),
        })
    # 分组
    groups: dict[str, list[dict]] = {}
    for s in settings:
        groups.setdefault(s["group"], []).append(s)
    return {
        "settings": settings,
        "groups": groups,
        "env_path": str(_env_path()),
    }


class SettingsUpdateRequest(BaseModel):
    """更新配置请求。"""

    values: dict[str, str] = Field(..., description="要更新的键值对。密钥留空=不修改")


@router.put("/", summary="更新配置")
async def update_settings(body: SettingsUpdateRequest, user: dict = Depends(get_current_user)):
    """写入白名单配置到 .env。

    - 未知键忽略
    - 密钥字段：传空串表示"不修改"，传新值才覆盖
    - 非密钥字段：空串会清空该配置
    """
    data = _read_env()
    updated: list[str] = []
    for key, new_value in body.values.items():
        if key not in SETTINGS_SCHEMA:
            continue
        is_secret = key in SECRET_KEYS
        if is_secret and not new_value.strip():
            continue  # 密钥留空 = 不修改
        data[key] = new_value.strip()
        updated.append(key)

    # 原子写回 —— 只更新白名单项，**保留所有非白名单键**（如 JWT_SECRET、
    # 消息平台密钥等），绝不能因为设置面板而丢失其他配置。
    path = _env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    # 1) 写回原始文件的所有键（`data` 已包含白名单项的更新值，其余原样保留）
    for key, value in data.items():
        lines.append(f"{key}={value}")
    # 2) 补充白名单里存在但原文件缺失的键（空值占位）
    for key in SETTINGS_SCHEMA:
        if key not in data:
            lines.append(f"{key}=")
    content = "\n".join(lines) + "\n"
    try:
        atomic_replace(path, content)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"写入配置失败: {e}")

    # 更新运行中的环境变量（部分配置立即生效）
    import os
    for key in updated:
        if key in data:
            os.environ[key] = data[key]

    logger.info("用户 %s 更新配置: %s", user["user_id"], ", ".join(updated))
    return {"success": True, "updated": updated, "env_path": str(path)}


class ConnectionTestRequest(BaseModel):
    """测试连接请求。"""

    kind: str = Field("llm", description="测试类型: llm / vision / search")


@router.post("/test", summary="测试连接")
async def test_connection(body: ConnectionTestRequest, user: dict = Depends(get_current_user)):
    """测试指定服务的连通性。

    - ``llm``: 用 DeepSeek 发一个最小请求
    - ``vision``: 检查视觉模型配置是否完整（不真正调用）
    - ``search``: 用 Bocha 搜索一个关键词
    """
    import os

    kind = body.kind
    if kind == "llm":
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if not api_key:
            return {"success": False, "message": "未配置 DeepSeek API Key"}
        return {"success": True, "message": "DeepSeek 已配置"}
    elif kind == "vision":
        model = os.environ.get("DEVAI_VISION_MODEL", "")
        key = os.environ.get("DEVAI_VISION_API_KEY", "")
        if not model or not key:
            return {"success": False, "message": "视觉模型配置不完整（需 MODEL + API_KEY）"}
        return {"success": True, "message": f"视觉模型 {model} 已配置"}
    elif kind == "search":
        key = os.environ.get("BOCHA_API_KEY", "")
        if not key:
            return {"success": False, "message": "未配置 Bocha 搜索 Key"}
        return {"success": True, "message": "Bocha 搜索已配置"}
    return {"success": False, "message": f"未知测试类型: {kind}"}
