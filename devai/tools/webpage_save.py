"""网页内容入库工具 — 抓取网页文本存入知识库（RAG）。

用户想让 agent"收藏这个网页""把这篇文章存进知识库"时调用：
1. httpx 抓取 URL 内容（SSRF 防护：仅 http/https + 拦截内网/元数据）
2. 提取可见文本（去 HTML 标签 / 简单清洗）
3. 存入知识库（title = 网页标题或 URL），agent 后续可检索长期使用

**中风险**：联网抓取 + 写入知识库，走 medium 预算（不弹审批）。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional
from urllib.parse import urlparse

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)


def _validate_web_url(url: str) -> None:
    """SSRF 防护：只允许 http/https，拒绝内网/链路本地/云元数据地址。

    与插件下载的校验策略一致（复用实现），防止代理抓取内网资源。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"仅支持 http/https URL: {url}")
    host = (parsed.netloc.rsplit("@", 1)[-1].split(":")[0].strip("[]") or "").lower()
    if not host:
        raise ValueError(f"无效 URL: {url}")
    if host == "localhost" or host.startswith("127."):
        raise ValueError(f"禁止抓取本地地址: {host}")

    import ipaddress
    import socket

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ValueError(f"无法解析域名: {host}")
    for _family, _t, _p, _c, sockaddr in infos:
        try:
            addr = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if (addr.is_loopback or addr.is_link_local or addr.is_private
                or addr.is_multicast or addr.is_unspecified):
            raise ValueError(f"禁止访问内网/保留地址: {host} ({sockaddr[0]})")


def _extract_text(html: str) -> str:
    """从 HTML 提取可读文本（极简清洗）。"""
    # 去 script/style
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    # 去标签
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    # 去实体
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"&#39;", "'", text)
    # 压缩空白
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def handle_webpage_save(args: dict, agent: Any = None) -> str:
    """抓取网页内容存入知识库。

    Args:
        url: 网页地址。
        title: 可选，自定义标题（默认用页面 <title> 或 URL）。
    """
    import httpx

    url = (args.get("url") or "").strip()
    if not url:
        return tool_error("需要 url 参数（要收藏的网页地址）")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url  # 自动补 scheme

    try:
        _validate_web_url(url)
    except ValueError as e:
        return tool_error(f"URL 校验失败: {e}")

    # 抓取
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": "DevAI/0.1 (knowledge-collector)"},
            timeout=20.0,
            follow_redirects=True,
        )
        resp.raise_for_status()
    except httpx.HTTPError as e:
        return tool_error(f"抓取失败: {e}")

    # 提取文本
    content = _extract_text(resp.text)
    if len(content) < 20:
        return tool_error("网页没有可提取的文本内容（可能是 JS 渲染页或验证页）")

    # 标题：参数 > <title> > URL
    title = (args.get("title") or "").strip()
    if not title:
        m = re.search(r"(?is)<title[^>]*>(.*?)</title>", resp.text)
        if m:
            title = m.group(1).strip()[:80]
    if not title:
        title = url[:80]

    # 限制长度（防止超大页面撑爆知识库）
    if len(content) > 200_000:
        content = content[:200_000] + "\n...[truncated]"

    try:
        from devai.rag.engine import get_rag_engine
        engine = get_rag_engine()
        result = engine.add_text(content, title=title)
    except Exception as e:
        logger.warning("网页入库失败: %s", e)
        return tool_error(f"知识库写入失败: {e}")

    if not result.get("success"):
        return tool_error(result.get("error", "写入失败"))

    return (
        f"✅ 已将网页存入知识库\n\n"
        f"**标题**：{title}\n"
        f"**来源**：{url}\n"
        f"**内容**：{result.get('chunks', 0)} 个分块，约 {len(content)} 字符\n\n"
        f"之后可以直接问相关问题时，我会检索这个网页内容。"
    )


# 注册
registry.register(
    "webpage_save",
    "web",
    {
        "name": "webpage_save",
        "description": (
            "抓取网页内容存入知识库（RAG），供后续检索长期使用。\n\n"
            "**适用场景：**\n"
            "- 用户说\"收藏这个网页\"\"把这篇存进知识库\"\"以后查资料用它\"\n"
            "- 想把某个在线文档/博客/教程保存下来长期参考\n\n"
            "参数：\n"
            "- `url`: 网页地址（自动补 https://）\n"
            "- `title`: 可选，自定义标题（默认用页面标题）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "网页地址，如 https://example.com/article",
                },
                "title": {
                    "type": "string",
                    "description": "可选，自定义标题",
                },
            },
            "required": ["url"],
        },
    },
    handle_webpage_save,
    description="抓取网页内容存入知识库",
)
