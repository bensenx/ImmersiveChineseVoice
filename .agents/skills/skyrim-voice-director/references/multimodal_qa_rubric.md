# Multimodal Audio QA Evaluation Rubric

When auditing audition takes (Phase 3) or generated `.fuz` outputs (Phase 5) via `read_file` on decoded `.wav` files, evaluate every listened clip across these **5 concrete dimensions** (1–5 scale, pass threshold ≥ 4.0 overall with NO critical failure):

| Dimension | Critical Failure (Must Fix/Regen) | Target Studio Standard (Score 4–5) |
| :--- | :--- | :--- |
| **1. Intelligibility & Cleanliness** | Alien babble, spoken style/control prompt, spoken stage markup (`括号`/`Alias`), swallowed words, tail noise, or clipping. | Every Chinese character pronounced clearly; clean start/end with zero artifacts or static. |
| **2. Timbre & Texture Fidelity** | Wrong gender/age, shifted to generic broadcast narrator, loud shouting distortion on `"哇！"`, or missing vocal grit/warmth/FX. | Instantly recognizable as the same Skyrim character speaking fluent Chinese; loudness matches original. |
| **3. Chinese Naturalness (去译制腔)** | Heavy English consonant/prosody bleed, unnatural pauses (`怎么了……奥璃`), wrong polyphone, or stiff written translationese (`你真高。`). | Indistinguishable from a native Chinese voice actor performing naturally with idiomatic spoken particles (`呀/嘛/啦`) at comfortable cadence. |
| **4. Persona Vibe & Scene Emotion** | Missing signature personality (e.g., playful Bosmer sounding solemn/flat) OR emotional inversion (smiling through a breakup/betrayal scene). | Captures both the character's signature persona (`俏皮笑腔` / `沉稳沙哑`) on banter AND authentic grief/anger/tenderness on dramatic scenes. |
| **5. Non-Verbal & Splice Seam Quality** | Robotic spoken `"hē hē hē"` / `"ài"`, pure laugh overwritten with TTS, mic-pop wind blasts (`PFFFSHH`), or spliced prefix leaking a chopped English syllable (`"Tou-"`). | Pure laughs/sighs/grunts preserved or generated cleanly via Fish S2 Pro; mixed lines seamlessly crossfade original vocalization into matched-volume Chinese speech. |
| **6. Cross-Category Timbre Cohesion & Gameplay Ergonomics** | Harsh guttural raw English screams (`raaah!`) clashing with a bright Chinese protagonist voice, bloated `3.5s+` combat/menu cues, or time/inventory/weapon immersion breaks (`早呀！` at night, `最后一根开锁器`). | Seamless single-actor timbre across Combat, Breath, Magic, Greeting, and Menu; crisp event-matched durations; context-universal fantasy writing. |

## Empirical Impact of Multimodal Gemini Ear QA (What Numeric Metrics Miss 100%)
1. **Persona Flattening ("Deadpan Cloning")**: A generated clip with `ok=True`, crisp Mandarin, and `-18 dBFS` loudness passes all automated checks while completely stripping a playful character's smiling larynx lift (`笑腔`) and pitch bounce — only A/B listening against `original_wav` catches missing personality!
2. **Shouting vs. Playfulness on Exclamations**: Prompts like `"语调轻快上扬"` sound great on medium sentences but cause TTS to yell harshly on short `"哇！"` lines; ear QA catches this immediately and refines the prompt with `"音量适中自然不喊叫"`.
3. **Spoken Control Prompts**: Misconfigured continuation caches can cause TTS to read style instructions aloud before the line (`ok=True`, normal audio stats) — instantly caught by ear QA and prevented in code.
4. **Silent Model Corruption**: Broken KV-cache masks (`transformers >= 5.x` on CosyVoice3) output normal-length, normal-RMS alien babble while returning `ok=True`.
5. **Scene Emotional Inversion & Micro-Splices**: Automated metrics cannot tell that line #32 is a heartbreaking breakup requiring `--style` override, nor can RMS valleys alone distinguish a two-pulse giggle (`1.02s`) from its first dip (`0.55s`) without leaking `"Touché"`.
6. **Non-Verbal Hallucinations & Air-Blast Pops**: Fish S2 Pro occasionally appends quiet English gibberish syllables after a clean `[sigh]`/`[inhale]`, and over-compressed breaths pass normal RMS checks while sounding like harsh `PFFFSHH` mic pops — only direct ear verification catches both 100% of the time.

## 100%-Coverage Thematic Audition Strip Protocol (Large Voice Packs)

For full-pack audits (e.g., 375-file PCHT packs) where sampling is not enough:
1. **Automated Technical Pre-Screen**: Check format (`44.1 kHz, 16-bit, mono`), missing/extra count vs. template, exact SHA-256 duplicates, sample clipping (`peak >= 0.995`), abrupt head pop (`first 30 ms RMS >= 0.18`), high-frequency hiss ratio (`>= 5.5 kHz energy > 0.22`), noisy floor, excessive duration (`> 2.3 s` on instant combat/magic cues), and loudness deviation vs. reference category.
2. **Pack Thematic Audition Strips**: Concatenate clips by category into 60–90 s WAV strips separated by a subtle category pip tone + `0.35–0.45 s` silence gaps, writing a companion JSON manifest (`rel`, `start`, `end`, `dur`, `flags`, `script`). Listen to **100% of strips** via `read_file` in parallel batches of 3–4 strips.
3. **Candidate & Final Verification Strips**:
   - During candidate picking, lightly preview-normalize candidate strips so takes can be judged fairly on acting/clarity.
   - **After mastering**, build a **Final Verification Strip directly from disk WITHOUT preview normalization** so you ear-verify 100% of modified clips at their **TRUE in-game relative loudness** before syncing to MO2.
