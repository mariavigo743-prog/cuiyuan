@echo off
REM ============================================
REM   DevAI + LiteLLM Proxy Launcher
REM   使用通义千问(Qwen)模型运行 DevAI
REM ============================================
REM
REM 架构: DevAI (Claude Agent SDK)
REM         → localhost:4000 (LiteLLM Proxy)
REM         → 通义千问 DashScope API
REM
REM 前置条件:
REM   1. 设置 QWEN_API_KEY 环境变量
REM   2. Python 虚拟环境已创建 (.venv)
REM ============================================

echo.
echo  ========================================
echo    DevAI + LiteLLM Proxy Launcher
echo  ========================================
echo.
echo   Claude Agent SDK -^> localhost:4000 (LiteLLM) -^> 千问 DashScope API
echo.

REM 检查千问 API Key
if "%QWEN_API_KEY%"=="" (
    echo [警告] QWEN_API_KEY 环境变量未设置！
    echo.
    echo 请先设置你的千问 API Key:
    echo   set QWEN_API_KEY=sk-xxxxxxxxxxxxx
    echo.
    echo 或者在项目 .env.litellm 文件中配置后运行:
    echo   devai
    pause
    exit /b 1
)

echo [1/2] 启动 LiteLLM Proxy (端口 4000)...
start "DevAI-Proxy" cmd /c ".venv\Scripts\litellm --config litellm_config.yaml --port 4000"

REM 等待代理启动
echo        等待代理启动...
timeout /t 4 /nobreak >nul

REM 验证代理
curl -s http://localhost:4000/health >nul 2>&1
if %ERRORLEVEL% NEQ 0 (
    echo [错误] 代理启动失败！请检查 QWEN_API_KEY 是否正确。
    pause
    exit /b 1
)
echo        代理就绪 ✓
echo.

echo [2/2] 启动 DevAI CLI...
echo.

REM 设置 DevAI 环境变量指向本地代理
set ANTHROPIC_API_KEY=dummy
set ANTHROPIC_BASE_URL=http://localhost:4000/v1/messages
set DEVAI_MODEL=qwen-plus

REM 启动 DevAI
call .venv\Scripts\activate
devai %*

echo.
echo DevAI 已退出。
echo.
echo 关闭代理...
taskkill /FI "WINDOWTITLE eq DevAI-Proxy*" /F >nul 2>&1
echo 完成。
pause
