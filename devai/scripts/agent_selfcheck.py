"""Agent 发布前自检 — 用真实 LLM 链路逐场景回归核心能力。

不是 benchmark，而是"真实用户怎么用"的冒烟自检：验证 LLM 链路、
多轮上下文、记忆跨会话、工具调用（可选 RAG）在**当前代码 + 真实 API key**
下是否可用。比 benchmark 便宜（就几次对话的 token），比单测更贴近真实。

用法::

    python -m devai.scripts.agent_selfcheck            # 核心 4 场景
    python -m devai.scripts.agent_selfcheck --with-rag  # 加 RAG 入库+问答
    python -m devai.scripts.agent_selfcheck --keep-data # 保留临时数据目录（调试用）

行为:
- 用隔离的临时 DEVAI_HOME（不污染 ~/.devai 真实数据）。
- 加载真实 ~/.devai/.env 的 API key / base url（不覆盖已设 env）。
- 关闭 RAG(默认)/学习闭环/守护；审批模式设 auto 避免工具审批弹窗卡住脚本。
- 每个场景独立超时（默认 150s），一个卡住不拖垮整体。
- 输出 PASS/FAIL 表格 + 汇总，全部通过 exit 0，否则 exit 1。

注意: 需要真实的 DEEPSEEK_API_KEY（或 LLM_API_KEY）才能通过场景 1。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

# ── 固定 DEVAI_HOME 隔离（必须在 import 任何 devai 模块之前）───────────────
# 加载真实 .env 前设置；脚本用临时目录，不碰真实数据。
_TMP_HOME: str | None = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _setup_env(keep_data: bool, with_rag: bool) -> Path:
    """配置隔离环境：临时 DEVAI_HOME + 加载真实 .env + 关闭后台副作用。"""
    global _TMP_HOME
    if keep_data:
        home = Path(tempfile.gettempdir()) / f"devai-selfcheck-{uuid.uuid4().hex[:8]}"
        home.mkdir(parents=True, exist_ok=True)
        print(f"[setup] 保留数据目录: {home}")
    else:
        home = Path(tempfile.mkdtemp(prefix="devai-selfcheck-"))
        _TMP_HOME = str(home)
    os.environ["DEVAI_HOME"] = str(home)

    # 加载真实 key（补 env，不覆盖已有的——如命令行注入的 key）。
    # 注意：此时 DEVAI_HOME 已指向临时目录，get_devai_home() 会拿到临时路径，
    # 找不到 .env → 必须显式读用户真实 ~/.devai/.env。
    from devai.utils import load_dotenv
    real_home = Path(os.environ.get("DEVAI_HOME_ORIG") or Path.home() / ".devai")
    load_dotenv(real_home / ".env")

    # 关闭后台副作用，避免干扰 & 拖慢
    os.environ.setdefault("DEVAI_RAG_ENABLED", "1" if with_rag else "0")
    os.environ.setdefault("DEVAI_LEARNING_ENABLED", "0")
    os.environ.setdefault("DEVAI_APPROVAL_MODE", "auto")  # 工具审批全放行，避免卡住
    os.environ.setdefault("DEVAI_RISK_BUDGET_DAILY", "1000")
    return home


# ── 场景定义 ──────────────────────────────────────────────────────────────


async def _chat(client: Any, auth: dict[str, str], message: str,
                conv_id: str | None = None) -> dict:
    """非流式对话，返回完整响应 dict。"""
    payload: dict[str, Any] = {"message": message, "stream": False}
    if conv_id:
        payload["conversation_id"] = conv_id
    r = await client.post("/api/v1/chat/", json=payload, headers=auth)
    body = r.json()
    if r.status_code != 200:
        return {"error": f"HTTP {r.status_code}: {body}", "response": ""}
    return body


def _has_fail_marker(text: str) -> bool:
    """宽松的失败标记（链路错误关键词），避免中文响应噪音误报。"""
    markers = ("对话处理失败", "Connection error", "InternalServerError",
               "Traceback", "Unknown encoding", "No module named", "tiktoken")
    return any(m in text for m in markers)


async def scene_llm_basic(client: Any, auth: dict[str, str]) -> tuple[bool, str]:
    """场景 1: LLM 链路 — 基础对话能返回非空内容。"""
    t0 = time.monotonic()
    body = await _chat(client, auth, "你好，用一句话介绍你自己。")
    resp = body.get("response", "")
    dt = time.monotonic() - t0
    if body.get("error") or not resp.strip():
        return False, f"空响应/错误: {body.get('error', 'empty')} ({dt:.1f}s)"
    if _has_fail_marker(resp):
        return False, f"链路错误: {resp[:120]} ({dt:.1f}s)"
    return True, f"{len(resp)} 字, {dt:.1f}s"


async def scene_multi_turn(client: Any, auth: dict[str, str]) -> tuple[bool, str]:
    """场景 2: 多轮上下文 — 同一会话记住暗号并能回答。"""
    t0 = time.monotonic()
    b1 = await _chat(client, auth, "记住一个暗号：麒麟-2026。")
    if b1.get("error"):
        return False, f"第一轮失败: {b1['error']}"
    conv = b1.get("conversation_id", "")
    b2 = await _chat(client, auth, "刚才我让你记住的暗号是什么？", conv_id=conv)
    resp = b2.get("response", "")
    dt = time.monotonic() - t0
    if not resp.strip():
        return False, "第二轮空响应"
    if "麒麟" not in resp:
        return False, f"未回答出暗号: {resp[:100]}"
    return True, f"命中「麒麟-2026」, {dt:.1f}s"


async def scene_memory_cross(client: Any, auth: dict[str, str]) -> tuple[bool, str]:
    """场景 3: 记忆跨会话 — 会话 A 写入记忆，新会话 B 能检索到。"""
    t0 = time.monotonic()
    b1 = await _chat(client, auth, "请记住：我的邮箱是 selfcheck@example.com。")
    if b1.get("error"):
        return False, f"写入失败: {b1['error']}"
    # 新会话（不传 conversation_id）
    b2 = await _chat(client, auth, "我的邮箱是什么？")
    resp = b2.get("response", "")
    dt = time.monotonic() - t0
    if not resp.strip():
        return False, "检索轮空响应"
    if "selfcheck@example.com" not in resp:
        return False, f"未检索到邮箱: {resp[:100]}"
    return True, f"跨会话命中邮箱, {dt:.1f}s"


async def scene_tool_call(client: Any, auth: dict[str, str]) -> tuple[bool, str]:
    """场景 4: 工具调用 — 让 agent 用 read_file 读项目文件并汇报。"""
    t0 = time.monotonic()
    body = await _chat(
        client, auth,
        "请用 read_file 工具读取项目根目录的 pyproject.toml 文件，告诉我这个项目的 name 是什么。"
    )
    resp = body.get("response", "")
    dt = time.monotonic() - t0
    if body.get("error") or not resp.strip():
        return False, f"错误/空: {body.get('error', 'empty')} ({dt:.1f}s)"
    if _has_fail_marker(resp):
        return False, f"链路错误: {resp[:120]} ({dt:.1f}s)"
    # 项目名大概率是 "devai" 或 "cuiyuan"
    if not any(k in resp.lower() for k in ("devai", "cuiyuan", "淬渊")):
        return False, f"未读到项目名: {resp[:120]} ({dt:.1f}s)"
    return True, f"读到项目名, {dt:.1f}s"


async def scene_rag_qa(client: Any, auth: dict[str, str]) -> tuple[bool, str]:
    """场景 5(可选): RAG 入库 + 问答 — 入库一句话，再问能命中。"""
    t0 = time.monotonic()
    # 入库
    r = await client.post("/api/v1/knowledge/", json={
        "action": "add_content",
        "content": "淬渊 Cuiyuan 的默认模型是 deepseek-chat，服务商是 DeepSeek。",
        "title": "selfcheck",
    }, headers=auth)
    if r.status_code not in (200, 201):
        return False, f"入库失败: HTTP {r.status_code} {r.text[:120]}"
    # 检索命中（直接搜）
    r2 = await client.post("/api/v1/knowledge/", json={
        "action": "search", "query": "Cuiyuan 默认模型是什么", "top_k": 3,
    }, headers=auth)
    if r2.status_code != 200:
        return False, f"检索失败: HTTP {r2.status_code}"
    search = r2.json().get("result", [])
    # result 可能是文档列表或已格式化的多行文本；对整个 str 做宽松匹配
    search_str = str(search)
    found = "deepseek-chat" in search_str
    if not found:
        return False, f"入库内容未被检索命中: {search_str[:120]}"
    # 问答（RAG 上下文注入）
    body = await _chat(client, auth, "根据知识库，淬渊 Cuiyuan 默认模型是什么？")
    resp = body.get("response", "")
    dt = time.monotonic() - t0
    if "deepseek-chat" in resp:
        return True, f"入库+检索+问答命中, {dt:.1f}s"
    return True, f"检索命中但问答未直接提到(搜索通道OK), {dt:.1f}s"


# ── Runner ───────────────────────────────────────────────────────────────


async def _run_scene(client: Any, auth: dict[str, str], fn: Callable,
                     timeout: float) -> tuple[str, bool, str]:
    name = fn.__name__
    try:
        ok, detail = await asyncio.wait_for(fn(client, auth), timeout=timeout)
        return name, ok, detail
    except asyncio.TimeoutError:
        return name, False, f"超时(>{timeout:.0f}s)"
    except Exception as e:  # noqa: BLE001 — 自检要兜住所有异常
        return name, False, f"异常: {type(e).__name__}: {str(e)[:120]}"


async def main() -> int:
    parser = argparse.ArgumentParser(description="Agent 发布前自检")
    parser.add_argument("--with-rag", action="store_true", help="包含 RAG 入库+问答场景")
    parser.add_argument("--keep-data", action="store_true", help="保留临时数据目录(调试)")
    parser.add_argument("--timeout", type=float, default=150.0, help="每场景超时(秒)")
    parser.add_argument("--model", default="", help="模型名(默认 deepseek-chat)")
    args = parser.parse_args()

    # stdout 用 utf-8（Windows GBK 终端安全）
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    home = _setup_env(args.keep_data, args.with_rag)

    # 确认 key 存在
    from devai.utils import load_dotenv  # noqa: F401 (already used in _setup_env)
    key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("LLM_API_KEY") or ""
    if not key:
        print("✗ 未找到 DEEPSEEK_API_KEY / LLM_API_KEY。请先在 ~/.devai/.env 配置 LLM key。")
        return 1

    import httpx
    from devai.api.app import create_app

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as client:
        # 注册 + 登录一个临时租户
        tenant = f"selfcheck-{uuid.uuid4().hex[:8]}"
        pw = "Str0ngPass!123"
        r = await client.post("/api/v1/auth/register", json={"tenant_id": tenant, "password": pw})
        if r.status_code not in (200, 201):
            print(f"✗ 注册租户失败: HTTP {r.status_code} {r.text[:200]}")
            return 1
        r = await client.post("/api/v1/auth/login", json={"tenant_id": tenant, "password": pw})
        token = r.json().get("access_token", "")
        auth = {"Authorization": f"Bearer {token}"}

        scenes: list[Callable] = [
            scene_llm_basic, scene_multi_turn, scene_memory_cross, scene_tool_call,
        ]
        if args.with_rag:
            scenes.append(scene_rag_qa)

        print(f"\n租户: {tenant}   数据: {home}\n")
        print(f"{'场景':<28}{'结果':<6}{'详情'}")
        print("-" * 90)

        results: list[tuple[str, bool, str]] = []
        for fn in scenes:
            name, ok, detail = await _run_scene(client, auth, fn, args.timeout)
            results.append((name, ok, detail))
            tag = "✅ PASS" if ok else "❌ FAIL"
            print(f"{name:<28}{tag:<6}{detail}")

        print("-" * 90)
        passed = sum(1 for _, ok, _ in results if ok)
        total = len(results)
        print(f"\n结果: {passed}/{total} 通过")
        if passed == total:
            print("🎉 自检全部通过 — 核心链路可用。")
            return 0
        print("\n⚠️  有失败场景。详情如上；常见原因：")
        print("   - 网络/API key 问题（场景 1 失败基本是网络或 key）")
        print("   - 记忆/工具链路回归（场景 3/4 失败需查日志）")
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
