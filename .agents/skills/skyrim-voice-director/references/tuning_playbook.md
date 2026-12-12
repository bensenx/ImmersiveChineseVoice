# Local TTS Cloning & Acoustic Tuning Playbook (Empirically Verified Across 5 Engines)

Use this reference during **Phase 3 (Closed-Loop Calibration)** and **Phase 5 (Ear QA Repair)** when listening to `original_wav` vs. `generated_wav` via `read_file`.

## 1. Empirically Verified Engine & Persona Cloning Matrix

| Character Archetype / Scenario | Winning Engine & Profile Recipe | Why (Ear-Verified Across 9-Method Benchmark) |
| :--- | :--- | :--- |
| **Playful / Cheeky / Lively / Sassy Characters** *(e.g. Auri, Sofia, Cicero, young witty followers)* | `--engine voxcpm --cloning-mode controllable --ref-mode auto --cn-anchor false --cfg 2.1 --steps 16 --lufs true --control "轻巧灵动、带着狡黠笑意与自然俏皮感的年轻少女语气，音量适中自然不喊叫"` + **per-line `--style` on sad/angry scenes** + **spoken particle polish (`呀/嘛/啦/呢`)** | Isolated reference mode without `--control` strips pitch bounce; adding a subtle non-shouting smiling persona at `steps=16, cfg=2.1` restores 100% cheeky smiling larynx ("笑腔") & exact actor timbre with **0% foreign accent**. |
| **Grounded / Gravelly / Stoic / Mature Characters** *(e.g. Kaidan, Inigo, Guards, Jarls, Warriors)* | `--engine voxcpm --cloning-mode controllable --ref-mode auto --cn-anchor false --cfg 2.1 --steps 16 --lufs true --control "低沉磁性、略带沙哑与无奈冷幽默感的沉稳青年男低音"` *(or `--control ""` with `--cn-anchor true`)* | Direct `(control)text` reference mode preserves deep chest grit with pure native Mandarin cadence at 3x speed and avoids continuation-anchor badcases on ultra-short replies; reserve `--cn-anchor true` for neutral `--control ""` profiles. |
| **Automatic Raw English Prosody Mirroring** *(when line-by-line pitch contour matters more than 0% accent)* | `--engine voxcpm --cloning-mode ultimate --cfg 2.3 --steps 16 --lufs true` | Extracts exact English `ref_text` natively from game files (`Skyrim - Interface.bsa`, original/disabled/optional/`.mohidden` `.esp`s, DSD JSONs, DBVO `en` JSONs, `downloads/*.zip`, with CPU `faster-whisper` only as last-resort fallback) and runs combined `reference_wav + prompt_wav + ref_text`. |
| **4GB VRAM / Ultra-Fast Low-Spec GPU** | `--engine cosyvoice3 --ref-mode auto --lufs true --speed-mode fixed` *(optional `--control "请用俏皮灵动的年轻少女语气说这句话。"`)* | ~3.5GB VRAM, crisp Mandarin articulation; `instruct2` adds lively anime-like energy (avoid `ultimate` zero-shot on CosyVoice3 0.5B for EN→ZH as `llm_prompt_speech_token` bleeds English retroflexes). |
| **Noisy / Hissy / Reverberant Mod Recordings** | Add `--denoise true` on `voxcpm` or switch to `--engine cosyvoice3` | ZipEnhancer strips room hum/hiss when heard in original audio; **do NOT enable `--denoise` on clean studio voices** (16kHz downsampling dulls high-frequency air). |
| **Reverb-Bearing / Daedric / Divine / Spectral Characters** *(e.g. Peryite, Azura, Potema, Meridia, Molag Bal, Statue of Mara, Ghostly Helgi)* | **Original Voice Cloning** (`--engine voxcpm --cn-anchor false --spatial-match true --cfg 2.3..2.35 --steps 16 --lufs true --fx ghost_ethereal\|daedric_overlord --reverb-mix 0.95..1.05`; use `controllable` + volume-bounded celestial/overlord `--control` for clean cathedral/overlord voices like Meridia/Molag Bal/Mara, OR `--cloning-mode ultimate --ref-mode per_line` when originals carry a continuous spectral drone or leading eerie ghost-wail swell like Ghostly Helgi!) | **Never replace iconic voiced characters with From-Scratch VoiceDesign**, **never enable `--cn-anchor true`** on wet voices, and **ear-test `controllable` vs `ultimate` on ghost voices**: a 1s leading spectral wind/wail swell can blur the opening consonant in `controllable` (`"海尔吉"` → `"哈儿吉"`), whereas `ultimate` + `per_line` aligns past the swell with 100% crisp child diction! |
| **Unvoiced Mods, Silent Protagonists, or Explicit Re-Casting ("Design-Then-Lock")** | `icv_ctl.py design-voice --designer qwen_design --takes 3` → **Ear-Pick (`read_file`)** → `save-designed-voice` → `--ref-mode designed --designed-voice <ID> --engine voxcpm --cfg 2.1 --steps 16` | Use **only** when there is no original voice to preserve or the user explicitly asks to re-cast a robotic/amateur voice. `Qwen3-TTS-12Hz-1.7B-VoiceDesign` sculpts age & vocal grain on a 10–12s mid-register anchor sentence, and `VoxCPM2` 48kHz locks speaker identity across emotional scenes. |
| **Non-Verbal Breaths, Exertions & Death Cries (PCHT / FX)** | **Fish Audio S2 Pro** (`[...]` square-bracket tags ONLY, 4–5 seeded takes, bright speaker ref + exact `ref_text`) | Produces natural athletic efforts, silky inhales/exhales, panting loops, and visceral death cries in the exact speaker timbre where speech-first TTS sounds robotic or produces harsh air-blast pops. **Never use `(...)` parentheses** (S2 Pro speaks them aloud); always ear-pick takes to reject occasional gibberish hallucinations. |

