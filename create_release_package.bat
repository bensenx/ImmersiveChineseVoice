@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo =======================================================
echo   Immersive Chinese Voice Release Packager (v4.0+)
echo =======================================================
echo.
echo [1] GitHub 开源轻量发布包 (Slim Release .7z + .zip)
echo [2] 百度网盘玩家便携目录与整合包 (Netdisk Portable Pack)
echo.
set /p "mode=请选择构建目标 [1/2] (默认 1): "
set "TARGET=github"
if "%mode%"=="2" set "TARGET=netdisk"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts/build_release.py --target %TARGET%
) else (
    uv run python scripts/build_release.py --target %TARGET%
)
if errorlevel 1 (
    echo.
    echo [ERROR] 打包校验未通过，请检查上方输出信息。
    pause
    exit /b 1
)
echo.
echo [SUCCESS] 发布包构建与完整性校验全部完成！
pause
endlocal
