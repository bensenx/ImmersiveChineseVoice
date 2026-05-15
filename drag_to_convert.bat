@echo off
chcp 65001
cd /d "%~dp0"

echo [DEBUG] 脚本已启动...
echo [DEBUG] 当前目录: %CD%
echo [DEBUG] 传入参数: %*

:: 检查是否有参数
if "%~1"=="" (
    echo [ERROR] 没有检测到文件。请将 .fuz 文件拖拽到此图标上。
    pause
    exit /b
)

:: 使用 uv run python 运行
echo [INFO] 正在调用 Python...
uv run python tool_fuz_to_wav.py %*

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 运行出错，错误代码: %ERRORLEVEL%
) else (
    echo [SUCCESS] 运行结束。
)

echo 按任意键退出...
pause
