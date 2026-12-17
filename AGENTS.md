# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Project Overview

Chinese Voice Project (**Immersive Chinese Voice**) is an automated toolkit that replaces English voice lines in **Skyrim SE/AE** (MO2 mods, vanilla BSAs, DBVO player packs, `sound/fx`, and unrecorded mods) with AI-generated Chinese voiceovers.

### Dual-Driven Architecture (Web UI Mainline + Antigravity Multimodal Skill)
1. **Human Mode (`run_web_ui.bat` / `web_ui.py`)**: 100% offline-capable browser UI serving as the single mainline workflow (MO2/BSA/DBVO/FX scanning, direct ESP/ILSTRINGS parsing without CSV, Voice Designer from-scratch voice casting, Voice Lab per-speaker cloning tuner & A/B auditioning, Voice Studio, QA outlier inspector, interactive CN/EN comparison HTML export, and `.7z` pack export).
2. **Agent Mode (`icv_ctl.py` + `.agents/skills/skyrim-voice-director/SKILL.md`)**: When opened in **Google Antigravity** (or compatible coding agents), activate the `skyrim-voice-director` skill. All voice synthesis runs locally (`voxcpm`, `qwen_design`, `indextts2`, `cosyvoice3`, `qwen`), while Gemini's native audio modality (`read_file` on decoded `.wav` files) acts as the Dubbing Director to triage grunts/laughs, cast from-scratch character voices ("Design-Then-Lock"), A/B tune speaker profiles (`voice_profiles.json`), audit QA outliers, export comparison HTML showcases (`icv_ctl.py export-showcase`), and pack releases.

## Architecture

### Core Modules

| Module | Files | Purpose |
|--------|-------|---------|
| **MO2 & Agent Core** | `mo2_pipeline.py`, `icv_ctl.py`, `web_ui.py` | Mainline MO2/ESP/BSA dubbing pipeline, structured Agent CLI, and browser UI |
| **Voice Design** | `voice_design.py` | From-scratch character voice casting ("Design-Then-Lock": `Qwen3-TTS-VoiceDesign` / `VoxCPM2` → `DesignedVoiceStore`) |
| **Voice Profiles & FX** | `voice_profiles.py`, `voice_bank.py`, `audio_fx.py` | Per-VoiceType recipes (`voice_bank`, `auto`, `per_line`, `designed`), Voice Bank builder, Skyrim vocal FX & loudness |
| **Showcase HTML** | `comparison_page.py` | Standalone offline CN/EN/Alternate interactive comparison web page (`export_comparison_html`) |
| **Voice Studio** | `voice_studio.py` | Voice unrecorded lines using Voice Bank, uploaded audio, or Designed Voices |
| **Voice Generation** | `generate_voice.py` | Legacy CSV TTS pipeline: CSV → filter → TTS → LIP |
| **Filtering** | `filter_logic.py`, `whitelist_logic.py` | Tone-word detection, TTS script diagnostics, + whitelist override |
| **FX Audio** | `tool_scan_fx_whisper.py`, `generate_fx_voice.py` | Whisper transcription + TTS for sound/fx |
| **DBVO** | `generate_dbvo_voice.py` | DragonbornVoiceOver mod support |
| **Packing** | `yakitori_pack.py` | WAV→WEM→FUZ + .7z release (supports `--plugin` filter) |
| **Utilities** | `check_and_fix_missing.py`, `audit_english_files.py`, `tool_force_generate.py`, `fix_voice.py`, `fix_lip_duration.py` | Repair/completion tools |
| **TTS Engine** | `tts_engine.py` | TTS abstraction (`voxcpm`, `qwen_design`, `indextts2`, `cosyvoice3`, `qwen`) |
| **Comparison** | `compare_engines.py` | A/B engine comparison with HTML listening page |
| **Shared Utils** | `utils.py` | Audio conversion, FUZ parsing, pinyin, file indexing |
| **Pipeline** | `pipeline.py` | Unified orchestrator for CSV steps |

### Python Environments

