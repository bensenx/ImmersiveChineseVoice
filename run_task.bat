@echo off
chcp 65001
setlocal

:: 加载环境配置 (用于国内加速)
if exist "%~dp0set_env.bat" call "%~dp0set_env.bat"

echo [INFO] 正在初始化运行环境...

:: 1. 定义关键路径
set "PROJECT_ROOT=%~dp0"
:: 去掉末尾的反斜杠 (如果需要)
if "%PROJECT_ROOT:~-1%"=="\" set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"
set "INDEXTTS_ROOT=%PROJECT_ROOT%\index-tts"

:: 2. 切换到 IndexTTS 目录 (uv run 必须在这里执行以使用它的虚拟环境)
cd /d "%INDEXTTS_ROOT%"

:: 3. 确保 pypinyin 在该环境中已安装
echo [INFO] 检查并安装依赖 (pypinyin)...
uv pip install pypinyin

:: 4. 运行我们的脚本
echo [INFO] 开始执行语音生成任务...
echo [INFO] 请耐心等待模型加载...

:: 使用 uv run 执行位于 PROJECT_ROOT 下的脚本
uv run "%PROJECT_ROOT%\generate_voice.py"

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 脚本运行出错，错误代码: %ERRORLEVEL%
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 任务完成！
pause
