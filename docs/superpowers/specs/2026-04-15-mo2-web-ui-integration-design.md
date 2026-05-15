# MO2 Web UI Integration — Design Spec

**Date:** 2026-04-15
**Status:** Approved
**Scope:** MO2-integrated Chinese voice generation with web UI (portable release is a separate follow-up)

---

## Overview

Add a web-based UI to ChineseVoiceProject that reads Mod Organizer 2's mod list, lets users select which mods to process, automatically resolves file conflicts using MO2's load order, runs TTS generation with real-time progress tracking, and deploys the output as a new MO2-compatible mod.

### Goals

- Zero manual file copying — scan, extract, generate, deploy all from one interface
- Respect MO2 load order so only winning voice files are processed
- Real-time progress with ETA for long runs (thousands of files)
- Persistent user preferences (skip/whitelist) across sessions
- Pause and resume for multi-hour generation sessions

### Non-Goals (this spec)

- Portable release packaging (separate follow-up design)
- Multiple TTS engine selection (VoxCPM2 only)
- Per-mod output splitting (single output mod)

---

## System Architecture

### New Files

```
ChineseVoiceProject/
├── mo2_pipeline.py          # Orchestrator: scan → extract → resolve → generate → deploy
├── web_ui.py                # Flask + Flask-SocketIO web server
├── web_ui/                  # Frontend assets
│   ├── index.html           # Single-page app (wizard flow)
│   ├── style.css
│   └── app.js               # WebSocket client, UI logic
├── run_web_ui.bat           # Entry point: launches web server + opens browser
├── web_config.json          # Remembered UI settings (MO2 path, CSV path) — gitignored
└── ...existing files unchanged...
```

### Data Flow

```
Browser (localhost:5000)
    ↕ WebSocket (real-time progress) + REST (config, actions)
web_ui.py (Flask + SocketIO)
    ↓ calls
mo2_pipeline.py (orchestrator)
    ├── Phase 1: Scan (→ UI Step 1-2: configure + select mods)
    ├── Phase 2: Prepare (→ UI Step 3: review/filter voice files)
    │   ├── Extract BSAs, resolve conflicts, apply filters
    │   └── User reviews and adjusts skip/whitelist in UI
    ├── Phase 3: Generate (→ UI Step 4: processing dashboard)
    │   ├── TTS via VoxCPM2 + LIP via Runalip
    │   └── Real-time progress via WebSocket
    ├── Phase 4: Pack (→ UI Step 4 continued)
    │   └── WAV → XWM → FUZ
    └── Phase 5: Deploy (→ UI Step 5: complete)
        └── Write to mods/ + generate meta.ini
```

The pipeline has 5 backend phases. UI Steps 1-3 are interactive (user input required between phases). Steps 4-5 run automatically with progress display.

### Module Reuse

`mo2_pipeline.py` imports and calls existing modules as Python functions:

| Module | Usage |
|--------|-------|
| `tts_engine.py` | `create_engine("voxcpm")` for TTS generation |
| `filter_logic.py` | Auto-filter tone words, action sounds, singing markers |
| `whitelist_logic.py` | Whitelist override logic |
| `utils.py` | FUZ parsing, audio conversion, file indexing, pinyin |
| `yakitori_pack.py` | WAV → XWM → FUZ packing |
| `generate_voice.py` | `GenerationManifest`, `calculate_dynamic_speed()` reuse |

The existing `pipeline.py` CLI workflow remains untouched.

---

## MO2 Integration

### Source Files Parsed

