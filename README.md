# Immersive Chinese Voice

[![Release](https://img.shields.io/github/v/release/bensenx/ImmersiveChineseVoice?label=release)](https://github.com/bensenx/ImmersiveChineseVoice/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/bensenx/ImmersiveChineseVoice/total)](https://github.com/bensenx/ImmersiveChineseVoice/releases)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue)](https://github.com/bensenx/ImmersiveChineseVoice/releases)
[![License](https://img.shields.io/badge/license-MIT-green)](#license)

> **Skyrim SE/AE Chinese AI voice toolkit — one-click installer with MO2 integration.**
> 为《上古卷轴 5：天际》(Skyrim SE/AE) 自动生成 AI 中文配音的一键工具,深度集成 Mod Organizer 2。

| | |
|---|---|
| 📥 **Download** | [Latest release (.7z 228 MB / .zip 312 MB)](https://github.com/bensenx/ImmersiveChineseVoice/releases/latest) |
| 📖 **Walkthrough** | [`WALKTHROUGH.md`](WALKTHROUGH.md) |
| 🪲 **Issues** | [GitHub Issues](https://github.com/bensenx/ImmersiveChineseVoice/issues) |
| 💬 **Discussions** | [GitHub Discussions](https://github.com/bensenx/ImmersiveChineseVoice/discussions) |

---

## ✨ What it does

Scans your **MO2** instance, picks up every English `.fuz` / `.wav` voice file with a matching Chinese line in a **LazyVoiceFinder** CSV, runs it through a voice-cloning TTS engine to produce a Chinese version, lip-syncs it with Runalip, and drops the rebuilt voice pack into `<MO2>/mods/ChineseVoicePack_Auto/` ready to enable.

通过 Web UI 扫描你的 MO2 整合,把每条有中文对照的英文语音用声音克隆引擎转换成同音色的中文版,自动生成口型 (LIP) 并打包成 `.fuz`,落到 MO2 的 `mods\ChineseVoicePack_Auto\` 里,启用即可。

## 🆕 v3.1.0 highlights / 本次亮点

- **📦 ~97 % smaller download / 安装包瘦身约 90%** — model weights are no longer bundled; the installer downloads only the engine(s) you pick. 6.9 GB → 228 MB.
- **🎛 Multi-engine choice / 引擎自选(支持多选)** — IndexTTS2 / Qwen3-TTS / Fish Speech S2 / VoxCPM2. Comma-list at install (`1,4`), switch live in the Web UI.
- **🌏 Chinese-first bilingual UI / 中文界面 + 行内说明** — default Chinese with one-click `中文 / EN` toggle. Inline help on every step (字段说明、常见错误、阶段图例) so users who skip the README still succeed.

See the full release notes at [releases/v3.1.0](https://github.com/bensenx/ImmersiveChineseVoice/releases/tag/v3.1.0).

## 🚀 Quick Start / 快速开始

1. **Download** the `.7z` or `.zip` from the [latest release](https://github.com/bensenx/ImmersiveChineseVoice/releases/latest) and extract anywhere.
2. Run **`install_dependencies.bat`** — pick your network (`1` China mirror / `2` international), then your engine(s) (e.g. `4` for VoxCPM2, or `1,4` for IndexTTS2 + VoxCPM2). The installer fetches the chosen model weights (~6–10 GB depending on engine).
3. Run **`run_web_ui.bat`** — your browser opens at `http://127.0.0.1:5000`.
4. Fill in your MO2 path + LazyVoiceFinder CSV path, pick mods, hit **开始生成 / Start generation**.

Full step-by-step in [`WALKTHROUGH.md`](WALKTHROUGH.md).

## 🧰 System Requirements / 系统要求

| | |
|---|---|
| OS / 操作系统 | Windows 10/11 64-bit (Build 17763+) |
| GPU / 显卡 | NVIDIA, **≥ 6 GB VRAM** (engine-dependent — see table below) |
| Disk / 硬盘 | ~20 GB free (venv + models + workspace) |
| Python | 3.10 or 3.11 (only to bootstrap `uv`; engines use isolated venvs) |
| Runtime / 运行时 | [Visual C++ Redistributable](https://aka.ms/vs/17/release/vc_redist.x64.exe) |
| MO2 | Configured Skyrim SE/AE profile |
| LazyVoiceFinder | for the EN→CN dialogue CSV |

## 🎛 Supported Engines / 引擎对比

| Engine | VRAM | Model | Cross-lingual EN→CN | Best for |
|---|---|---|---|---|
| **VoxCPM2** (default) | ~8 GB | ~9 GB | ★★★★★ | Newcomers — stable cloning, best cross-lingual quality |
| IndexTTS2 | ~6 GB | ~6 GB | ★★★★☆ | Tight VRAM budgets; native Chinese TTS |
| Qwen3-TTS | ~8 GB | ~2 GB | ★★★★☆ | Smallest model download |
| Fish Speech S2 | ~12–24 GB | ~11 GB | ★★★☆☆ | Same-language cloning (not recommended for EN→CN — "dubbed-movie accent") |

Install multiple side-by-side and switch in the Web UI any time.

## 🧱 How it works / 工作流程

```
LazyVoiceFinder CSV  ──►  MO2 modlist scan  ──►  conflict resolution (load-order)
                                                      │
                                                      ▼
                              ┌── filter (tone words / Special.csv) ──┐
                              │                                       │
        skip → keep English   │                                       ▼
                              │             [ user override via Web UI ]
                              ▼                                       │
                  ┌──────────────────────────┐                         │
                  │  TTS engine subprocess   │ ◄──── selected engine  │
                  │  (voxcpm / qwen / fish / │       per session      │
                  │  indextts2)              │                        │
                  └──────────────────────────┘                        │
                              │                                       │
                              ▼                                       │
                  Chinese WAV (48 kHz) ──► Runalip (.lip) ──► FUZ packer
                              │
                              ▼
                  <MO2>/mods/ChineseVoicePack_Auto/sound/voice/<plugin>/<voice_type>/*.fuz
```

The Web UI runs as a Flask + SocketIO app on `localhost:5000`. The TTS engines run in their own Python venvs and talk to the orchestrator over a stdin/stdout JSON protocol — switching engines doesn't taint your root environment.

## 📂 Project layout / 仓库结构

```
web_ui.py, mo2_pipeline.py     — orchestrator + Flask backend
web_ui/                        — HTML / JS / CSS + i18n.json (132 keys, zh+en)
mo2_integration/               — MO2 ini/modlist parse, BSA extract, coverage, session
tts_engine.py                  — engine abstraction; subprocess workers
voxcpm/, qwen-tts/, fish-speech/, index-tts/   — per-engine worker + venv (model weights downloaded at install time)
download_models.py             — unified HF model-fetch helper (used by installer)
install_dependencies.bat       — multi-select engine setup + model download
run_web_ui.bat                 — launch the Web UI
create_release_package.bat     — build the slim release archive
```

## 🤝 Contributing

Issues and PRs welcome. If you're adding a new TTS engine, the pattern lives in `tts_engine.py` — implement a `TTSEngine` subclass with a stdin/stdout JSON worker, register it in `create_engine()`, add a setup branch to `install_dependencies.bat`, and add a probe entry in `web_ui.py`'s `/api/engines`.

For larger architectural changes, please open a Discussion first so we can talk through it.

## 📜 License

MIT for the code in this repository. Bundled third-party tools (Runalip, BSArch, 7-Zip, FFmpeg, xWMAEncode) ship under their own licenses — see `Tools/*/LICENSE` and the corresponding upstream projects.

Voice models (VoxCPM2, IndexTTS2, Qwen3-TTS, Fish Speech S2) are downloaded from HuggingFace at install time and remain under their original licenses.

## 🙏 Credits

- **VoxCPM2** by [OpenBMB](https://huggingface.co/openbmb/VoxCPM2)
- **IndexTTS2** by [IndexTeam](https://github.com/index-tts/index-tts)
- **Qwen3-TTS** by [Alibaba Qwen](https://huggingface.co/Qwen)
- **Fish Speech S2** by [FishAudio](https://github.com/fishaudio/fish-speech)
- **LazyVoiceFinder** — Skyrim mod providing the EN↔CN dialogue lookup tables
- **Runalip** by Perchik71 — Skyrim FaceFX-based LIP file generator
- **BSArch** (xEdit project) — Skyrim BSA archive extraction
- **Mod Organizer 2** — the mod-management framework this tool builds on top of
- **uv** by Astral — fast Python package manager used to bootstrap engine venvs

---

> 🎮 _Made for the Chinese Skyrim modding community. Bug reports, translations, and engine integrations are welcome._
> 🎮 _为中文 Skyrim Mod 社区而作。欢迎反馈 bug、贡献翻译,或集成新的 TTS 引擎。_
