"""tiktoken 离线编码缓存 — 确保 token 计数在无网/被墙环境可用。

tiktoken 的 OpenAI 编码文件（cl100k_base 等 .tiktoken）默认从
``openaipublic.blob.core.windows.net`` 下载，中国大陆直连被墙 → 发消息时
litellm token 计数抛 SSLError。本模块把编码文件内置到包内
``devai/tiktoken_cache/``，启动时设置 ``TIKTOKEN_CACHE_DIR`` 指向它，
tiktoken 命中缓存即离线可用（文件名 = sha1(官方 URL)，见
``tiktoken/load.py::read_file_cached``）。

- 源码运行：缓存目录 = ``devai/tiktoken_cache/``（随包分发）。
- PyInstaller 打包：``--collect-data devai.tiktoken_cache`` 收集到
  ``_MEIPASS/devai/tiktoken_cache/``，frozen 时指向该路径。

必须在不 import tiktoken/litellm 之前调用（否则读取时 TIKTOKEN_CACHE_DIR
才生效）。由 ``devai/api/pool.py``（共享引擎）和
``devai/api/run_single.py``（打包入口）在模块顶部调用。
"""

from __future__ import annotations

import os
import sys


def ensure_tiktoken_cache() -> None:
    """设置 TIKTOKEN_CACHE_DIR 指向内置编码缓存（不覆盖用户显式配置）。"""
    if os.environ.get("TIKTOKEN_CACHE_DIR"):
        return  # 用户显式设置优先（如指向自定义缓存）
    if getattr(sys, "frozen", False):
        # PyInstaller：collect-data 解压到 _MEIPASS/devai/tiktoken_cache/
        base = getattr(sys, "_MEIPASS", os.path.dirname(__file__))
        cache_dir = os.path.join(base, "devai", "tiktoken_cache")
    else:
        # 源码运行：devai/tiktoken_cache/
        cache_dir = os.path.join(os.path.dirname(__file__), "tiktoken_cache")
    if os.path.isdir(cache_dir):
        os.environ["TIKTOKEN_CACHE_DIR"] = cache_dir
