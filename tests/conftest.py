"""pytest 共享 fixture — 隔离的 DEVAI_HOME + TestClient。

所有测试用独立的临时 DEVAI_HOME，不污染真实 ~/.devai。
必须在导入任何 devai 模块前设置 DEVAI_HOME。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

# 确保项目根目录在 sys.path（conftest 位于 tests/ 下）
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# test_auth.py 是脚本式测试（自带 sys.exit），不按 pytest 收集
collect_ignore = ["test_auth.py"]

# 关闭 RAG / 学习闭环 / 守护监控（测试环境不要后台副作用）
os.environ.setdefault("DEVAI_HOME", tempfile.mkdtemp(prefix="devai-pytest-"))
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")
os.environ.setdefault("DEVAI_LEARNING_ENABLED", "0")
os.environ.setdefault("DEVAI_RISK_BUDGET_DAILY", "10")
# 测试用假 LLM key（不真正调用外部）
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")
os.environ.setdefault("DEEPSEEK_BASE_URL", "http://test.local/v1")


@pytest.fixture(scope="session")
def client():
    """提供 TestClient（隔离 DEVAI_HOME）。"""
    from fastapi.testclient import TestClient
    from devai.api.app import create_app

    app = create_app()
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def auth_headers(client):
    """注册并登录一个测试租户，返回带 Authorization 的 header。"""
    # 注册一个唯一的测试租户
    import uuid

    tenant_id = f"t-{uuid.uuid4().hex[:8]}"
    password = "Str0ngPass!123"
    r = client.post("/api/v1/auth/register", json={
        "tenant_id": tenant_id, "password": password,
    })
    assert r.status_code == 201, f"注册失败: {r.text}"

    r = client.post("/api/v1/auth/login", json={
        "tenant_id": tenant_id, "password": password,
    })
    assert r.status_code == 200, f"登录失败: {r.text}"
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="function")
def reset_budget():
    """每个测试后重置风险预算，避免状态泄漏。"""
    yield
    from devai.tools.risk import reset_budget
    reset_budget()
