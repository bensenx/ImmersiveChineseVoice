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

:: 2. 切换到项目根目录
cd /d "%PROJECT_ROOT%"

:: 3. 运行语气词提取脚本
echo [INFO] 开始扫描 LazyVoiceFinder_export.csv 并提取语气词到 Special.csv...
echo [INFO] 这将根据最新的文本数据更新屏蔽列表...

uv run "%PROJECT_ROOT%\Tools\filter_special_csv.py"

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 脚本运行出错，错误代码: %ERRORLEVEL%
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 语气词提取完成！Special.csv 已更新。
pause

