@echo off

:: --- Pre-flight: Windows build check (ASCII so old systems can read it) ---
set "WIN_BUILD=0"
for /f "delims=" %%a in ('powershell -NoProfile -Command "[System.Environment]::OSVersion.Version.Build" 2^>nul') do set "WIN_BUILD=%%a"
if %WIN_BUILD% LSS 17763 goto :win_too_old
goto :win_ok

:win_too_old
echo.
echo ============================================================
echo  WARNING: Old Windows version detected ^(Build %WIN_BUILD%^).
echo.
echo  This installer uses UTF-8 batch scripts, which require
echo  Windows 10 1809 ^(Build 17763, Oct 2018^) or newer.
echo  On your system the Chinese text below may render as
echo  gibberish and installation may fail.
echo.
echo  Recommended: update Windows, then re-run this script.
echo ============================================================
echo.
set /p "ack=Continue anyway? [y/N]: "
if /i "%ack%"=="y" goto :win_ok
exit /b 1

:win_ok
chcp 65001 >nul
cd /d "%~dp0"

echo =======================================================
echo   VoxCPM2 环境安装 / VoxCPM2 Environment Setup
echo =======================================================
echo.
echo 需要 ~8GB VRAM, 模型首次运行时自动从 HuggingFace 下载
echo Requires ~8GB VRAM, model auto-downloads from HuggingFace
echo.

where uv >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未检测到 uv，请先运行根目录的 install_dependencies.bat
    pause
    exit /b 1
)

if not exist .venv (
    echo [INFO] 正在创建虚拟环境 (Python 3.11)...
    uv venv --python 3.11
    if %errorlevel% neq 0 (
        echo [错误] 创建虚拟环境失败！
        pause
        exit /b 1
    )
)

echo [INFO] 正在安装 PyTorch + CUDA...
uv pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu129
if %errorlevel% neq 0 (
    echo [错误] PyTorch 安装失败。请检查网络连接，或在国内网络下使用清华镜像。
    pause
    exit /b 1
)

echo [INFO] 正在预装构建工具 (setuptools / wheel)...
uv pip install setuptools wheel
if %errorlevel% neq 0 (
    echo [错误] setuptools/wheel 预装失败。
    pause
    exit /b 1
)

echo [INFO] 正在安装 VoxCPM2 依赖 (voxcpm + soundfile)...
uv pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [错误] 依赖安装失败。请把上方完整报错截图反馈，并检查 PyPI/镜像源是否可达。
    pause
    exit /b 1
)

echo [INFO] 正在校验关键依赖 (soundfile + voxcpm + torch)...
.venv\Scripts\python.exe -c "import soundfile, voxcpm, torch; print('OK')"
if %errorlevel% neq 0 (
    echo [错误] 依赖校验失败，soundfile 或 voxcpm 未正确安装。
    pause
    exit /b 1
)

echo.
echo =======================================================
echo   安装完成 / Setup Complete
echo =======================================================
echo 测试: .venv\Scripts\python.exe worker.py
echo.
pause
