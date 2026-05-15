@echo off
chcp 65001
setlocal

echo ============================================================
echo  ChineseVoiceProject - Unified Pipeline
echo ============================================================
echo.

:: Key paths
set "PROJECT_ROOT=%~dp0"
if "%PROJECT_ROOT:~-1%"=="\" set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"

:: Load environment config (for domestic mirrors)
if exist "%PROJECT_ROOT%\set_env.bat" call "%PROJECT_ROOT%\set_env.bat"

:: Run pipeline from project root — pipeline.py handles venv switching
:: internally (IndexTTS2 steps run from index-tts/, Qwen from root)
cd /d "%PROJECT_ROOT%"

:: Default: full pipeline
if "%~1"=="" (
    echo Running full pipeline (generate + fx + dbvo + fix + audit + pack)
    echo.
    uv run pipeline.py --full
) else (
    echo Running: pipeline.py %*
    echo.
    uv run pipeline.py %*
)

echo.
echo Pipeline finished.
pause
