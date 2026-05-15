# Immersive Chinese Voice Project (Skyrim SE/AE)

这是一个自动化工具包，旨在将《上古卷轴5：天际》(Skyrim SE/AE) 及其 Mod 中的英文语音替换为高质量的 AI 中文语音。
本发行版通过 **MO2 Web UI** 直接扫描你的 MO2 整合，自动完成语音合成 (TTS)、口型生成 (LIP) 与封包 (.fuz)。

---

## 🌐 快速开始 / Quick Start

**模型权重已随发布包内置 (~9.2 GB)，首次生成无需下载。**

1. 解压发布包到任意目录（任何盘符均可）。
2. 双击 **`install_dependencies.bat`** → 选择网络环境 (1=国内/2=国际) → 选择引擎 `4` (VoxCPM2)。
   *首次运行会下载 PyTorch CUDA 包 (~2 GB)，请耐心等待。*
3. 双击 **`run_web_ui.bat`** → 浏览器自动打开 `http://127.0.0.1:5000`。
4. 在网页中填入 MO2 安装路径和 LazyVoiceFinder CSV → 扫描 → 选择 Mod → 开始生成。
5. 完成后，输出 Mod 出现在 `<MO2 路径>\mods\ChineseVoicePack_Auto\`，在 MO2 中启用即可。

详细操作清单见根目录下的 **`WALKTHROUGH.md`**。

---

## 🧰 系统要求 / Requirements

| 项目 | 说明 |
|------|------|
| 操作系统 | Windows 10/11 64-bit |
| 显卡 | NVIDIA, ≥8 GB VRAM (推荐 12 GB+)，需安装最新驱动 |
| 系统 Python | 3.10 或 3.11 (用于引导 uv 安装；项目内部独立环境由 uv 管理) |
| 运行时库 | Visual C++ Redistributable (https://aka.ms/vs/17/release/vc_redist.x64.exe) |
| MO2 | 已安装并配置好至少一个 Skyrim SE/AE Profile |
| LazyVoiceFinder | 用于导出 MO2 整合的语音清单 CSV |
| FFmpeg | 已内置 (`ffmpeg/bin/ffmpeg.exe`)，无需额外安装 |

---

## 🌐 Web UI 操作流程 / Workflow

1. **配置**：填入 MO2 路径与 LazyVoiceFinder CSV，点击 Scan。
2. **选择 Mod**：从 "loose audio" / "BSA-only" 列表中勾选要翻译的 Mod。Coverage 角标显示该 Mod 的 CSV 命中率。
3. **审查语音文件**：自动跳过纯语气词/动作声（如 Hahaha、Sigh）。点击 ▶ 试听原版，按需手动调整 Skip 复选框。
4. **开始生成**：实时显示进度、ETA 与日志。可随时 Pause/Close，下次启动时点 "Continue" 续传。
5. **完成**：输出 Mod 落到 MO2 的 `mods\ChineseVoicePack_Auto\`，并附带 `meta.ini` 与会话状态文件。

---

## 🛡️ 过滤逻辑与自定义控制 (Filtering)

Web UI 已内置自动过滤；如需进一步控制，按以下方式介入：

### 1. 自动过滤
- 工具检查每条对白的英文文本。如果整行只有 "Hahaha"、"Hmm"、"Sigh" 等语气词或纯动作描述，会自动标记为 **Skipped**，原声直接保留。
- 在 "Review voice files" 步骤中，勾选/取消 Skip 即可手动覆盖判断。

### 2. 强制生成白名单 - `Input/Whitelist.csv`
如果某个重要文件被自动过滤跳过，但你想强制生成中文语音：
1. 打开 `Input/Whitelist.csv`。
2. 填入对应文件的 **FileName**、**VoiceType**、**Plugin** (LazyVoiceFinder 导出中可查到)。
3. 重新启动 Web UI 并扫描，该文件会被强制纳入生成队列。

### 3. 修改源码 (高级用户)
- `filter_logic.py` — `is_invalid_text(text)` 函数定义无效语气词的正则规则。
- `whitelist_logic.py` — 白名单加载与匹配逻辑。

---

## 📂 目录结构 (发行版本) / Layout

| 路径 | 说明 |
|------|------|
| `web_ui.py`, `mo2_pipeline.py`, `mo2_integration/` | Web UI 与 MO2 集成核心 |
| `web_ui/` | 前端 HTML/JS/CSS |
| `tts_engine.py`, `voxcpm/` | TTS 引擎抽象层 + VoxCPM2 worker (含 `hf_cache/` 内置模型) |
| `utils.py`, `yakitori_pack.py`, `filter_logic.py`, `whitelist_logic.py` | 共享工具 |
| `Tools/Runalip/`, `Tools/BSArch/`, `Tools/7-Zip/` | 第三方命令行工具 |
| `ffmpeg/`, `YakitoriAudioConverter/` | 音频格式转换 |
| `Input/Whitelist.csv` | 强制生成白名单 (默认空模板) |
| `install_dependencies.bat`, `run_web_ui.bat` | 安装与启动入口 |
| `WALKTHROUGH.md`, `RELEASE_NOTE.txt` | 操作清单与发行说明 |

---

## ⚠️ 常见问题 (FAQ)

**Q: 浏览器打不开 / 没有自动跳转 http://127.0.0.1:5000?**
A: 检查命令行窗口是否有报错。手动在浏览器输入 http://127.0.0.1:5000 也可以。如果端口被占用，关闭其他占用 5000 端口的程序后重试。

**Q: 安装时提示 `DLL load failed` 或 `_kaldifst` 相关错误?**
A: 99% 是缺少 Visual C++ Redistributable。下载并安装 https://aka.ms/vs/17/release/vc_redist.x64.exe ，重启电脑后再试。详见 `README_DLL错误解决方案.txt`。

**Q: PyTorch / CUDA 包下载超时?**
A: 重新运行 `install_dependencies.bat` 并选 `1` (中国大陆模式)。这会启用清华 pip 镜像加速。

**Q: 模型在哪里？我的硬盘空间够不够?**
A: VoxCPM2 模型已内置于 `voxcpm/hf_cache/` (~9.2 GB)。Python 虚拟环境另需约 5 GB；建议至少预留 20 GB 可用空间。

**Q: 生成出的中文语音有英文口音 / 语速不对?**
A: VoxCPM2 在跨语言克隆 (英→中) 上效果最佳。如发现某些角色语速明显不合，可在 `filter_logic.py` 自行调整或在 Web UI 中手动 Skip 该文件并保留原声。

**Q: 如何重置环境 / 重新安装?**
A: 删除 `.venv/` 与 `voxcpm/.venv/` 目录后重新运行 `install_dependencies.bat`。模型权重 `voxcpm/hf_cache/` 不要删除，否则需要重新下载。

---

## Credits

- **VoxCPM2** (OpenBMB) — 多语言语音克隆模型
- **Faster-Whisper** — 语音识别 (FX 检测)
- **Runalip** — Skyrim 口型生成
- **Yakitori Audio Converter** — XWM/FUZ 封包
- **BSArch** (xEdit) — BSA 提取
- **Mod Organizer 2** — Mod 管理框架
- **uv** — Python 包管理
