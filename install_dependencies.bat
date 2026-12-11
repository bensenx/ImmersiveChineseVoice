@echo off
setlocal enabledelayedexpansion

:: --- Pre-flight: Windows build check ---
set "WIN_BUILD=0"
for /f "delims=" %%a in ('powershell -NoProfile -NonInteractive -Command "[System.Environment]::OSVersion.Version.Build" ^<nul 2^>nul') do set "WIN_BUILD=%%a"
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
set "ROOT_DIR=%~dp0"
:: Suppress cross-drive hardlink warnings when uv cache is on C: and project is on D:/E:/F:/G:
set "UV_LINK_MODE=copy"

echo ======================================================================
echo            Immersive Chinese Voice 一键环境与引擎安装向导
echo ======================================================================
echo.
echo 请选择您的网络与 Python 引导模式 / Select network ^& Python bootstrap mode:
echo.
echo [1] 中国大陆用户 - 清华 PyPI 源 + 多源 Python 自动回退 + 魔搭/HF-Mirror (推荐)
echo [2] International Users - Official PyPI, GitHub ^& HuggingFace
echo [3] 跳过独立 Python 在线拉取 - 强制仅复用本机/根目录已有 Python (离线包/内网排障)
echo.
if defined ICV_NET_CHOICE (
    set "choice=!ICV_NET_CHOICE!"
) else (
    set /p "choice=请输入数字 [1/2/3] (默认 1): "
)
if "!choice!"=="" set "choice=1"

set "TORCH_INDEX=https://download.pytorch.org/whl/cu128"
set "DL_SOURCE=auto"
set "NET_MODE=cn"
set "SKIP_PYTHON_DL=0"
if "%ICV_SKIP_PYTHON_DOWNLOAD%"=="1" set "SKIP_PYTHON_DL=1"

if "%choice%"=="2" (
    set "NET_MODE=intl"
    set "UV_INDEX_URL="
    set "UV_PYTHON_INSTALL_MIRROR="
    set "HF_ENDPOINT="
    set "HF_MIRROR="
    set "DL_SOURCE=hf"
    echo.
    echo [Enabled] International Mode
    goto :after_net_choice
)
if "%choice%"=="3" (
    set "NET_MODE=cn"
    set "SKIP_PYTHON_DL=1"
    set "UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple"
    set "UV_PYTHON_INSTALL_MIRROR="
    set "HF_ENDPOINT=https://hf-mirror.com"
    set "HF_MIRROR=https://hf-mirror.com"
    set "DL_SOURCE=auto"
    echo.
    echo [已启用] 本地解释器复用模式 - 跳过独立 cpython 在线下载 + 清华 PyPI 源
    goto :after_net_choice
)

set "NET_MODE=cn"
set "UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple"
set "UV_PYTHON_INSTALL_MIRROR=https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone"
set "HF_ENDPOINT=https://hf-mirror.com"
set "HF_MIRROR=https://hf-mirror.com"
set "DL_SOURCE=auto"
echo.
echo [已启用] 国内高速加速模式 - 清华源 + 多镜像自动降级回退 + ModelScope / HF-Mirror

:after_net_choice
echo.
echo =======================================================
echo 1. 准备 uv 包管理器与 Python 运行时 (免预装裸机/离线自适应)...
echo =======================================================
set "UV_EXE=uv"
if exist "%~dp0Tools\uv\uv.exe" (
    set "UV_EXE=%~dp0Tools\uv\uv.exe"
    echo [INFO] 使用内置便携版 uv: !UV_EXE!
) else (
    where uv >nul 2>nul
    if !errorlevel! neq 0 (
        echo [INFO] 未检测到 uv，尝试自动下载独立 uv.exe 到 Tools\uv\...
        if not exist "Tools\uv" mkdir "Tools\uv"
        powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile 'Tools\uv\uv.zip'; Expand-Archive -Force 'Tools\uv\uv.zip' 'Tools\uv'; del 'Tools\uv\uv.zip' } catch { exit 1 }"
        if exist "%~dp0Tools\uv\uv.exe" (
            set "UV_EXE=%~dp0Tools\uv\uv.exe"
        ) else (
            echo [INFO] 尝试通过系统 pip 安装 uv...
            pip install uv
            if !errorlevel! neq 0 (
                echo [错误] 无法获取 uv。请将 uv.exe 放入 Tools\uv\ 或安装 Python 3.11。
                pause
                exit /b 1
            )
        )
    )
)
"!UV_EXE!" --version

