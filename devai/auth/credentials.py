"""凭证管理。

参考 Hermes agent/credential_pool.py — 管理多 provider 的 API keys。

解析优先级: 环境变量 > .env 文件 > 配置文件 > None
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

from devai.utils import get_config_dir, get_devai_home, load_env_file

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 已知 Provider 的默认环境变量名和 Base URL
# ---------------------------------------------------------------------------

_KNOWN_PROVIDERS: dict[str, dict[str, str]] = {
    "anthropic": {
        "env_key": "ANTHROPIC_API_KEY",
        "base_url_env": "ANTHROPIC_BASE_URL",
        "default_base_url": "https://api.anthropic.com",
    },
    "openai": {
        "env_key": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "default_base_url": "https://api.openai.com/v1",
    },
    "deepseek": {
        "env_key": "DEEPSEEK_API_KEY",
        "base_url_env": "DEEPSEEK_BASE_URL",
        "default_base_url": "https://api.deepseek.com",
    },
    "moonshot": {
        "env_key": "MOONSHOT_API_KEY",
        "base_url_env": "MOONSHOT_BASE_URL",
        "default_base_url": "https://api.moonshot.cn/v1",
    },
    "zhipu": {
        "env_key": "ZHIPU_API_KEY",
        "base_url_env": "ZHIPU_BASE_URL",
        "default_base_url": "https://open.bigmodel.cn/api/paas/v4",
    },
    "qwen": {
        "env_key": "DASHSCOPE_API_KEY",
        "base_url_env": "DASHSCOPE_BASE_URL",
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    },
    "groq": {
        "env_key": "GROQ_API_KEY",
        "base_url_env": "GROQ_BASE_URL",
        "default_base_url": "https://api.groq.com/openai/v1",
    },
    "openrouter": {
        "env_key": "OPENROUTER_API_KEY",
        "base_url_env": "OPENROUTER_BASE_URL",
        "default_base_url": "https://openrouter.ai/api/v1",
    },
    "ollama": {
        "env_key": "OLLAMA_API_KEY",
        "base_url_env": "OLLAMA_BASE_URL",
        "default_base_url": "http://localhost:11434/v1",
    },
    "google": {
        "env_key": "GOOGLE_API_KEY",
        "base_url_env": "GOOGLE_BASE_URL",
        "default_base_url": "https://generativelanguage.googleapis.com",
    },
}

# 提供 OpenAI 兼容接口的 provider（统一使用 /chat/completions 路径）
_OPENAI_COMPATIBLE_PROVIDERS = frozenset({
    "deepseek", "moonshot", "zhipu", "qwen", "groq", "openrouter", "ollama",
})


# ---------------------------------------------------------------------------
# CredentialPool
# ---------------------------------------------------------------------------


class CredentialPool:
    """管理 API 凭证 —— 环境变量、.env 文件、配置文件。

    解析优先级（从高到低）：
    1. 进程环境变量
    2. ``~/.devai/.env`` 文件
    3. ``~/.devai/config/config.yaml`` 中的 ``providers.<name>.api_key``
    4. ``None``（未配置）

    Usage::

        pool = CredentialPool()
        key = pool.get_api_key("deepseek")
        url = pool.get_base_url("deepseek")
    """

    def __init__(self, config: Optional[dict] = None) -> None:
        """初始化 CredentialPool。

        Args:
            config: 预加载的配置字典。若为 None，则延迟加载。
        """
        self._config: Optional[dict] = config
        self._env_vars: Optional[dict[str, str]] = None

    # ── 懒惰加载 ──

    def _load_env_vars(self) -> dict[str, str]:
        """加载 .env 文件中的环境变量（若尚未加载）。"""
        if self._env_vars is not None:
            return self._env_vars

        env_path = get_devai_home() / ".env"
        try:
            self._env_vars = load_env_file(env_path)
            logger.debug("已加载 .env 文件: %s (%d 个变量)", env_path, len(self._env_vars))
        except FileNotFoundError:
            logger.debug(".env 文件不存在: %s", env_path)
            self._env_vars = {}
        except Exception:
            logger.exception("加载 .env 文件失败: %s", env_path)
            self._env_vars = {}

        return self._env_vars

    def _load_config(self) -> dict:
        """加载配置文件（若尚未加载）。"""
        if self._config is not None:
            return self._config

        from devai.utils import load_config as _load_config

        self._config = _load_config()
        return self._config

    # ── 公共 API ──

    def get_api_key(self, provider: str, model: Optional[str] = None) -> Optional[str]:
        """按优先级解析 API key: env var > .env > config > None。

        Args:
            provider: Provider 名称（如 ``"deepseek"``, ``"anthropic"``）。
            model: 可选模型名，用于 provider 内的模型级 key 覆盖。

        Returns:
            API key 字符串，或 ``None``。
        """
        provider = provider.strip().lower()

        # 1. 进程环境变量 —— 最高优先级
        provider_info = _KNOWN_PROVIDERS.get(provider, {})
        env_key_name = provider_info.get("env_key", f"{provider.upper()}_API_KEY")
        env_val = os.environ.get(env_key_name)
        if env_val:
            return env_val

        # 2. .env 文件
        dotenv = self._load_env_vars()
        dotenv_val = dotenv.get(env_key_name)
        if dotenv_val:
            return dotenv_val

        # 3. 配置文件 providers.<name>.api_key
        config = self._load_config()
        providers_config = config.get("providers", {})

        # 检查 provider 下的 api_key
        provider_config = providers_config.get(provider, {})
        if isinstance(provider_config, dict):
            config_key = provider_config.get("api_key")
            if config_key:
                return config_key

            # 模型级 key 覆盖: providers.<name>.models.<model>.api_key
            if model:
                models = provider_config.get("models", {})
                if isinstance(models, dict):
                    model_config = models.get(model, {})
                    if isinstance(model_config, dict):
                        model_key = model_config.get("api_key")
                        if model_key:
                            return model_key

        return None

    def get_base_url(self, provider: str) -> Optional[str]:
        """获取 provider 的 base URL。

        解析顺序：环境变量 > .env > 已知默认值。

        Args:
            provider: Provider 名称。

        Returns:
            Base URL 字符串，或 ``None``。
        """
        provider = provider.strip().lower()
        provider_info = _KNOWN_PROVIDERS.get(provider, {})
        base_url_env = provider_info.get("base_url_env", f"{provider.upper()}_BASE_URL")

        # 1. 进程环境变量
        env_val = os.environ.get(base_url_env)
        if env_val:
            return env_val

        # 2. .env 文件
        dotenv = self._load_env_vars()
        dotenv_val = dotenv.get(base_url_env)
        if dotenv_val:
            return dotenv_val

        # 3. 配置文件
        config = self._load_config()
        providers_config = config.get("providers", {})
        provider_config = providers_config.get(provider, {})
        if isinstance(provider_config, dict):
            config_url = provider_config.get("base_url")
            if config_url:
                return config_url

        # 4. 已知默认值
        return provider_info.get("default_base_url")

    def list_configured_providers(self) -> list[str]:
        """列出所有已配置的 provider（有 API key 的）。

        Returns:
            Provider 名称列表。
        """
        configured: set[str] = set()

        # 扫描已知 provider
        for provider in _KNOWN_PROVIDERS:
            if self.get_api_key(provider):
                configured.add(provider)

        # 扫描配置文件中的自定义 provider
        config = self._load_config()
        providers_config = config.get("providers", {})
        if isinstance(providers_config, dict):
            for name, cfg in providers_config.items():
                if name in _KNOWN_PROVIDERS:
                    continue
                if isinstance(cfg, dict) and cfg.get("api_key"):
                    configured.add(name)

        return sorted(configured)

    def validate_credentials(self, provider: str) -> tuple[bool, Optional[str]]:
        """验证 provider 的凭证是否有效。

        当前验证策略：
        - 检查 API key 是否存在且非空
        - 检查 key 格式是否有明显问题（如包含空格）

        Args:
            provider: Provider 名称。

        Returns:
            ``(is_valid, error_message)`` 元组。
        """
        provider = provider.strip().lower()
        api_key = self.get_api_key(provider)

        if not api_key:
            env_key = _KNOWN_PROVIDERS.get(provider, {}).get(
                "env_key", f"{provider.upper()}_API_KEY"
            )
            return False, (
                f"未找到 {provider} 的 API key。"
                f"请设置环境变量 {env_key} 或在 ~/.devai/.env / ~/.devai/config/config.yaml 中配置"
            )

        api_key = api_key.strip()

        if not api_key:
            return False, f"{provider} 的 API key 为空"

        # 基本格式检查
        if " " in api_key or "\n" in api_key or "\t" in api_key:
            return False, f"{provider} 的 API key 包含空白字符，可能被错误格式化"

        # 最小长度检查
        if len(api_key) < 8:
            return False, f"{provider} 的 API key 长度不足（< 8 字符）"

        return True, None

    def get_provider_info(self, provider: str) -> dict[str, Any]:
        """获取 provider 的完整连接信息。

        Args:
            provider: Provider 名称。

        Returns:
            包含 ``api_key``, ``base_url``, ``is_openai_compatible`` 等字段的字典。
        """
        provider = provider.strip().lower()
        return {
            "provider": provider,
            "api_key": self.get_api_key(provider),
            "base_url": self.get_base_url(provider),
            "is_openai_compatible": provider in _OPENAI_COMPATIBLE_PROVIDERS,
        }

    def reload(self) -> None:
        """重新加载 .env 和配置文件（清除缓存）。"""
        self._env_vars = None
        self._config = None
        logger.debug("CredentialPool 缓存已清除，将在下次访问时重新加载")
