@echo off
chcp 65001
setlocal

:: 加载环境配置 (用于国内加速)
if exist "%~dp0set_env.bat" call "%~dp0set_env.bat"

echo [INFO] 正在初始化运行环境 (白名单强制补全)...

:: 1. 定义关键路径
set "PROJECT_ROOT=%~dp0"
:: 去掉末尾的反斜杠
if "%PROJECT_ROOT:~-1%"=="\" set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"

set "INDEXTTS_ROOT=%PROJECT_ROOT%\index-tts"

:: 2. 切换到 IndexTTS 目录
cd /d "%INDEXTTS_ROOT%"

:: 3. 运行强制生成脚本
echo [INFO] 开始读取 Input/Whitelist.csv 并强制生成...
echo [INFO] 这将从 SkyrimVoice 提取源文件，并无视过滤逻辑进行生成...

uv run "%PROJECT_ROOT%\tool_force_generate.py"

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 脚本运行出错，错误代码: %ERRORLEVEL%
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 白名单补全任务完成！
pause

