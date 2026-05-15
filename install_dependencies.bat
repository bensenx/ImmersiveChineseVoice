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

echo ======================================================================
echo                Immersive Chinese Voice 环境安装脚本 (uv版)
echo ======================================================================
echo.
echo 请选择您的网络环境 / Please select your network environment:
echo.
echo [1] 中国大陆用户 (使用清华源加速 pip，使用 hf-mirror 加速模型下载)
echo [2] International Users (Use default official sources)
echo.
set /p "choice=请输入数字 [1/2] (默认 1): "
if "%choice%"=="" set "choice=1"

:: 设置环境变量
if "%choice%"=="1" (
    set "UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple"
    set "HF_ENDPOINT=https://hf-mirror.com"
    set "HF_MIRROR=https://hf-mirror.com"
    echo.
    echo [已启用] 国内加速模式
    echo - UV/Pip 源: 清华大学镜像
    echo - HF 源: hf-mirror.com
) else (
    set "UV_INDEX_URL="
    set "HF_ENDPOINT="
    set "HF_MIRROR="
    echo.
    echo [Enabled] International Mode
)

echo.
echo =======================================================
echo 1. 检查并安装 uv 包管理器...
echo =======================================================
where uv >nul 2>nul
if %errorlevel% neq 0 (
    echo [INFO] 未检测到 uv，正在通过 pip 安装...
    pip install uv
    if %errorlevel% neq 0 (
        echo [错误]无法安装 uv。请确保 python 已安装并添加到 PATH。
        pause
        exit /b 1
    )
    echo [成功] uv 已安装。
) else (
    echo [INFO] uv 已安装，版本：
    uv --version
)

echo.
echo =======================================================
echo 2. 安装根目录依赖 (Whisper, Tools)...
echo =======================================================
echo [INFO] 正在创建/同步根目录虚拟环境...
uv sync
if %errorlevel% neq 0 (
    echo [错误] 根目录环境同步失败！
    pause
    exit /b %errorlevel%
)

echo.
echo =======================================================
echo 3. 请选择要安装的语音引擎 / Select TTS engine(s) to install:
echo =======================================================
echo.
echo [1] IndexTTS2 (推荐, 需要 ~6GB VRAM)
echo [2] Qwen3-TTS (需要 ~8GB VRAM)
echo [3] Fish Speech S2 (需要 ~12-24GB VRAM, ~11GB 磁盘空间)
echo [4] VoxCPM2 (需要 ~8GB VRAM, 模型自动下载)
echo [5] 全部安装 / Install All
echo.
set /p "engine_choice=请选择要安装的引擎,多个用逗号或空格分隔 (例如 1,4) / Select engines to install — comma/space separated (e.g. 1,4): "
if "!engine_choice!"=="" set "engine_choice=4"

:: Ask whether to download model weights now (so we can prompt once instead of per engine)
echo.
set /p "model_dl=下载模型权重? (~9GB) / Download model weights now? [Y/n]: "
if /i "!model_dl!"=="n" (
    set "DOWNLOAD_MODELS=0"
) else (
    set "DOWNLOAD_MODELS=1"
)

:: Normalise separators: turn commas into spaces, then parse into a deduped digit list.
set "engine_choice=!engine_choice:,= !"
set "ENGINE_LIST="
set "_session_installed="
set "_session_first="
for %%T in (!engine_choice!) do call :parse_token "%%T"
goto :after_parse

:parse_token
set "_tok=%~1"
if "!_tok!"=="5" (
    for %%D in (1 2 3 4) do call :add_engine_digit %%D
    goto :eof
)
if "!_tok!"=="1" goto :_ok_tok
if "!_tok!"=="2" goto :_ok_tok
if "!_tok!"=="3" goto :_ok_tok
if "!_tok!"=="4" goto :_ok_tok
echo [警告 / WARN] 忽略无效输入 / ignoring invalid token: !_tok!
goto :eof
:_ok_tok
call :add_engine_digit !_tok!
goto :eof

