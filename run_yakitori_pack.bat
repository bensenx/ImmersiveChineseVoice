@echo off
chcp 65001
setlocal

:: 加载环境配置
if exist "%~dp0set_env.bat" call "%~dp0set_env.bat"

echo [INFO] 正在初始化...
set "PROJECT_ROOT=%~dp0"
:: 去掉末尾的反斜杠
if "%PROJECT_ROOT:~-1%"=="\" set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"

:: 检查工具是否存在 (Yakitori 文件夹)
if not exist "%PROJECT_ROOT%\YakitoriAudioConverter\xWMAEncode.exe" (
    echo [ERROR] 找不到 xWMAEncode.exe
    echo [ERROR] 请检查 YakitoriAudioConverter 文件夹结构是否完整。
    pause
    exit /b 1
)

echo.
echo ========================================
echo   音频打包工具 - 模式选择
echo ========================================
echo.
echo 请选择打包模式：
echo.
echo   1. FUZ 模式（默认）
echo      将音频和口型文件打包为 .fuz 格式
echo      优点：文件体积小
echo      注意：长句子可能导致声音和口型不同步
echo.
echo   2. XWM 模式（推荐用于长句子）
echo      音频文件保存为 .xwm，口型文件保存为 .lip
echo      优点：可以避免长句子口型不同步问题
echo      注意：文件体积可能稍大
echo.
set /p MODE_CHOICE="请输入选项 (1 或 2，直接回车默认选择 1): "

if "%MODE_CHOICE%"=="" set MODE_CHOICE=1
if "%MODE_CHOICE%"=="1" (
    set PACK_MODE=fuz
    echo.
    echo [INFO] 已选择 FUZ 模式
    if not exist "%PROJECT_ROOT%\YakitoriAudioConverter\BmlFuzTools_1.0.0.0\BmlFuzEncode.exe" (
        echo [ERROR] FUZ 模式需要 BmlFuzEncode.exe，但找不到该文件
        echo [ERROR] 请检查 YakitoriAudioConverter 文件夹结构是否完整。
        pause
        exit /b 1
    )
    echo [INFO] 开始使用 BmlFuzTools 进行官方级 FUZ 打包...
    echo [INFO] 这将调用 xWMAEncode 和 BmlFuzEncode...
) else if "%MODE_CHOICE%"=="2" (
    set PACK_MODE=xwm
    echo.
    echo [INFO] 已选择 XWM 模式
    echo [INFO] 开始转换 WAV 到 XWM（音频和口型文件将分开保存）...
) else (
    echo [ERROR] 无效的选项，请重新运行脚本
    pause
    exit /b 1
)

echo.

uv run "%PROJECT_ROOT%\yakitori_pack.py" --mode %PACK_MODE%

if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] 脚本运行出错。
    pause
    exit /b %ERRORLEVEL%
)

echo.
echo [INFO] 全部完成！压缩包已生成。
pause