### Why Other Engines Fell Short on Expressive Cross-Lingual Acting (Benchmark Notes)
- **IndexTTS2 (`emo_alpha=1.0`)**: Clean 22kHz Mandarin, but BigVGAN + discrete emotion adapter smooths out bubbly sing-song pitch contours into polite, calm delivery.
- **Qwen3-TTS (`1.7B` + Whisper `ref_text`)**: Crisp articulation, but shifts unique Bosmer/Nordic timbres toward a generic mature Chinese broadcast narrator.
- **CosyVoice3 (`0.5B` `inference_zero_shot` + Whisper `ref_text`)**: Transfers bouncy pitch well, but leaks heavy English phoneme articulation into Mandarin consonants; use `inference_instruct2` (`--control`) or `inference_cross_lingual` instead.

---

## 2. Diagnosing & Fixing What You Hear (`read_file` on `generated_wav`)

### A. Character Lost Their Playfulness / Cheekiness / Signature Vibe (`缺少俏皮感 / 太正经平淡`)
- **Root Cause**:
  1. Isolated timbre reference (`reference_wav_path` without `--control` or `ultimate` mode) deliberately strips dynamic pitch bounce to avoid foreign accent.
  2. Literal fan translations end cheeky remarks with flat periods (`"哇。你真高。"`, `"我真佩服。"`), prompting declarative newsreader intonation.
- **Fix**:
  1. Set speaker `--control` with a **specific, volume-bounded** acting persona (e.g., `"轻巧灵动、带着狡黠笑意与自然俏皮感的年轻少女语气，音量适中自然不喊叫"`), `--cn-anchor false`, `--cfg 2.1`, `--steps 16`.
  2. **CRITICAL**: Always include `"音量适中自然不喊叫"` and avoid `"语调上扬"` when lines start with `"哇！"` / `"哦！"`, otherwise exclamations turn into loud shouting!
  3. Polish stiff Chinese punctuation/particles via `override-text` (`"哇，凯丹，你长得可真高呀！"`, `"我可真佩服你呀！"`).
  4. Check `lines` for sad/angry/breakup scenes on that same speaker and assign scene-specific `--style` overrides so they don't smile during tragedy!

