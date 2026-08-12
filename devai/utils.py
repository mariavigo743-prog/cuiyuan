"""通用工具函数。

提供 DevAI 项目共用的路径管理、文件操作、配置加载、字符串处理等工具。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 路径管理
# ---------------------------------------------------------------------------


def get_devai_home() -> Path:
    """获取 DevAI 主目录: ``$DEVAI_HOME`` 或 ``~/.devai``。"""
    env_home = os.environ.get("DEVAI_HOME", "")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return Path.home() / ".devai"


def get_config_dir(home: Optional[Path] = None) -> Path:
    """获取配置文件目录: ``<devai_home>/config``。"""
    return (home or get_devai_home()) / "config"


def get_memories_dir(home: Optional[Path] = None) -> Path:
    """获取记忆存储目录: ``<devai_home>/memories``。"""
    return (home or get_devai_home()) / "memories"


def get_skills_dir(home: Optional[Path] = None) -> Path:
    """获取技能目录: ``<devai_home>/skills``。"""
    return (home or get_devai_home()) / "skills"


def get_logs_dir(home: Optional[Path] = None) -> Path:
    """获取日志目录: ``<devai_home>/logs``。"""
    return (home or get_devai_home()) / "logs"


def get_data_dir(home: Optional[Path] = None) -> Path:
    """获取数据目录: ``<devai_home>/data``。"""
    return (home or get_devai_home()) / "data"


def get_cron_dir(home: Optional[Path] = None) -> Path:
    """获取定时任务目录: ``<devai_home>/cron``。"""
    return (home or get_devai_home()) / "cron"


def get_diary_dir(home: Optional[Path] = None) -> Path:
    """获取每日日记目录: ``<devai_home>/diary``。"""
    return (home or get_devai_home()) / "diary"


def get_auth_dir(home: Optional[Path] = None) -> Path:
    """获取认证数据目录: ``<devai_home>/auth``。"""
    return (home or get_devai_home()) / "auth"


def get_cache_dir(home: Optional[Path] = None) -> Path:
    """获取缓存目录: ``<devai_home>/cache``。"""
    return (home or get_devai_home()) / "cache"


def get_plugins_dir(home: Optional[Path] = None) -> Path:
    """获取插件目录: ``<devai_home>/plugins``。"""
    return (home or get_devai_home()) / "plugins"


def ensure_dirs(home: Optional[Path] = None) -> None:
    """创建所有 DevAI 标准目录。"""
    base = home or get_devai_home()
    dirs = [
        base,
        get_config_dir(base),
        get_memories_dir(base),
        get_skills_dir(base),
        get_logs_dir(base),
        get_data_dir(base),
        get_cron_dir(base),
        get_diary_dir(base),
        get_auth_dir(base),
        get_cache_dir(base),
        get_plugins_dir(base),
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)


def load_dotenv(path: Optional[Path] = None) -> None:
    """加载 ``.env`` 文件中的环境变量到 ``os.environ``。

    仅在环境变量尚未设置时设置（不覆盖已有值）。

    Args:
        path: ``.env`` 文件路径。默认为 ``<devai_home>/.env``。
    """
    if path is None:
        path = get_devai_home() / ".env"
    if not path.is_file():
        return
    try:
        for key, value in load_env_file(path).items():
            if key not in os.environ:
                os.environ[key] = value
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 文件操作
# ---------------------------------------------------------------------------


def atomic_replace(path: Path, content: str, mode: int = 0o644) -> None:
    """使用临时文件 + ``os.replace`` 实现原子文件写入。

    写入过程中其他进程读取该文件时只会看到旧内容或新内容，
    不会看到部分写入的内容。

    Args:
        path: 目标文件路径。
        content: 要写入的文本内容。
        mode: 文件权限位（Unix）。

    Raises:
        OSError: 写入或替换失败。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix="." + path.name + ".",
        suffix=".tmp",
    )
    try:
        os.write(tmp_fd, content.encode("utf-8"))
        os.fsync(tmp_fd)
        os.close(tmp_fd)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, str(path))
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


# ---------------------------------------------------------------------------
# 类型 / 值检查
# ---------------------------------------------------------------------------


