# Immersive Chinese Voice

## 本地配音导演 · 4.5

首次使用请先运行 `install_dependencies.bat`，安装需要的语音引擎和权重。本体包不含模型。使用「全量中文转写」前，可运行 `install_qa_model.bat`，约 1.6 GB，已缓存则跳过。已有本地模型时，可将 `ICV_QA_MODEL` 指向完整的 faster-whisper 模型目录。启动工坊后在「预览与质检」复核旧包。无需单独启动 Agent。

VoxCPM2 的 [官方使用指南](https://voxcpm.readthedocs.io/zh-cn/latest/usage_guide.html)列出模型默认 10 步。工坊的「沿用」保留现有设置，具体步数可因角色和入口而异。切换进程不改变步数。

1. 运行 `run_web_ui.bat`，选好 MO2 目录，进入「已生成语音预览」。新批次自动回听本轮成品。旧包点「全量中文转写」，按角色、场景或风险筛选。点异常时间跳转，空格播放，A 原声、B 当前中配、C 第一版候选，上下键换句。隐藏字幕可盲听。
2. 在「角色参考、音高与混响」中，挑无拼接、台词准确、0.6–16 秒的中配，绑定固定音色及平静、喜悦、愤怒、恐惧或悲伤样本。绑定会立即更新该插件下该角色的配方。VoxCPM 用情绪样本和对应原文进行续写，续写时不读风格指令。IndexTTS2 使用独立情绪提示。仅支持单参考的引擎会改用情绪样本。音高边界只做检查，年龄和音色描述是表演提示。
3. 「声纹与音高」按插件和角色分组。至少四句才比较声纹，每句与其余句的平均声纹作余弦比较。跳过拼接句。换版、增删台词后重新检查。需本地 IndexTTS2 环境及 CAMPPlus 权重。中文回听需要本地 faster-whisper large-v3-turbo。疑似漏字、专名、长停顿和音色偏移都需要试听确认。
4. 朗读稿、字幕、全局同音替换和口型拼音单独保存或计算。句首、句尾切点取自原声音轨。仅在勾选缩短候选尾静音时，才会对无句尾拼接且尾静音至少 0.8 秒的台词保留约 0.35 秒尾静音，并在此后生成口型。保存返工稿后可批量出候选，或单句生成 1–3 版。生成候选保留已装语音，采用后可切回历史版本。通过当前版后可按审核状态导出。归档在临时目录校验后替换。
5. 批量生成默认按台词缓存干声。仅改后期时，合成输入相同的台词可直接重混。跨台词复用需在角色中开启。单句重制、候选和实验室试听始终重新合成。前台预计时间来自本机完整批次，运行时随最近 12–50 句校准。首次运行暂无估算。多进程会增加显存占用，建议先选自动。
6. 模型权重、`Temp/director` 的解码和推理缓存、`VoicePackStorage` 的参考音色及历史版本均保留在本机。迁移工作区请备份角色库、复核记录及输出目录元数据。复核记录按输出绝对路径隔离。缓存可在停止任务后清理。旧清单缺少的指纹在下次实际生成时补齐。

### 批量进程和步数

[查看 2026-12-12 的实测数据与样本限制](docs/batch-tuning-2026-12-12.md)

在「环境与引擎」选择自动进程。MO2 和新台词工坊会在启动前重读首个可见 NVIDIA 设备的空闲显存。若有实测数据，调度器按预计完成时间选进程，5% 以内优先少开进程。手动并发也受空闲显存和待办数限制。混合引擎、12 句以内的队列或未能读取显存时，自动模式使用单进程。低于单进程建议值时会提示风险，单进程仍可能耗尽显存。运行过程中不会强制切换已选声线的引擎。

| 引擎 | 单进程建议空闲 | 双进程建议空闲 | 三进程建议空闲 | 36 句建议 |
|---|---:|---:|---:|---|
| VoxCPM2 | 9.5 GiB | 18.5 GiB | 26 GiB | 优先自动选择进程，步数先沿用角色配方 |
| CosyVoice3 | 4.5 GiB | 8.5 GiB | 12 GiB | 在显存预算内按实测选择，最多三进程 |

表中阈值由 RTX 5090 上 17 种声线、36 句实测峰值推算，含额外余量。CosyVoice3 数据来自 GPU 主模型和 CPU 语音分词器。其他显卡、后台程序、长台词和推理环境都会影响结果。当前设备的额外用量峰值乘 1.10 再加 512 MiB 若更高，会优先采用较高值。没有实测时，自动模式下不足 24 句用一个进程，更大批次最多两个进程。

步数默认沿用角色配方或工坊设置。选择数字后会持续应用到 VoxCPM 批量任务。切回「沿用」即可恢复原来的配方。步数变化会重新判定是否需要生成，只改进程数可继续复用同一成品。命令行在 `icv_ctl.py generate` 的原参数后追加 `--gpu-workers 0 --batch-steps 10`。CosyVoice3 不使用此步数参数。

### 在自己的机器上复测

关闭其他占用显存的任务，按预算删减下方的进程数。基准会复制语音包到 `Temp/director-bench`，从本机可读的英文原声选取长短不同的台词，逐组重新合成、生成口型、封装并校验。计时包含冷启动和封装，离线中文转写另计。重复种子有助于同句对比，仍可能有个别样本差异。

```powershell
uv run icv_ctl.py qa --mo2 "<MO2>" --analyse --asr --voiceprint --top 0
uv run scripts/benchmark_director.py --pack "<MO2>/mods/ChineseVoicePack_Auto" --steps 8 10 12 --workers 1 2 3 --count 36 --asr --seed 20261212 --calibrate
uv run scripts/benchmark_director.py --pack "<MO2>/mods/ChineseVoicePack_Auto" --engine cosyvoice3 --workers 1 2 3 --count 36 --asr --calibrate
uv run scripts/benchmark_report.py "<VoxCPM基准目录>" --compare "<CosyVoice3基准目录>" --timbre
```

`--calibrate` 只将完整、未命中干声缓存且每组至少 12 句的计时写入 `Temp/director/batch-calibration.json`。每张显卡、每种配置保留最近五次。只复测某一句可用 `--only-key 插件名/声线/文件主名`。混响对照使用 `--room-key`，共用一次干声，试听页用 `--room` 加入混响目录。

打开第一组基准下的 `listening/index.html` 对照原包与新配音。`--timbre` 额外加入英文原声和本地 CAMPPlus 声纹相似度，需本机 IndexTTS2 环境和权重。显存每约半秒抽样，页面只对有一至三进程完整实测的组合提供显存试算。转写提示和声纹仅供复核。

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

## v4.1 Highlights / 历史版本亮点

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