### B. TTS Spoke the Style Prompt Aloud (`把括号里的风格指令读出来了`)
- **Root Cause**: In `VoxCPM2`, `(control)` prefix tags are ONLY interpreted as style instructions when `prompt_cache["mode"] == "reference"` (no continuation cache). `voxcpm/worker.py` now enforces this invariant automatically (styling the anchor instead when `use_cn_anchor=True`). Never manually embed `(风格指令)` inside dialogue `text`!

### C. Emotional Inversion Across Scenes (Smiling During Breakup / Cheerful During Heartbreak)
- **Root Cause**: Using a single upbeat `voice_bank` or playful speaker `--control` across an entire mod that also contains betrayal/grief scenes.
- **Fix**: Keep `--ref-mode auto` AND pass `--style "<Scene-Specific Emotion>"` (e.g. `"克制着委屈与心碎、声音轻柔微颤的低落伤感少女语气"` or `--style ""` for neutral) via `icv_ctl.py override-text` / `regen` on dramatic lines.

### D. Foreign Accent / "Dubbed-Movie Cadence" (`译制片腔调`)
- **Cause**: `--cloning-mode ultimate` on proper nouns, or English-order translationese (`"这里好热，"他说`).
- **Fix**: Use `--cloning-mode controllable` (with `--cn-anchor true` for grounded voices or `--control` for expressive voices) and rewrite dialogue into natural spoken Mandarin order.

