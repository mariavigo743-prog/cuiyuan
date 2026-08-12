"""PyInstaller 打包后端为单 exe。

用法（在项目根目录）::

    python desktop/build_backend.py            # 用当前解释器
    python desktop/build_backend.py --python D:/anaconda/python.exe

注意：
- 建议用干净 venv（不含 litellm-enterprise/proxy-extras）构建，
  否则 litellm 全家桶会把 exe 撑到几百 MB。
- 入口用 devai/api/run_single.py（uvicorn.Server 直跑，
  避免 uvicorn.run 在 Windows 的 multiprocessing spawn 坑）。
- 产物 dist/devai-backend.exe → 由 Electron extraResources 内嵌。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DIST_BACKEND = PROJECT_ROOT / "dist" / "devai-backend.exe"
DESKTOP_BACKEND_DIR = Path(__file__).resolve().parent / "backend"

# PyInstaller 命令（全部 hidden-import 来自打包评估）
PYINSTALLER_OPTS = [
    "--noconfirm",
    "--clean",
    "--onefile",
    "--name", "devai-backend",
    # 收集子模块（动态发现的工具；litellm 只收集实际用到的，不全家桶）
    "--collect-submodules", "devai",
    "--collect-submodules", "devai.tools",
    # 静态前端
    "--collect-data", "devai.api.static",
    # 运行时动态 import（PyInstaller 静态分析漏掉的）
    "--hidden-import", "python_multipart",
    "--hidden-import", "uvicorn.loops.auto",
    "--hidden-import", "uvicorn.loops.asyncio",
    "--hidden-import", "uvicorn.protocols.http.auto",
    "--hidden-import", "uvicorn.protocols.http.h11_impl",
    "--hidden-import", "uvicorn.protocols.websockets.auto",
    "--hidden-import", "uvicorn.protocols.websockets.websockets_impl",
    "--hidden-import", "openai",
    # openai SDK：litellm 深度依赖，子模块（openai.resources/...）动态加载。
    # 不能 exclude openai.resources（当初为省体积，运行时 "No module named
    # 'openai.resources'"）。必须 collect-submodules 收全部。
    "--collect-submodules", "openai",
    # tiktoken：collect-submodules 而非 hidden-import——hidden-import 只收 __init__
    # 及其静态 import；tiktoken.core 函数内 import tiktoken.load 会漏 → frozen
    # 运行时 "No module named 'tiktoken.load'"。collect-submodules 收全部子模块。
    "--collect-submodules", "tiktoken",
    # 注意：tiktoken_ext 是 namespace 包（无 __init__.py），PyInstaller 无论
    # hidden-import 还是 collect-submodules，模块都进 PYZ，不落盘物理目录 →
    # tiktoken 用 pkgutil.iter_modules(tiktoken_ext.__path__) 扫描不到 → 仍报
    # "Plugins found: []"。必须用 --add-data 把 openai_public.py 显式复制到
    # _MEI/tiktoken_ext/（物理目录存在，pkgutil 才能发现）。源路径在 main() 动态拼。
    "--hidden-import", "aiohttp",
    # litellm：静态分析能发现本体（函数内 import 也在字节码里），
    # 不 collect-submodules 避免把几十个 provider + 可选依赖全收进来。
    # 若运行时报缺模块，再按需补 hidden-import。
    # 关键：必须收集数据文件（model_prices_and_context_window_backup.json 等）。
    # 不收集时 frozen 运行时 litellm 读文件 → FileNotFoundError（发送消息失败）。
    "--collect-data", "litellm",
    # tiktoken：① 编码插件 openai_public（namespace 包 pkgutil 动态发现，
    # 静态分析发现不了）→ 不收集时 frozen 报 "Unknown encoding cl100k_base.
    # Plugins found: []"。② 离线编码文件（devai/tiktoken_cache/，sha1 缓存名，
    # 由 devai.tiktoken_cache.ensure_tiktoken_cache 在启动时指向）——避免联网
    # 下载被墙 → SSLError。用 hidden-import 而非 collect-submodules：
    # 只收插件本身，不把整个 tiktoken_ext 目录都拉进来。
    # 编码文件用 add-data（devai/tiktoken_cache 无 __init__.py，collect-data 不可靠），
    # 源路径相对项目根（subprocess cwd=PROJECT_ROOT）。
    "--add-data", "devai/tiktoken_cache/*;devai/tiktoken_cache",
    # 排除：桌面版不需要的重/外部依赖（litellm 的可选 provider 全家桶）
    "--exclude-module", "easyocr",
    "--exclude-module", "playwright",
    "--exclude-module", "pywebview",
    # Qt 绑定：anaconda 同时装了 PyQt5/PySide6，PyInstaller 拒绝同时收集
    "--exclude-module", "PyQt5",
    "--exclude-module", "PyQt6",
    "--exclude-module", "PySide6",
    "--exclude-module", "PySide2",
    # litellm 可选重型依赖（体积/构建失败的来源）
    "--exclude-module", "matplotlib",
    "--exclude-module", "nbformat",
    "--exclude-module", "black",
    "--exclude-module", "jupyter_client",
    "--exclude-module", "databricks_sdk",
    "--exclude-module", "google.auth",
    "--exclude-module", "google.generativeai",
    "--exclude-module", "vertexai",
    "--exclude-module", "boto3",
    "--exclude-module", "botocore",
    "--exclude-module", "anthropic",
    "--exclude-module", "azure",
    "--exclude-module", "devai.platforms",
    "--exclude-module", "devai.gateway",
    "--exclude-module", "devai.cli",
]

# 入口脚本（相对项目根）
ENTRY = "devai/api/run_single.py"


def main() -> None:
    parser = argparse.ArgumentParser(description="打包 DevAI 后端为单 exe")
    parser.add_argument("--python", default=sys.executable,
                        help="用于运行 PyInstaller 的解释器（默认当前）")
    args = parser.parse_args()

    # 1. 检查 pyinstaller
    check = subprocess.run(
        [args.python, "-m", "PyInstaller", "--version"],
        capture_output=True, text=True,
    )
    if check.returncode != 0:
        print("错误: 未找到 PyInstaller。请先安装: pip install pyinstaller")
        print(check.stderr)
        sys.exit(1)
    print(f"PyInstaller 版本: {check.stdout.strip()}")

    # 2. 运行打包
    # tiktoken_ext 插件必须物理落盘（namespace 包，pkgutil 扫物理目录才找得到）。
    # 源 = 构建解释器的 site-packages/tiktoken_ext/openai_public.py → _MEI/tiktoken_ext/
    tk_ext_py = (
        Path(args.python).resolve().parent.parent / "Lib" / "site-packages"
        / "tiktoken_ext" / "openai_public.py"
    )
    opts = list(PYINSTALLER_OPTS)
    if not tk_ext_py.is_file():
        print(f"警告: 未找到 tiktoken_ext 插件 {tk_ext_py}，打包后 tiktoken 将不可用")
    else:
        opts += ["--add-data", f"{tk_ext_py};tiktoken_ext"]

    cmd = [args.python, "-m", "PyInstaller", *opts, str(ENTRY)]
    print("打包命令:")
    print("  " + " ".join(cmd))
    result = subprocess.run(cmd, cwd=str(PROJECT_ROOT))
    if result.returncode != 0:
        print("打包失败！")
        sys.exit(result.returncode)

    # 3. 校验产物并拷入 desktop/backend/
    if not DIST_BACKEND.is_file():
        print(f"打包完成但未找到产物: {DIST_BACKEND}")
        sys.exit(1)
    size_mb = DIST_BACKEND.stat().st_size / 1024 / 1024
    print(f"产物: {DIST_BACKEND} ({size_mb:.1f} MB)")

    DESKTOP_BACKEND_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(DIST_BACKEND, DESKTOP_BACKEND_DIR / "devai-backend.exe")
    print(f"已拷入: {DESKTOP_BACKEND_DIR / 'devai-backend.exe'}")


if __name__ == "__main__":
    main()
