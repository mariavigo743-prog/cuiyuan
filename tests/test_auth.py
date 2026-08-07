"""多租户认证端到端测试。

使用独立的临时 DEVAI_HOME 隔离测试数据，不影响真实 ~/.devai。
通过 TestClient 直接调用应用，不依赖运行中的服务。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 指向临时 DEVAI_HOME（必须在导入 devai 前设置）
_TMP_HOME = tempfile.mkdtemp(prefix="devai-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
# 关闭 RAG（避免加载无关知识库）
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from devai.api.app import create_app

app = create_app()
client = TestClient(app)

passed = 0
failed = 0
failures = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failed += 1
        failures.append(name)
        print(f"  ❌ {name} — {detail[:150]}")


print("=" * 60)
print("多租户认证测试 (DEVAI_HOME=" + _TMP_HOME + ")")
print("=" * 60)

# ── 1. 无 token 访问受保护端点 → 401 ──
print("\n[1] 认证闸门")
r = client.get("/api/v1/conversations/")
check("无 token 访问 → 401", r.status_code == 401, str(r.status_code))
r = client.get("/api/v1/memories/")
check("无 token 访问 memories → 401", r.status_code == 401, str(r.status_code))
r = client.get("/api/v1/knowledge/")
check("无 token 访问 knowledge → 401", r.status_code == 401, str(r.status_code))
r = client.get("/api/health")
check("health 无需认证 → 200", r.status_code == 200, str(r.status_code))

# ── 2. 注册 ──
print("\n[2] 租户注册")
r = client.post("/api/v1/auth/register", json={
    "tenant_id": "acme", "password": "Str0ngPass!", "display_name": "Acme Inc",
})
check("注册 acme → 201", r.status_code == 201, f"{r.status_code}: {r.text[:120]}")
acme_token = r.json().get("access_token", "")
acme_refresh = r.json().get("refresh_token", "")
check("注册返回 access token", bool(acme_token), "no token")

r = client.post("/api/v1/auth/register", json={
    "tenant_id": "acme", "password": "AnotherPass1",
})
check("重复注册 acme → 409", r.status_code == 409, str(r.status_code))

r = client.post("/api/v1/auth/register", json={
    "tenant_id": "short", "password": "short",  # 密码不足 8 位
})
check("密码过短 → 422", r.status_code == 422, str(r.status_code))

# ── 3. 登录 ──
print("\n[3] 租户登录")
r = client.post("/api/v1/auth/login", json={
    "tenant_id": "acme", "password": "Str0ngPass!",
})
check("登录正确 → 200", r.status_code == 200, f"{r.status_code}: {r.text[:120]}")
acme_token = r.json().get("access_token", "")

r = client.post("/api/v1/auth/login", json={
    "tenant_id": "acme", "password": "WrongPass!",
})
check("密码错误 → 401", r.status_code == 401, str(r.status_code))

r = client.post("/api/v1/auth/login", json={
    "tenant_id": "nonexistent", "password": "Whatever1",
})
check("不存在的租户 → 401（防枚举）", r.status_code == 401, str(r.status_code))

# ── 4. 带 token 访问受保护端点 ──
print("\n[4] 认证后访问")
H = {"Authorization": f"Bearer {acme_token}"}
r = client.get("/api/v1/conversations/", headers=H)
check("带 token 访问 → 200", r.status_code == 200, str(r.status_code))

r = client.get("/api/v1/memories/", headers=H)
check("带 token 访问 memories → 200", r.status_code == 200, str(r.status_code))

# 坏 token
r = client.get("/api/v1/conversations/", headers={"Authorization": "Bearer bad.token.here"})
check("坏 token → 401", r.status_code == 401, str(r.status_code))

# ── 5. 跨租户隔离 ──
print("\n[5] 租户隔离")
r = client.post("/api/v1/auth/register", json={
    "tenant_id": "other", "password": "OtherPass!1",
})
check("注册 other 租户 → 201", r.status_code == 201, str(r.status_code))
other_token = r.json().get("access_token", "")
H_other = {"Authorization": f"Bearer {other_token}"}

# acme 创建一个会话（直接建会话记录，不走 LLM，避免测试环境缺 API key）
from devai.api.deps import get_session_store
acme_conv = get_session_store().create_conversation(
    tenant_id="acme", user_id="default", title="隔离测试会话",
)
check("acme 创建会话", bool(acme_conv), str(acme_conv))

# other 尝试访问 acme 的会话 → 403
if acme_conv:
    r = client.get(f"/api/v1/conversations/{acme_conv}", headers=H_other)
    check("跨租户访问会话 → 403", r.status_code == 403, str(r.status_code))
    r = client.delete(f"/api/v1/conversations/{acme_conv}", headers=H_other)
    check("跨租户删除会话 → 403", r.status_code == 403, str(r.status_code))

# other 看不到 acme 的会话列表
r = client.get("/api/v1/conversations/", headers=H_other)
other_convs = r.json().get("conversations", [])
check("other 看不到 acme 会话", len(other_convs) == 0, f"{len(other_convs)} convs")

# ── 6. Token 刷新 ──
print("\n[6] Token 刷新")
r = client.post("/api/v1/auth/token/refresh", json={"refresh_token": acme_refresh})
check("刷新 token → 200", r.status_code == 200, f"{r.status_code}: {r.text[:80]}")
new_token = r.json().get("access_token", "")
check("刷新返回新 access token", bool(new_token), "no new token")
r = client.get("/api/v1/conversations/", headers={"Authorization": f"Bearer {new_token}"})
check("新 token 可用 → 200", r.status_code == 200, str(r.status_code))

r = client.post("/api/v1/auth/token/refresh", json={"refresh_token": "invalid.refresh.token"})
check("无效 refresh → 401", r.status_code == 401, str(r.status_code))

# ── 汇总 ──
print("\n" + "=" * 60)
print(f"结果: {passed} 通过, {failed} 失败")
if failures:
    print("失败项: " + ", ".join(failures))
else:
    print("🎉 全部通过")
print("=" * 60)
sys.exit(1 if failed else 0)
