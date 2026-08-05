"""网络搜索工具 — 实时互联网信息检索。

支持：
- DuckDuckGo 搜索（免费，无需 API Key）
- 可配置 SerpApi（需要 API Key，结果更精准）
"""

from __future__ import annotations

import logging
from typing import Any, Optional
import httpx

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)


def register_web_search_tool() -> None:
    """注册 web_search 工具。"""
    registry.register(
        "web_search",
        "web",
        {
            "name": "web_search",
            "description": (
                "实时网络搜索工具。用于获取最新信息、新闻、研究论文、产品评论等。\n\n"
                "**适用场景：**\n"
                "- 查询最新新闻或事件\n"
                "- 搜索技术文档或 API 参考\n"
                "- 查找产品评论或比较\n"
                "- 验证实时信息（天气、股票、 sports 比分等）\n"
                "- 搜索最新的研究或博客文章\n\n"
                "**注意事项：**\n"
                "- 默认使用 DuckDuckGo（免费，无需 API Key）\n"
                "- 可配置 SerpApi 获得更精准结果（需要 API Key）\n"
                "- 搜索结果可能被搜索引擎限流\n\n"
                "参数：\n"
                "- `query`: 搜索关键词（必填）\n"
                "- `num_results`: 返回结果数量，默认 5，最大 10\n"
                "- `time_range`: 时间范围，可选：`'d'`（天）/`'w'`（周）/`'m'`（月）/`'y'`（年），默认全部"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词。支持高级语法（如 site:github.com, filetype:pdf）。",
                    },
                    "num_results": {
                        "type": "integer",
                        "description": "最大返回结果数量（默认 5，最大 10）",
                        "default": 5,
                    },
                    "time_range": {
                        "type": "string",
                        "description": "时间范围筛选：'d'=天内，'w'=周内，'m'=月内，'y'=年内",
                        "enum": ["d", "w", "m", "y"],
                    },
                },
                "required": ["query"],
            },
        },
        handle_web_search,
        description="实时网络搜索（DuckDuckGo/SerpApi）",
    )


def handle_web_search(args: dict, agent: Any = None) -> dict:
    """执行网络搜索。

    Args:
        args: 工具参数字典。
            - query (str): 搜索关键词。
            - num_results (int): 最大返回数，默认 5。
            - time_range (str, optional): 时间范围。
        agent: Agent 实例（未使用）。

    Returns:
        {
            "success": bool,
            "query": str,
            "results": list[dict],
            "total": int,
            "source": "duckduckgo" | "serpapi"
        }
    """
    import os

    query = args.get("query", "")
    if not query or not query.strip():
        return tool_error("query 为必填项")

    num_results = args.get("num_results", 5)
    if not isinstance(num_results, int) or num_results < 1:
        num_results = 5
    num_results = min(num_results, 10)  # 安全上限

    time_range = args.get("time_range")

    # 优先使用 SerpApi（如果有 API Key）
    serpapi_key = os.environ.get("SERPAPI_API_KEY", "")
    if serpapi_key:
        logger.info("使用 SerpApi 进行网络搜索 (query=%r)", query)
        return _search_with_serpapi(query, num_results, time_range, serpapi_key)
    else:
        logger.info("使用 DuckDuckGo 进行网络搜索 (query=%r)", query)
        return _search_with_duckduckgo(query, num_results, time_range)


def _search_with_duckduckgo(query: str, num_results: int, time_range: Optional[str]) -> dict:
    """使用 DuckDuckGo HTML API 进行搜索。

    DuckDuckGo 免费使用，但结果数量有限（约 10-20 条）。
    """
    try:
        # DuckDuckGo HTML 搜索端点
        base_url = "https://html.duckduckgo.com/html/"

        params = {
            "q": query,
        }

        # 时间范围映射
        if time_range:
            # DuckDuckGo 时间参数：d=w (周), d=m (月), d=y (年)
            params["df"] = time_range

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/91.0.4472.124 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

        with httpx.Client(timeout=30.0) as client:
            resp = client.get(base_url, params=params, headers=headers)
            resp.raise_for_status()

            html = resp.text

            # 简单解析 HTML 提取结果
            results = _parse_duckduckgo_html(html, num_results)

        if not results:
            return {
                "success": True,
                "query": query,
                "results": [],
                "total": 0,
                "source": "duckduckgo",
                "note": "未找到结果，可能搜索词需要调整或网络限流",
            }

        return {
            "success": True,
            "query": query,
            "results": results,
            "total": len(results),
            "source": "duckduckgo",
        }

    except httpx.TimeoutException:
        logger.warning("DuckDuckGo 搜索超时 (query=%r)", query)
        return tool_error("搜索超时，请稍后重试")
    except httpx.RequestError as e:
        logger.error("DuckDuckGo 搜索失败：%s", e)
        return tool_error(f"网络错误：{str(e)}")
    except Exception as e:
        logger.exception("DuckDuckGo 搜索异常 (query=%r)", query)
        return tool_error(f"搜索失败：{str(e)}")


