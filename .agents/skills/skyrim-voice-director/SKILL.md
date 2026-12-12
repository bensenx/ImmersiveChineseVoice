---
name: skyrim-voice-director
description: >-
  End-to-end AI Dubbing Director workflow for generating studio-grade Chinese voiceovers
  for Skyrim SE/AE mods (MO2 loose/BSA mods, PC Head Tracking protagonist voice packs, DBVO
  player voices, sound/fx, and unvoiced mods) using local TTS & Voice Design engines
  (Qwen3-TTS-VoiceDesign, VoxCPM2, Fish Audio S2 Pro, IndexTTS2, Fun-CosyVoice3) and Gemini's
  native audio listening (`read_file` on `.wav` files). Activate this skill whenever the user
  asks to localize, design voices from scratch, generate, tune, audit, fix, or pack Chinese
  voices for Skyrim or any Skyrim mod.
---

# Skyrim Chinese Voice Director Skill (`skyrim-voice-director`)

This project converts English Skyrim SE/AE mod voices into high-fidelity, lip-synced Chinese `.fuz` voice packs **100% locally** via `icv_ctl.py` (sharing the exact same state files and core pipeline as `web_ui.py`).

## Core Director Principles (Empirically Calibrated)

1. **Local Synthesis + Multimodal Ear Direction**: Never use cloud TTS for final audio. Synthesize 100% locally (`voxcpm`, `indextts2`, `cosyvoice3`, `qwen`), and use **your native audio listening (`read_file` on `.wav` files)** as the Dubbing Director to profile character personality, calibrate cloning parameters, and QA final outputs.
2. **Natural Chinese Cadence Over Artificial Duration Matching**: Skyrim `.fuz` files carry their own Chinese-aligned `.lip` timing and advance dialogue naturally when playback ends. **Default to `--speed-mode fixed --speed 1.0`** — never squeeze or stretch Chinese speech just to match English clip duration.
3. **Never Speak Non-Spoken Text or Robotic Onomatopoeia**: Strip all stage brackets `(...)`/`[...]`/`*...*` and engine tags `<Alias=...>`, preserve pure laughs/sighs/combat grunts/singing untouched (`skip`), and for mixed lines **listen first** to strip literal onomatopoeia and crossfade-splice the actor's real vocalization — either at the start (`--splice-sec <END_SEC>`) or at the end (`--splice-tail-sec <START_SEC>`, e.g. multi-second trailing demonic laughs or sobs). **Never** prefix-splice (`--splice-sec`) if an English word precedes a mid-sentence cough (e.g. `"By *cough* Ysmir's beard"` would leak `"By"`!).
4. **Match Cloning Mode to Character Personality & Scene Emotion**:
   - **Expressive / Playful / Cheeky / Sassy Characters (e.g., Auri, Cicero, Sofia)**: Isolated reference mode strips pitch bounce unless guided! Use **`--engine voxcpm --cloning-mode controllable --ref-mode auto --cn-anchor false --cfg 2.1 --steps 16 --lufs true --control "轻巧灵动、带着狡黠笑意与自然俏皮感的年轻少女语气，音量适中自然不喊叫"`** (always include `"音量适中自然不喊叫"` so exclamations don't shout!), **polish stiff translated periods into spoken particles (`呀/嘛/啦/呢`)**, AND assign **per-line `--style` overrides** on sad/angry/breakup scenes so playful characters never smile through heartbreak!
   - **Alternative Automatic Prosody Transfer (`--cloning-mode ultimate`)**: Uses combined `reference_wav + prompt_wav + English transcript` — **automatically extracted directly from game & MO2 files** (`Skyrim - Interface.bsa` / mod `.bsa` string tables, original English `.esp` mods, `optional/` & `.mohidden` backups, Dynamic String Distributor JSONs, DBVO `en` packs, and `downloads/*.zip`, falling back to CPU `faster-whisper` only when a standalone mod overwrote its sole `.esp` in-place) — to copy exact line-by-line pitch bounce and voice cracks automatically.
   - **Grounded / Gravelly / Stoic Characters (e.g., Kaidan, Guards, Elders)**: Use **`--engine voxcpm --cloning-mode controllable --ref-mode auto --cfg 2.1 --steps 16 --lufs true`** — either with a subtle persona `--control` (`--cn-anchor false`, 3x faster & zero short-clip continuation badcases) OR neutral `--control ""` with `--cn-anchor true`.
   - **From-Scratch Voice Design ("Design-Then-Lock" for Unvoiced Mods, Amateur/xVASynth Recordings, or Generic Vanilla VoiceTypes)**:
     - **Never** run un-anchored per-line `VoiceDesign` across a multi-line character (urgent/emotional lines drift in speaker age!).
     - Instead, cast 3 seeded candidate takes on a **10–12s balanced mid-register calibration line** (avoid leading `"嘿！"`/`"哇！"` shouts!) using **`Qwen3-TTS-12Hz-1.7B-VoiceDesign` (`--designer qwen_design`, strongest age/grain sculpting)** or **`VoxCPM2` (`--designer voxcpm`)**, **ear-pick (`read_file`)** the best take, lock it via `save-designed-voice`, and bind `--ref-mode designed --designed-voice <VOICE_ID>` so `VoxCPM2` 48kHz dubs the entire mod with **100% locked speaker identity + scene-specific `--style` acting**!

## Execution & Sandbox Efficiency Note

- Commands inside `e:\ChineseVoiceProject` (unit tests, skill/code inspection, listening to decoded `.wav` files under `Temp/`) run inside the standard sandbox with **zero user prompts**.
- When accessing an external MO2 directory (e.g., `G:\fox-Skyrim`), consolidate batch steps or use clean prefix-matchable `.\.venv\Scripts\python.exe icv_ctl.py ...` commands (avoid PowerShell `;` or `&&` chains, which defeat prefix auto-approval).

## Standard 5-Phase Closed-Loop Workflow

### Phase 1: Environment Doctor & MO2 Discovery
1. Verify GPU VRAM, external binaries (`FFmpeg`, `Runalip`, `BSArch`, `xWMAEncode`, `BmlFuzEncode`), and installed engines:
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py doctor
   ```
2. Scan the user's MO2 instance (`--csv` is **optional** — omitting it invokes the built-in direct `.esp`/`.esm`/`.ilstrings` parser):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py scan --mo2 "<MO2_ROOT>" [--csv "<CSV_PATH>"]
   ```
3. Confirm target mods (`--mods`, `--bsa-mods`, `--dbvo-mods`, `--fx-mods`) with the user when multiple candidates exist.

### Phase 2: Multimodal Non-Verbal Triage, Colloquial Polish & Scene Emotion Mapping
Before synthesizing a single line, audit **both** borderline audio candidates AND the full Chinese dialogue script:

1. Surface pure tone-words, bracketed stage directions, unbracketed leading interjections (`呵呵呵，`/`哈哈哈！`/`唉。`/`哼！`), engine tags (`<Alias=...>`), malformed ellipsis (`。。。`/`..`), and ultra-short barks — with automatic decoded WAVs and RMS silence-valley `suggested_splice_sec`:
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py audit-candidates --mo2 "<MO2_ROOT>" --mods "<MOD_NAME>" --decode-ambiguous --limit 60
   ```
2. Dump the dialogue script (`lines`) to catch translation typos, stiff translationese periods that kill playfulness, and **emotional scene shifts** (e.g., banter vs. romance breakup/betrayal/combat cheers):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py lines --mo2 "<MO2_ROOT>" --mods "<MOD_NAME>"
   ```
3. **Listen (`read_file`) to flagged `decoded_wav` files** (plus key emotional/banter originals) and apply targeted overrides:
   - **Pure non-verbal sound** (giggle, laugh, sigh, groan, combat scream, death rattle, bard song, Thu'um): Mark `--action skip`:
     ```powershell
     .\.venv\Scripts\python.exe icv_ctl.py set-selection --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --stem "<STEM>" --action skip
     ```
   - **Spoken line falsely caught by filter**: Force-generate with `--action force`.
   - **Mixed leading or trailing vocalization + speech** (e.g. `0.0s–1.0s` leading laugh/sigh/cough before speech, OR `7.75s–12.0s` trailing demonic laugh/sob after speech): Strip literal Chinese onomatopoeia and set ear-verified `--splice-sec` (leading cut point) and/or `--splice-tail-sec` (trailing start timestamp in original audio):
     ```powershell
     .\.venv\Scripts\python.exe icv_ctl.py override-text --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --stem "<STEM>" --text "<CLEAN_SPOKEN_CN>" [--splice-sec 1.02] [--splice-tail-sec 7.75]
     ```
   - **Colloquial script polish & scene-specific acting `--style` override**: Polish stiff written translations into spoken Chinese that fits the character's persona, and tag dramatic/heartbreak/angry lines with `--style` so they override any upbeat/playful speaker default:
     ```powershell
     .\.venv\Scripts\python.exe icv_ctl.py override-text --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --stem "<STEM>" --text "<SPOKEN_CN>" --style "克制着委屈与心碎、声音轻柔微颤的低落伤感少女语气"
     ```

### Phase 3: Speaker Acoustic Profiling & Closed-Loop A/B Calibration
Never launch a batch without ear-verifying each major `VoiceType` first!

1. Decode 3 length-diverse samples (short, medium, long) per speaker:
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py speakers --mo2 "<MO2_ROOT>" --mods "<MOD_NAME>" --decode-samples
   ```
2. **Listen (`read_file`) to each speaker's `decoded_wav` samples** to profile:
   - **Acting persona & prosody**: Is the voice playful/smiling/bouncy ("笑腔"), wry/sarcastic, stoic/gravelly, gentle, or solemn?
   - **Recording cleanliness & FX**: Dry studio voice vs. hiss/reverb (`--denoise`) vs. Daedric/ghost/helmet resonance (`--fx`).
3. Run fast A/B auditions (`Temp/audition/`, never modifies game files) comparing candidate strategies from [tuning_playbook.md](./references/tuning_playbook.md):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py audition --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --source "<SOURCE_FILE>" --text "<SAMPLE_CN>" --engine voxcpm --ref-mode auto --cloning-mode controllable --cfg 2.1 --steps 16 --lufs --control "轻巧灵动、带着狡黠笑意与自然俏皮感的年轻少女语气，音量适中自然不喊叫"
   ```
4. **Listen (`read_file`) to BOTH `original_wav` and EVERY `generated_wav`**! Evaluate against [multimodal_qa_rubric.md](./references/multimodal_qa_rubric.md) — verify timbre fidelity, authentic personality/playfulness, zero shouting on exclamations, and zero foreign accent.
5. Save the winning profile per speaker before batch synthesis (supports both original cloning AND `--ref-mode designed --designed-voice <ID>` re-casting):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py set-profile --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --engine voxcpm --ref-mode auto --cloning-mode controllable --cn-anchor false --lufs true --speed-mode fixed --speed 1.0 --cfg 2.1 --steps 16 --control "<PERSONA_STYLE>" --fx none
   ```
   - **Original Voice Cloning First — Never Overwrite Iconic Voiced Actors with Designed Voices**:
     - For voiced mods and vanilla replacers where an actor already recorded a distinctive voice/reverb signature (e.g., Daedric Princes, custom follower/boss voices, `Revoiced` packs), **ALWAYS use Original Voice Cloning (`--ref-mode voice_bank` / `auto` / `per_line`) with `--spatial-match true` and `--cn-anchor false` on wet/reverberant voices** so the original actor's exact timbre and spatial reverb tail are preserved!
     - Reserve **From-Scratch Voice Design (`--ref-mode designed`)** strictly for **unrecorded mods, silent protagonist packs, or amateur/xVASynth placeholder voices the user explicitly wants re-cast**:
     ```powershell
     .\.venv\Scripts\python.exe icv_ctl.py design-presets
     .\.venv\Scripts\python.exe icv_ctl.py design-voice --archetype high_elf_archmage --designer qwen_design --takes 3
     # Listen (`read_file`) to all 3 candidate WAVs, then lock the winner:
     .\.venv\Scripts\python.exe icv_ctl.py save-designed-voice --wav "<WINNING_TAKE_WAV>" --name "冬堡高精灵女法师" --archetype high_elf_archmage
     .\.venv\Scripts\python.exe icv_ctl.py set-profile --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --ref-mode designed --designed-voice "<VOICE_ID>" --engine voxcpm --cfg 2.1 --steps 16 --lufs true
     ```

### Phase 4: Pipelined Batch Generation (MO2 Voices + DBVO + FX)
Run the 4-stage pipeline (async FFmpeg decode + optional CPU Whisper ASR ∥ GPU TTS ∥ Runalip pinyin `.lip` ∥ multi-threaded `.fuz` packing):
```powershell
.\.venv\Scripts\python.exe icv_ctl.py generate --mo2 "<MO2_ROOT>" [--csv "<CSV_PATH>"] --mods "<MOD_NAME>" [--dbvo-mods ...] [--fx-mods ...]
```

### Phase 5: Post-Generation Multimodal Ear QA, Repair & Packing
Numeric metrics (`ok=True`, RMS, file size) **CANNOT** detect missing playfulness, emotional inversion on breakup scenes, gibberish babble, foreign accent bleed, or chopped splice boundaries! Always perform real Ear QA:

1. Run QA scan (optionally scoped via `--mods`, `--bsa-mods`, `--plugins`, or `--voice-types` when multiple mods share `ChineseVoicePack_Auto` / `skyrim.esm`) and decode suspect outliers **plus** showcase banter, spliced laughs, and dramatic lines:
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py qa --mo2 "<MO2_ROOT>" [--mods "<MOD_NAME>"] [--bsa-mods "<BSA_MOD_NAME>"] --decode --top 25
   ```
2. **Listen (`read_file`) to `decoded_generated_wav` alongside `decoded_original_wav`** across:
   - Every item with `suspicion_score > 0`
   - Every prefix-spliced (`--splice-sec`) and tail-spliced (`--splice-tail-sec`) laugh/sigh/cough line (confirm seamless loudness & zero chopped English syllable)
   - Both **signature persona lines** (e.g., playful banter, iconic Daedric speeches) AND **contrasting emotional scenes** (e.g., heartbreak/begging/confrontation) per speaker
3. Repair any single line in seconds (adjusting text, punctuation, `--splice-sec`, `--splice-tail-sec`, or per-line `--style`):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py regen --mo2 "<MO2_ROOT>" --plugin "<PLUGIN>" --voice-type "<VT>" --stem "<STEM>" --text "<FIXED_TEXT>" [--splice-sec 1.02] [--splice-tail-sec 7.75] [--style "<LINE_STYLE>"]
   ```
4. **Windows AppContainer Lip-Sync Verification (`missing_lip_sync` / `WinError 623`)**:
   `Tools/Runalip/tools/FaceFXWrapper.exe` is a legacy 32-bit binary (`ImageBase=0x00010000`, `DYNAMIC_BASE=False`) that fails with `WinError 623` inside Windows AppContainer sandboxes. Keep all `generate` / `regen` synthesis steps sandboxed (`BypassSandbox: false`), then if `icv_ctl.py qa` reports `missing_lip_sync` (`has_lip: false`), run **one single lossless 5-second lip-mux pass** outside the sandbox (`BypassSandbox: true`, zero TTS re-run, zero XWMA re-encode):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py repair-lips --mo2 "<MO2_ROOT>" [--mods "<MOD_NAME>"] [--bsa-mods "<BSA_MOD_NAME>"]
   ```
5. Export an interactive HTML bilingual & A/B comparison preview page (`index.html` + decoded WAVs, including `🎬 视频录制连播 (原声→中配)` auto-play mode for Bilibili/Douyin screen recording) and/or standalone `.7z` voice pack (use `--mods` / `--bsa-mods` / `--voice-types` to scope mods that share `skyrim.esm`):
   ```powershell
   .\.venv\Scripts\python.exe icv_ctl.py export-showcase --mo2 "<MO2_ROOT>" --mods "<MOD_NAME>" [--bsa-mods "<BSA_MOD_NAME>"] --out-dir "<SHOWCASE_DIR>" --title "<ModName> 中文化配音对比试听台"
   .\.venv\Scripts\python.exe icv_ctl.py pack --mo2 "<MO2_ROOT>" --archive-name "<ModName>_CN_Voice.7z" [--mods "<MOD_NAME>"] [--bsa-mods "<BSA_MOD_NAME>"] [--voice-types "<VT>"]
   ```

## Custom Protagonist Voice Packs (PC Head Tracking / PCHT)

For 72-category / 375-file protagonist packs (`Sound\FX\PC Head Tracking\<Category>\<Event>\01.wav..05.wav`, 44.1 kHz mono 16-bit PCM):

1. **Dual-Engine Hybrid Routing**:
   - **VoxCPM2** for all spoken lines & crisp Chinese combat calls — match reference clip energy to event type (warm/chatty ref for Greeting/Location/Menu, energetic combat ref for Combat/Magic, soft/whisper ref for Lockpicking/Sneak/Eagle Eye spoken cues).
   - **Fish Audio S2 Pro** for pure non-verbal slots (panting, sprints, Eagle Eye inhale/exhale, athletic combat exertions, pained death cries). **CRITICAL**: Use **`[...]` square brackets ONLY** for S2 Pro tags (e.g. `[soft relaxed sigh][exhale]`) — **`(...)` parentheses are read aloud by S2 Pro**, and always ear-check every take because S2 Pro occasionally hallucinates gibberish syllables on pure breath prompts.
2. **Timbre Cohesion & Asset Hygiene**:
   - **Never copy audio content from reference packs** (e.g., Lucina) — use them strictly for folder layout, duration budgets, and per-category loudness targets.
   - **Never splice harsh guttural English screams** (`raaah!`/`naaaah!`) into a bright Chinese voice pack; replace with timbre-matched VoxCPM2 calls or Fish S2 Pro exertions.
   - **Never overwrite existing backups** and **never touch MO2 `profiles\*\modlist.txt` or `plugins.txt`** when syncing finished WAVs into MO2.
3. **100%-Coverage Strip Audit & Broadcast Mastering**:
   - Follow the thematic audition strip protocol in [multimodal_qa_rubric.md](./references/multimodal_qa_rubric.md) to ear-audit **100% of clips**, then master with the soft-breath-safe broadcast chain in [tuning_playbook.md](./references/tuning_playbook.md) and ear-verify **all modified files un-normalized directly from disk**.
