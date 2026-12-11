# Immersive Chinese Voice

[![Release](https://img.shields.io/github/v/release/bensenx/ImmersiveChineseVoice?label=release)](https://github.com/bensenx/ImmersiveChineseVoice/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/bensenx/ImmersiveChineseVoice/total)](https://github.com/bensenx/ImmersiveChineseVoice/releases)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue)](https://github.com/bensenx/ImmersiveChineseVoice/releases)
[![License](https://img.shields.io/badge/license-MIT-green)](#license)

> **Skyrim SE/AE local AI Chinese voiceover workbench — unified Web UI, MO2 integration, and optional Antigravity AI Voice Director.**
> 为《上古卷轴 5：天际》(Skyrim SE/AE) 及各类 Mod 自动生成本地 AI 中文配音的一体化工作台，深度集成 Mod Organizer 2，支持手动 Web UI 与 Antigravity 多模态自动执导双工作流。

| | |
|---|---|
| 📥 **Download** | [Latest release (.7z / .zip)](https://github.com/bensenx/ImmersiveChineseVoice/releases/latest) |
| 📖 **Walkthrough** | [`WALKTHROUGH.md`](WALKTHROUGH.md) |
| 🎬 **AI Director Skill** | [`.agents/skills/skyrim-voice-director/SKILL.md`](.agents/skills/skyrim-voice-director/SKILL.md) |
| 🪲 **Issues** | [GitHub Issues](https://github.com/bensenx/ImmersiveChineseVoice/issues) |
| 💬 **Discussions** | [GitHub Discussions](https://github.com/bensenx/ImmersiveChineseVoice/discussions) |

---

## ✨ What it does / 核心能力

Scans your **MO2** instance (both loose files and `.bsa` archives), parses `.esp`/`.esm`/`.esl` + `.ILSTRINGS` directly (or enriches with an optional **LazyVoiceFinder** CSV), clones each speaker's voice locally, generates Skyrim `.lip` lip-sync via Runalip with Skyrim polyphone disambiguation, applies acoustic FX matching (loudness, helmet/ghost/daedra filters, ambient `sound/fx` bed remixing), and outputs directly into `<MO2>/mods/ChineseVoicePack_Auto/` or exports a shareable `.7z` mod package.

通过离线可用的 **Web UI** 一站式扫描你的 MO2 整合包（自动处理松散文件与 BSA 归档冲突），支持**免 CSV 直接解析汉化 ESP / ILSTRINGS**，同时完整支持 **DBVO（主角配音）**、**`sound/fx` 环境混音台词**、**无原声 Mod 配音工坊 (Voice Studio)**、**按角色音色实验室 (Voice Lab) 实时试听调参**、**QA 异常检测重制** 与 **一键导出 `.7z` 发布包**。100% 语音均由本地模型合成，无需任何云端 API 费用。

## 🆕 v4.1 Highlights / 本次升级亮点

- **🛡️ Zero-Deadlock 4-Tier Bootstrap Installer / 零卡死四级回退安装向导 (`v4.1.0`)** — Bundles portable `Tools/uv/uv.exe` out of the box, prioritizes offline reuse of existing local Python 3.11 / root `.venv` interpreters, adds an explicit `[3] Skip standalone Python download` mode, cascades across 4 Python mirrors (`NJU astral-sh` → `Alibaba npmmirror` → `Astral Cloudflare` → `GitHub Direct` for VPN users), enforces `--python ".venv\Scripts\python.exe"` isolation, and eliminates cross-drive hardlink warnings (`UV_LINK_MODE=copy`).
- **🌊 48 kHz Velvet Convolution Reverb & 35 ms Prefix Splice / 神魔长混响丝绒卷积与前导气口无损拼接 (`v4.1.0`)** — Automatically detects wet/reverberant spatial recordings (Daedric Lords, deities, undead crypts — even on generic `VoiceType`s), disables dry Mandarin anchor dilution, switches continuous ambient-drone voices to `VoxCPM2` Ultimate latent cloning, applies zero-pitch-shift 48 kHz parallel Velvet impulse-response convolution (`afir`), and preserves leading English laughs/sighs/`Shh!` breaths via energy-valley detection + 35 ms equal-power `cos²` crossfade.
- **🎨 Voice Design ("Design-Then-Lock") & Interactive Showcase Export / 无配音模组从零铸声与离线对比网页 (`v4.1.0`)** — Integrates `Qwen3-TTS-12Hz-1.7B-VoiceDesign` to cast 10s master character seeds from text descriptions for unvoiced mods (locked into `DesignedVoiceStore` for consistent `VoxCPM2` batch acting), automatic pre-TTS Chinese script trap diagnostics (e.g. `He, he, he.` mistranslations & 4-char homophone slurring), and 1-click standalone CN/EN comparison HTML showcase export (`comparison_page.py`).
- **🌐 Unified Offline Web UI + Direct ESP Parser / 离线一体化 Web UI 与免 CSV 直读** — System Doctor check, pure-Python `.esp`/`.esm`/`.esl` + `.ILSTRINGS` + `DSD` binary parser (zero manual CSV export required), DBVO & `sound/fx` support, Voice Lab live A/B auditioning, Voice Studio, QA outlier inspector, and `.7z` mod packager.
- **🎬 Antigravity Multimodal Voice Director / AI 语音导演 Skill（可选）** — Includes `.agents/skills/skyrim-voice-director/SKILL.md` + `icv_ctl.py` JSON CLI sharing state with Web UI for automated multimodal `.wav` ear-auditing and tuning.

## 🚀 Quick Start / 快速开始

1. **Extract** the release archive anywhere on disk (avoid paths with non-ASCII symbols if possible, though supported).
2. Run **`install_dependencies.bat`** — choose network (`1` China ModelScope/HF-Mirror / `2` HuggingFace official), then select one or more engines (e.g. `4` for VoxCPM2, `1,4` for IndexTTS2 + VoxCPM2, or `5` for lightweight CosyVoice3-0.5B).
3. Run **`run_web_ui.bat`** — automatically opens `http://127.0.0.1:5000` (auto-picks a free port if 5000 is busy).
4. Set your **MO2 Path** (leave CSV empty to parse Chinese `.esp` / `.ILSTRINGS` directly, or optionally specify a LazyVoiceFinder CSV), review/tune speakers in **Voice Lab**, and click **开始生成 / Start Generation**.

> 💡 **Using with Antigravity (Optional)**: Open this project folder in Antigravity and ask the agent to *"use skyrim-voice-director to scan my MO2 mods, tune key NPC voices, and generate the Chinese voice pack"*.

Full step-by-step guide in [`WALKTHROUGH.md`](WALKTHROUGH.md).

## 🧰 System Requirements / 系统要求

| | |
|---|---|
| OS / 操作系统 | Windows 10/11 64-bit (Build 17763+) |
| GPU / 显卡 | NVIDIA GPU with CUDA (**≥ 4 GB VRAM** with CosyVoice3-0.5B, **≥ 6 GB** IndexTTS2, **≥ 8 GB** VoxCPM2) |
| Disk / 硬盘 | ~15–25 GB free (engine venv + weights + workspace) |
| Python | Bundled `Tools/uv/uv.exe` in portable package, or Python 3.10–3.11 |
| Runtime / 运行时 | [Visual C++ Redistributable x64](https://aka.ms/vs/17/release/vc_redist.x64.exe) |
| MO2 | Configured Skyrim SE/AE instance |

## 🎛 Supported Engines / 本地引擎矩阵

| Engine | VRAM | Model Size | Cross-lingual EN→CN | Highlights |
|---|---|---|---|---|
| **VoxCPM2** *(recommended)* | ~8 GB | ~9 GB | ★★★★★ | 48 kHz native output, `cfg_value` timbre/style slider, Mandarin anchor, ZipEnhancer denoising |
| **IndexTTS2** *(primary)* | ~6 GB | ~6 GB | ★★★★☆ | Explicit 8D emotion vector / emotion text control, natural Chinese prosody, FP16 low-VRAM friendly |
| **Fun-CosyVoice3-0.5B** *(lightweight)* | ~3.5 GB | ~2 GB | ★★★★☆ | Fast inference on 4–6 GB GPUs, trained on 1M hours speech, supports natural-language instruct control |
| **Qwen3-TTS** | ~8 GB | ~3.5 GB | ★★★★☆ | Clean reference-transcript cross-lingual voice cloning |

*(Legacy `fish` engine adapter remains supported in backend CLI/API for A/B testing, though not recommended for EN→CN due to cross-lingual prosody carryover.)*

## 📂 Project Layout / 仓库结构

```
web_ui.py, mo2_pipeline.py     — Unified Flask/SocketIO backend + 4-stage MO2/ESP/DBVO/FX pipeline
web_ui/                        — Offline-ready HTML / JS / CSS + vendor Socket.IO + bilingual i18n.json
icv_ctl.py                     — Structured JSON CLI sharing state with Web UI (for AI agents & automation)
.agents/skills/                — Antigravity workspace skill (skyrim-voice-director) & tuning playbook
mo2_integration/               — MO2 ini/modlist parser, BSA extractor, direct ESP/ILSTRINGS parser, 3-tuple sidecars
voice_profiles.py              — Per-VoiceType cloning parameters + Skyrim Chinese polyphone table
audio_fx.py                    — Acoustic analysis, LUFS loudness matching, helmet/ghost/daedra DSP, ambient FX remix
tts_engine.py                  — Thread-safe subprocess JSON engine abstraction
voxcpm/, index-tts/, cosyvoice/, qwen-tts/ — Isolated per-engine subprocess workers
download_models.py             — ModelScope + HuggingFace unified downloader
scripts/build_release.py       — Deterministic GitHub & Baidu Netdisk release stager and verifier
```

## 📦 Building Release Packages / 打包分发

```powershell
# Slim GitHub release (.7z + .zip, downloads weights via install_dependencies.bat)
uv run python scripts/build_release.py --target github

# Portable Baidu Netdisk package (bundles Tools/uv + optional pre-seeded weights)
uv run python scripts/build_release.py --target netdisk
```

## 📜 License & Credits

MIT License for the code in this repository. Bundled third-party tools (`Runalip` by Perchik71, `BSArch` by xEdit team, `7-Zip`, `FFmpeg`, `xWMAEncode`, `BmlFuzEncode`) and downloaded open-source voice models (`VoxCPM2` by OpenBMB, `IndexTTS2` by IndexTeam, `Fun-CosyVoice3` by FunAudioLLM, `Qwen3-TTS` by Alibaba Qwen) remain under their respective upstream licenses.
