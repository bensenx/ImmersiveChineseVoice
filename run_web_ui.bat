@echo off
setlocal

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
echo  The Chinese Voice web UI uses UTF-8 console output, which
echo  requires Windows 10 1809 ^(Build 17763, Oct 2018^) or newer.
echo  On older systems Chinese log lines may render as gibberish,
echo  but the web UI itself should still be usable in the browser.
echo ============================================================
echo.
set /p "ack=Continue anyway? [y/N]: "
if /i "%ack%"=="y" goto :win_ok
exit /b 1

:win_ok
chcp 65001 >nul
cd /d %~dp0

:: Force UTF-8 on parent Python stdout/stderr so worker logs forwarded through
:: web_ui.py render correctly in this console (otherwise CJK characters become
:: '?' or gibberish under CP936/GBK).
set "PYTHONIOENCODING=utf-8"

echo Starting Chinese Voice web UI...
start "" "http://127.0.0.1:5000"

uv run python web_ui.py

endlocal
