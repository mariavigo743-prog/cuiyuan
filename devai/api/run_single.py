"""单进程启动脚本 — 避免 uvicorn 在 Windows 下 fork anaconda worker。

用 ``uvicorn.Server`` 类直接 serve，不用 ``uvicorn.run``（后者在 Windows
下用 multiprocessing spawn worker，spawn 时 sys.executable 错误解析到
anaconda python，导致环境不一致 → litellm Connection error）。

用法::

    python -m devai.api.run_single [--port 8000] [--host 0.0.0.0]
"""

from __future__ import annotations

import argparse
import logging
import os
import threading

# 打包/源码统一：先设置 tiktoken 离线缓存（frozen 时指向 _MEIPASS 内嵌资源），
# 避免 litellm token 计数联网下载编码被墙而挂。必须在 import litellm 前。
from devai.tiktoken_cache import ensure_tiktoken_cache

ensure_tiktoken_cache()

import uvicorn
from uvicorn.config import Config
from uvicorn.server import Server

from devai.api.app import create_app

logging.basicConfig(level=logging.INFO)

logger = logging.getLogger("run_single")

# 统一 truthy 集合（项目历史：env 解析坑）
_TRUTHY = ("1", "true", "yes", "on", "")


def _gateway_auto_enabled() -> bool:
    val = os.environ.get("DEVAI_GATEWAY_AUTO", "1").strip().lower()
    return val in _TRUTHY


def _start_gateway_thread() -> None:
    """随 web 服务启动消息网关（daemon 线程，独立 event loop）。

    仅当 config.yaml 里启用了 weixin（iLink）平台时启动，避免无配置时
    GatewayRunner 抛"没有已启用的平台"。独立线程与 uvicorn 主循环解耦，
    进程退出时由 daemon 兜底终止。
    """
    try:
        from devai.gateway.config import GatewayConfig
        from devai.gateway.runner import GatewayRunner

        config = GatewayConfig.load()
        if not config.is_platform_enabled("weixin"):
            logger.debug("未启用 weixin 平台，网关不随启（config.yaml platforms 段配置后生效）")
            return

        # 只保留 weixin 平台：run_single 随启仅用于微信聊天。其他平台
        # （feishu/wecom 等）由独立 `devai gateway start` 启动——它们缺
        # 依赖（如 lark-oapi）会在 GatewayRunner 串行连接时卡住整个队列，
        # 阻塞 weixin 建立连接。
        wx_platform = next(
            (p for p in config.platforms if p.platform.lower() == "weixin"), None
        )
        if wx_platform is None:
            return
        wx_platform.enabled = True
        config.platforms = [wx_platform]

        def _run() -> None:
            import asyncio

            runner = GatewayRunner(config)
            try:
                asyncio.run(runner.start())
            except Exception as exc:
                logger.exception("消息网关启动失败: %s", exc)

        t = threading.Thread(target=_run, name="devai-gateway", daemon=True)
        t.start()
        logger.info("消息网关已随 web 服务启动（weixin 平台）")
    except Exception:
        logger.exception("消息网关初始化失败")


def main() -> None:
    parser = argparse.ArgumentParser(description="DevAI API 单进程启动")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    app = create_app()  # 直接构建 app 实例
    if _gateway_auto_enabled():
        _start_gateway_thread()
    config = Config(app=app, host=args.host, port=args.port, log_level=args.log_level)
    server = Server(config)
    server.run()


if __name__ == "__main__":
    main()
