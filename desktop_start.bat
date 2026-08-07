@echo off
REM ============================================
REM   淬渊 Cuiyuan 桌面版启动器
REM   双击即可打开桌面应用
REM ============================================
cd /d "%~dp0"

REM 清掉可能污染的环境变量
set PYTHONPATH=

echo.
echo  ========================================
echo    淬渊 Cuiyuan 桌面版
echo  ========================================
echo.

REM 检查虚拟环境
if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到 .venv 虚拟环境，请先创建:
    echo   uv venv --python 3.11 .venv
    echo   .venv\Scripts\pip install -e ".[api]"
    pause
    exit /b 1
)

REM 检查 pywebview
.venv\Scripts\python.exe -c "import webview" 2>nul
if errorlevel 1 (
    echo [提示] 首次运行，安装 pywebview...
    .venv\Scripts\python.exe -m pip install pywebview
)

echo 启动淬渊桌面版...
.venv\Scripts\python.exe desktop.py

echo.
echo 已退出。
pause
