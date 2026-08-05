@echo off
REM ============================================
REM   DevAI 个人版启动脚本
REM ============================================

echo.
echo  ========================================
echo    DevAI 个人版
echo  ========================================
echo.

REM 检查 API Key
if "%QWEN_API_KEY%"=="" (
    echo [警告] QWEN_API_KEY 环境变量未设置！
    echo.
    echo 请先设置你的 API Key:
    echo   set QWEN_API_KEY=sk-xxxxxxxxxxxxx
    echo.
    pause
    exit /b 1
)

echo 启动 DevAI...
echo.

REM 设置环境变量
set QWEN_API_KEY=%QWEN_API_KEY%

REM 启动 DevAI
call .venv\Scripts\activate
devai %*

echo.
echo 完成。
pause
