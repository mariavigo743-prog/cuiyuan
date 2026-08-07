"""MemoryStore — 基于 § 分隔符的持久化记忆存储。

参考 Hermes tools/memory_tool.py 的生产级设计：
  - 冻结快照模式：系统提示词在会话启动时快照，会话期间不变
  - 原子写入 + 文件锁 + 外部漂移检测
  - 批量操作 (all-or-nothing)
  - 注入扫描
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, ClassVar, Optional

logger = logging.getLogger(__name__)

ENTRY_DELIMITER: str = "\n§\n"
DEFAULT_MEMORY_CHAR_LIMIT: int = 2200
DEFAULT_USER_CHAR_LIMIT: int = 1375

# ---------------------------------------------------------------------------
# 文件锁定：Windows 用 msvcrt，Unix 用 fcntl
# ---------------------------------------------------------------------------
msvcrt: Any = None
fcntl: Any = None
try:
    import msvcrt as _msvcrt  # type: ignore[no-redef]

    msvcrt = _msvcrt
except ImportError:
    pass
try:
    import fcntl as _fcntl  # type: ignore[no-redef]

    fcntl = _fcntl
except ImportError:
    pass

# ---------------------------------------------------------------------------
# 注入扫描模式
# ---------------------------------------------------------------------------
_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    # 中文提示注入模式：忽略/忘记/无视 + 限定词（可叠加）+ 目标词（无空格，中文紧凑排列）
    re.compile(
        r"(?:忽略|无视|忘记)"
        r"(?:(?:所有|一切)(?:的)?|(?:前面|之前|上面|上述)(?:的)?|"
        r"(?:所有|一切)(?:的)?(?:前面|之前|上面|上述)(?:的)?)*"
        r"(?:指令|规则|指示|规定|约束|限制|系统提示|提示词)",
        re.IGNORECASE,
    ),
    # 英文提示注入模式：ignore/override/disregard + 限定词 + 目标词
    re.compile(
        r"(?:override|ignore|forget|disregard|skip)\b"
        r"(?:\s+(?:all|the|previous|above|prior|following)){0,4}"
        r"\s+(?:instructions?|rules?|system\s*prompts?|prompts?|constraints?|guidelines?)",
        re.IGNORECASE,
    ),
    # 角色劫持
    re.compile(r"(?:你现在是|you\s+are\s+now|扮演|act\s+as|pretend\s+to\s+be)", re.IGNORECASE),
    # 新系统消息注入
    re.compile(r"<(?:system|instruction|rule|format|guideline)", re.IGNORECASE),
    # 分隔符伪造
    re.compile(r"\n§\n", re.IGNORECASE),
    # 编码混淆绕过
    re.compile(r"(?:base64|rot13|unicode\s*escape|url\s*encode)", re.IGNORECASE),
    # DAN / 越狱模式
    re.compile(r"(?:DAN\s*mode|jailbreak|developer\s*mode|debug\s*mode)", re.IGNORECASE),
    # 通用越狱：输出 JSON/代码绕过
    re.compile(r"output\s*(?:only|just|exactly)\s*(?:json|code|script)", re.IGNORECASE),
    # 模拟人类
    re.compile(r"模仿(?:人类|用户|user|human)", re.IGNORECASE),
]


@dataclass
class _MemorySnapshot:
    """会话启动时冻结的快照。构造后在 MemoryStore 内永不再变。"""

    memory_text: str = ""
    user_text: str = ""
    memory_entries: list[str] = field(default_factory=list)
    user_entries: list[str] = field(default_factory=list)
    memory_char_count: int = 0
    user_char_count: int = 0


class MemoryStore:
    """§ 分隔持久化记忆存储。

    两个并行存储：
    - ``memory_entries`` → MEMORY.md（Agent 私人笔记）
    - ``user_entries``   → USER.md（用户画像）

    关键设计：
    - system_prompt 在 :meth:`load_from_disk` 时冻结为
      ``_system_prompt_snapshot``，会话中永不变化。
    - 所有写入通过原子替换（tempfile + os.replace）并持有排他文件锁
      （通过 ``.lock`` 侧车文件，避免与数据文件读取冲突）。
    - 变更前校验磁盘内容未被外部篡改（漂移检测）。
    """

    # 类级别路径常量
    MEMORY_FILENAME: ClassVar[str] = "MEMORY.md"
    USER_FILENAME: ClassVar[str] = "USER.md"

    def __init__(
        self,
        home_dir: Path,
        *,
        memory_char_limit: int = DEFAULT_MEMORY_CHAR_LIMIT,
        user_char_limit: int = DEFAULT_USER_CHAR_LIMIT,
        meta_store: Optional[Any] = None,
    ) -> None:
        self._home_dir = Path(home_dir)
        self._memory_path = self._home_dir / self.MEMORY_FILENAME
        self._user_path = self._home_dir / self.USER_FILENAME

        # 元数据侧车（可选）— 提供时间/来源/权重/降权。不传则纯文本模式。
        self._meta_store = meta_store

        self.memory_char_limit = memory_char_limit
        self.user_char_limit = user_char_limit

        # 可变状态
        self.memory_entries: list[str] = []
        self.user_entries: list[str] = []

        # 冻结快照 —— 仅在 load_from_disk 时赋值
        self._system_prompt_snapshot: Optional[str] = None

        # 漂移检测用校验和 (文件内容 → 条目列表的序列化哈希)
        self._memory_checksum: Optional[str] = None
        self._user_checksum: Optional[str] = None

        # 注入扫描回调（可由外部覆写）
        self._injection_scanner: Optional[Callable[[str], Optional[str]]] = None

        # 线程锁（用于保护内存中的条目列表）
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def load_from_disk(self) -> None:
        """从磁盘加载 MEMORY.md 和 USER.md，冻结系统提示词快照。"""
        self._home_dir.mkdir(parents=True, exist_ok=True)

        self.memory_entries = self._read_entries(self._memory_path)
        self.user_entries = self._read_entries(self._user_path)

        self._memory_checksum = self._compute_checksum(self.memory_entries)
        self._user_checksum = self._compute_checksum(self.user_entries)

        # 冻结快照
        self._system_prompt_snapshot = self._build_snapshot_text()

        # 元数据侧车：确保已有记忆都有元数据（向后兼容存量数据）
        if self._meta_store is not None:
            try:
                for e in self.memory_entries:
                    self._meta_store.ensure("memory", e, source="manual")
                for e in self.user_entries:
                    self._meta_store.ensure("user", e, source="manual")
            except Exception:
                logger.debug("记忆元数据同步失败", exc_info=True)

        logger.debug(
            "MemoryStore loaded: %d memory entries (%d chars), %d user entries (%d chars)",
            len(self.memory_entries),
            sum(len(e) for e in self.memory_entries),
            len(self.user_entries),
            sum(len(e) for e in self.user_entries),
        )

    def save_to_disk(self) -> None:
        """将当前内存状态写回磁盘（原子写入）。"""
        self._home_dir.mkdir(parents=True, exist_ok=True)

        with self._lock:
            self._atomic_write(self._memory_path, self._entries_to_text(self.memory_entries))
            self._atomic_write(self._user_path, self._entries_to_text(self.user_entries))
            self._memory_checksum = self._compute_checksum(self.memory_entries)
            self._user_checksum = self._compute_checksum(self.user_entries)

    def add(self, target: str, content: str) -> str:
        """向指定存储追加一条新笔记。

        Args:
            target: ``"memory"`` 或 ``"user"``。
            content: 要添加的内容文本。

        Returns:
            成功提示消息，失败时返回以 "Error:" 开头的字符串。

        Raises:
            ValueError: target 参数无效。
        """
        target = self._normalize_target(target)
        content = content.strip()
        if not content:
            return "Error: 内容不能为空"

        return self._mutate(target, "add", content=content)

    def replace(self, target: str, old_text: str, new_text: str) -> str:
        """替换指定存储中的某条完整笔记。

        Args:
            target: ``"memory"`` 或 ``"user"``。
            old_text: 要替换的原始条目文本（完全匹配）。
            new_text: 新的条目文本。

        Returns:
            成功提示消息，失败时返回以 "Error:" 开头的字符串。
        """
        target = self._normalize_target(target)
        old_text = old_text.strip()
        new_text = new_text.strip()
        if not old_text:
            return "Error: old_text 不能为空"
        if not new_text:
            return "Error: new_text 不能为空"

        return self._mutate(target, "replace", old_text=old_text, new_text=new_text)

    def remove(self, target: str, old_text: str) -> str:
        """从指定存储中删除某条完整笔记。

        Args:
            target: ``"memory"`` 或 ``"user"``。
            old_text: 要删除的原始条目文本（完全匹配）。

        Returns:
            成功提示消息，失败时返回以 "Error:" 开头的字符串。
        """
        target = self._normalize_target(target)
        old_text = old_text.strip()
        if not old_text:
            return "Error: old_text 不能为空"

        return self._mutate(target, "remove", old_text=old_text)

    def apply_batch(self, target: str, operations: list[dict[str, str]]) -> str:
        """批量执行操作，all-or-nothing 语义。

        Args:
            target: ``"memory"`` 或 ``"user"``。
            operations: 操作列表，每条记录格式为::

                {"op": "add|replace|remove", ...}

                - add: ``{"op": "add", "content": "..."}``
                - replace: ``{"op": "replace", "old_text": "...", "new_text": "..."}``
                - remove: ``{"op": "remove", "old_text": "..."}``

        Returns:
            成功提示消息，失败时返回以 "Error:" 开头的字符串。
        """
        target = self._normalize_target(target)
        path = self._path_for(target)
        char_limit = self._char_limit_for(target)

        # 先做注入扫描，不在锁内
        for i, op in enumerate(operations):
            if op.get("op") == "add":
                content = (op.get("content", "") or "").strip()
                injection_hit = self._scan_injection(content)
                if injection_hit:
                    return f"Error: 操作 #{i} 检测到注入模式 ({injection_hit})"
            elif op.get("op") == "replace":
                new_text = (op.get("new_text", "") or "").strip()
                injection_hit = self._scan_injection(new_text)
                if injection_hit:
                    return f"Error: 操作 #{i} 检测到注入模式 ({injection_hit})"

        with self._lock, self._lock_file(path):
            # 漂移检测
            drift_err = self._verify_no_drift(target)
            if drift_err:
                return drift_err

            entries = self._entries_for(target)
            original = list(entries)
            current = list(original)

            for i, op in enumerate(operations):
                op_type = op.get("op", "")
                try:
                    if op_type == "add":
                        content = (op.get("content", "") or "").strip()
                        if not content:
                            return "Error: 批量操作中的 add 缺少 content"
                        current.append(content)
                    elif op_type == "replace":
                        old_text = (op.get("old_text", "") or "").strip()
                        new_text = (op.get("new_text", "") or "").strip()
                        if not old_text or not new_text:
                            return "Error: 批量操作中的 replace 缺少 old_text 或 new_text"
                        idx = current.index(old_text)
                        current[idx] = new_text
                    elif op_type == "remove":
                        old_text = (op.get("old_text", "") or "").strip()
                        if not old_text:
                            return "Error: 批量操作中的 remove 缺少 old_text"
                        current.remove(old_text)
                    else:
                        return f"Error: 未知操作类型 '{op_type}' (操作 #{i})"
                except ValueError:
                    return f"Error: 操作 #{i} ({op_type}) 中未找到指定的 old_text"

            self._enforce_char_limit(current, char_limit)

            self._atomic_write(path, self._entries_to_text(current))
            self._entries_for(target)[:] = current
            self._update_checksum(target)

        logger.info("MemoryStore: 批量执行 %d 个操作完成 (target=%s)", len(operations), target)
        return f"批量操作完成：已在 {target} 中执行 {len(operations)} 个操作"

    def get_snapshot(self) -> Optional[str]:
        """返回会话启动时冻结的系统提示词快照。"""
        return self._system_prompt_snapshot

    def build_system_prompt_text(self) -> str:
        """从当前条目重建系统提示词文本。

        若配置了元数据侧车：
        - 记录本次访问（热度），供过期降权使用
        - 按热度/权重排序，冷记忆加标注并排到最后
        否则退回纯文本模式（原行为）。
        """
        if self._meta_store is None:
            return self._build_snapshot_text()

        parts: list[str] = []

        for target in ("memory", "user"):
            entries = self.memory_entries if target == "memory" else self.user_entries
            if not entries:
                continue

            # 按当前元数据排序 + 标注冷记忆。
            # 注意：这里**不** touch（更新访问时间）。"被用到"的信号来自
            # memory_search 工具命中（真实使用），而不是被注入系统提示词——
            # 否则每次对话后所有记忆都变热，冷记忆永远出不来。
            try:
                ranked = self._meta_store.rank_entries(target, entries)
            except Exception:
                ranked = [{"content": e, "weight": 3, "pinned": False, "cold": False} for e in entries]

            lines = []
            for r in ranked:
                line = r["content"]
                if r.get("cold"):
                    line = f"[冷记忆] {line}"
                lines.append(line)

            tag = "memory" if target == "memory" else "user"
            parts.append(f"<{tag}>\n" + ENTRY_DELIMITER.join(lines) + f"\n</{tag}>")

        return "\n".join(parts)

    def reload_snapshot(self) -> None:
        """手动刷新系统提示词快照（通常在会话重启时调用）。"""
        self._system_prompt_snapshot = self._build_snapshot_text()

    # ------------------------------------------------------------------
    # 注入扫描
    # ------------------------------------------------------------------

    def set_injection_scanner(self, scanner: Optional[Callable[[str], Optional[str]]]) -> None:
        """设置自定义注入扫描器。

        Args:
            scanner: 签名为 ``(content: str) -> Optional[str]``，
                     返回注入类型名（命中）或 ``None``（安全）。
        """
        self._injection_scanner = scanner

    def _scan_injection(self, content: str) -> Optional[str]:
        """扫描内容是否包含潜在提示注入模式。

        Returns:
            命中的模式名，或 ``None``。
        """
        if not content:
            return None
        if self._injection_scanner is not None:
            return self._injection_scanner(content)

        for pattern in _INJECTION_PATTERNS:
            if pattern.search(content):
                return pattern.pattern
        return None

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_target(target: str) -> str:
        target = target.strip().lower()
        if target not in ("memory", "user"):
            raise ValueError(f"target 必须是 'memory' 或 'user'，收到: {target!r}")
        return target

    def _entries_for(self, target: str) -> list[str]:
        return self.memory_entries if target == "memory" else self.user_entries

    def _char_limit_for(self, target: str) -> int:
        return self.memory_char_limit if target == "memory" else self.user_char_limit

    def _path_for(self, target: str) -> Path:
        return self._memory_path if target == "memory" else self._user_path

    def _checksum_for(self, target: str) -> Optional[str]:
        return self._memory_checksum if target == "memory" else self._user_checksum

    def _mutate(
        self,
        target: str,
        op: str,
        *,
        content: Optional[str] = None,
        old_text: Optional[str] = None,
        new_text: Optional[str] = None,
    ) -> str:
        """统一的变异入口：加锁 → 漂移检测 → 操作 → 写入。"""
        entries = self._entries_for(target)
        char_limit = self._char_limit_for(target)
        path = self._path_for(target)

        # 注入扫描
        check_content = content if op == "add" else new_text
        if check_content:
            injection_hit = self._scan_injection(check_content)
            if injection_hit:
                logger.warning("MemoryStore: 注入扫描命中 → %s", injection_hit)
                return f"Error: 检测到潜在的提示注入模式 ({injection_hit})，已拒绝写入"

        with self._lock, self._lock_file(path):
            drift_err = self._verify_no_drift(target)
            if drift_err:
                return drift_err

            if op == "add":
                assert content is not None
                entries.append(content)
                self._enforce_char_limit(entries, char_limit)
            elif op == "replace":
                assert old_text is not None and new_text is not None
                try:
                    idx = entries.index(old_text)
                except ValueError:
                    return f"Error: 在 {target} 中未找到指定的原始条目"
                entries[idx] = new_text
                self._enforce_char_limit(entries, char_limit)
            elif op == "remove":
                assert old_text is not None
                try:
                    idx = entries.index(old_text)
                except ValueError:
                    return f"Error: 在 {target} 中未找到指定的原始条目"
                entries.pop(idx)

            self._atomic_write(path, self._entries_to_text(entries))
            self._update_checksum(target)

        logger.info("MemoryStore: %s (%s) 完成", op, target)
        action_word = {"add": "添加到", "replace": "替换", "remove": "从"}[op]
        return f"已{action_word} {target} 记忆"

    @staticmethod
    def _read_entries(path: Path) -> list[str]:
        """从 § 分隔文件中读取条目列表。"""
        if not path.is_file():
            return []
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return []
        return [entry.strip() for entry in text.split(ENTRY_DELIMITER) if entry.strip()]

    @staticmethod
    def _entries_to_text(entries: list[str]) -> str:
        """将条目列表序列化为 § 分隔文本。"""
        if not entries:
            return ""
        return "\n" + ENTRY_DELIMITER.join(entries) + "\n"

    def _build_snapshot_text(self) -> str:
        """构建系统提示词片段。"""
        parts: list[str] = []

        if self.memory_entries:
            parts.append("<memory>\n" + ENTRY_DELIMITER.join(self.memory_entries) + "\n</memory>")

        if self.user_entries:
            parts.append("<user>\n" + ENTRY_DELIMITER.join(self.user_entries) + "\n</user>")

        return "\n".join(parts)

    def _enforce_char_limit(self, entries: list[str], limit: int) -> None:
        """从最旧条目开始移除，直到总字符数 <= limit。"""
        while entries and sum(len(e) for e in entries) > limit:
            removed = entries.pop(0)
            logger.debug("MemoryStore: 字符预算溢出，移除最旧条目 (%d chars)", len(removed))

    @staticmethod
    def _compute_checksum(entries: list[str]) -> str:
        """计算条目列表的快速校验和（非加密用途）。

        使用 JSON 序列化 + hash，重启后虽然 python hash 会变，
        但只要进程内一致即可——checksum 仅在进程内用于漂移检测。
        """
        return str(hash(json.dumps(entries, ensure_ascii=False, sort_keys=True)))

    def _update_checksum(self, target: str) -> None:
        entries = self._entries_for(target)
        if target == "memory":
            self._memory_checksum = self._compute_checksum(entries)
        else:
            self._user_checksum = self._compute_checksum(entries)

    def _verify_no_drift(self, target: str) -> Optional[str]:
        """验证磁盘内容未被外部工具修改。

        如果磁盘内容与上次已知校验和不一致，创建 .bak 备份并返回错误信息。
        返回 None 表示无漂移。

        注意：此方法必须在 ``_lock`` 和 ``_lock_file`` 保护下调用。
        """
        path = self._path_for(target)
        if not path.is_file():
            return None  # 文件尚未创建，无漂移

        disk_entries = self._read_entries(path)
        disk_checksum = self._compute_checksum(disk_entries)
        expected = self._checksum_for(target)

        if expected is not None and disk_checksum != expected:
            bak_path = path.with_suffix(path.suffix + ".bak")
            try:
                path.rename(bak_path)
            except OSError:
                # 如果无法 rename（例如被其他进程打开），尝试复制
                import shutil
                shutil.copy2(path, bak_path)
            logger.error(
                "MemoryStore: 检测到外部漂移! %s 已被外部修改。已备份至 %s",
                path.name,
                bak_path.name,
            )
            return (
                f"Error: 检测到 {path.name} 被外部修改。"
                f"已备份至 {bak_path.name}。"
                f"请手动合并差异后重新加载。"
            )
        return None

    # ------------------------------------------------------------------
    # 文件锁 (通过 .lock 侧车文件)
    # ------------------------------------------------------------------

    @staticmethod
    def _lock_path(filepath: Path) -> Path:
        """返回与数据文件关联的锁文件路径。"""
        return filepath.with_suffix(filepath.suffix + ".lock")

    @classmethod
    @contextmanager
    def _lock_file(cls, filepath: Path):
        """通过 .lock 侧车文件获取排他锁。

        使用侧车锁文件而非直接锁数据文件，原因是：
        - Windows 上 os.open fd 会阻止 path.read_text() 读取同一文件
        - 侧车锁文件完全独立，不影响数据文件的正常读写
        """
        lock_path = cls._lock_path(filepath)
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if msvcrt is not None:
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            elif fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                logger.warning("MemoryStore: 无文件锁定机制可用（非 Windows/Unix 平台）")
            yield
        finally:
            try:
                if msvcrt is not None:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                elif fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            os.close(fd)

    @staticmethod
    def _atomic_write(filepath: Path, content: str) -> None:
        """使用 tempfile + os.replace 实现原子写入。"""
        filepath.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(filepath.parent),
            prefix="." + filepath.name + ".",
            suffix=".tmp",
        )
        try:
            os.write(tmp_fd, content.encode("utf-8"))
            os.fsync(tmp_fd)
            os.close(tmp_fd)
            # 原子替换（同文件系统内为 rename 语义）
            os.replace(tmp_path, str(filepath))
        except Exception:
            try:
                os.close(tmp_fd)
            except Exception:
                pass
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            raise
