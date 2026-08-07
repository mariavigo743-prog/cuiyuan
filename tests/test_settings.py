"""设置 API 测试 — 确保白名单更新不丢失非白名单配置（如 JWT_SECRET）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _write_env(tmp_path, content: str):
    """写一个带非白名单键的 .env 到 tmp_path。"""
    from devai.utils import get_devai_home

    # 用 monkeypatch 重定向 DEVAI_HOME 由测试完成，这里直接用 tmp_path
    env_file = tmp_path / ".env"
    env_file.write_text(content, encoding="utf-8")
    return env_file


def test_settings_preserves_non_whitelist(monkeypatch, tmp_path, client):
    """更新白名单配置后，非白名单键（JWT_SECRET）必须保留。"""
    from devai.api.routes.settings import _env_path
    from devai.utils import get_devai_home

    # 重定向 DEVAI_HOME 到 tmp_path
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    # 重新导入让 _env_path 生效
    import importlib
    import devai.api.routes.settings as settings
    importlib.reload(settings)

    # 写一个含 JWT_SECRET 和注释的 .env
    settings._env_path().parent.mkdir(parents=True, exist_ok=True)
    settings._env_path().write_text(
        "DEEPSEEK_API_KEY=sk-real-key-12345\n"
        "DEVAI_JWT_SECRET=my-jwt-secret\n"
        "WECOM_CORP_ID=corp-abc\n",
        encoding="utf-8",
    )

    # 调用更新逻辑（直接调内部，避免依赖 client 认证）
    from devai.api.routes.settings import update_settings, SettingsUpdateRequest

    # 构造一个假 user
    class _User:
        pass
    user = {"user_id": "test", "tenant_id": "t1"}

    # 更新白名单项
    import asyncio
    req = SettingsUpdateRequest(values={"DEEPSEEK_API_KEY": "sk-new-key-99999"})
    result = asyncio.run(update_settings(req, user))

    # 读回文件验证
    content = settings._env_path().read_text(encoding="utf-8")
    assert "DEVAI_JWT_SECRET=my-jwt-secret" in content, "JWT_SECRET 被设置 API 删除了!"
    assert "WECOM_CORP_ID=corp-abc" in content, "非白名单键被删除!"
    assert "DEEPSEEK_API_KEY=sk-new-key-99999" in content, "白名单项应被更新"