call :resolve_python_runtime
if not defined TARGET_PYTHON (
    echo.
    echo [错误] 未能获取可用的 Python 3.10 / 3.11 运行时！
    echo [解决方案]
    echo   1. 请自行从 https://www.python.org/downloads/ 安装 Python 3.11 ^(勾选 Add to PATH^)，
    echo      随后重新运行本脚本并选择 [3] 跳过独立 Python 在线拉取；
    echo   2. 或关闭拦截下载的防火墙/杀毒软件后重试。
    pause
    exit /b 1
)
:: Lock uv from ever attempting unexpected online cpython downloads in later steps
set "UV_PYTHON_DOWNLOADS=never"

echo.
echo =======================================================
echo 2. 同步主程序 Web UI 环境 (Python 3.10 / 3.11)...
echo =======================================================
:check_venv_lock
set "VENV_LOCKED=0"
for /f "delims=" %%L in ('powershell -NoProfile -NonInteractive -Command "$root = (Resolve-Path '.').Path; if (Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase) }) { '1' } else { '0' }" ^<nul 2^>nul') do set "VENV_LOCKED=%%L"
if "!VENV_LOCKED!"=="1" (
    echo.
    echo [提示] 检测到本项目的 Python / Web UI 正在后台运行并占用 .venv 目录！
    echo        请先关闭正在运行的 run_web_ui.bat 命令行窗口，然后按任意键继续...
    pause >nul
    goto :check_venv_lock
)

if exist ".venv\Scripts\python.exe" (
    "!UV_EXE!" sync --no-python-downloads
) else (
    if exist .venv rmdir /s /q .venv
    "!UV_EXE!" sync --python "!TARGET_PYTHON!" --no-python-downloads
)
if !errorlevel! neq 0 (
    echo.
    echo [错误] 根目录 .venv 环境同步失败！
    echo [排查提示] 若上方出现 Access is denied ^(os error 5^)：
    echo   请关闭所有正在运行的 Web UI 窗口、VSCode/IDE 终端或杀毒软件实时扫描后重试。
    pause
    exit /b 1
)

echo.
echo =======================================================
echo 3. 请选择要安装的本地语音克隆引擎 (支持逗号多选):
echo =======================================================
echo.
echo [1] VoxCPM2           (主力推荐, ~8GB 显存, 48kHz 超清跨语种 + 风格控制)
echo [2] IndexTTS2         (甜点卡推荐, ~6GB 显存, 音色情绪解耦 + 拼音正音)
echo [3] Fun-CosyVoice3    (轻量极速黑马, ~3.5GB 显存, 抗底噪无译制片腔)
echo [4] Qwen3-TTS         (备选引擎, ~8GB 显存, 2GB 小体积权重)
echo [5] 黄金双主力组合    (同时安装 VoxCPM2 + IndexTTS2)
echo.
if defined ICV_ENGINE_CHOICE (
    set "engine_choice=!ICV_ENGINE_CHOICE!"
) else (
    set /p "engine_choice=请输入编号, 多个用逗号分隔 (默认 1): "
)
if "!engine_choice!"=="" set "engine_choice=1"

echo.
if defined ICV_MODEL_DL (
    set "model_dl=!ICV_MODEL_DL!"
) else (
    set /p "model_dl=是否立即自动下载对应模型权重? (若已有网盘离线模型包可选 n) [Y/n]: "
)
if /i "!model_dl!"=="n" (
    set "DOWNLOAD_MODELS=0"
) else (
    set "DOWNLOAD_MODELS=1"
)

set "engine_choice=!engine_choice:,= !"
set "ENGINE_LIST="
set "_session_installed="
set "_session_first="
set "_session_failed="
for %%T in (!engine_choice!) do call :parse_token "%%T"
goto :after_parse

:parse_token
set "_tok=%~1"
if "!_tok!"=="5" (
    call :add_engine_digit 1
    call :add_engine_digit 2
    goto :eof
)
if "!_tok!"=="1" goto :_ok_tok
if "!_tok!"=="2" goto :_ok_tok
if "!_tok!"=="3" goto :_ok_tok
if "!_tok!"=="4" goto :_ok_tok
echo [警告] 忽略无效编号: !_tok!
goto :eof
:_ok_tok
call :add_engine_digit !_tok!
goto :eof

