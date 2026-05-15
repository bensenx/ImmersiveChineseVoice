@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"

echo =======================================================
echo   ChineseVoiceProject Web UI Release Packager
echo =======================================================
echo.
echo Builds a redistributable .7z of the MO2 Web UI (slim — model
echo downloaded at install time).
echo.

set /p "confirm=Continue? [y/n]: "
if /i not "%confirm%"=="y" exit /b 0

set "RELEASE_DIR=Release_Build"
set "PACKAGE_NAME=ImmersiveChineseVoice_WebUI_v3.1.0.7z"
set "ZIP_FALLBACK=ImmersiveChineseVoice_WebUI_v3.1.0.zip"
set "SEVEN_ZIP=Tools\7-Zip\7z.exe"

:: -------------------------------------------------------
:: [1/5] Wipe prior build dir
:: -------------------------------------------------------
echo [1/5] Cleaning prior build...
if exist "%RELEASE_DIR%" rmdir /s /q "%RELEASE_DIR%"
mkdir "%RELEASE_DIR%"
echo.

:: -------------------------------------------------------
:: [2/5] Mirror project tree, excluding bloat / dev-only / engines
:: -------------------------------------------------------
echo [2/5] Copying source tree to %RELEASE_DIR% (this can take a few minutes)...
robocopy . "%RELEASE_DIR%" /MIR /NFL /NDL /NJH /NJS /R:1 /W:1 ^
    /XD ".git" ".venv" "__pycache__" ".pytest_cache" ".idea" ".vscode" ".cursor" ".agent" ".claude" ^
        "_archived" "_related" ".skill-archive" "docs" "tests" ^
        "hf_cache" "checkpoints" ^
        "index-tts" "qwen-tts" "fish-speech" ^
        "VoicePackStorage" "Output_CN" "%RELEASE_DIR%" ^
        "BG3_Chinese" "BG3_MVP" "MakeVideo" "wemap" "Communication&ModDescription" ^
        "Temp" "Temp_Lip_Output" "Temp_DBVO_Lip_Output" "Temp_Runalip_Workplace_DBVO" ^
        "temp_processing" "temp_dbvo_processing" "temp_fix_missing" ^
        "bg3-modders-multitool" "BG3DialogTimelineUpdater" "LSLib" "vgmstream" ^
        "wavtowemscript" "ffmpeg-master-latest-win64-gpl-shared" ^
    /XF ".gitignore" ".gitattributes" "*.log" "*.7z" "*.zip" "*.rar" ^
        "manual_fix_required.txt" "ussep_missing_text_log.txt" "clean_invalid_files.log" ^
        "create_release_package.bat" "set_env.bat" "web_config.json" "nul" ^
        "CLAUDE.md" "Legacy_Mod_Info.txt" "Tool_Runalip_README.txt" ^
        "generate_voice.py" "generate_fx_voice.py" "generate_dbvo_voice.py" ^
        "pipeline.py" "compare_engines.py" "run_voxcpm_comparison.py" ^
        "audit_english_files.py" "check_and_fix_missing.py" ^
        "tool_force_generate.py" "tool_fuz_to_wav.py" "tool_scan_fx_whisper.py" ^
        "fix_voice.py" "fix_lip_duration.py" ^
        "check_file.py" "clean_ambiguous_files.py" "clean_invalid_files.py" ^
        "diagnose_source_files.py" "filter_special_csv.py" "fix_pronunciation_chuan.py" ^
        "reset_env.bat" "zSound2wem.cmd" ^
        "run_task.bat" "run_find_invalid.bat" "run_clean_invalid.bat" ^
        "run_yakitori_pack.bat" "run_fix_missing.bat" "run_force_generate.bat" ^
        "run_scan_fx.bat" "run_generate_fx.bat" "run_generate_dbvo.bat" ^
        "run_audit.bat" "run_pipeline.bat" "run_fix_pronunciation.bat" ^
        "compare_engines.bat" "drag_to_convert.bat"
:: robocopy returns 0-7 for success states; >=8 is failure
if errorlevel 8 (
    echo [ERROR] robocopy failed with code %errorlevel%
    exit /b 1
)
echo.

:: -------------------------------------------------------
:: [3/5] Trim subdirectories
:: -------------------------------------------------------
echo [3/5] Trimming bundled subdirectories...

:: Drop voxcpm/.venv (rebuilt by install_dependencies.bat / setup_env.bat)
if exist "%RELEASE_DIR%\voxcpm\.venv" rmdir /s /q "%RELEASE_DIR%\voxcpm\.venv"

