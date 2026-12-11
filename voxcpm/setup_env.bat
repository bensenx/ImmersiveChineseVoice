@echo off
setlocal enabledelayedexpansion

:: --- Pre-flight: Windows build check (ASCII so old systems can read it) ---
set "WIN_BUILD=0"
for /f "delims=" %%a in ('powershell -NoProfile -Command "[System.Environment]::OSVersion.Version.Build" 2^>nul') do set "WIN_BUILD=%%a"
if %WIN_BUILD% LSS 17763 goto :win_too_old
goto :win_ok

:win_too_old
echo.
echo ============================================================
echo  WARNING: Old Windows version detected ^(Build %WIN_BUILD%^).
echo  Windows 10 1809 ^(Build 17763^) or newer is recommended.
echo ============================================================
echo.
set /p "ack=Continue anyway? [y/N]: "
if /i "%ack%"=="y" goto :win_ok
exit /b 1

:win_ok
chcp 65001 >nul
cd /d "%~dp0"
set "UV_LINK_MODE=copy"

echo =======================================================
echo   VoxCPM2 环境安装 / VoxCPM2 Environment Setup
echo =======================================================
echo.

set "UV_EXE=uv"
if exist "%~dp0..\Tools\uv\uv.exe" (
    set "UV_EXE=%~dp0..\Tools\uv\uv.exe"
) else (
    where uv >nul 2>nul
    if !errorlevel! neq 0 (
        echo [错误] 未检测到 uv，请先运行根目录的 install_dependencies.bat
        pause
        exit /b 1
    )
)

if not exist ".venv\Scripts\python.exe" (
    if exist .venv rmdir /s /q .venv
    echo [INFO] 正在创建虚拟环境...
    set "TARGET_PY="
    set "_tmp_find=%TEMP%\icv_vox_py_%RANDOM%.txt"
    "!UV_EXE!" python find 3.11 --no-python-downloads > "!_tmp_find!" 2>nul
    if !errorlevel! equ 0 set /p TARGET_PY=<"!_tmp_find!"
    if exist "!_tmp_find!" del /q "!_tmp_find!" >nul 2>nul

    if defined TARGET_PY (
        "!UV_EXE!" venv .venv --python "!TARGET_PY!" --no-python-downloads
    ) else (
        set "UV_PYTHON_INSTALL_MIRROR=https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone"
        "!UV_EXE!" venv .venv --python 3.11
        if not exist ".venv\Scripts\python.exe" (
            set "UV_PYTHON_INSTALL_MIRROR=https://registry.npmmirror.com/-/binary/python-build-standalone"
            "!UV_EXE!" venv .venv --python 3.11
        )
        if not exist ".venv\Scripts\python.exe" (
            set "UV_PYTHON_INSTALL_MIRROR="
            "!UV_EXE!" venv .venv --python 3.11
        )
        if not exist ".venv\Scripts\python.exe" (
            if exist "%~dp0..\.venv\Scripts\python.exe" (
                "!UV_EXE!" venv .venv --python "%~dp0..\.venv\Scripts\python.exe" --no-python-downloads
            )
        )
    )
    if not exist ".venv\Scripts\python.exe" (
        echo [错误] 创建虚拟环境失败！建议运行根目录 install_dependencies.bat。
        pause
        exit /b 1
    )
)

echo [INFO] 正在安装 VoxCPM2 依赖 (voxcpm + soundfile + modelscope)...
"!UV_EXE!" pip install --python ".venv\Scripts\python.exe" -r requirements.txt modelscope
if !errorlevel! neq 0 (
    echo [错误] 依赖安装失败。请检查 PyPI/镜像源是否可达。
    pause
    exit /b 1
)

echo [INFO] 正在安装 PyTorch + CUDA...
"!UV_EXE!" pip install --python ".venv\Scripts\python.exe" --reinstall-package torch --reinstall-package torchaudio torch torchaudio --index-url https://download.pytorch.org/whl/cu128
if !errorlevel! neq 0 (
    echo [错误] PyTorch 安装失败。请检查网络连接。
    pause
    exit /b 1
)

echo [INFO] 正在校验关键依赖 (soundfile + voxcpm + torch)...
".venv\Scripts\python.exe" -c "import soundfile, voxcpm, torch; print('OK')"
if !errorlevel! neq 0 (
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
endlocal
pause
