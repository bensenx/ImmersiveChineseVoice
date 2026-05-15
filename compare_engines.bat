@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist set_env.bat call set_env.bat
echo ======================================================================
echo   TTS Engine A/B Comparison Test | 语音引擎对比测试
echo ======================================================================
echo.
echo Default: IndexTTS2 vs Fish Speech S2
echo To compare different engines: uv run compare_engines.py --engines indextts2 qwen fish
echo.
uv run compare_engines.py %*
pause
