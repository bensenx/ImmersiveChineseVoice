@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo 请先双击 install_dependencies.bat 安装工坊运行环境。
    pause
    exit /b 1
)
if exist "set_env.bat" call "set_env.bat"
set "PYTHONIOENCODING=utf-8"
echo 准备中文转写模型。首次下载约 1.6 GB，已有完整缓存会跳过。
".venv\Scripts\python.exe" download_models.py --engine qa --skip-if-present
if errorlevel 1 (
    echo 下载未完成。请检查网络后重试，或用 ICV_QA_MODEL 指定离线模型。
    pause
    exit /b 1
)
echo 模型已就绪。请在工坊的「预览与质检」中选择「全量中文转写」。
pause
exit /b 0