:add_engine_digit
echo ;!ENGINE_LIST!; | findstr /c:";%~1;" >nul
if !errorlevel! neq 0 set "ENGINE_LIST=!ENGINE_LIST!%~1;"
goto :eof

:after_parse
if "!ENGINE_LIST!"=="" (
    echo [错误] 未选择有效引擎，已退出。
    pause
    exit /b 1
)

for %%E in (1 2 3 4) do (
    echo ;!ENGINE_LIST!; | findstr /c:";%%E;" >nul && (
        if "%%E"=="1" call :install_voxcpm
        if "%%E"=="2" call :install_indextts
        if "%%E"=="3" call :install_cosyvoice3
        if "%%E"=="4" call :install_qwen
    )
)
goto :after_engines

:install_voxcpm
echo.
echo [3a] 正在安装 VoxCPM2 独立环境...
if not exist voxcpm mkdir voxcpm
pushd voxcpm
call :make_venv
if "!_step_err!"=="1" goto :engine_env_failed
if exist requirements.txt (
    "!UV_EXE!" pip install --python ".venv\Scripts\python.exe" -r requirements.txt modelscope
) else (
    "!UV_EXE!" pip install --python ".venv\Scripts\python.exe" voxcpm soundfile modelscope
)
if !errorlevel! neq 0 set "_step_err=1"
"!UV_EXE!" pip install --python ".venv\Scripts\python.exe" --reinstall-package torch --reinstall-package torchaudio torch torchaudio --index-url !TORCH_INDEX!
if !errorlevel! neq 0 set "_step_err=1"
popd
call :verify_engine voxcpm voxcpm
if "!DOWNLOAD_MODELS!"=="1" call :run_download voxcpm --cache-dir "%~dp0voxcpm\hf_cache"
goto :eof

:install_indextts
echo.
echo [3b] 正在安装 IndexTTS2 独立环境...
if not exist index-tts (
    echo [INFO] 正在拉取 IndexTTS2 运行库...
    git clone https://github.com/index-tts/index-tts.git index-tts_upstream
    if exist index-tts_upstream (
        xcopy /E /I /Y index-tts_upstream\* index-tts\ >nul
        rmdir /s /q index-tts_upstream
    )
)
if not exist index-tts\pyproject.toml (
    echo [警告] index-tts 目录不完整，请确认使用完整发布包或检查网络。
    set "_session_failed=!_session_failed! indextts2"
    goto :eof
)
pushd index-tts
set "_step_err=0"
if exist ".venv\Scripts\python.exe" (
    "!UV_EXE!" sync --no-python-downloads
) else (
    if exist .venv rmdir /s /q .venv
    "!UV_EXE!" sync --python "!TARGET_PYTHON!" --no-python-downloads
)
if !errorlevel! neq 0 set "_step_err=1"
popd
call :verify_engine indextts2 index-tts
if "!DOWNLOAD_MODELS!"=="1" call :run_download indextts2
goto :eof

:install_cosyvoice3
echo.
echo [3c] 正在安装 Fun-CosyVoice3-0.5B 独立环境...
if not exist cosyvoice mkdir cosyvoice
pushd cosyvoice
if not exist CosyVoice (
    echo [INFO] 正在克隆 FunAudioLLM/CosyVoice 推理代码库...
    git clone --recursive https://github.com/FunAudioLLM/CosyVoice.git CosyVoice
)
call :make_venv
if "!_step_err!"=="1" goto :engine_env_failed
"!UV_EXE!" pip uninstall --python ".venv\Scripts\python.exe" whisper >nul 2>nul
set "_pip_rc=0"
if exist requirements.txt (
    "!UV_EXE!" pip install --python ".venv\Scripts\python.exe" -r requirements.txt
    set "_pip_rc=!errorlevel!"
)
if !_pip_rc! neq 0 set "_step_err=1"
"!UV_EXE!" pip install --python ".venv\Scripts\python.exe" --reinstall-package torch --reinstall-package torchaudio torch torchaudio --index-url !TORCH_INDEX!
if !errorlevel! neq 0 set "_step_err=1"
popd
call :verify_engine cosyvoice3 cosyvoice
if "!DOWNLOAD_MODELS!"=="1" call :run_download cosyvoice3
goto :eof

