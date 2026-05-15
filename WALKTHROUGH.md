# MO2 Web UI — End-to-End Walkthrough

## Prerequisites
- A working **Mod Organizer 2** install with at least one Skyrim SE/AE profile and the mods you want translated enabled
- A **LazyVoiceFinder** CSV export covering the voice files you care about (run LazyVoiceFinder against your active MO2 profile)
- `Tools/BSArch/BSArch.exe` (already bundled in this release; provided via xEdit releases)
- VoxCPM2 environment installed via `install_dependencies.bat` option 4 (model weights are pre-bundled in `voxcpm/hf_cache/` — no first-run download required)
- For a smooth first walkthrough, pick **one small test mod** (single plugin, a handful of voice files) so verification is quick

## Setup (first time only)
1. Extract this release to any folder on any drive.
2. Run `install_dependencies.bat` → choose your network mode → choose engine `4` (VoxCPM2).
3. Run `run_web_ui.bat`. A browser tab opens at http://127.0.0.1:5000.

## Verification checklist

### Step 1: Launch
- [ ] Double-click `run_web_ui.bat`
- [ ] Browser opens to http://127.0.0.1:5000
- [ ] Resume modal is NOT shown (first run)

### Step 2: Configure and scan
- [ ] Enter MO2 path (the folder that contains `mods\`, `profiles\`, `ModOrganizer.ini`)
- [ ] Enter CSV path (your LazyVoiceFinder export)
- [ ] Click "Scan MO2"
- [ ] Progress: server logs show scan completion in under 30 seconds
- [ ] UI advances to Step 2, mod lists populated
- [ ] Loose-audio mods are auto-checked; BSA-only mods are unchecked
- [ ] Coverage badges show correct counts (spot-check one mod)

### Step 3: Select mods
- [ ] Uncheck all but one small test mod in "loose audio" group
- [ ] Click "Next: Review voice files"
- [ ] Step 3 shows voice file list within 10 seconds
- [ ] Auto-filtered rows (tone words) show with "Skipped" checked
- [ ] Click ▶ on a row — audio plays in browser
- [ ] Change a skip checkbox — summary updates live
- [ ] Click "Start generation"

### Step 4: Processing
- [ ] Phase indicator shows "Generating voices..."
- [ ] Progress bar advances
- [ ] Process log scrolls with per-file entries
- [ ] ETA display updates
- [ ] Click "Pause" — generation stops after current file
- [ ] Page shows pause confirmation
- [ ] Close browser

### Step 5: Resume
- [ ] Relaunch `run_web_ui.bat`
- [ ] Configure fields auto-populated from previous session
- [ ] Resume modal appears with correct completed/total counts
- [ ] Click "Continue"
- [ ] Generation resumes without re-processing completed files

### Step 6: Complete
- [ ] After all files done, Step 5 displays summary
- [ ] Output mod folder `<MO2_path>\mods\ChineseVoicePack_Auto\` exists
- [ ] Contains `meta.ini`, `sound\voice\<plugin>\<voice_type>\*.fuz` files
- [ ] Contains `user_selections.json` and `generation_manifest.json`

### Step 7: Verify in game
- [ ] Open MO2 — `ChineseVoicePack_Auto` appears in mod list
- [ ] Enable the mod, drag to top priority
- [ ] Launch Skyrim SE
- [ ] Hear Chinese voices for the tested dialogue lines

## If anything fails
Capture:
- The exact step that failed
- Screenshot or text of the error
- Relevant server console output
- Corresponding log entries
Open an issue referencing this walkthrough.