:add_engine_digit
:: %1 = digit 1-4; appends ";<d>;" form to ENGINE_LIST without duplicates
echo ;!ENGINE_LIST!; | findstr /c:";%~1;" >nul
if !errorlevel! neq 0 set "ENGINE_LIST=!ENGINE_LIST!%~1;"
goto :eof

:after_parse

if "!ENGINE_LIST!"=="" (
    echo [错误 / ERROR] 未选择任何有效引擎 / No valid engines selected. Aborting.
    pause
    exit /b 1
)

echo.
echo [INFO] 将依次安装 / Installing in order: !ENGINE_LIST!
echo.

:: Loop through the parsed digits and dispatch to the matching :install_* block.
:: We use call so each branch can `goto :eof` back to the next iteration.
for %%E in (1 2 3 4) do (
    echo ;!ENGINE_LIST!; | findstr /c:";%%E;" >nul && (
        if "%%E"=="1" call :install_indextts
        if "%%E"=="2" call :install_qwen
        if "%%E"=="3" call :install_fish
        if "%%E"=="4" call :install_voxcpm
    )
)

goto :after_engines

:install_indextts
echo.
echo =======================================================
echo 3a. 安装 IndexTTS2 环境依赖 (TTS, PyTorch CUDA)...
echo -------------------------------------------------------
echo 注意：PyTorch [CUDA版] 体积巨大。
echo 即使使用了国内源，部分核心包仍可能下载缓慢，请耐心等待。
echo =======================================================
if not exist index-tts (
    echo [错误] index-tts/ 目录不存在！请先克隆 IndexTTS2 仓库。
    goto :eof
)
cd index-tts
echo [INFO] 正在创建/同步 IndexTTS2 虚拟环境...
uv sync
if !errorlevel! neq 0 (
    echo [警告] IndexTTS2 环境同步失败！
    cd ..
    goto :eof
)
cd ..
call :record_engine indextts2
if "!DOWNLOAD_MODELS!"=="1" call :run_download indextts2
goto :eof

:install_qwen
echo.
echo =======================================================
echo 3b. 安装 Qwen3-TTS 环境依赖...
echo =======================================================
if not exist qwen-tts (
    mkdir qwen-tts
)
cd qwen-tts
if not exist .venv (
    echo [INFO] 正在创建 Qwen3-TTS 虚拟环境 (Python 3.11)...
    uv venv --python 3.11
)
echo [INFO] 正在安装 Qwen3-TTS 依赖...
uv pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu129
if exist requirements.txt (
    uv pip install -r requirements.txt
) else (
    uv pip install qwen-tts soundfile transformers accelerate
)
echo [INFO] Qwen3-TTS 环境安装完成。
cd ..
call :record_engine qwen
if "!DOWNLOAD_MODELS!"=="1" call :run_download qwen
goto :eof

:install_fish
echo.
echo =======================================================
echo 3c. 安装 Fish Speech S2 环境依赖...
echo -------------------------------------------------------
echo 需要 ~12-24GB VRAM, 模型文件约 11GB
echo =======================================================
if not exist fish-speech (
    echo [INFO] 正在克隆 Fish Speech 仓库...
    git clone https://github.com/fishaudio/fish-speech.git
    if !errorlevel! neq 0 (
        echo [错误] Fish Speech 仓库克隆失败！请检查网络连接。
        goto :eof
    )
) else (
    echo [INFO] fish-speech/ 目录已存在，跳过克隆。
)
cd fish-speech
echo [INFO] 正在创建/同步 Fish Speech 虚拟环境...
uv venv --python 3.12
uv sync --extra cu129
if !errorlevel! neq 0 (
    echo [警告] Fish Speech 环境同步失败！
    cd ..
    goto :eof
)
cd ..
echo [INFO] Fish Speech S2 环境安装完成。
call :record_engine fish
if "!DOWNLOAD_MODELS!"=="1" call :run_download fish
goto :eof

