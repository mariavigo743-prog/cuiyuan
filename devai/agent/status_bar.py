"""Agent 状态栏 — 任务规划 / 环境状态 / 侧信道信息。

基于状态栏理论，在轨迹末尾注入三类高频动态信息（放 system prompt 会毁掉
前缀缓存命中，必须拼在当前 user 消息尾部）：

1. **任务规划（TODO）**：多步任务被 todo 工具分解成步骤清单，状态栏
   每轮回显 ☑/☐ 进度，提醒模型当前进展与剩余目标，防止陷入局部子任务。
2. **环境状态**：当前时间、工作目录、工具调用汇总，以及"某工具已被
   重复调用 N 次"的异常操作提醒（模型卡在工具循环时触发）。
3. **侧信道信息**：距上次 Agent 回复的时间间隔，帮助模型感知时序。

第 4 类「可用能力清单」（已装 Skill 元数据）已在 system prompt 的
``## 已安装技能`` 实现（变更频率最低），不在此重复。

状态是**纯内存**态，按 conversation_id 键控（重启即清，同审批模式缓存）。
状态栏**不持久化**进会话历史——每次请求由调用方现场构建、现场注入。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 重复调用提醒阈值：某工具调用次数 >= 此值才在状态栏显示 ⚠️
REPEAT_WARNING_THRESHOLD = 3

# 工具调用汇总最多显示条数（按次数降序取前 N）
_TOOL_SUMMARY_MAX = 5

# 距上次回复的时间间隔只在 >= 此秒数时显示（避免刚回复立刻注入无意义信息）
_ELAPSED_MIN_SECONDS = 2


class TaskPlanner:
    """每会话的 TODO 任务清单。

    存储：``{conv_id: {"steps": [{"id", "text", "status", "ts"}]}}``。
    status ∈ ``pending | in_progress | completed | cancelled``。
    工具接口用 1-based index；每步另有稳定 ``id``（``t1``、``t2``…）供重排后定位。
    """

    # 状态集合与显示符号
    STATUS_PENDING = "pending"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_COMPLETED = "completed"
    STATUS_CANCELLED = "cancelled"
    VALID_STATUS = frozenset({STATUS_PENDING, STATUS_IN_PROGRESS, STATUS_COMPLETED, STATUS_CANCELLED})
    _SYMBOL = {
        STATUS_PENDING: "☐",
        STATUS_IN_PROGRESS: "⏳",
        STATUS_COMPLETED: "☑",
        STATUS_CANCELLED: "✕",
    }

    def __init__(self) -> None:
        self._plans: dict[str, dict] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _new_step(text: str, step_id: str) -> dict:
        from devai.cron.tz import local_now
        return {
            "id": step_id,
            "text": text,
            "status": TaskPlanner.STATUS_PENDING,
            "ts": local_now().isoformat(timespec="seconds"),
        }

    @staticmethod
    def _normalize_status(status: str) -> Optional[str]:
        """归一化状态名；非法返回 None。"""
        s = (status or "").strip().lower()
        if s in TaskPlanner.VALID_STATUS:
            return s
        # 兼容英文同义词
        alias = {"todo": "pending", "doing": "in_progress", "done": "completed",
                 "complete": "completed", "cancel": "cancelled", "cancelled": "cancelled"}
        return alias.get(s)

    def create(self, conv_id: str, steps: list[str]) -> str:
        """替换整个计划。返回给模型的提示文本。"""
        steps = [s.strip() for s in (steps or []) if s and s.strip()]
        if not steps:
            return "Error: steps 不能为空"
        with self._lock:
            self._plans[conv_id] = {
                "steps": [self._new_step(s, f"t{i + 1}") for i, s in enumerate(steps)]
            }
        return f"已创建任务清单（{len(steps)} 步）"

    def add(self, conv_id: str, step: str) -> str:
        """追加一个步骤。"""
        step = (step or "").strip()
        if not step:
            return "Error: step 不能为空"
        with self._lock:
            plan = self._plans.setdefault(conv_id, {"steps": []})
            plan["steps"].append(self._new_step(step, f"t{len(plan['steps']) + 1}"))
        return f"已追加步骤 {len(plan['steps'])}: {step}"

    def done(self, conv_id: str, index: int) -> str:
        """标记第 index（1-based）步完成（兼容旧语义 → completed）。"""
        return self._set_status(conv_id, index, self.STATUS_COMPLETED,
                                verb="已完成")

    def undo(self, conv_id: str, index: int) -> str:
        """撤销第 index（1-based）步的完成状态 → pending。"""
        return self._set_status(conv_id, index, self.STATUS_PENDING,
                                verb="已标记为未完成")

    def set_status(self, conv_id: str, index_or_id, status: str) -> str:
        """设置某步状态，支持 1-based index 或 id（如 ``t2``）。"""
        st = self._normalize_status(status)
        if st is None:
            return f"Error: 无效状态 {status}（可选 {', '.join(sorted(TaskPlanner.VALID_STATUS))}）"
        return self._set_status(conv_id, index_or_id, st)

    def _set_status(self, conv_id: str, index_or_id, status: str, *, verb: str = "") -> str:
        """按 index（int）或 id（str）定位步骤并设置状态。"""
        with self._lock:
            plan = self._plans.get(conv_id)
            if plan is None or not plan["steps"]:
                return "Error: 当前没有任务清单，先用 create 创建"
            idx = self._locate(plan, index_or_id)
            if idx is None:
                return f"Error: 步骤 {index_or_id} 无效（共 {len(plan['steps'])} 步）"
            step = plan["steps"][idx]
            step["status"] = status
            from devai.cron.tz import local_now
            step["ts"] = local_now().isoformat(timespec="seconds")
        if verb:
            return f"步骤 {index_or_id} {verb}: {step['text']}"
        return f"步骤 {index_or_id} 状态已设为 {status}: {step['text']}"

    def rewrite(self, conv_id: str, steps: list[dict]) -> str:
        """替换整个清单，保留已存在 id，其余新生成。steps: [{text, status?}]。"""
        items = []
        for s in steps or []:
            text = (s.get("text") if isinstance(s, dict) else s) or ""
            text = str(text).strip()
            if not text:
                continue
            st = self._normalize_status(s.get("status")) if isinstance(s, dict) else self.STATUS_PENDING
            items.append({"text": text, "status": st})
        if not items:
            return "Error: rewrite 的 steps 不能为空"
        with self._lock:
            old = self._plans.get(conv_id, {}).get("steps", [])
            old_ids = {o["text"]: o["id"] for o in old}  # 按文本保留 id
            new_steps = []
            for i, it in enumerate(items):
                step_id = old_ids.get(it["text"], f"t{i + 1}")
                new_steps.append(self._new_step(it["text"], step_id))
                new_steps[-1]["status"] = it["status"]
            self._plans[conv_id] = {"steps": new_steps}
        return f"任务清单已重写（{len(items)} 步）"

    def clear(self, conv_id: str) -> str:
        """清空任务清单。"""
        with self._lock:
            removed = self._plans.pop(conv_id, None)
        return "已清空任务清单" if removed else "当前没有任务清单"

    @staticmethod
    def _locate(plan: dict, index_or_id) -> Optional[int]:
        """定位步骤：int=1-based index，str=id。返回 0-based 或 None。"""
        steps = plan["steps"]
        if isinstance(index_or_id, int) or (isinstance(index_or_id, str) and index_or_id.isdigit()):
            try:
                i = int(index_or_id) - 1
                if 0 <= i < len(steps):
                    return i
            except (ValueError, TypeError):
                pass
            return None
        # 按 id 匹配
        for i, s in enumerate(steps):
            if s.get("id") == index_or_id:
                return i
        return None

    def list_steps(self, conv_id: str) -> list[dict]:
        """返回计划快照（供工具返回给模型）：[{index, id, text, status, ts}]。"""
        with self._lock:
            plan = self._plans.get(conv_id)
            if plan is None or not plan["steps"]:
                return []
            return [
                {
                    "index": i + 1,
                    "id": s.get("id", f"t{i + 1}"),
                    "text": s["text"],
                    "status": s.get("status", self.STATUS_PENDING),
                    "ts": s.get("ts", ""),
                }
                for i, s in enumerate(plan["steps"])
            ]

    def build_block(self, conv_id: str) -> str:
        """构建【任务规划】文本块；无计划返回空串。

        cancelled 步折叠成一行（避免噪音），其余按状态显示 ☐/⏳/☑。
        """
        with self._lock:
            plan = self._plans.get(conv_id)
            if plan is None or not plan["steps"]:
                return ""
            steps = list(plan["steps"])
        lines = ["【任务规划】"]
        active = []
        cancelled = 0
        completed = 0
        for i, s in enumerate(steps):
            st = s.get("status", self.STATUS_PENDING)
            if st == self.STATUS_CANCELLED:
                cancelled += 1
                continue
            if st == self.STATUS_COMPLETED:
                completed += 1
            active.append((i + 1, s["text"], st))
        for idx, text, st in active:
            mark = self._SYMBOL.get(st, "☐")
            lines.append(f"{mark} {idx}. {text}")
        total = len(steps)
        status_bits = [f"已完成 {completed}/{total}"]
        if cancelled:
            status_bits.append(f"已取消 {cancelled}")
        lines.append(f"（{'，'.join(status_bits)}）")
        return "\n".join(lines)


class StatusBar:
    """组合构建完整状态栏：TODO + 环境 + 侧信道。"""

    def __init__(self) -> None:
        self.planner = TaskPlanner()
        # {conv_id: {tool_name: count}} — 工具调用计数（统计"尝试"次数）
        self._tool_counts: dict[str, dict[str, int]] = {}
        # {conv_id: 上次回复完成的时间戳}
        self._last_reply_ts: dict[str, float] = {}
        # {conv_id: 会话级 cwd（bash cd 后更新）}
        self._cwd: dict[str, str] = {}
        self._lock = threading.Lock()
        # 系统信息（进程内稳定，只算一次）
        self._sys_info: Optional[dict] = None

    # ── 状态更新 ─────────────────────────────────────────────────────────

    def note_tool_call(self, conv_id: str, tool: str) -> None:
        """记录一次工具调用（工具循环每次执行前调用）。"""
        if not tool:
            return
        with self._lock:
            counts = self._tool_counts.setdefault(conv_id, {})
            counts[tool] = counts.get(tool, 0) + 1

    def tool_count(self, conv_id: str, tool: str) -> int:
        """当前会话某工具的累计调用次数（供工具结果逐次标记）。"""
        with self._lock:
            return self._tool_counts.get(conv_id, {}).get(tool, 0)

    def note_reply(self, conv_id: str) -> None:
        """记录一次完整回复完成的时间（流式结束/超轮次时调用）。"""
        if conv_id:
            with self._lock:
                self._last_reply_ts[conv_id] = time.time()

    def set_cwd(self, conv_id: str, cwd: str) -> None:
        """记录会话级工作目录（bash 执行 cd 后调用）。"""
        if conv_id and cwd:
            with self._lock:
                self._cwd[conv_id] = str(cwd)

    def get_cwd(self, conv_id: str) -> Optional[str]:
        """返回会话级工作目录（无则 None）。"""
        with self._lock:
            return self._cwd.get(conv_id)

    # ── 系统信息（OS / Shell / Python 版本）──────────────────────────────

    def _get_sys_info(self) -> dict:
        if self._sys_info is None:
            import platform as _platform
            import sys as _sys

            shell = os.environ.get("SHELL", "") or ""
            if not shell:
                comspec = os.environ.get("COMSPEC", "")
                shell = comspec.rsplit("\\", 1)[-1] if comspec else "unknown"
            self._sys_info = {
                "os": f"{_platform.system()} ({_sys.platform})",
                "shell": shell,
                "python": _platform.python_version(),
            }
        return self._sys_info

    # ── 构建 ─────────────────────────────────────────────────────────────

    def build(
        self,
        conv_id: str,
        *,
        now: Optional[datetime] = None,
        cwd: Optional[str] = None,
    ) -> str:
        """组装完整状态栏块；内容全空时返回空串（调用方不注入）。

        Args:
            conv_id: 会话 ID（API 端为 conversation_id，CLI 端为 session_id）。
            now: 注入当前时间（测试用）；默认取本地时区当前时间。
            cwd: 注入工作目录（测试用）；默认 ``Path.cwd().resolve()``。
        """
        sections: list[str] = []

        # ① 任务规划
        todo_block = self.planner.build_block(conv_id)
        if todo_block:
            sections.append(todo_block)

        # ② 环境状态（时间 + 工作目录 + 系统信息 + 工具调用）
        env_lines = ["【环境状态】"]
        if now is not None:
            t = now
        else:
            from devai.cron.tz import local_now
            t = local_now()
        env_lines.append(f"当前时间: {t.strftime('%Y-%m-%d %H:%M:%S')} ({t.strftime('%z') or 'UTC'})")
        # 会话级 cwd（bash cd 后更新）优先，否则注入参数/进程默认
        session_cwd = self.get_cwd(conv_id) if conv_id else None
        env_lines.append(f"工作目录: {self._resolve_cwd(cwd or session_cwd)}")
        sys_info = self._get_sys_info()
        env_lines.append(f"操作系统: {sys_info['os']}")
        env_lines.append(f"Shell: {sys_info['shell']}")
        env_lines.append(f"Python: {sys_info['python']}")

        with self._lock:
            counts = self._tool_counts.get(conv_id, {})
        if counts:
            top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:_TOOL_SUMMARY_MAX]
            summary = ", ".join(f"{name}×{n}" for name, n in top if n >= 2)
            if summary:
                env_lines.append(f"工具调用: {summary}")
            repeats = [(name, n) for name, n in sorted(counts.items()) if n >= REPEAT_WARNING_THRESHOLD]
            for name, n in repeats:
                env_lines.append(
                    f"⚠️ 注意: {name} 已被调用 {n} 次，若任务卡住请停下并告知用户"
                )

        # 熔断器状态（只显示非 closed 的桶，诊断外部服务故障）
        try:
            from devai.agent.circuit_breaker import all_breakers_status
            open_buckets = [
                (b, s) for b, s in all_breakers_status().items()
                if s.get("state") != "closed"
            ]
            if open_buckets:
                parts = []
                for b, s in open_buckets:
                    left = s.get("cooldown_left", 0)
                    parts.append(f"{b}={s.get('state')}(剩余 {left}s)")
                env_lines.append(f"熔断器: {', '.join(parts)}")
        except Exception:
            pass
        sections.append("\n".join(env_lines))

        # ③ 侧信道信息（距上次回复间隔）
        with self._lock:
            last_ts = self._last_reply_ts.get(conv_id)
        if last_ts is not None:
            elapsed = int(time.time() - last_ts)
            if elapsed >= _ELAPSED_MIN_SECONDS:
                sections.append(
                    "【侧信道信息】\n" + self._fmt_elapsed(elapsed)
                )

        if not sections:
            return ""
        return "<status_bar>\n" + "\n\n".join(sections) + "\n</status_bar>"

    # ── 内部辅助 ──────────────────────────────────────────────────────────

    @staticmethod
    def _resolve_cwd(cwd: Optional[str]) -> str:
        if cwd:
            return cwd
        try:
            return str(Path.cwd().resolve())
        except OSError:
            return os.getcwd()

    @staticmethod
    def _fmt_elapsed(seconds: int) -> str:
        if seconds < 60:
            return f"距上次回复: {seconds} 秒"
        minutes, sec = divmod(seconds, 60)
        if minutes < 60:
            return f"距上次回复: {minutes} 分 {sec} 秒"
        hours, minutes = divmod(minutes, 60)
        return f"距上次回复: {hours} 小时 {minutes} 分"


# 模块单例（pool / litellm_engine / plan 工具共享）
status_bar = StatusBar()
