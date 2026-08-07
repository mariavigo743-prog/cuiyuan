"""一次性迁移脚本 — 把旧的 default 租户数据迁入标准多租户路径。

用法::

    python -m devai.scripts.migrate_default_tenant [--password PW] [--dry-run]

动作（幂等，可重复运行）:
1. 确保租户注册表 ``<devai_home>/auth/tenants.db`` 存在
2. 若 ``default`` 租户缺失：创建它（user_id="default"），
   密码取 ``--password`` → env ``DEVAI_DEFAULT_TENANT_PASSWORD`` → 随机生成并打印一次
3. 知识库: ``~/.devai/knowledge_base/`` → ``<data>/knowledge/tenants/default/knowledge_base/``
4. 记忆: ``~/.devai/memories/MEMORY.md`` / ``USER.md`` → ``<memories>/tenants/default/``
5. 会话/技能: 已在正确路径，无需迁移
6. cron: no-op，打印已知缺口警告

``--dry-run`` 只打印将执行的动作，不触碰磁盘。
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import shutil
import sys
from pathlib import Path

from devai.utils import (
    get_auth_dir,
    get_data_dir,
    get_devai_home,
    get_memories_dir,
)

# 旧 default 知识库路径（rag/engine.py 中的 DEFAULT_KNOWLEDGE_BASE_DIR）
LEGACY_KNOWLEDGE_DIR = Path.home() / ".devai" / "knowledge_base"

logger = logging.getLogger("migrate")


def _print(msg: str) -> None:
    print(msg, flush=True)


def _plan_default_tenant(dry_run: bool) -> None:
    """确保 default 租户存在。返回 (tenant_created, password)。"""
    from devai.api.auth import hash_password
    from devai.api.tenants import TenantsStore

    store = TenantsStore(get_auth_dir() / "tenants.db")

    if store.tenant_exists("default"):
        _print("  [skip] default 租户已存在")
        return

    password = os.environ.get("DEVAI_DEFAULT_TENANT_PASSWORD", "")
    if not password and not dry_run:
        # 仅当未提供且非 dry-run 时生成随机密码
        password = secrets.token_urlsafe(12)

    pw_display = password or "（dry-run，未生成）"
    _print(f"  [create] default 租户 (password={pw_display!r})")

    if dry_run:
        return

    store.create_tenant("default", hash_password(password), user_id="default")
    if os.environ.get("DEVAI_DEFAULT_TENANT_PASSWORD"):
        _print("  [ok] 已使用 DEVAI_DEFAULT_TENANT_PASSWORD 创建 default 租户")
    else:
        _print(f"  ⚠️  IMPORTANT: default 租户密码是 {password!r}")
        _print("    请立即保存！后续登录 default 租户需要它。")


def _plan_move(src: Path, dst: Path, label: str, dry_run: bool) -> None:
    """迁移单个目录/文件（幂等）。"""
    if not src.exists():
        _print(f"  [skip] {label}: 源不存在 ({src})")
        return
    if dst.exists():
        _print(f"  [skip] {label}: 目标已存在 ({dst})")
        return

    _print(f"  [move] {label}: {src} → {dst}")
    if dry_run:
        return

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    _print(f"  [ok] {label} 迁移完成")


def main() -> None:
    parser = argparse.ArgumentParser(description="迁移 default 租户数据到标准路径")
    parser.add_argument("--password", default="", help="default 租户密码")
    parser.add_argument("--dry-run", action="store_true", help="只打印动作，不落盘")
    args = parser.parse_args()

    if args.password:
        os.environ["DEVAI_DEFAULT_TENANT_PASSWORD"] = args.password

    home = get_devai_home()
    _print(f"DevAI home: {home}")
    _print("== 1. default 租户注册 ==")
    _plan_default_tenant(args.dry_run)

    _print("== 2. 知识库迁移 ==")
    std_kb = (
        get_data_dir() / "knowledge" / "tenants" / "default" / "knowledge_base"
    )
    _plan_move(LEGACY_KNOWLEDGE_DIR, std_kb, "知识库", args.dry_run)

    _print("== 3. 记忆迁移 ==")
    src_mem = get_memories_dir()
    dst_mem = get_memories_dir() / "tenants" / "default"
    for fname in ("MEMORY.md", "USER.md"):
        _plan_move(src_mem / fname, dst_mem / fname, f"记忆文件 {fname}", args.dry_run)

    _print("== 4. 会话/技能 ==")
    _print("  [skip] 已在标准租户路径，无需迁移")

    _print("== 5. Cron 缺口提示 ==")
    _print("  ⚠️  cron 调度器当前读取根目录 jobs.json，"
           "租户 cron 任务不会被调度器执行（已知缺口，本次不修）")

    if args.dry_run:
        _print("\n[DRY-RUN] 以上为计划动作，未触碰磁盘")
    else:
        _print("\n✅ 迁移完成")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