:install_voxcpm
echo.
echo =======================================================
echo 3d. 安装 VoxCPM2 环境依赖...
echo -------------------------------------------------------
echo 需要 ~8GB VRAM
echo 首次安装会从 HuggingFace 下载模型权重 (~9GB) 到 voxcpm\hf_cache。
echo 不再依赖发布包内置缓存。
echo =======================================================
if not exist voxcpm (
    mkdir voxcpm
)
cd voxcpm
if not exist .venv (
    echo [INFO] 正在创建 VoxCPM2 虚拟环境 (Python 3.11)...
    uv venv --python 3.11
)
echo [INFO] 正在安装 PyTorch + CUDA...
uv pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu129
echo [INFO] 正在安装 VoxCPM2 依赖...
if exist requirements.txt (
    uv pip install -r requirements.txt
) else (
    uv pip install voxcpm soundfile
)
echo [INFO] VoxCPM2 环境安装完成。
cd ..
call :record_engine voxcpm
if "!DOWNLOAD_MODELS!"=="1" call :run_download voxcpm --cache-dir "%~dp0voxcpm\hf_cache"
goto :eof

:: ---------- helpers ----------
:record_engine
:: %1 = canonical engine name
if "!_session_first!"=="" set "_session_first=%~1"
if "!_session_installed!"=="" (
    set "_session_installed=%~1"
) else (
    echo ;!_session_installed!; | findstr /c:";%~1;" >nul || set "_session_installed=!_session_installed!;%~1"
)
goto :eof

:run_download
:: %1 = engine name, %2..%n = optional extra args (e.g. --cache-dir PATH)
set "_dl_engine=%~1"
shift
set "_dl_extra="
:_dl_collect
if "%~1"=="" goto :_dl_call
set "_dl_extra=!_dl_extra! %~1"
shift
goto :_dl_collect
:_dl_call
echo [INFO] Downloading !_dl_engine! model weights (skip-if-present)...
uv run python download_models.py --engine !_dl_engine! --skip-if-present !_dl_extra!
if !errorlevel! neq 0 (
    echo [警告 / WARN] 模型下载失败 / model download failed.
    echo                首次生成时会自动重试 / will retry on first generation.
)
goto :eof

:after_engines
echo.
echo =======================================================
echo 4. 配置运行时环境
echo =======================================================

:: 生成 set_env.bat 供后续脚本调用
if defined HF_ENDPOINT (
    echo set HF_ENDPOINT=%HF_ENDPOINT%> set_env.bat
    echo set UV_INDEX_URL=%UV_INDEX_URL%>> set_env.bat
    echo.>> set_env.bat
    echo [成功] 已生成 set_env.bat。
    echo 脚本会自动读取此配置以加速模型下载。
) else (
    if exist set_env.bat del set_env.bat
)

:: ---- Merge web_config.json with this session's installed engines ----
if not "!_session_installed!"=="" (
    echo [INFO] 更新 web_config.json...
    set "WEB_CFG_NEW=!_session_installed!"
    set "WEB_CFG_FIRST=!_session_first!"
    uv run python -c "import json, os, pathlib; p=pathlib.Path('web_config.json'); cfg=json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}; new=os.environ['WEB_CFG_NEW'].split(';'); first=os.environ['WEB_CFG_FIRST']; installed=sorted(set(cfg.get('installed_engines', [])) | set(e for e in new if e)); cfg['installed_engines']=installed; cfg['tts_engine']=cfg.get('tts_engine') or first; p.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding='utf-8'); print('  - tts_engine =', cfg['tts_engine']); print('  - installed_engines =', installed)"
    if !errorlevel! neq 0 (
        echo [警告 / WARN] web_config.json 更新失败 / failed to update web_config.json
    )
)

echo.
echo =======================================================
echo 所有安装步骤已完成！ / All Done!
echo =======================================================
endlocal
pause
