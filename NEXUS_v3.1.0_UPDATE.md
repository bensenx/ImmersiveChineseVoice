# Immersive Chinese Voice (Web UI) — v3.1.0 Update

> 一键安装的 Skyrim SE/AE 中文 AI 配音工具包，现支持多引擎选择与中文界面。
> One-click installer for Skyrim SE/AE Chinese AI voice mod, now with multi-engine choice and a Chinese UI.

---

## 🆕 What's New in v3.1.0 / 本次更新亮点

- **📦 安装包瘦身约 90% / ~90% smaller download.** 模型权重不再打包进发布版,改为在 `install_dependencies.bat` 阶段按需下载。原 6.9 GB → 现 _<新文件大小见下方表格>_。
- **🎛 引擎自选(支持多选)/ Choose your TTS engine(s) at install.** 安装时可勾选 IndexTTS2 / Qwen3-TTS / Fish Speech S2 / VoxCPM2(逗号分隔,例如 `1,4`);Web UI 中也能在已安装的引擎之间随时切换。
- **🌏 全中文界面 + 内嵌操作说明 / Chinese UI with inline guidance.** 默认中文,右上角一键切换 EN。每个步骤都加了"字段说明 / 常见错误 / 阶段图例"等行内提示,即使不读 README 也能跑通。

---

## 📥 安装包对比 / Download Size Comparison

| 发布 / Release | 7z | zip | 备注 / Note |
|---|---|---|---|
| v3.0.1 | 6.9 GB | 7.7 GB | 内置 VoxCPM2 模型(~9 GB) |
| **v3.1.0** | **228 MB** | **312 MB** | 模型于安装时按需下载(~97% 体积削减) |

> 首次安装时,`install_dependencies.bat` 会自动下载你选中的引擎的模型权重(VoxCPM2 ≈ 9 GB / IndexTTS2 ≈ 1.5 GB + 依赖 / Qwen ≈ 2 GB / Fish ≈ 11 GB)。国内用户已内置 `hf-mirror.com` 镜像选项。

---

## ⬆️ v3.0.1 用户升级须知 / Upgrade Guide for v3.0.1 Users

1. 解压 v3.1.0 到一个**新目录**(不要覆盖旧的)。
2. 把旧版的 `Input/Whitelist.csv`、`Output_CN/Special.csv`(自定义黑白名单)拷贝到新目录的同名路径。
3. 旧的 `voxcpm/hf_cache/` 也可以直接复制到新目录的相同位置,这样就跳过 9 GB 重新下载。如不复制,首次安装时会自动下载。
4. 在新目录运行 `install_dependencies.bat`。

### English

1. Extract v3.1.0 to a **new folder** (don't overwrite the old install).
2. Copy `Input/Whitelist.csv` and `Output_CN/Special.csv` from the old install if you customized them.
3. You can also copy the old `voxcpm/hf_cache/` to the new install to skip the 9 GB re-download. Otherwise the installer will fetch it.
4. Run `install_dependencies.bat` in the new folder.

---

## 🌐 首次安装的网络要求 / First-Run Network Requirements

模型在首次安装时下载,需要约 **6–10 GB 网络流量**(视所选引擎而定)。

- **国内用户 / China users**: 安装脚本第一步选择 `[1] 中国大陆`,后续模型权重自动走 `hf-mirror.com` 加速。
- **海外用户 / International**: 选择 `[2] International`,直接走 HuggingFace 官方源。
- 网络不稳定可以在安装时回答 `n` 跳过下载,首次生成语音时会自动重试。

---

## 🎛 引擎速查表 / Engine Quick-Pick

| 引擎 / Engine | 显存 / VRAM | 模型大小 / Model | 中文质量 / Quality | 推荐场景 / Best for |
|---|---|---|---|---|
| **VoxCPM2** | ~8 GB | ~9 GB | ★★★★★ | **新手首选**;声音克隆稳定,跨语言效果最好 |
| **IndexTTS2** | ~6 GB | ~6 GB | ★★★★☆ | 显存吃紧的玩家;原生中文 TTS |
| **Qwen3-TTS** | ~8 GB | ~2 GB | ★★★★☆ | 想要更小的模型下载量 |
| **Fish Speech S2** | ~12–24 GB | ~11 GB | ★★★☆☆ | **不推荐**用于英→中跨语言克隆(译制片腔调) |

> 多个引擎可以一起装(例如 `1,4` 同时装 IndexTTS2 + VoxCPM2),Web UI 中随时切换。

---

## ⚠️ 已知限制 / Known Limitations

- **IndexTTS2** 仍需要单独 `git clone` `index-tts/` 仓库到根目录后再运行 `install_dependencies.bat`;本次发布只处理它的 HuggingFace 前置依赖(w2v-bert / MaskGCT / campplus),主模型 checkpoint 需手动放置。
- 切换引擎不会迁移已生成的语音文件,只影响后续新生成或重新生成的语音。
- 引擎切换需要在下一次"开始生成"或"重新生成"时才生效;运行中不能热切换。

---

## 📝 更新日志 / Changelog

完整变更见 GitHub Release: <https://github.com/xiebenshuai/ImmersiveChineseVoice/releases/tag/v3.1.0>

源代码: <https://github.com/xiebenshuai/ImmersiveChineseVoice>

---

## 🙏 鸣谢 / Credits

- **VoxCPM2** by OpenBMB — <https://huggingface.co/openbmb/VoxCPM2>
- **IndexTTS2** by IndexTeam — <https://github.com/index-tts/index-tts>
- **Qwen3-TTS** by Alibaba — <https://huggingface.co/Qwen>
- **Fish Speech S2** by FishAudio — <https://github.com/fishaudio/fish-speech>
- **LazyVoiceFinder** Skyrim mod — 提供中英文对照表 / for the EN↔CN dialogue lookup
- **Runalip** by Perchik71 — Skyrim LIP 文件生成 / lip-sync file generation
