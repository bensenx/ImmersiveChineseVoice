@echo off
chcp 65001
setlocal

:: 加载环境配置
if exist "%~dp0set_env.bat" call "%~dp0set_env.bat"

echo [INFO] 正在初始化 DBVO 语音生成环境...

:: 1. 定义关键路径
set "PROJECT_ROOT=%~dp0"
set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"
set "INDEXTTS_ROOT=%PROJECT_ROOT%\index-tts"

:: 2. 切换到 IndexTTS 目录
cd /d "%INDEXTTS_ROOT%"

:: 3. 运行生成脚本
echo [INFO] 开始生成 DBVO 中文语音...
echo [INFO] 脚本: %PROJECT_ROOT%\generate_dbvo_voice.py
echo [INFO] 输入源: Input/DBVO_Voice

:: 使用 uv run 调用上级目录的脚本
uv run "%PROJECT_ROOT%\generate_dbvo_voice.py"

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 生成过程中出错，错误代码: %ERRORLEVEL%
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 所有任务完成！
pause

