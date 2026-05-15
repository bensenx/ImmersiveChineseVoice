@echo off
chcp 65001
setlocal

:: 加载环境配置 (用于国内加速)
if exist "%~dp0set_env.bat" call "%~dp0set_env.bat"

echo [INFO] 正在启动 FX 音频扫描工具...
echo [INFO] 依赖环境: 根目录 uv (Whisper/Faster-Whisper)

:: 获取当前脚本所在目录作为项目根目录
set "PROJECT_ROOT=%~dp0"
cd /d "%PROJECT_ROOT%"

:: 检查 uv 是否可用
uv --version >nul 2>&1
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 未找到 uv 命令。请确保已安装 uv 并添加到 PATH。
    pause
    exit /b 1
)

:: 运行扫描脚本
echo [INFO] 开始扫描...
uv run tool_scan_fx_whisper.py %*

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 扫描过程中出错。
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 扫描完成！请检查 Input/Fx_Transcriptions.csv
pause

