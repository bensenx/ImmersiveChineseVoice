# Changelog

## 4.6.1 - 2026-12-16

- 修复同一 Mod 目录同时包含松散语音和含语音 `.bsa` 时（如《凯耶-Kaidan》《爱的大冒险扩展》等混合型 Mod），扫描和构建清单会丢弃全部 BSA 语音的问题。现自动合并松散与 BSA 语音并按路径去重，同名时松散文件优先。
- 修复 BSA 路径含前导/尾随斜杠时漏扫，以及多 BSA Mod 中个别归档无法快速读取头表时未回退 `BSArch` 列表的问题。
- 修复 Dynamic String Distributor（DSD）多句回复（`INFO NAM1`）从 0 开始编号时第 2 句覆盖第 1 句的问题，并兼容 `0xFE` 轻插件 FormID。编号方式按每条对话单独判断，不影响同一文件中的其他台词。

## 4.6.0 - 2026-12-16

- 台词按游戏的插件加载顺序取用，与游戏内字幕一致。此前按 MO2 左侧的 Mod 顺序合并，排在后面的补丁可能被忽略。受影响的台词会在下次批量配音时重做，其余保持不变。
- 同一插件有多份字幕（Strings 或 BSA）时，改为采用优先级最高的 Mod。MO2 的 overwrite 目录也会读取。
- 点击「扫描」总会重新读取已启用的 Mod，新增或更换的语音无需重启即可看到。
- 在审阅清单中取消「跳过」后会正确保存，并从 Special.csv 移除对应标记。撤销选择只收回工坊自己写入的内容，手工填写的 Special.csv 和 Whitelist.csv 条目保持原样。
- 批量配音、试音、单句重制、复核、口型修复和命令行共用一把任务锁，不再同时抢占显卡。程序意外退出后自动解锁。批量配音期间仍可通过或标记台词。
- 准备清单时按下的暂停会生效。终止会等当前台词封包后结束，不再留下旧进度。恢复上次未封包的台词时也能及时暂停。刷新页面可回到正在运行的任务，在其他窗口放弃旧进度不会终止它。
- 模型下载中断后不再显示为已安装，重新运行安装程序会补齐缺失文件，包括 IndexTTS2 的辅助模型。CosyVoice3 的残缺目录不再挡住完整的缓存。
- 「仅导出已通过」会逐条核对文件，通过后又被重新生成的语音不会混入，并提示需要复核的数量。
- 工坊任务因忙碌被拒绝时，不再覆盖正在使用的参考音色。
- 复核大型语音包时，通过一条台词不再重新读取全部文件。
- 启动时清理最旧的音频缓存，已生成的语音和复核版本不受影响。

## 4.5.1 - 2026-12-15

建议所有 4.5.0 用户升级。已完成的配音会保留，无需重新生成。

- 修复暂停后继续时，同一批台词在每次运行中反复重做、无法完成的问题。每个角色的参考音色建立后固定不变。
- 更新工坊、移动目录或复制模型不再让已完成的台词失效。批量步数设置不再覆盖单句重制后保留的版本。
- 继续旧进度时，完整恢复 BSA、原版语音、DBVO 和音效 Mod 的勾选。
- 单句的拼接点、情绪参考或原声有误时，只报告该句，其余台词继续生成。某个显卡进程超时或显存不足时，自动重启或交给其他进程。
- 设置文件损坏时停止并提示，不再用空白内容覆盖朗读稿、角色配方、勾选记录或声线库。进度文件支持多处同时写入。
- 仅接受本机页面的请求，其他网站无法再通过浏览器操作工坊。删除和重制只作用于输出 Mod 目录。
- 更正 README 中的引擎安装编号。

## 4.5.0 - 2026-12-14

- MO2 和新台词工坊按当前可用显存、台词数和本机实测选择推理进程。可覆盖 VoxCPM 批量步数，选择「沿用」可恢复使用角色配方。
- 基准覆盖 VoxCPM 和 CosyVoice3。离线试听页增加显存试算、跨引擎同句对比、英文原声及声纹复核。
- 长短句都检查干声静音。异常干声重试一次，解码后接近静音的成品不可覆盖已安装语音。
- 新增可选的中文质检模型安装入口。声纹检查可读取 IndexTTS2 安装目录的 CAMPPlus 缓存。

- 4.2 增加离线回听、拼音差异和停顿定位。双向拼接与 Runalip 口型、FUZ 解码通过校验后再计为完成。
- 4.3 新增导演复核队列、波形定位、盲听、批量候选、采用、历史回滚和仅导出已通过语音。
- 4.4 新增角色参考、情绪样本、声纹偏移检查、音高边界及自适应混响。
- 4.5 新增干声缓存、历史耗时预测、实测校准、并行进程选择及本地基准。导出包通过压缩完整性检查后替换旧文件。

