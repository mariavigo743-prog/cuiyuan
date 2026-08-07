"""审批模式 — 控制工具执行前是否需要用户确认。

类似 Claude Code 的权限模式，按"信任程度"分 4 档：

- **auto（放行）**：所有工具（含 bash/write_file/edit_file）自动执行，不弹审批。
  完全信任 agent，适合明确授权"你来搞定"的场景。
- **standard（标准，默认）**：现有行为 —— low 自动、medium 预算内自动/透支审批、
  high 必须审批。安全与效率的平衡点。
- **strict（严格）**：所有工具（含 low 只读工具）都弹审批。适合不完全信任 / 审计场景。
- **readonly（只读）**：只允许 low 只读工具自动执行；medium/high 直接拒绝（不弹窗）。
  最安全的模式，agent 只能查询不能修改。

生效顺序（优先级从高到低）：
1. 会话级覆盖 —— 存会话 ``metadata.approval_mode``，经
   ``PATCH /conversations/{id}/approval-mode`` 设置，仅影响该会话。
2. 全局默认 —— ``DEVAI_APPROVAL_MODE`` 环境变量（settings 面板可配置），
   所有未设置会话级覆盖的会话生效。调用时读取，改完立即生效无需重启。
3. 兜底 —— ``standard``。

所有模式都尊重"接管模式豁免"（接管期内屏幕操作工具免审批），因为那是用户
主动授权的临时提升，与审批模式正交。
"""

from __future__ import annotations

import os
from typing import Optional

# 模式常量
MODE_AUTO = "auto"          # 放行：全自动
MODE_STANDARD = "standard"  # 标准：默认
MODE_STRICT = "strict"      # 严格：全审批
MODE_READONLY = "readonly"  # 只读：只允许查询

ALL_MODES = (MODE_AUTO, MODE_STANDARD, MODE_STRICT, MODE_READONLY)

# 展示用中文标签
MODE_LABELS: dict[str, str] = {
    MODE_AUTO: "放行（全自动）",
    MODE_STANDARD: "标准",
    MODE_STRICT: "严格（全确认）",
    MODE_READONLY: "只读",
}

# 只读模式下仅允许 low 工具；medium/high 一律拒绝
READONLY_DENY_REASON = (
    "当前会话为「只读」审批模式，只允许查询/只读操作，已拒绝执行该工具"
)

DEFAULT_MODE = MODE_STANDARD


def is_valid_mode(mode: Optional[str]) -> bool:
    """校验模式名是否合法。"""
    return mode in ALL_MODES


def get_global_mode() -> str:
    """返回全局默认审批模式（调用时读 env，改完立即生效）。"""
    mode = os.environ.get("DEVAI_APPROVAL_MODE", "").strip().lower()
    return mode if is_valid_mode(mode) else DEFAULT_MODE


def mode_label(mode: str) -> str:
    """返回模式的展示标签。"""
    return MODE_LABELS.get(mode, mode)