- **Root `.venv/`** (Python 3.10-3.11 via `uv`): Whisper, pydub, Skyrim scripts
- **`index-tts/.venv/`** (Python 3.11): IndexTTS2 with torch/CUDA, numba
- **`qwen-tts/.venv/`** (Python 3.11): Qwen3-TTS with torch/CUDA, transformers
- **`fish-speech/.venv/`** (Python 3.12): Fish Speech S2 with torch/CUDA, torchaudio
- **`voxcpm/.venv/`** (Python 3.11): VoxCPM2 with torch/CUDA

Python version constraint for root: `>=3.10, <3.12` (numba/llvmlite incompatibility with 3.12+). TTS engine venvs are isolated.

### External Tools (not in git)

| Tool | Path | Purpose |
|------|------|---------|
| Runalip | `Tools/Runalip/Runalip.exe` | Skyrim LIP file generation. **Requires pinyin in `Dialogue 2`, not Chinese characters** — see "Runalip CSV Requirements" below. |
| FFmpeg/FFprobe | `ffmpeg/bin/` | Audio processing |
| xWMAEncode | `YakitoriAudioConverter/xWMAEncode.exe` | WAV→XWM conversion |
| BmlFuzEncode | `YakitoriAudioConverter/BmlFuzTools_1.0.0.0/BmlFuzEncode.exe` | XWM+LIP→FUZ packing |
| IndexTTS2 | `index-tts/` | Chinese TTS with voice cloning |
| Qwen3-TTS | `qwen-tts/` | Chinese TTS with voice cloning (subprocess worker) |
| Fish Speech S2 | `fish-speech/` | Chinese TTS with voice cloning (subprocess worker, 4.4B DualAR) |
| VoxCPM2 | `voxcpm/` | Multilingual TTS with voice cloning (subprocess worker, 2B params, 48kHz, 30 languages) |

## Running Scripts

All scripts use `uv run` as the runner. Batch files (`.bat`) are the primary entry points.

### Pipeline (recommended)

```
uv run pipeline.py --full                # filter → generate → fix → clean → pack
uv run pipeline.py --generate            # TTS generation only
uv run pipeline.py --generate --fx       # TTS + FX generation
uv run pipeline.py --generate --dbvo     # TTS + DBVO generation
uv run pipeline.py --fix                 # fix missing + clean invalid
uv run pipeline.py --pack                # yakitori pack to .fuz + .7z
uv run pipeline.py --pack --plugin seranadialogueexpansion.esp "seranadialogueexpansion - romance.esp" --archive-name SDE_v1.1.7z  # pack specific plugins
uv run pipeline.py --engine qwen --english-csv Input\LazyVoiceFinder_english.csv  # Qwen TTS
uv run pipeline.py --engine fish                                                 # Fish Speech S2
uv run pipeline.py --engine voxcpm                                               # VoxCPM2
uv run pipeline.py --full --speed-match  # enable dynamic speed matching
uv run compare_engines.py               # A/B comparison (IndexTTS2 vs Fish Speech)
uv run compare_engines.py --engines indextts2 voxcpm     # Compare IndexTTS2 vs VoxCPM2
uv run compare_engines.py --engines indextts2 qwen fish  # Compare all three
```

**Pipeline subprocess architecture**: `pipeline.py` runs TTS-dependent steps (generate, fx, dbvo, fix) as `uv run` subprocesses from the correct working directory — `index-tts/` for IndexTTS2, `fish-speech/` for Fish Speech S2, or project root for Qwen and VoxCPM2 (subprocess workers handle venv isolation). Non-TTS steps (audit, pack) run as direct imports. This means `uv run pipeline.py` works correctly from the project root regardless of engine choice.

### Individual Batch Files (still work)

```
run_find_invalid.bat     # Extract tone words → Output_CN/Special.csv
run_task.bat             # Main voice generation (generate_voice.py)
run_fix_missing.bat      # Scan and complete missing files
run_clean_invalid.bat    # Remove incorrectly generated tone-word files
run_yakitori_pack.bat    # WAV→WEM→FUZ packing + .7z release
run_scan_fx.bat          # Whisper FX transcription
run_generate_fx.bat      # FX voice generation
run_generate_dbvo.bat    # DBVO voice generation
compare_engines.bat      # A/B TTS engine comparison test
```

## Key Technical Details

