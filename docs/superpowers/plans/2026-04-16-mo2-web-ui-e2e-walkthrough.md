# MO2 Web UI — End-to-End Walkthrough

## Prerequisites
- MO2 at `G:\JIZIYU\JIZIYU` with the active profile `季梓虞整合Y5.0 （高配）`
- `Tools/BSArch/BSArch.exe` downloaded from xEdit releases
- VoxCPM2 installed and model downloaded (first-run behavior from install_dependencies.bat)
- A LazyVoiceFinder CSV export covering at least a handful of voice files
- A small test mod (single-plugin, few voice files) enabled in MO2

## Verification checklist

### Step 1: Launch
- [ ] Double-click `run_web_ui.bat`
- [ ] Browser opens to http://127.0.0.1:5000
- [ ] Resume modal is NOT shown (first run)

### Step 2: Configure and scan
- [ ] Enter MO2 path: `G:\JIZIYU\JIZIYU`
- [ ] Enter CSV path (real LazyVoiceFinder export)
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
- [ ] Output mod folder `G:\JIZIYU\JIZIYU\mods\ChineseVoicePack_Auto\` exists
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