## 4.1.0 - 2026-12-10

### Features
- **48 kHz Velvet Impulse-Response Reverb & Wet-Cloning Pipeline (`audio_fx.py`, `mo2_pipeline.py`)**: Automatically detect reverberant/ambient-bed recordings (`analyze_spatial_acoustics`), disable dry Mandarin anchor dilution on wet voices, switch continuous ambient-drone voices (e.g. Azura, undead spirits) to `VoxCPM2` Ultimate latent cloning, and replace pitch-shifting reverb filters with zero-pitch-shift 48 kHz parallel Velvet IR convolution (`afir`) + unmodulated Haas stereo widening.
- **35 ms Leading Breath / Laugh Lossless Splice (`audio_fx.py`)**: Automatically detect pre-speech laughter, sighs, and `Shh!` cues in original English dialogue, locate the pre-consonant silence valley, and crossfade seamlessly into synthesized Chinese speech with a 35 ms equal-power `cos²` window.
- **From-Scratch Voice Design ("Design-Then-Lock", `voice_design.py`)**: Integrate `Qwen3-TTS-12Hz-1.7B-VoiceDesign` to cast custom 10s character master seeds from natural-language persona prompts for unvoiced mods and lock them into `DesignedVoiceStore` for consistent `VoxCPM2` batch acting.
- **Pre-TTS Script Trap Diagnostics & Standalone Showcase HTML (`filter_logic.py`, `comparison_page.py`)**: Automatically flag mistranslated English interjections (e.g. `He, he, he.` → `他，他，他。`) and repeated-character tone-slurring traps before synthesis, and export interactive offline CN/EN/Before-After comparison web pages (`icv_ctl.py export-showcase` & Web UI).
- **Bundled Portable `uv.exe` & 4-Tier Python Bootstrap (`install_dependencies.bat`, `scripts/build_release.py`)**: Bundle `Tools/uv/uv.exe` in release archives so bare-metal Windows installs never depend on GitHub to bootstrap `uv`, prioritize local Python 3.11 / root `.venv` offline reuse, add `[3] Skip standalone Python download` option, and cascade across `NJU (astral-sh)` → `Alibaba npmmirror` → `Astral Cloudflare` → `GitHub Direct` (VPN-compatible).

### Fixes
- **Eliminate `Invalid gzip header` (`5.79 KiB`) Installer Deadlock (`install_dependencies.bat`, `voxcpm/setup_env.bat`)**: Remove stale `indygreg/python-build-standalone` mirror URL that returned HTML error pages for 2026 CPython tags and trapped VPN users on a single hardcoded mirror.
- **Strict Per-Engine Virtualenv Isolation & Space-Safe Paths (`install_dependencies.bat`)**: Bind every `uv pip` command explicitly to `--python ".venv\Scripts\python.exe"` so engine packages can never spill into the root `.venv`, enable `UV_LINK_MODE=copy` to silence cross-drive hardlink warnings, and preserve quoted `--cache-dir` paths when extracted into Nexus folders containing spaces.
- **Complete IndexTTS2 Metadata in Clean Releases (`scripts/build_release.py`)**: Include `index-tts/README.md`, `LICENSE*`, and `uv.lock` in staged releases so `hatchling` never fails during first-time `uv sync`.

---

## 4.0.0 - 2026-12-03

### Features
- **Unified Offline Web UI & Zero-CSV Direct ESP Parser (`web_ui.py`, `mo2_integration/esp_parser.py`)**: Parse Skyrim `.esp`/`.esm`/`.esl`, `.ILSTRINGS` (loose & BSA), `.mohidden` backups, MO2 download archives, and Dynamic String Distributor (`DSD`) JSON translations directly without requiring manual CSV exports.
- **4-Stage Speaker-Clustered Pipeline, Voice Bank & Voice Lab (`mo2_pipeline.py`, `voice_bank.py`, `voice_profiles.py`)**: Introduce golden speaker reference aggregation, `(Plugin, VoiceType)` batch clustering, live A/B speaker auditioning in Voice Lab, Voice Studio for unvoiced mods, DBVO & `sound/fx` integration, and canonical 3-tuple `(Plugin, VoiceType, Stem)` state isolation.
- **Fun-CosyVoice3-0.5B Support & Antigravity Multimodal Director Skill (`cosyvoice/worker.py`, `icv_ctl.py`, `.agents/skills/skyrim-voice-director/`)**: Add lightweight ~3.5 GB VRAM CosyVoice3 engine adapter, ModelScope + HF-Mirror dual-source weight downloader, and structured Agent CLI/Skill.

---

## 3.1.0 - 2026-05-15

### Features
- **Slim On-Demand Release (~97% Smaller Download)**: Decouple multi-GB TTS weights from the core archive into `install_dependencies.bat` with multi-engine selection and Chinese-first bilingual Web UI.
