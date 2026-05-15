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

:: 2. 切换到项目根目录 (uv run 需要在包含 pyproject.toml 的目录或正确上下文，或者直接指定脚本路径)
cd /d "%PROJECT_ROOT%"

:: 3. 确保依赖已安装 (filter_logic 等模块需要)
echo [INFO] 检查环境依赖...
:: 这里的依赖其实在之前运行 generate_voice 时应该已经装好了，
:: clean_invalid_files.py 主要依赖标准库和项目内的模块。
:: 只需要确保能在正确的 Python 环境下运行即可。

:: 4. 运行清理脚本
echo [INFO] 开始执行无效文件清理...
echo [INFO] 这将扫描 Output_CN 并根据最新的 filter_logic 删除不需要的文件...

:: 使用 uv run 执行
uv run "%PROJECT_ROOT%\Tools\clean_invalid_files.py"

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 脚本运行出错，错误代码: %ERRORLEVEL%
    pause
    exit /b %ERRORLEVEL%
)

echo [INFO] 清理任务完成！
pause