def _parse_duckduckgo_html(html: str, max_results: int) -> list[dict]:
    """解析 DuckDuckGo HTML 搜索结果。

    使用简单字符串匹配，避免依赖 BeautifulSoup。
    """
    import re
    from html import unescape

    results = []

    # 提取结果块
    # DuckDuckGo 结果格式：<a class="result__a" href="...">标题</a>
    title_pattern = r'<a\s+class="result__a"\s+href="([^"]+)">([^<]+)</a>'
    # 摘要格式：<a class="result__snippet" ...>摘要</a>
    snippet_pattern = r'<a\s+class="result__snippet"[^>]*>([^<]+)</a>'

    titles = re.findall(title_pattern, html, re.IGNORECASE)
    snippets = re.findall(snippet_pattern, html, re.IGNORECASE)

    for i, (url, title) in enumerate(titles[:max_results]):
        # 清理 HTML 实体
        title_clean = unescape(title)
        url_clean = unescape(url)

        # 清理 URL（DuckDuckGo 使用重定向链接）
        if url_clean.startswith("//"):
            url_clean = "https:" + url_clean
        elif not url_clean.startswith("http"):
            continue  # 跳过非 HTTP 链接

        snippet = unescape(snippets[i]) if i < len(snippets) else ""

        results.append({
            "title": title_clean,
            "url": url_clean,
            "snippet": snippet.strip(),
        })

        if len(results) >= max_results:
            break

    return results


def _search_with_serpapi(
    query: str, num_results: int, time_range: Optional[str], api_key: str
) -> dict:
    """使用 SerpApi 进行搜索（需要 API Key）。

    SerpApi 提供 Google 搜索结果，更精准但需要付费。
    """
    try:
        base_url = "https://serpapi.com/search"

        params = {
            "engine": "google",
            "q": query,
            "api_key": api_key,
            "num": num_results,
        }

        # 时间范围映射
        if time_range:
            # Google 时间参数：qdr:d (天), qdr:w (周), qdr:m (月), qdr:y (年)
            params["qdr"] = time_range

        with httpx.Client(timeout=30.0) as client:
            resp = client.get(base_url, params=params)
            resp.raise_for_status()
            data = resp.json()

        organic_results = data.get("organic_results", [])

        results = []
        for r in organic_results[:num_results]:
            results.append({
                "title": r.get("title", ""),
                "url": r.get("link", ""),
                "snippet": r.get("snippet", ""),
                "position": r.get("position", 0),
            })

        if not results:
            return {
                "success": True,
                "query": query,
                "results": [],
                "total": 0,
                "source": "serpapi",
                "note": "未找到结果",
            }

        return {
            "success": True,
            "query": query,
            "results": results,
            "total": len(results),
            "source": "serpapi",
        }

    except httpx.TimeoutException:
        logger.warning("SerpApi 搜索超时 (query=%r)", query)
        return tool_error("搜索超时，请稍后重试")
    except httpx.RequestError as e:
        logger.error("SerpApi 搜索失败：%s", e)
        return tool_error(f"网络错误：{str(e)}")
    except Exception as e:
        logger.exception("SerpApi 搜索异常 (query=%r)", query)
        return tool_error(f"搜索失败：{str(e)}")


# ── 自动注册 ──────────────────────────────────────────────

register_web_search_tool()
logger.debug("web_search 工具已注册")