def is_truthy(value: Any) -> bool:
    """检查配置值是否为真。

    视为真的情况：
    - ``bool(value) is True``
    - 字符串 ``"true"``, ``"yes"``, ``"1"``, ``"on"``（大小写不敏感）
    - 数值 ``1``（整数）

    Args:
        value: 任意配置值。

    Returns:
        ``True`` 如果该值被视为真。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "on")
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def env_var_enabled(name: str, default: bool = False) -> bool:
    """检查环境变量是否为真值。

    如果环境变量未设置或为空字符串，返回 ``default``。

    Args:
        name: 环境变量名称。
        default: 未设置时的默认值。

    Returns:
        ``True`` 如果环境变量值为真。
    """
    value = os.environ.get(name, "")
    if not value:
        return default
    return is_truthy(value)


# ---------------------------------------------------------------------------
# 字符串工具
# ---------------------------------------------------------------------------


def truncate_middle(text: str, max_chars: int) -> str:
    """截断文本，保留头部和尾部，中间插入 ``[...]``。

    Args:
        text: 原始文本。
        max_chars: 最大输出字符数（含 ``[...]`` 占位符）。

    Returns:
        截断后的文本。
    """
    if len(text) <= max_chars:
        return text
    placeholder = "[...]"
    if max_chars <= len(placeholder):
        return placeholder[:max_chars]
    half = (max_chars - len(placeholder)) // 2
    head = text[:half]
    tail = text[-(max_chars - len(head) - len(placeholder)):]
    return head + placeholder + tail


def safe_filename(text: str) -> str:
    """将任意文本转换为安全的文件名。

    移除或替换以下字符：``\\ / : * ? " < > |`` 以及控制字符。
    同时去除首尾空白和点号。

    Args:
        text: 原始文本。

    Returns:
        安全的文件名。
    """
    unsafe = set(r'\/:*?"<>|')
    result: list[str] = []
    for ch in text:
        if ch in unsafe or ord(ch) < 32:
            result.append("_")
        else:
            result.append(ch)
    safe = "".join(result).strip().strip(".")
    return safe[:128] or "untitled"


# ---------------------------------------------------------------------------
# 环境文件加载
# ---------------------------------------------------------------------------

_ENV_LINE_RE = re.compile(
    r'^\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>.*?)\s*$'
)


def load_env_file(path: Path) -> dict[str, str]:
    """从 ``.env`` 文件加载键值对。

    支持以下格式：
    - ``KEY=value``
    - ``export KEY=value``
    - ``#`` 开头的注释行
    - 双引号或单引号包裹的值

    Args:
        path: ``.env`` 文件路径。

    Returns:
        键值对字典。

    Raises:
        FileNotFoundError: 文件不存在。
    """
    if not path.is_file():
        raise FileNotFoundError(f".env 文件不存在: {path}")

    result: dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            # 跳过空行和注释
            if not line or line.startswith("#"):
                continue
            m = _ENV_LINE_RE.match(line)
            if m is None:
                continue
            key = m.group("key")
            value = m.group("value").strip()

            # 去除引号
            if len(value) >= 2:
                if (value.startswith('"') and value.endswith('"')) or \
                   (value.startswith("'") and value.endswith("'")):
                    value = value[1:-1]

            result[key] = value

    return result


# ---------------------------------------------------------------------------
# YAML 配置加载
# ---------------------------------------------------------------------------

# ${VAR} 或 ${VAR:-default} 引用模式
_ENV_REF_RE = re.compile(r"\$\{(?P<var>[A-Za-z_][A-Za-z0-9_]*)(?::-(?P<default>[^}]*))?\}")


def _expand_env_refs(value: str) -> str:
    """展开字符串中的 ``${VAR}`` 和 ``${VAR:-default}`` 环境变量引用。

    Args:
        value: 包含环境变量引用的字符串。

    Returns:
        展开后的字符串。
    """
    def _replacer(m: re.Match[str]) -> str:
        var_name = m.group("var")
        default_val = m.group("default")
        env_val = os.environ.get(var_name)
        if env_val:
            return env_val
        if default_val is not None:
            return default_val
        # 无默认值且未设置 —— 保留原始引用
        return m.group(0)

    return _ENV_REF_RE.sub(_replacer, value)


def _expand_env_in_obj(obj: Any) -> Any:
    """递归展开对象中所有字符串的 ``${VAR}`` 引用。

    Args:
        obj: 任意 Python 对象（dict、list、str 等）。

    Returns:
        展开后的对象。
    """
    if isinstance(obj, str):
        return _expand_env_refs(obj)
    if isinstance(obj, dict):
        return {k: _expand_env_in_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env_in_obj(item) for item in obj]
    return obj


def load_config(path: Optional[Path] = None) -> dict:
    """加载 ``config.yaml``，展开 ``${VAR}`` 环境变量引用。

    Args:
        path: 配置文件路径。若为 None，依次尝试：
              ``$DEVAI_CONFIG``, ``<config_dir>/config.yaml``,
              ``<devai_home>/config.yaml``。

    Returns:
        配置字典。若文件不存在或解析失败，返回空字典。
    """
    try:
        import yaml
    except ImportError:
        return {}

    if path is None:
        # 优先级: DEVAI_CONFIG > config_dir/config.yaml > devai_home/config.yaml
        env_config = os.environ.get("DEVAI_CONFIG", "")
        if env_config:
            path = Path(env_config).expanduser()
        else:
            config_yaml = get_config_dir() / "config.yaml"
            if config_yaml.is_file():
                path = config_yaml
            else:
                fallback = get_devai_home() / "config.yaml"
                if fallback.is_file():
                    path = fallback

    if path is None or not path.is_file():
        return {}

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError):
        return {}

    if raw is None:
        return {}

    return _expand_env_in_obj(raw)


def save_config(config: dict, path: Optional[Path] = None) -> None:
    """原子写入 ``config.yaml``。

    Args:
        config: 配置字典。
        path: 目标路径。若为 None，写 ``<devai_home>/config.yaml``。
    """
    try:
        import yaml
    except ImportError:
        raise RuntimeError("yaml 库未安装，无法写入 config.yaml") from None

    if path is None:
        path = get_devai_home() / "config.yaml"
    content = yaml.safe_dump(config, allow_unicode=True, sort_keys=False, default_flow_style=False)
    atomic_replace(path, content)


def cfg_get(config: dict, dotted_key: str, default: Any = None) -> Any:
    """按点分隔的键路径获取嵌套配置值。

    Args:
        config: 配置字典。
        dotted_key: 点分隔的键路径，如 ``"agent.model"``, ``"memory.char_limit"``。
        default: 路径不存在时返回的默认值。

    Returns:
        配置值，或 ``default``。
    """
    if not dotted_key:
        return default
    keys = dotted_key.split(".")
    current: Any = config
    for key in keys:
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return default
    return current


# ---------------------------------------------------------------------------
# JSON 工具
# ---------------------------------------------------------------------------


def load_json(path: Path, default: Any = None) -> Any:
    """加载 JSON 文件，文件不存在时返回默认值。

    Args:
        path: JSON 文件路径。
        default: 文件不存在或解析失败时的默认值。

    Returns:
        解析后的 Python 对象。
    """
    if not path.is_file():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path: Path, data: Any, indent: int = 2) -> None:
    """原子写入 JSON 文件。

    Args:
        path: 目标文件路径。
        data: 要序列化的 Python 对象。
        indent: JSON 缩进空格数。
    """
    content = json.dumps(data, ensure_ascii=False, indent=indent, default=str)
    atomic_replace(path, content + "\n")


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串。"""
    return datetime.now(timezone.utc).isoformat()


def utc_now_ts() -> float:
    """返回当前 UTC 时间的 Unix 时间戳。"""
    return datetime.now(timezone.utc).timestamp()


def parse_iso(iso_string: str) -> Optional[datetime]:
    """解析 ISO 8601 时间字符串，失败时返回 None。

    Args:
        iso_string: ISO 8601 格式的时间字符串。

    Returns:
        ``datetime`` 对象或 ``None``。
    """
    if not iso_string:
        return None
    try:
        dt = datetime.fromisoformat(iso_string)
        return dt
    except (ValueError, TypeError):
        try:
            # 处理末尾带 Z 的格式
            if iso_string.endswith("Z"):
                return datetime.fromisoformat(iso_string[:-1] + "+00:00")
        except (ValueError, TypeError):
            pass
        return None