### E. Robotic `"呵呵呵"` / `"哈哈哈"` / `"唉"` or Leading/Trailing Real Laughs & Mid-Sentence Coughs
- **Fix**: Listen to `original_wav` via `read_file`!
  1. **Leading chuckle/sigh/cough**: Strip literal onomatopoeia and set `--splice-sec` inside the silence valley before the first English word. **CRITICAL**: Verify no English word precedes the vocalization (`"By *cough* Ysmir's beard"` cannot use `--splice-sec` without leaking `"By"` — render clean spoken Chinese instead).
  2. **Trailing demonic laugh / sob / choke** (e.g., Molag Bal's 4.3s echoing evil laugh at the end of `da10_da10molagbalfinaltopi_000ac992_2`): Strip trailing written laughs and set `--splice-tail-sec <START_SEC>` at the silence valley right after the final English word so the actor's real trailing vocalization is loudness-matched and crossfade-spliced onto the end of the Chinese line.

### F. Reverb-Bearing Voices Sound Too Dry or Drift in Timbre (`带混响角色混响不足、音色偏移`)
- **Root Causes**:
  1. Substituting a From-Scratch Designed Voice instead of cloning the original actor on an already-voiced mod.
  2. Leaving `--cn-anchor true` active on a wet/dark reference (merges `"你好，很高兴认识你，今天天气真不错"` into the prompt cache, pulling timbre & space toward dry conversational speech).
  3. Neural vocoders truncating late (`>250 ms`) reverb tails, or legacy series `asetrate` / short `aecho` comb-filtering the vocal formants.
- **Fix**:
  1. Keep **Original Voice Cloning** (`--ref-mode auto` or `voice_bank`, `--cn-anchor false`, `--spatial-match true`, `--cfg 2.35`, `--steps 14`).
  2. For **un-styled / zero-config** characters with a true sustained Oblivion/spectral ambient drone bed (elevated `p10` & `p25` floor across `>= 1.6s`, e.g. Azura, Wolf Queen Potema), `spatial_match` automatically engages `VoxCPM2` `ultimate` continuation + gentle parallel `afir` Velvet Cathedral tail extension. Explicit persona `--control` or manual `--fx` profiles remain strictly in `controllable` mode so acting instructions are never overridden.
  3. Fine-tune tail richness with `--reverb-mix 1.0..1.35` (parallel convolution bus never alters dry vocal formants!).

---

## 3. TTS-Hostile Chinese Scripting Pitfalls (PCHT & Dialogue)

When writing or polishing Chinese lines for local TTS (especially short combat/event triggers), avoid these empirically verified traps:

| Pitfall | Real-World Failure Example | Clean Fix |
| :--- | :--- | :--- |
| **Leading `呜……` / `嘶……` / `哈啊——`** | Triggers choked squeaky yelps (`ah-uh`) or 2-second pained yawn-groans (`Menu\Sleep Wait\01`). | Replace with clean spoken openers (`哎哟，`/`哎呀，`/`不行……`) or drop the written yawn completely. |
| **Homophones, `l/n` Nasal Drift & Polyphone Typos** | `看箭！` sounds like `看见！`; `旅 (lǚ)` in `旅人`/`旅者`/`旅馆` on warm nasal female voices (e.g. Statue of Mara) nasalizes into `女 (nǚ)` (`女人`/`女者`/`女馆`)!; mod translation typo `令人唏嘘得了` risks reading `dé liǎo` instead of `de le`; sentence-final double `？！` on fierce scolding prompts (`明白吗？！`) triggers a trailing `"切！"` scoff artifact. | Replace `旅人` with `远行者` (`yuǎn xíng zhě`, zero `lǚ/nǚ` phoneme) and `旅馆` with Skyrim-authentic `酒馆`; fix `得了` particle typos to `的了`; simplify sentence-final `？！` to `？` (`明白了吗？`). |
| **Stiff Pseudo-Classical Prose on Deep Bass Voices** | Literary fan translations like `然魔君皆有仇雠。吾之宿敌波耶西亚遣祭司秽之` sound wooden and tongue-twisting on deep Daedric sub-bass voices (Molag Bal). | Polish into authoritative, cadence-rich spoken Daedric Mandarin (`但魔神也有宿敌。我的死对头波耶西亚派祭司玷污了它……`) while keeping 100% lore fidelity. |
| **Literal Onomatopoeia / Singing** | `阿嚏！`, `咻。`, `啦啦啦` are read flatly as literal words instead of sneezes/arrows/humming. | Rewrite into vivid spoken imagery (`就是冻得鼻子红通通的`), crisp action cues (`放箭！`/`去吧！`), or delegate pure breaths to Fish S2 Pro. |
| **Mid-Word Ellipsis / Stutter** | `走……开！` or `还、还没完！` breaks prosody or produces pure hiss + grunt. | Write clean unbroken words (`走开！`, `还没完！`) and convey fatigue via control prompt + breath ref. |
| **Gameplay-Context Immersion Breaks** | `早呀！` at midnight, `天亮了再说` during daytime Wait, `最后一根开锁器了` with 50 lockpicks, `看剑！` with a warhammer, or modern `拜拜` in medieval Skyrim. | Keep universal event lines time-agnostic, weapon-agnostic, inventory-agnostic, and medieval-fantasy appropriate (`近来可好呀？`, `养足精神再出发`, `先走一步，保重呀。`). |

---

## 4. Broadcast Loudness Mastering & Soft-Breath Guard (PCHT / Sound FX)

Standard spoken/combat clips in PCHT should match the reference pack's per-category active-speech RMS so the player hears consistent volume across Combat, Greeting, Magic, and Menu:

1. **Spoken & Combat Chain**: Zero-phase 65 Hz HPF → pre-normalize active RMS (`0.14`) → soft speech compressor (`thresh=-17 dBFS`, `ratio=2.1:1`, `knee=6 dB`, `8 ms` attack / `110 ms` release) → scale to category active-RMS target (`~94%` of reference, capped at `0.225`; whispers like Sneak/Lockpicking at `~85%`, capped at `0.185`) → 5 ms lookahead brickwall limiter (`0.945` / `-0.49 dBFS`, **zero clipping**) → smooth edge fades (`8 ms` in, `18 ms` out).
2. **CRITICAL Soft-Breath & Sprint Guard**: **Never** push quiet pure-breath clips (`Breath\Sprint`, `Eagle Eye Enter/Exit`, `Attack Ranged` soft exhale) through heavy speech compression or loud spoken RMS targets — doing so amplifies noise floors and turns silky breaths into harsh `PFFFSHH` mic-pop wind blasts!
   - `Breath\Sprint`: Linear-scale cleanly to **`~0.015` RMS** (must stay subtle during continuous sprinting).
   - Pure soft breaths (`Eagle Eye Enter/Exit`, bow-release exhale): HPF + **linear scaling only** to **`0.080–0.115` active RMS** (`peak <= 0.72`) with generous fades (`25 ms` in, `45 ms` out).