| File | Location | Purpose |
|------|----------|---------|
| `ModOrganizer.ini` | MO2 root (e.g., `G:\JIZIYU\JIZIYU\`) | Extract `gamePath`, active profile name |
| `modlist.txt` | `profiles/<active_profile>/` | Enabled mods (`+` prefix) and priority order |
| `archives.txt` | `profiles/<active_profile>/` | Vanilla BSA list for base game voice extraction |

### Priority Rules

- `modlist.txt` top-to-bottom = highest-to-lowest priority
- Vanilla game files are lowest priority — any mod overriding a vanilla voice file wins
- Conflict resolution key: `sound/voice/<plugin>/<voice_type>/<filename>.fuz`

### Conflict Resolution Algorithm

```python
def build_winning_files(enabled_mods, vanilla_bsas):
    file_map = {}  # relative_path → (source_mod, priority)

    # 1. Vanilla BSA contents (lowest priority)
    for bsa in vanilla_voice_bsas:
        for voice_file in list_bsa_contents(bsa):
            file_map[voice_file] = (source="vanilla", priority=LOWEST)

    # 2. Walk mods bottom-to-top (lowest priority first)
    #    Later entries overwrite → top mod wins
    for mod in reversed(enabled_mods):
        for voice_file in mod.voice_files:
            if voice_file in file_map:
                log_conflict(voice_file, winner=mod, loser=file_map[voice_file])
            file_map[voice_file] = (source=mod, priority=mod.priority)

    return file_map
```

Only winning files are sent to TTS. Overridden files are logged but never processed.

### BSA Extraction

- **Tool:** CLI-based BSA extractor. Decision criteria: must support SSE BSA v105 format, command-line interface, selective path extraction (only `sound/voice/`). Candidates: BSABrowser CLI, bsab, BSArch (from xEdit). Evaluate during implementation and pick the first one that meets all criteria.
- **Selective extraction:** Only `sound/voice/` contents, not textures/meshes
- **Cache:** Extracted files stored in `ChineseVoicePack_Auto/_bsa_cache/`, reused across sessions
- **Cache invalidation:** Compare BSA file size + modification date; only re-extract if changed

---

## Web UI Design

Single-page app with wizard flow. Tech stack: Flask + Flask-SocketIO backend, vanilla HTML/CSS/JS frontend.

### Step 1: Configuration

- **MO2 directory** — text input, remembered from last session (saved to `ChineseVoiceProject/web_config.json`)
- **LazyVoiceFinder CSV path** — file picker, also remembered
- **[Scan]** button → triggers Phase 1
- No engine selection (VoxCPM2 hardcoded)
- No mode selector (handled by resume prompt)

**Resume prompt:** On launch, if `_session_state.json` exists with an unfinished task, show dialog: *"You have an unfinished session (X/Y files completed). Continue where you left off, or start a new session?"* — **[Continue]** / **[Start Fresh]**

### Step 2: Mod Selection

Three collapsible sections:

| Section | Default State | Contents |
|---------|--------------|----------|
| Vanilla Game BSAs | Unchecked | `Skyrim - Voices_en0.bsa` etc. from game Data folder |
| Mods with loose audio | Auto-checked | Mods with `sound/voice/` files directly in folder |
| Mods with BSA-only audio | Unchecked | Mods that only have `.bsa` files containing voice data |

Each row shows: checkbox, mod name, voice file count, estimated size.

**CSV coverage indicator per mod:**
- `342/350 voices have Chinese text` (green)
- `12/200 voices have Chinese text` (yellow)
- `0/89 voices have Chinese text` (red)

**Explanatory text at top:**
> *"Only voice files with corresponding Chinese translation text in the LazyVoiceFinder CSV can be converted. Mods showing low or no coverage may need their translations added to the CSV first."*

Per-section "Select All" / "Deselect All". Search/filter bar for finding mods.

### Step 3: Voice File Review & Filtering

Full list of voice files that will be processed, with per-file controls:

| Column | Description |
|--------|-------------|
| **Play** (▶) | Plays original English voice in browser (server decodes .fuz → .wav on demand, cached in temp dir) |
| **File Name** | Voice file stem |
| **Voice Type** | e.g., MaleSlyCynical, FemaleEvenToned |
| **Plugin** | e.g., skyrim.esm, seranadialogueexpansion.esp |
| **Chinese Text** | Translation text from CSV |
| **Skip** | Checkbox — user marks files to exclude |

**Auto-filtering:**
- Existing `filter_logic.py` rules pre-applied: tone words, action sounds, filename patterns, singing markers marked as "skip" with label (e.g., *"Auto-filtered: tone word"*)
- `whitelist_logic.py` overrides honored: whitelisted files unchecked even if filters would skip

**Persistent selections:**
- All user choices saved to `user_selections.json` (in output mod folder)
- On subsequent runs, previous choices restored with label: *"Skipped (your previous choice)"* or *"Force generate (your previous choice)"*
- User choices take precedence over auto-filters
- When mods update: unchanged files keep saved choices, new files get auto-filter defaults

**Bulk actions:** "Skip all from voice type: [X]", "Skip all tone words", "Unskip all"

**Search/filter bar:** Filter by voice type, plugin, text content.

**Summary line:** *"423 files to generate, 87 auto-filtered, 12 user-skipped"*

**Scalability:** With potentially thousands of voice files, the table uses virtual scrolling (render only visible rows) to keep the UI responsive. Server sends full data; client handles virtualization in JS.

### Step 4: Processing Dashboard

- **Overall progress bar** — X / Total files, percentage
- **Current phase** — "Extracting BSAs..." → "Resolving conflicts..." → "Generating voices..." → "Packing FUZ files..." → "Deploying mod..."
- **Per-file scrolling log** — current file with status icons
- **ETA display** — rolling average (50-file window), shows elapsed time and files/minute
- **Conflict summary** — collapsible panel showing skipped files due to conflicts
- **[Pause]** button — stops after current file, saves session state for resume on next launch
- **[Cancel]** button — confirmation dialog, stops and discards session state (keeps already-generated files)

### Step 5: Complete

- Summary: X generated, Y skipped (conflicts), Z skipped (no translation), W skipped (user/filter)
- Output location: `mods/ChineseVoicePack_Auto/`
- Instruction text:
  > *"To activate the Chinese voices:"*
  > 1. *Open Mod Organizer 2*
  > 2. *Find "ChineseVoicePack_Auto" in your mod list*
  > 3. *Enable it (check the box)*
  > 4. *Drag it to the TOP of your mod list so it overrides all other voice files*

### WebSocket Protocol

**Server → Client:**

| Event | Payload |
|-------|---------|
| `scan_result` | Categorized mod list with CSV coverage |
| `progress` | `{phase, current, total, percent, file_name, voice_type, plugin, eta_seconds, eta_display, elapsed, files_per_minute}` |
| `conflict_log` | `{file_path, winner_mod, loser_mods}` |
| `phase_change` | `{phase_name, phase_number}` |
| `complete` | `{summary stats}` |
| `error` | `{message, recoverable}` |

**Client → Server:**

| Event | Payload |
|-------|---------|
| `start_scan` | `{mo2_path, csv_path}` |
| `start_process` | `{selected_mods[], user_selections}` |
| `pause` | — |
| `resume` | — |
| `cancel` | — |
| `preview_audio` | `{file_path}` → returns audio URL |

---

## Processing Pipeline

### Phase Breakdown

| Phase | Duration Estimate | Details |
|-------|-------------------|---------|
| **Scan** | 5-30 seconds | Parse MO2 config, walk mod folders, list BSA contents, cross-reference CSV |
| **Prepare** | 1-10 minutes | Extract selected BSAs (voice only), build winning file map, apply filters |
| **Generate** | Hours (bulk) | Decode .fuz reference audio, TTS via VoxCPM2, LIP via Runalip (batched/500) |
| **Pack** | 5-30 minutes | WAV → XWM (xWMAEncode), XWM + LIP → FUZ (BmlFuzEncode) |
| **Deploy** | Seconds | Write to `mods/ChineseVoicePack_Auto/`, generate `meta.ini` |

### Efficiency

- **Producer-consumer parallelism** (existing pattern): background thread pre-decodes next reference audio while main thread runs GPU inference
- **Incremental generation:** `generation_manifest.json` tracks completed files with text hashes; unchanged files skipped
- **Runalip batching:** Every 500 files with 300s timeout; crash-safe
- **BSA cache:** Extracted BSA contents cached in `_bsa_cache/`, invalidated by file size + mtime

### Progress & ETA

```python
class ProgressTracker:
    window_size = 50  # rolling average over last 50 files
    # Emits per-file WebSocket event with:
    # current, total, percent, eta_seconds, eta_display, elapsed, files_per_minute
```

### Pause & Resume

- **Pause:** Completes current file, saves `_session_state.json`:
  ```json
  {
    "status": "paused",
    "phase": "generate",
    "completed_files": [...],
    "work_list": [...],
    "selected_mods": [...],
    "started_at": "2026-04-15T10:00:00",
    "paused_at": "2026-04-15T11:23:45"
  }
  ```
- **Resume:** Detected on next launch, user prompted to continue or start fresh
- **Fallback:** Even without session state, `generation_manifest.json` prevents re-generating existing files in incremental mode

### Error Handling

| Error | Behavior |
|-------|----------|
| Single file TTS failure | Log, skip, continue. Show in summary |
| Engine crash | Restart once. If second failure, pause session and notify user |
| Disk full | Detect before writing, pause and warn |
| Corrupted source .fuz | Log, skip, continue |

---

## Output Structure

```
G:\JIZIYU\JIZIYU\mods\ChineseVoicePack_Auto\
├── meta.ini                    # MO2 metadata
├── sound\
│   └── voice\
│       ├── skyrim.esm\
│       │   ├── maleslycinical\
│       │   │   └── *.fuz
│       │   └── femaleeventoned\
│       │       └── *.fuz
│       ├── seranadialogueexpansion.esp\
│       │   └── ...
│       └── <other plugins>\
├── user_selections.json        # Persistent skip/whitelist choices
├── generation_manifest.json    # Incremental build tracking
├── _session_state.json         # Pause/resume state (transient)
└── _bsa_cache\                 # Extracted BSA temp files
```

### meta.ini

```ini
[General]
modid=0
version=d2026.4.15
newestVersion=
category="44,"
installationFile=
repository=
gameName=SkyrimSE
notes=Auto-generated Chinese voice pack by ChineseVoiceProject
```

### Persistence Files

| File | Purpose | Lifetime |
|------|---------|----------|
| `user_selections.json` | Skip/whitelist choices | Permanent, survives re-runs |
| `generation_manifest.json` | Tracks generated files by hash | Permanent, enables incremental |
| `_session_state.json` | Pause/resume state | Transient, deleted on completion or "Start Fresh" |
| `_bsa_cache/` | Extracted BSA voice files | Cached, invalidated by BSA mtime+size |

### Sync with Existing CSV Files

User selections from the web UI sync back to `Special.csv` (skip list) and `Whitelist.csv` (force generate) so the CLI `pipeline.py` workflow remains compatible.

---

## Dependencies

### New Python Dependencies (root venv)

| Package | Purpose |
|---------|---------|
| `flask` | Web server |
| `flask-socketio` | WebSocket support |
| `gevent` | Async worker for SocketIO (preferred over eventlet for Windows compatibility) |

### New External Tool

| Tool | Purpose | Notes |
|------|---------|-------|
| BSA extractor CLI | Extract voice files from .bsa archives | Must support SSE BSA v105; candidates: BSABrowser CLI, bsab, BSArch |

---

## Future Work (not in this spec)

- **Portable release packaging** — bundle Python, tools, model downloader into distributable archive
- **Multiple TTS engine support in UI** — currently VoxCPM2 only
- **Auto-delete stale output** — when source mods are removed, clean up corresponding generated files