:install_qwen
echo.
echo [3d] 正在安装 Qwen3-TTS 独立环境...
if not exist qwen-tts mkdir qwen-tts
pushd qwen-tts
call :make_venv
if "!_step_err!"=="1" goto :engine_env_failed
if exist requirements.txt (
    "!UV_EXE!" pip install --python ".venv\Scripts\python.exe" -r requirements.txt
) else (
    "!UV_EXE!" pip install --python ".venv\Scripts\python.exe" qwen-tts soundfile transformers accelerate
)
if !errorlevel! neq 0 set "_step_err=1"
"!UV_EXE!" pip install --python ".venv\Scripts\python.exe" --reinstall-package torch --reinstall-package torchaudio torch torchaudio --index-url !TORCH_INDEX!
if !errorlevel! neq 0 set "_step_err=1"
popd
call :verify_engine qwen qwen-tts
if "!DOWNLOAD_MODELS!"=="1" call :run_download qwen
goto :eof

:: =======================================================================
:: Python Runtime Discovery & Multi-Mirror Fallback Cascade
:: =======================================================================
:resolve_python_runtime
set "TARGET_PYTHON="
:: 1. Prefer any already-installed local Python 3.11 (zero network download!)
call :probe_local_python "3.11"
if defined TARGET_PYTHON (
    echo [INFO] 已检测到本机 Python 3.11，直接离线复用 ^(跳过独立 cpython 下载^): !TARGET_PYTHON!
    goto :eof
)

:: 2. If user requested skipping online cpython download, jump straight to local 3.10/root fallback
if "!SKIP_PYTHON_DL!"=="1" goto :fallback_local_310

:: 3. Online cpython 3.11 bootstrap with automatic mirror fallback
echo [INFO] 本机未检测到现成 Python 3.11，正在准备独立 Python 3.11 运行时...
if "!NET_MODE!"=="intl" (
    call :try_install_py311 "GitHub Official Releases" ""
    if defined TARGET_PYTHON goto :eof
    call :try_install_py311 "Astral Cloudflare Mirror" "https://python-standalone.org/mirror/astral-sh/python-build-standalone"
    if defined TARGET_PYTHON goto :eof
    goto :fallback_local_310
)

:: Mainland China cascade: NJU (astral-sh) -> Alibaba npmmirror -> Astral Cloudflare -> GitHub Direct (VPN-friendly)
call :try_install_py311 "南京大学镜像 (astral-sh)" "https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone"
if defined TARGET_PYTHON goto :eof
call :try_install_py311 "阿里云 npmmirror 镜像" "https://registry.npmmirror.com/-/binary/python-build-standalone"
if defined TARGET_PYTHON goto :eof
call :try_install_py311 "Astral 全球 CDN 镜像" "https://python-standalone.org/mirror/astral-sh/python-build-standalone"
if defined TARGET_PYTHON goto :eof
call :try_install_py311 "GitHub 官方直连 (兼容代理/梯子)" ""
if defined TARGET_PYTHON goto :eof

:fallback_local_310
:: 4. Emergency offline safety net: reuse existing root .venv or any local Python 3.10/3.11
if exist "%~dp0.venv\Scripts\python.exe" (
    set "TARGET_PYTHON=%~dp0.venv\Scripts\python.exe"
    echo [INFO] 已自动回退并复用根目录现有解释器 ^(免下载独立 cpython^): !TARGET_PYTHON!
    goto :eof
)
call :probe_local_python ">=3.10,<3.12"
if defined TARGET_PYTHON (
    echo [INFO] 已自动回退并复用本机兼容 Python 解释器 ^(免下载独立 cpython^): !TARGET_PYTHON!
    goto :eof
)
goto :eof

:probe_local_python
set "_py_req=%~1"
set "_tmp_find=%TEMP%\icv_uv_py_%RANDOM%.txt"
"!UV_EXE!" python find "!_py_req!" --no-python-downloads > "!_tmp_find!" 2>nul
if !errorlevel! equ 0 (
    set "_cand_py="
    set /p _cand_py=<"!_tmp_find!"
    if defined _cand_py (
        if exist "!_cand_py!" set "TARGET_PYTHON=!_cand_py!"
    )
)
if exist "!_tmp_find!" del /q "!_tmp_find!" >nul 2>nul
goto :eof

