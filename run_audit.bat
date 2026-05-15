@echo off
chcp 65001
setlocal

:: 加载环境配置 (用于国内加速)
if exist "%~dp0set_env.bat" call "%~dp0set_env.bat"

echo [INFO] 正在初始化运行环境...

:: 1. 定义关键路径
set "PROJECT_ROOT=%~dp0"
:: 去掉末尾的反斜杠
if "%PROJECT_ROOT:~-1%"=="\" set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"

set "INDEXTTS_ROOT=%PROJECT_ROOT%\index-tts"

:: 2. 切换到 IndexTTS 目录 (uv run 必须在这里执行以使用它的虚拟环境)
cd /d "%INDEXTTS_ROOT%"

:: 3. 确保依赖已安装
echo [INFO] 检查环境依赖...
uv pip install pypinyin

:: 4. 运行审计与清理脚本
echo [INFO] 开始审计 Output_CN 目录，查找并删除未正确生成的英文语音...
echo [INFO] 这可能需要一些时间来比对文件大小...

uv run "%PROJECT_ROOT%\audit_english_files.py"

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 审计脚本运行出错，错误代码: %ERRORLEVEL%
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 审计清理完成！
echo [INFO] 接下来，请运行 run_fix_missing.bat 来重新生成被删除的文件。
pause

