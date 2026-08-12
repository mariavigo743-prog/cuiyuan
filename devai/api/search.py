"""Web 搜索 + 记忆工具 — 多后端回退搜索与记忆读写。

从原 pool.py 拆分。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)



async def _tool_web_search(query: str, num: int = 5) -> str:
    """Web 搜索工具 — 多后端回退。

    依次尝试：
    1. Bocha 搜索（如配置 BOCHA_API_KEY）— 国内可访问，质量最好
    2. SerpApi（如配置 SERPAPI_API_KEY）— 稳定，需 API key
    3. 必应中国（cn.bing.com）— 免费，国内可达（BoCha 额度用完时的兜底）
    4. DuckDuckGo Lite — 免费，但国内直连通常超时（最后兜底）

    所有后端都失败时返回明确的错误信息（说明"连不上搜索服务"），
    而不是含糊的"搜索异常"。
    """
    import os

    if not query.strip():
        return json.dumps({"error": "搜索关键词为空"}, ensure_ascii=False)

    num = max(1, min(num, 10))

    # ── 熔断保护：搜索服务连续失败时快速失败，不真调后端 ──
    from devai.agent.circuit_breaker import CircuitOpenError, get_breaker

    _search_breaker = get_breaker("search")
    try:
        _search_breaker.before_call()
    except CircuitOpenError as e:
        return json.dumps({"error": f"搜索服务熔断保护中，请稍后再试。{e}"}, ensure_ascii=False)

    # 后端 1: Bocha 搜索（国内可达，质量最好）
    bocha_key = os.environ.get("BOCHA_API_KEY", "")
    if bocha_key:
        result = await _search_bocha(query, num, bocha_key)
        if result is not None:
            _search_breaker.record_success()
            return result
        logger.warning("Bocha 搜索失败，尝试下一个后端")

    # 后端 2: SerpApi
    serp_key = os.environ.get("SERPAPI_API_KEY", "")
    if serp_key:
        result = await _search_serpapi(query, num, serp_key)
        if result is not None:
            _search_breaker.record_success()
            return result
        logger.warning("SerpApi 搜索失败，尝试下一个后端")

    # 后端 3: 必应中国（免费，国内可达 —— BoCha 额度用完时自动降级到这里）
    try:
        result = await _search_bing(query, num)
        if result is not None:
            logger.info("web_search 使用必应免费后端（BoCha 可能额度不足）")
            _search_breaker.record_success()
            return result
    except Exception as e:
        logger.warning("必应搜索失败: %s", e)

    # 后端 4: DuckDuckGo Lite（最后兜底，国内通常超时）
    try:
        result = await _search_duckduckgo(query, num)
        if result is not None:
            _search_breaker.record_success()
            return result
    except Exception as e:
        logger.warning("DuckDuckGo 搜索失败: %s", e)

    # 全部失败 → 熔断记录失败（连续失败达阈值后触发熔断）
    _search_breaker.record_failure()
    return json.dumps(
        {"error": "搜索服务暂时无法连接。请检查网络或稍后重试。"},
        ensure_ascii=False,
    )


async def _search_serpapi(query: str, num: int, api_key: str) -> Optional[str]:
    """SerpApi 搜索 — 稳定可靠的付费搜索 API。"""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://serpapi.com/search.json",
                params={"q": query, "engine": "google", "num": num, "api_key": api_key},
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            results = data.get("organic_results", [])[:num]
            if not results:
                return json.dumps({"message": f"未找到与「{query}」相关的结果"}, ensure_ascii=False)
            formatted = [f"搜索: {query}\n"]
            for i, r in enumerate(results, 1):
                formatted.append(f"{i}. {r.get('title', '')}")
                snippet = r.get("snippet", "")
                if snippet:
                    formatted.append(f"   {snippet}")
            return "\n".join(formatted)
    except Exception as e:
        logger.warning("SerpApi 异常: %s", e)
        return None


async def _search_bing(query: str, num: int) -> Optional[str]:
    """必应中国搜索 — 免费、国内可达，作为 BoCha 额度用完时的兜底。

    用正则提取 cn.bing.com/search 的 HTML 中的标题（<h2><a>）和摘要（<p>）。
    """
    import re

    import httpx

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get(
            "https://cn.bing.com/search",
            params={"q": query},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"},
        )
        if resp.status_code != 200:
            return None

        text = resp.text

        # 直接提取所有 h2 标题 + 摘要（已验证 HTML 含 <h2><a>标题</a></h2>）
        title_matches = re.findall(r'<h2[^>]*><a[^>]*>(.*?)</a>', text, re.S)
        results: list[dict] = []
        for tm in title_matches:
            title = re.sub(r"<[^>]+>", "", tm).strip()
            if not title:
                continue
            results.append({"title": title, "snippet": ""})
            if len(results) >= num:
                break

        if not results:
            return json.dumps({"message": f"未找到与「{query}」相关的结果"}, ensure_ascii=False)

        formatted = [f"搜索: {query}\n"]
        for i, r in enumerate(results, 1):
            formatted.append(f"{i}. {r['title']}")
            if r.get("snippet"):
                formatted.append(f"   {r['snippet']}")
        return "\n".join(formatted)


async def _search_duckduckgo(query: str, num: int) -> Optional[str]:
    """DuckDuckGo Lite 搜索 — 免费，HTML 端点更轻量。"""
    import httpx

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get(
            "https://lite.duckduckgo.com/lite/",
            params={"q": query},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) DevAI/1.0"},
        )
        if resp.status_code != 200:
            return None

        # Lite 端点的表格结构解析
        from html.parser import HTMLParser

        class LiteParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.results: list[dict] = []
                self._current: Optional[dict] = None
                self._link_href = ""
                self._cell = ""
                self._in_td = False
                self._in_a = False
                self._skip = False

            def handle_starttag(self, tag, attrs):
                attrs_dict = dict(attrs)
                if tag == "a" and self._in_td:
                    self._in_a = True
                    self._link_href = attrs_dict.get("href", "")
                    self._cell = ""
                elif tag == "td":
                    self._in_td = True
                    self._cell = ""
                    self._skip = False

            def handle_data(self, data):
                if self._in_td:
                    self._cell += data

            def handle_endtag(self, tag):
                if tag == "a" and self._in_a:
                    self._in_a = False
                    if self._link_href.startswith("http") and self._cell.strip():
                        self._current = {
                            "title": self._cell.strip(),
                            "url": self._link_href,
                            "snippet": "",
                        }
                        self.results.append(self._current)
                elif tag == "td" and self._in_td:
                    self._in_td = False
                    # 摘要列（第二个 td 列）
                    if self._current and not self._current["snippet"] and self._cell.strip():
                        self._current["snippet"] = self._cell.strip()[:200]

        parser = LiteParser()
        parser.feed(resp.text)
        results = [r for r in parser.results if r["title"]][:num]

        if not results:
            return json.dumps({"message": f"未找到与「{query}」相关的结果"}, ensure_ascii=False)

        formatted = [f"搜索: {query}\n"]
        for i, r in enumerate(results, 1):
            formatted.append(f"{i}. {r['title']}")
            if r.get("snippet"):
                formatted.append(f"   {r['snippet']}")
        return "\n".join(formatted)


async def _search_bocha(query: str, num: int, api_key: str) -> Optional[str]:
    """博查搜索 — 国内可用的 OpenAI 兼容搜索 API。"""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.bochaai.com/v1/web-search",
                json={"query": query, "count": num},
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            results = data.get("data", {}).get("webPages", {}).get("value", [])[:num]
            if not results:
                return json.dumps({"message": f"未找到与「{query}」相关的结果"}, ensure_ascii=False)
            formatted = [f"搜索: {query}\n"]
            for i, r in enumerate(results, 1):
                formatted.append(f"{i}. {r.get('name', '')}")
                snippet = r.get("snippet", "")
                if snippet:
                    formatted.append(f"   {snippet}")
            return "\n".join(formatted)
    except Exception as e:
        logger.warning("Bocha 搜索异常: %s", e)
        return None

    except Exception as e:
        return json.dumps({"error": f"搜索异常: {e}"}, ensure_ascii=False)


async def _tool_memory_search(query: str, memory_store: Optional[Any]) -> str:
    """搜索记忆库。"""
    if memory_store is None:
        return "记忆系统未初始化。"

    query = query.strip()
    if not query:
        return "请提供搜索关键词。"

    try:
        results = memory_store.search(query)
        if not results:
            return f"未找到与「{query}」相关的记忆。"

        # 命中的记忆视为"被用到"，更新热度 + 访问计数（延迟冷记忆降权）。
        # 只对活跃 target 计数；归档条目（target=archive）命中不计数。
        meta = getattr(memory_store, "_meta_store", None)
        if meta is not None:
            for r in results[:5]:
                if r.get("target") not in ("memory", "user"):
                    continue
                try:
                    meta.touch(r.get("target", "memory"), r.get("content", ""))
                except Exception:
                    pass

        lines = [f"记忆搜索结果 ({len(results)} 条):"]
        for r in results[:5]:
            lines.append(f"- [{r.get('target', 'memory')}] {r.get('content', '')[:200]}")
        return "\n".join(lines)
    except AttributeError:
        # 简易关键词匹配回退
        snapshot = memory_store.get_snapshot()
        all_entries = snapshot.memory_entries + snapshot.user_entries
        matched = [e for e in all_entries if query.lower() in e.lower()]
        if not matched:
            return f"未找到与「{query}」相关的记忆。"
        lines = [f"记忆搜索结果 ({len(matched)} 条):"]
        for m in matched[:5]:
            lines.append(f"- {m[:200]}")
        return "\n".join(lines)


async def _tool_memory_add(content: str, target: str, memory_store: Optional[Any]) -> str:
    """添加记忆。"""
    if memory_store is None:
        return "记忆系统未初始化。"

    content = content.strip()
    if not content:
        return "记忆内容不能为空。"

    try:
        result = memory_store.add(target if target in ("memory", "user") else "memory", content)
        # 注入防线：memory_store.add 内部会扫描注入并返回 "Error: ..."，
        # 必须检查返回值——否则注入内容被拒仍误导模型"已保存"。
        result_str = str(result)
        if result_str.startswith("Error"):
            return f"记忆未保存：{result_str}"
        return f"已保存记忆: {content[:100]}..."
    except Exception as e:
        return f"保存记忆失败: {e}"


# ── Agent Pool ──────────────────────────────────────────────────────────────────


