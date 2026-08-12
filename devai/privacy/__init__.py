"""统一脱敏层 — 分析管道（trace/审计/RAG query/记忆）出口的唯一防线。

对应 OpenClaw 的"类型系统把隐私约束变成编译时强制检查"理念的 Python 等价：
所有进入分析管道的用户内容，统一经过 ``redact_content`` 才落库/上报。
这样隐私不是散落的惯例，而是一个强制边界——新埋点只要走这个函数就不会漏。

当前脱敏规则（正则，保守优先——宁可多脱敏也不漏）：
- 手机号：保留前3后4 → 138****1234
- 身份证：保留前3后4 → 110***********1234
- 银行卡：保留前4后4 → 6222***********1234
- 邮箱：保留用户名首字符 + 域名 → a***@example.com
- API Key / 密钥：sk-/api_/ghp_/AIza/Bearer 等前缀 + 长串 → sk-***ab12
- IPv4 地址 → 保留前两段
- JWT / 长 token 串

env:
- ``DEVAI_REDACT_ENABLED``  truthy 集合，默认 on（关掉则存原文，自部署可全量留痕）
"""
from __future__ import annotations

import os
import re

# 统一 truthy 集合（项目历史：env 解析坑）
_TRUTHY = ("1", "true", "yes", "on", "")


def redact_enabled() -> bool:
    val = os.environ.get("DEVAI_REDACT_ENABLED", "1").strip().lower()
    return val in _TRUTHY


# ── 脱敏规则 ──────────────────────────────────────────────────────────────
# 每项: (正则, 替换函数)。替换函数返回脱敏串。

# 手机号（中国大陆）：保留前3后4。用 (?<!\d)(?!\d) 而非 \b——
# 中文前后无词边界，\b 匹配不到（"手机号138..." 中 138 前是中文，\b 失效）
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
# 身份证：保留前3后4
_ID_RE = re.compile(r"(?<!\d)(\d{3})\d{11}(\d{3}[\dXx])(?!\d)")
# 银行卡/长数字串：保留前4后4（13-19 位）
_CARD_RE = re.compile(r"(?<!\d)(\d{4})\d{5,11}(\d{4})(?!\d)")
# 邮箱：保留用户名首字符 + 域名
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
# API Key / 密钥（常见前缀 + 长串）
_KEY_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{6,}|api[_-]?key[=: ]+[A-Za-z0-9_\-]{8,}"
    r"|ghp_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_\-]{20,}|Bearer\s+[A-Za-z0-9_\-\.]{20,})",
    re.IGNORECASE,
)
# IPv4 地址：保留前两段
_IP_RE = re.compile(r"(\d{1,3}\.\d{1,3})\.(\d{1,3}\.\d{1,3})")


def _mask_phone(m: re.Match) -> str:
    return f"{m.group(1)}****{m.group(2)}"


def _mask_id(m: re.Match) -> str:
    return f"{m.group(1)}***********{m.group(2)}"


def _mask_card(m: re.Match) -> str:
    return f"{m.group(1)}********{m.group(2)}"


def _mask_email(m: re.Match) -> str:
    return f"{m.group(1)}***{m.group(2)}"


def _mask_key(m: re.Match) -> str:
    raw = m.group(0)
    # 保留前缀前4 + 末4
    if len(raw) <= 12:
        return raw[:2] + "***"
    return raw[:4] + "***" + raw[-4:]


def _mask_ip(m: re.Match) -> str:
    return f"{m.group(1)}.***.***"


_RULES: list[tuple[re.Pattern, callable]] = [
    (_KEY_RE, _mask_key),     # 密钥最优先（防 API key 泄露）
    (_PHONE_RE, _mask_phone),
    (_ID_RE, _mask_id),
    (_CARD_RE, _mask_card),
    (_EMAIL_RE, _mask_email),
    (_IP_RE, _mask_ip),
]


def redact_content(text: str) -> str:
    """脱敏文本中的敏感信息（手机/身份证/银行卡/邮箱/密钥/IP）。

    规则顺序：密钥优先（防 key 泄露），再数字类，再邮箱/IP。
    不可用/无文本原样返回。

    Args:
        text: 原始内容（用户消息 / 工具参数 / 检索 query 等）。

    Returns:
        脱敏后的文本。若 ``DEVAI_REDACT_ENABLED=0`` 返回原文。
    """
    if not text:
        return text
    if not redact_enabled():
        return text
    result = str(text)
    for pattern, masker in _RULES:
        result = pattern.sub(masker, result)
    return result


def redact_dict_value(value) -> str:
    """脱敏单个值（工具参数里的 str 值），非 str 转 str 后脱敏。"""
    if value is None:
        return ""
    return redact_content(str(value))