### TTS Engine Abstraction (`tts_engine.py`)
`create_engine("indextts2"|"qwen"|"fish"|"voxcpm")` returns a `TTSEngine` with `initialize()` and `generate(ref_audio, text, output, speed, ref_text)`. IndexTTS2 uses cwd-switching hack + direct Python import. Qwen3-TTS uses a subprocess worker (`qwen-tts/worker.py`) running in its own venv, communicating via stdin/stdout JSON protocol. Fish Speech S2 uses a subprocess worker (`fish-speech/worker.py`) running in its own venv (Python 3.12), communicating via the same JSON protocol; it caches encoded reference audio VQ tokens to avoid re-encoding the same speaker. VoxCPM2 uses a subprocess worker (`voxcpm/worker.py`) running in its own venv (Python 3.11), supporting two cloning modes: controllable cloning (reference audio only) and ultimate cloning (reference audio + transcript) for higher fidelity; it natively supports 30 languages with cross-lingual voice cloning. The `ref_text` parameter provides the English transcript of the reference audio for improved voice cloning quality; IndexTTS2 ignores it, Qwen3-TTS, Fish Speech S2, and VoxCPM2 use it.

**Cross-lingual limitation (Fish Speech S2):** Fish Speech S2 has a significant "dubbed movie accent" (译制片腔调) problem when cloning from English reference audio to Chinese output. The model copies all acoustic features from reference audio — including language-specific prosody, rhythm, and intonation — not just speaker timbre. Fish Speech's own paper explicitly excludes cross-lingual evaluation. This makes it **not recommended for this project's primary use case** (English Skyrim voices → Chinese TTS). IndexTTS2 handles this cross-lingual scenario significantly better.

### Adaptive Speed Control
`calculate_dynamic_speed()` in `generate_voice.py` estimates natural Chinese duration (~0.24s/char) and adjusts speed within [0.9, 1.15] for lip-sync matching. Currently opt-in via `--speed-match` flag. The IndexTTS2 `infer_v2.py` was modified to expose a `speed` parameter.

### Filter System (`filter_logic.py` + `whitelist_logic.py`)
Five-level filter hierarchy: pure action/tone → filename patterns → Special.csv blocklist → singing markers → final decision. Whitelist uses **(FileName, VoiceType, Plugin)** 3-tuple matching to override all filters. `Output_CN/Special.csv` has data-protection — user-edited rows (non-empty `State` column) are preserved across re-runs.

### Efficiency Features (`generate_voice.py`)
- **Generation Manifest**: `Output_CN/generation_manifest.json` tracks generated files with text hashes. Re-runs skip matching entries; changed text triggers re-generation. Defined in `utils.GenerationManifest`.
- **CSV Pre-filtering**: All CSV rows are resolved and manifest-checked BEFORE loading the TTS model (~30s startup saved when nothing needs generation).
- **Producer-Consumer Parallelism**: A background thread pre-converts reference audio (FFmpeg, ~150ms each) while the main thread runs GPU TTS inference. Overlapping saves ~15-30 min over 10k files.
- **Periodic Runalip Batching**: Runs Runalip every 500 files (configurable via `RUNALIP_BATCH_SIZE`). If the process crashes at file 9000, LIPs for files 1-8500 are already saved. Runalip has a 300s timeout to prevent pipeline hangs.
- **Manifest File Locking**: `GenerationManifest.save()` uses a PID-based lock file to prevent concurrent pipeline runs from corrupting `generation_manifest.json`.

### English Dialogue Lookup (`Input/english_dialogue_lookup.json`)
Maps voice file stems to original English dialogue text (34,264 entries). Built by cross-referencing FormIDs in voice filenames (e.g., `_000130da_1`) against `Input/skyrim_dialogue.csv` (sourced from Thuum.org). Used by `compare_engines.py` to provide `ref_text` for Fish Speech S2 cross-lingual voice cloning. Covers ~42% of the Chinese CSV entries.

### A/B Engine Comparison (`compare_engines.py`)
Selects diverse test samples (short/medium/long), runs multiple TTS engines on identical inputs, and generates an HTML listening page with scoring forms at `Output_CN/_comparison/comparison.html`. Prefers samples with English transcripts available (needed for Fish Speech). Results saved to `Output_CN/_comparison/results.json`.