:try_install_py311
set "_m_name=%~1"
set "_m_url=%~2"
echo [INFO] 正在尝试通过 [!_m_name!] 获取 Python 3.11...
set "UV_PYTHON_INSTALL_MIRROR=!_m_url!"
"!UV_EXE!" python install 3.11
call :probe_local_python "3.11"
if defined TARGET_PYTHON (
    echo [成功] Python 3.11 已就绪: !TARGET_PYTHON!
    goto :eof
)
echo [警告] 源 [!_m_name!] 拉取或解压失败，正在清理缓存并自动切换下一可用源...
"!UV_EXE!" python uninstall 3.11 >nul 2>nul
goto :eof

:make_venv
:: Runs inside the engine folder. Uses pre-resolved local TARGET_PYTHON offline
:: so step 3 never triggers broken mirror downloads or half-built .venv folders.
set "_step_err=0"
if exist ".venv\Scripts\python.exe" goto :eof
if exist .venv rmdir /s /q .venv
"!UV_EXE!" venv .venv --python "!TARGET_PYTHON!" --no-python-downloads
if not exist ".venv\Scripts\python.exe" set "_step_err=1"
goto :eof

:engine_env_failed
:: Without its own .venv, never allow pip install to run or touch root .venv.
for %%I in (.) do set "_failed_dir=%%~nxI"
popd
echo [错误] !_failed_dir!\.venv 创建失败，已跳过该引擎的依赖安装。
set "_session_failed=!_session_failed! !_failed_dir!"
goto :eof

:verify_engine
:: %1 = engine id, %2 = folder. The Web UI only lists an engine as ready when
:: <folder>\.venv\Scripts\python.exe exists, so check the same thing here.
if not exist "%~2\.venv\Scripts\python.exe" set "_step_err=1"
if "!_step_err!"=="1" (
    echo [错误] %~1 的运行环境没有装成功 ^(%~2\.venv^)，请向上翻看报错信息。
    set "_session_failed=!_session_failed! %~1"
    goto :eof
)
call :record_engine %~1
goto :eof

:record_engine
if "!_session_first!"=="" set "_session_first=%~1"
if "!_session_installed!"=="" (
    set "_session_installed=%~1"
) else (
    echo ;!_session_installed!; | findstr /c:";%~1;" >nul || set "_session_installed=!_session_installed!;%~1"
)
goto :eof

:run_download
set "_dl_engine=%~1"
shift
set "_dl_extra="
:_dl_collect
if "%~1"=="" goto :_dl_call
set "_dl_extra=!_dl_extra! %1"
shift
goto :_dl_collect
:_dl_call
"!UV_EXE!" run --no-python-downloads python download_models.py --engine !_dl_engine! --source !DL_SOURCE! --skip-if-present !_dl_extra!
goto :eof

:after_engines
if defined HF_ENDPOINT (
    echo set "HF_ENDPOINT=%HF_ENDPOINT%"> set_env.bat
    echo set "UV_INDEX_URL=%UV_INDEX_URL%">> set_env.bat
) else (
    if exist set_env.bat del set_env.bat
)

if not "!_session_installed!"=="" (
    set "WEB_CFG_NEW=!_session_installed!"
    set "WEB_CFG_FIRST=!_session_first!"
    "!UV_EXE!" run --no-python-downloads python -c "import json, os, pathlib; p=pathlib.Path('web_config.json'); cfg=json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}; new=os.environ['WEB_CFG_NEW'].split(';'); first=os.environ['WEB_CFG_FIRST']; installed=sorted(set(cfg.get('installed_engines', [])) | set(e for e in new if e)); cfg['installed_engines']=installed; cfg['tts_engine']=cfg.get('tts_engine') or first; p.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding='utf-8')"
)

echo.
if not "!_session_failed!"=="" (
    echo =======================================================
    echo [未完成] 以下引擎的运行环境安装失败:!_session_failed!
    echo   Web UI 中这些引擎会显示为未就绪，即使模型权重已经下载好。
    echo   常见原因: 网络中断、磁盘空间不足、杀毒软件拦截、路径过长。
    echo   请向上翻看红色报错，处理后重新运行本脚本并勾选同一引擎。
    echo =======================================================
) else (
    echo =======================================================
    echo 安装完成！双击 run_web_ui.bat 即可启动中文配音工坊。
    echo =======================================================
)
if not "%ICV_NO_PAUSE%"=="1" pause
endlocal
