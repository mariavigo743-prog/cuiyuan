"""python -m devai.api 入口点。

Usage::

    python -m devai.api                 # 默认 host=0.0.0.0 port=8000
    python -m devai.api --port 8080     # 自定义端口
    python -m devai.api --reload        # 开发模式（热重载）

环境变量:
    DEVAI_API_HOST: 监听地址（默认 0.0.0.0）
    DEVAI_API_PORT: 监听端口（默认 8000）
    DEVAI_JWT_SECRET: JWT 签名密钥（生产环境必须设置）
    DEVAI_ENV: 运行环境（development/production）
"""

from __future__ import annotations

import argparse
import os
import sys


def main() -> None:
    """解析命令行参数并启动 uvicorn 服务器。"""
    # 加载 ~/.devai/.env（必须在导入应用模块前，确保环境变量就绪）
    try:
        from devai.utils import load_dotenv
        load_dotenv()
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="DevAI API — 多租户 SaaS 后端",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python -m devai.api                        # 默认启动 (0.0.0.0:8000)
  python -m devai.api --port 8080            # 自定义端口
  python -m devai.api --reload               # 开发模式（热重载）
  python -m devai.api --host 127.0.0.1       # 仅本地访问

环境变量:
  DEVAI_API_HOST      监听地址
  DEVAI_API_PORT      监听端口
  DEVAI_JWT_SECRET    JWT 签名密钥（生产环境必须设置）
  DEVAI_ENV           运行环境 (development/production)
        """,
    )

    parser.add_argument(
        "--host",
        default=os.environ.get("DEVAI_API_HOST", "0.0.0.0"),
        help="监听地址 (默认: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("DEVAI_API_PORT", "8000")),
        help="监听端口 (默认: 8000)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        default=os.environ.get("DEVAI_ENV", "").lower() in ("dev", "development"),
        help="启用热重载 (开发模式)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("DEVAI_LOG_LEVEL", "info"),
        choices=["critical", "error", "warning", "info", "debug"],
        help="日志级别 (默认: info)",
    )

    args = parser.parse_args()

    # 建立日志
    import logging

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    # 生产环境警告
    if not args.reload and not os.environ.get("DEVAI_JWT_SECRET"):
        import secrets

        logging.warning(
            "未设置 DEVAI_JWT_SECRET 环境变量！"
            "使用随机密钥，服务重启后所有 token 将失效。"
            "生产环境请务必设置 DEVAI_JWT_SECRET。"
        )

    # 启动
    import uvicorn

    logging.info("DevAI API 启动中 (host=%s, port=%d, reload=%s)...", args.host, args.port, args.reload)

    uvicorn.run(
        "devai.api.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
        # 仅在生产模式下隐藏 uvicorn 的 access log（由自定义中间件处理）
        access_log=args.log_level == "debug",
    )


if __name__ == "__main__":
    main()