### Plugin-Filtered Packing (`yakitori_pack.py`)
`--plugin` filters WAV→FUZ conversion to specific plugin directories (case-insensitive match against `sound/voice/<plugin>/`). `--archive-name` sets a custom output filename. Both flags are available via `pipeline.py --pack` as well. Used for releasing mod-specific voice packs (e.g., SDE) separately from the main pack.

### Runalip CSV Requirements
Runalip is FaceFX-based and lip-syncs from **phonemes (toneless pinyin)**, not from Chinese characters. The `run_runalip()` function in `utils.py` writes a CSV with `Dialogue 2` as the lip-sync text source — this column **must contain ASCII pinyin** (e.g. `lai ba ni zhe yu chun de jia huo`), produced by `utils.get_pinyin_text(chinese_text)`. If raw Chinese characters are passed, Runalip silently produces no `.lip` files: there is no error, just an empty output directory, and downstream FUZ packing emits files with no lip-sync data. **Every code path that calls `run_runalip` must convert Chinese → pinyin first.** The legacy `generate_voice.py` does this at the call site (line ~323); `mo2_pipeline._build_runalip_csv_rows` and `mo2_pipeline.regenerate_single_file` do the same. `pypinyin` is required and declared in `pyproject.toml`.

Two more Runalip CSV gotchas (also silent failures with "Can't find file" entries in `Tools/Runalip/Runalip.log`):

- **`File Name` MUST include the `.wav` extension** (e.g. `relationsh__0007478e_1.wav`, not `relationsh__0007478e_1`). Runalip does not auto-append the extension; the bare stem is treated as a literal filename and never resolved. Verified against the legacy `Output_CN/runalip_list.csv` which always uses `.wav`.
- **`src_voice_root` MUST be the `sound/voice` root**, not a plugin sub-folder. Runalip resolves files as `<src_voice_root>/<csv.Plugin>/<csv.VoiceType>/<csv.FileName>` — passing a plugin sub-folder produces a duplicated path like `.../voice/Foo.esp/Foo.esp/...` and every entry fails. The legacy `generate_voice.py` passes `OUTPUT_DIR / "sound" / "voice"`; `mo2_pipeline.run_generation` passes `voice_wav_root` (which is `<output_mod>/_wav/sound/voice`).
- **Voice-type folders may legitimately start with `_`** (some mods, e.g. `_FemaleUniqueOnean`). The underscore is part of the on-disk folder name — preserve it verbatim. Don't strip or normalise it in the CSV.
- The `[Runalip] Error the file ".../FaceFXWrapper.exe" does not fit.` line is a **non-fatal** CRC32 hash mismatch warning per Perchik71's forum discussion — ignore it; it does not affect lip generation.

### Load Order, Scans and the Job Lock (4.6)
- **Dialogue text follows the plugin load order, not MO2's mod order.** `mo2_pipeline._plugins_low_to_high` sorts by `MO2Config.load_plugin_order()` (`loadorder.txt` + `plugins.txt`). MO2's mod order only picks which copy of a same-named plugin or `Strings` file is used. Overridden copies and inactive plugins stay as the lowest-ranked fallback so coverage never drops.
- **`refresh_scans()` drops every scan and text cache.** Call it wherever the user asks to look again. Nothing else notices a file added to an enabled mod.
- **Take `job_lock.Job(name)` at entry points** (web handlers, `icv_ctl._JOBS`) for anything that uses the GPU or rewrites generated files. It is not re-entrant, so never take it inside library functions. Release it before emitting the final event, because the page may start the next job at once.
- **`model_files.py` lists the files a complete model needs.** The installer, `resolve_hf_snapshot` and the web UI share it.
- **`csv_sync` may only undo its own changes.** `Input/Whitelist.csv` and `Output_CN/Special.csv` hold rows typed by hand. `UserSelections.whitelist_added` and `special_before` record what the sync added or overwrote.

### CSV Encoding
All CSV files must use **`utf-8-sig`** encoding (BOM) for compatibility with Chinese characters and Excel.

### Archived Files
BG3 project, legacy code, and dead utilities are preserved in `_archived/` (gitignored). Restore point: `git tag pre-restructure`.
