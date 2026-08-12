"""共享视觉模型调用 — 描述图片内容。

从 chat.py 的 ``_vision_describe`` 抽出，供 see_screen 工具与聊天附件共用，
避免 tools → chat 循环 import。

配置（环境变量，写入 ~/.devai/.env）：
- ``DEVAI_VISION_MODEL``     如 "glm-4v-flash" / "qwen-vl-plus"
- ``DEVAI_VISION_API_KEY``   视觉模型 API key
- ``DEVAI_VISION_BASE_URL``  OpenAI 兼容 base url（可选）

优雅降级：未配置 / 图片过大 / 调用异常 → 返回 None。
"""

from __future__ import annotations

import base64
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 超过 2MB 的图片不做视觉（请求体过大）
MAX_VISION_IMAGE_BYTES = 2 * 1024 * 1024

# 视觉模型调用超时（秒）
VISION_TIMEOUT = 30

# 截图保存目录（see_screen / browser_open 共用）
SCREENSHOTS_DIR = Path.home() / ".devai" / "screenshots"


def take_screenshot(prefix: str = "see") -> Optional[tuple[Path, int, int]]:
    """截全屏保存到文件，返回 (path, width, height)；失败返回 None。

    Args:
        prefix: 文件名前缀（如 "see" / "web"），用于区分来源。

    安全：文件名用**随机 uuid** 而非秒级时间戳——历史版本用
    ``see_YYYYMMDD_HHMMSS.png`` 可被按时间段枚举拉取（/screenshots
    无鉴权公开，屏幕内容敏感）。截图时顺带清理超龄文件控制磁盘增长。
    """
    import uuid

    try:
        import pyautogui
    except ImportError:
        return None

    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_screenshots()
    # 随机文件名（128-bit uuid），不可枚举
    path = SCREENSHOTS_DIR / f"{prefix}_{uuid.uuid4().hex[:16]}.png"
    img = pyautogui.screenshot()
    img.save(str(path))
    return path, img.width, img.height


def _cleanup_old_screenshots(max_age_hours: int = 24, max_files: int = 200) -> int:
    """删除超过保留期 / 超数量的截图，防止磁盘无限增长。

    截图仅用于聊天内短时预览（视觉理解），24 小时后的旧图没有保留价值。

    Returns:
        删除的文件数。
    """
    import time as _time

    try:
        if not SCREENSHOTS_DIR.is_dir():
            return 0
        now = _time.time()
        cutoff = now - max_age_hours * 3600
        removed = 0
        # 先按修改时间排序列出所有截图
        files = sorted(
            SCREENSHOTS_DIR.glob("*.png"),
            key=lambda p: p.stat().st_mtime,
        )
        # 超过 max_files 的最旧文件
        for p in files[:-max_files]:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        # 超过保留期的
        for p in files:
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
        if removed:
            logger.info("清理旧截图 %d 个（保留 %dh / %d 个）", removed, max_age_hours, max_files)
        return removed
    except Exception:
        return 0


def is_vision_configured() -> bool:
    """视觉模型是否已配置（MODEL + API_KEY 均非空）。"""
    model = os.environ.get("DEVAI_VISION_MODEL", "").strip()
    api_key = os.environ.get("DEVAI_VISION_API_KEY", "").strip()
    return bool(model and api_key)


def describe_image(path: Path, prompt: Optional[str] = None) -> Optional[str]:
    """用视觉模型描述图片内容。

    Args:
        path: 图片文件路径。
        prompt: 可选，自定义描述提示词（默认"详细描述内容"）。

    Returns:
        视觉模型返回的描述文本；未配置/失败/图片过大 → None。
    """
    model = os.environ.get("DEVAI_VISION_MODEL", "").strip()
    api_key = os.environ.get("DEVAI_VISION_API_KEY", "").strip()
    if not model or not api_key:
        return None

    # ── 熔断保护：视觉模型连续失败时快速跳过（优雅降级为 None）──
    from devai.agent.circuit_breaker import CircuitOpenError, get_breaker

    _vision_breaker = get_breaker("vision")
    try:
        _vision_breaker.before_call()
    except CircuitOpenError:
        logger.warning("视觉模型熔断保护中，跳过图片理解")
        return None

    try:
        if path.stat().st_size > MAX_VISION_IMAGE_BYTES:
            logger.debug("图片 %s 超过 %d 字节，跳过视觉模型", path, MAX_VISION_IMAGE_BYTES)
            return None
        ext = path.suffix.lower()
        mime = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
            ".ico": "image/x-icon",
        }.get(ext, "image/png")
        b64 = base64.b64encode(path.read_bytes()).decode()

        base_url = os.environ.get("DEVAI_VISION_BASE_URL", "").strip() or None
        from litellm import completion

        text_prompt = prompt or "请用中文详细描述这张图片的内容，包括可见的文字、物体、场景。"
        resp = completion(
            model=f"openai/{model}",
            api_key=api_key,
            api_base=base_url,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": text_prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }],
            max_tokens=1024,
            stream=False,
            timeout=VISION_TIMEOUT,
        )
        _vision_breaker.record_success()
        if resp and resp.choices:
            return resp.choices[0].message.content
        return None
    except Exception as exc:
        _vision_breaker.record_failure(exc)
        logger.warning("视觉模型调用失败: %s", exc)
        return None