:: Drop tests cache if it slipped through
if exist "%RELEASE_DIR%\tests\__pycache__" rmdir /s /q "%RELEASE_DIR%\tests\__pycache__"

:: Slim Input/ down to just Whitelist.csv (web UI uses only that file)
if exist "%RELEASE_DIR%\Input" (
    pushd "%RELEASE_DIR%\Input"
    for %%F in (*) do (
        if /i not "%%~nxF"=="Whitelist.csv" del /q "%%F" 2>nul
    )
    if exist "SkyrimVoice" rmdir /s /q "SkyrimVoice"
    if exist "DBVO_Voice" rmdir /s /q "DBVO_Voice"
    if exist "AdditionalPackage" rmdir /s /q "AdditionalPackage"
    popd
)

:: Sanitize web_config.json so user lands on the configuration screen
> "%RELEASE_DIR%\web_config.json" echo {}
echo.

:: -------------------------------------------------------
:: [4/5] Purge any model-cache dirs that slipped through robocopy
:: -------------------------------------------------------
echo [4/5] Purging stray model-cache directories...
for %%D in (
    "voxcpm\hf_cache"
    "qwen-tts\hf_cache"
    "fish-speech\checkpoints"
    "index-tts\checkpoints"
) do (
    if exist "%RELEASE_DIR%\%%~D" rmdir /s /q "%RELEASE_DIR%\%%~D"
)
echo.

:: -------------------------------------------------------
:: [5/5] Sanity gate + compression
:: -------------------------------------------------------
echo [5/5] Sanity check + compress...
set "MISSING=0"
for %%P in (
    "%RELEASE_DIR%\web_ui.py"
    "%RELEASE_DIR%\mo2_pipeline.py"
    "%RELEASE_DIR%\run_web_ui.bat"
    "%RELEASE_DIR%\install_dependencies.bat"
    "%RELEASE_DIR%\download_models.py"
    "%RELEASE_DIR%\voxcpm\worker.py"
    "%RELEASE_DIR%\Tools\Runalip\Runalip.exe"
    "%RELEASE_DIR%\ffmpeg\bin\ffmpeg.exe"
    "%RELEASE_DIR%\YakitoriAudioConverter\xWMAEncode.exe"
) do (
    if not exist %%P (
        echo [MISSING] %%P
        set /a MISSING=MISSING+1
    )
)
if !MISSING! gtr 0 (
    echo [ERROR] !MISSING! required files missing from %RELEASE_DIR%. Aborting.
    exit /b 1
)
echo   - All required files present.
echo.

:: 7z a (add mode) accumulates entries across runs and never removes obsolete
:: ones. Delete any prior archive first so each release is built fresh.
if exist "%PACKAGE_NAME%" del /q "%PACKAGE_NAME%"
if exist "%ZIP_FALLBACK%" del /q "%ZIP_FALLBACK%"

if exist "%SEVEN_ZIP%" (
    echo   - Compressing with %SEVEN_ZIP% to %PACKAGE_NAME%...
    "%SEVEN_ZIP%" a -t7z -mx=9 -r "%PACKAGE_NAME%" ".\%RELEASE_DIR%\*"
    if errorlevel 1 (
        echo [ERROR] 7z compression failed.
        exit /b 1
    )
    echo [SUCCESS] Created %PACKAGE_NAME%
    echo.
    echo   - Also creating .zip for users without 7-Zip: %ZIP_FALLBACK%...
    "%SEVEN_ZIP%" a -tzip -mx=9 "%ZIP_FALLBACK%" ".\%RELEASE_DIR%\*"
    if errorlevel 1 (
        echo [ERROR] zip compression failed.
        exit /b 1
    )
    echo [SUCCESS] Created %ZIP_FALLBACK%
) else (
    echo   - 7-Zip not found at %SEVEN_ZIP%; falling back to .zip via PowerShell...
    powershell -NoProfile -Command "Compress-Archive -Path '%RELEASE_DIR%\*' -DestinationPath '%ZIP_FALLBACK%' -Force"
    if errorlevel 1 (
        echo [ERROR] zip compression failed.
        exit /b 1
    )
    echo [SUCCESS] Created %ZIP_FALLBACK%
)

echo.
echo =======================================================
echo Done. Test the archive on a different drive letter
echo (or another machine) before publishing.
echo =======================================================
endlocal
