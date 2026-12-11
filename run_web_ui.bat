@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

REM Load domestic mirror environment variables if present
if exist "set_env.bat" call "set_env.bat"

set "PYTHONIOENCODING=utf-8"

REM Prefer bundled standalone uv.exe if present (portable netdisk pack)
set "UV_CMD=uv"
if exist "%~dp0Tools\uv\uv.exe" set "UV_CMD=%~dp0Tools\uv\uv.exe"

echo ============================================================
echo   Starting Immersive Chinese Voice Web UI ...
echo ============================================================

"%UV_CMD%" run python web_ui.py --auto-port --open-browser %*
if errorlevel 1 (
    echo.
    echo [ERROR] Web UI exited with an error. Please run install_dependencies.bat first.
    pause
)

endlocal
