"""Deterministic release builder & verifier for GitHub (`--target github`) and
Baidu Netdisk (`--target netdisk`) distributions.

Replaces the error-prone robocopy exclusion list in `create_release_package.bat`
that previously stripped `qwen-tts/worker.py` and `index-tts/`, ensuring every
engine adapter, offline Web UI vendor asset, external tool, and Antigravity
Skill is verified before archiving.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEVEN_ZIP = PROJECT_ROOT / "Tools" / "7-Zip" / "7z.exe"
RELEASE_VERSION = "v" + re.search(
    r'^version\s*=\s*"([^"]+)"', (PROJECT_ROOT / "pyproject.toml").read_text("utf-8"), re.M
).group(1)

CORE_FILES = (
    "web_ui.py",
    "mo2_pipeline.py",
    "icv_ctl.py",
    "job_lock.py",
    "model_files.py",
    "tts_engine.py",
    "voice_bank.py",
    "voice_design.py",
    "voice_profiles.py",
    "director_audio.py",
    "director_review.py",
    "director_cast.py",
    "director_perf.py",
    "batch_tuning.py",
    "voice_studio.py",
    "comparison_page.py",
    "audio_fx.py",
    "filter_logic.py",
    "whitelist_logic.py",
    "yakitori_pack.py",
    "utils.py",
    "download_models.py",
    "pyproject.toml",
    "uv.lock",
    "install_dependencies.bat",
    "install_qa_model.bat",
    "run_web_ui.bat",
    "README.md",
    "CHANGELOG.md",
    "WALKTHROUGH.md",
    "AGENTS.md",
    "CLAUDE.md",
    "README_DLL错误解决方案.txt",
    "docs/batch-tuning-2026-12-12.md",
)

CORE_DIRS = (
    "web_ui",
    "mo2_integration",
    ".agents/skills/skyrim-voice-director",
    "Tools",
    "ffmpeg",
    "YakitoriAudioConverter",
)

ENGINE_ADAPTER_FILES = (
    "scripts/eval_audio.py",
    "scripts/campplus_worker.py",
    "scripts/benchmark_director.py",
    "scripts/benchmark_report.py",
    "scripts/benchmark_report.html",
    "voxcpm/worker.py",
    "voxcpm/requirements.txt",
    "voxcpm/setup_env.bat",
    "index-tts/worker.py",
    "index-tts/pyproject.toml",
    "index-tts/uv.lock",
    "index-tts/README.md",
    "index-tts/LICENSE",
    "index-tts/LICENSE_ZH.txt",
    "index-tts/requirements.txt",
    "cosyvoice/worker.py",
    "cosyvoice/requirements.txt",
    "qwen-tts/worker.py",
    "qwen-tts/requirements.txt",
)

REQUIRED_POST_STAGE = (
    "job_lock.py",
    "model_files.py",
    "director_audio.py",
    "director_review.py",
    "director_perf.py",
    "director_cast.py",
    "scripts/campplus_worker.py",
    "scripts/eval_audio.py",
    "scripts/benchmark_director.py",
    "scripts/benchmark_report.py",
    "web_ui/director.js",
    "web_ui/director.css",
    "web_ui/i18n.json",
    "web_config.json",
    "install_qa_model.bat",
    "download_models.py",
    "run_web_ui.bat",
    "install_dependencies.bat",
    "pyproject.toml",
    "uv.lock",
    "batch_tuning.py",
    "scripts/benchmark_report.html",
    "web_ui.py",
    "mo2_pipeline.py",
    "icv_ctl.py",
    "voice_design.py",
    "comparison_page.py",
    "web_ui/index.html",
    "web_ui/app.js",
    "web_ui/vendor/socket.io.min.js",
    ".agents/skills/skyrim-voice-director/SKILL.md",
    "voxcpm/worker.py",
    "index-tts/worker.py",
    "index-tts/pyproject.toml",
    "index-tts/indextts/infer_v2.py",
    "cosyvoice/worker.py",
    "cosyvoice/CosyVoice/cosyvoice/cli/cosyvoice.py",
    "qwen-tts/worker.py",
)

EXTERNAL_BINARIES = (
    "Tools/BSArch/BSArch.exe",
    "Tools/7-Zip/7z.exe",
    "Tools/7-Zip/7z.dll",
    "Tools/Runalip/Runalip.exe",
    "Tools/uv/uv.exe",
    "ffmpeg/bin/ffmpeg.exe",
    "YakitoriAudioConverter/xWMAEncode.exe",
    "YakitoriAudioConverter/BmlFuzTools_1.0.0.0/BmlFuzEncode.exe",
)

NETDISK_GUIDE = r"""MandarinBorn 中文语音工坊 __VERSION__　｜　上古卷轴 5 天际 SE / AE

这是工坊本体。模型权重、Python 环境、游戏和成品语音包需另备。
已有 4.1 的玩家请先看下方「从旧版升级」，保留原安装目录作为备份。

一　第一次使用
1. 将本体完整解压到可写的短路径，如 D:\MandarinBorn。7z 与 ZIP 任选一个。
2. 双击 install_dependencies.bat，选择网络和至少一个语音引擎。可先选 VoxCPM2。
   包内附带 uv。首次安装 Python 和依赖通常需要联网。已有离线权重可跳过模型下载。
3. 如需视频里的「全量中文转写」，安装完依赖后双击「安装中文质检模型.bat」。
   这一步可选，首次下载约 1.6 GB，已缓存完整权重会跳过。转写在本机运行。
   若已有独立的 faster-whisper 模型，可将 ICV_QA_MODEL 指向含 model.bin 的模型目录。
   「声纹与音高」另需 IndexTTS2 的运行环境和 CAMPPlus 权重。
4. 双击「启动中文配音工坊.bat」，选择 MO2 根目录。网页操作无需另开 AI 助手。

二　已有语音包怎么复核
打开「预览与质检」，点「全量中文转写」，按「待查异常」筛选。
点停顿标记定位，用 A 听原声、B 听当前中配、C 听第一条候选。机器提示需要人工判断。
先改朗读稿再生成候选。采用才替换当前配音，可从历史回滚。
多句可先存返工稿，再批量生成候选。导出时可勾选仅包含通过审核的对话。
批量进程建议先用自动，按空闲显存与待办数规划。步数选「沿用」可保留角色设置。
VoxCPM2 模型默认 10 步，既有角色配方可能不同。本次更新不会批量修改旧角色的步数。

三　从旧版升级
请先关闭工坊并完整备份旧目录和 MO2 内的 ChineseVoicePack_Auto（含全部 JSON）。
建议解压到新目录，再运行安装脚本。不要跨目录搬运 .venv。
需要保留旧设置、声线和复核历史时，可从备份复制 web_config.json、VoicePackStorage 和自定义 Input 数据。
复核历史按 MO2 输出绝对路径区分。若更换路径，旧历史不会自动关联。
不要用新包的空 web_config.json 覆盖旧配置，也不要把旧版程序文件盖回新版。

四　已有离线权重时，按引擎放在下列目录
VoxCPM2                  voxcpm\hf_cache\
IndexTTS2                index-tts\checkpoints\
Fun-CosyVoice3           cosyvoice\checkpoints\Fun-CosyVoice3-0.5B\
Qwen3-TTS / VoiceDesign  qwen-tts\hf_cache\

更多参数和本机复测方法见 README.md。可选的 AI 导演技能位于 .agents\skills\skyrim-voice-director。
""".replace("__VERSION__", RELEASE_VERSION)


def _ignore_junk(_dir: str, names: list[str]) -> set[str]:
    ignored = {"__pycache__", ".pytest_cache", ".git", ".venv", "hf_cache", "checkpoints", "Generated"}
    # GUI preferences include the last output paths and machine-specific window positions.
    if Path(_dir).name == "YakitoriAudioConverter":
        ignored.update({"Temp", "YakitoriAudioConverter.ini"})
    elif Path(_dir).name == "Runalip":
        ignored.add("Runalip UI.ini")
    return {n for n in names if n in ignored or n.endswith(".pyc") or n.endswith(".log")}


def stage_release(stage_dir: Path, *, target: str = "github") -> list[str]:
    """Populate `stage_dir` cleanly from an explicit allowlist and return warnings."""
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []

    # 1. Copy core files
    for rel in CORE_FILES:
        src = PROJECT_ROOT / rel
        if src.is_file():
            dst = stage_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    # 2. Copy core directories (excluding caches/venvs/dev Generated leftovers)
    for dname in CORE_DIRS:
        src_d = PROJECT_ROOT / dname
        if src_d.is_dir():
            shutil.copytree(src_d, stage_dir / dname, ignore=_ignore_junk, dirs_exist_ok=True)

    # The maintainer's sandbox paths and permission tips do not apply to players.
    skill = stage_dir / ".agents/skills/skyrim-voice-director/SKILL.md"
    if skill.is_file():
        text = skill.read_text("utf-8")
        skill.write_text(re.sub(r"(?ms)^## Execution & Sandbox Efficiency Note\n.*?(?=^## )", "", text),
                         encoding="utf-8")

    # 2b. Ensure portable `Tools/uv/uv.exe` is bundled so bare-metal users never need GitHub to bootstrap uv
    staged_uv = stage_dir / "Tools" / "uv" / "uv.exe"
    if not staged_uv.is_file():
        sys_uv = shutil.which("uv")
        if sys_uv and Path(sys_uv).is_file():
            staged_uv.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sys_uv, staged_uv)

    # 3. Copy IndexTTS2 & CosyVoice3 Python runtime sources without bundling GB checkpoints
    # so end users never need `git` installed or GitHub access during `install_dependencies.bat`!
    indextts_pkg = PROJECT_ROOT / "index-tts" / "indextts"
    if indextts_pkg.is_dir():
        shutil.copytree(
            indextts_pkg,
            stage_dir / "index-tts" / "indextts",
            ignore=_ignore_junk,
            dirs_exist_ok=True,
        )
    for cv_sub in ("cosyvoice", "third_party"):
        cv_src = PROJECT_ROOT / "cosyvoice" / "CosyVoice" / cv_sub
        if cv_src.is_dir():
            shutil.copytree(
                cv_src,
                stage_dir / "cosyvoice" / "CosyVoice" / cv_sub,
                ignore=_ignore_junk,
                dirs_exist_ok=True,
            )

    # 4. Copy per-engine worker scripts & requirements
    for rel in ENGINE_ADAPTER_FILES:
        src = PROJECT_ROOT / rel
        if src.is_file():
            dst = stage_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    # 5. Minimal Input/ directory (Whitelist.csv only, never 30MB dev exports)
    (stage_dir / "Input").mkdir(exist_ok=True)
    for wl_name in ("Whitelist.csv", "WhiteList.csv"):
        wl_src = PROJECT_ROOT / "Input" / wl_name
        if wl_src.is_file():
            shutil.copy2(wl_src, stage_dir / "Input" / "Whitelist.csv")
            break

    # 6. Sanitized web_config.json
    (stage_dir / "web_config.json").write_text("{}\n", encoding="utf-8")

    # 7. Netdisk-friendly Chinese launcher alias + guide
    if target == "netdisk":
        shutil.copy2(PROJECT_ROOT / "run_web_ui.bat", stage_dir / "启动中文配音工坊.bat")
        shutil.copy2(PROJECT_ROOT / "install_qa_model.bat", stage_dir / "安装中文质检模型.bat")
        (stage_dir / "百度网盘玩家必读说明.txt").write_text(NETDISK_GUIDE, encoding="utf-8-sig")

    # 8. Enforce strict CRLF (\r\n) on all .bat / .cmd files so Windows cmd.exe
    # never miscomputes byte seek offsets on goto/call/chcp 65001!
    for bat_file in stage_dir.rglob("*"):
        if bat_file.is_file() and bat_file.suffix.lower() in (".bat", ".cmd"):
            raw = bat_file.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\n", b"\r\n")
            if normalized != bat_file.read_bytes():
                bat_file.write_bytes(normalized)

    for bin_rel in EXTERNAL_BINARIES:
        if not (stage_dir / bin_rel).is_file():
            warnings.append(f"External binary not present in workspace: {bin_rel}")

    return warnings


def verify_staged_tree(stage_dir: Path, *, require_binaries: bool = False) -> list[str]:
    """Return list of missing required paths (empty list = 100% valid)."""
    missing = [rel for rel in REQUIRED_POST_STAGE if not (stage_dir / rel).is_file()]
    if require_binaries:
        missing.extend(rel for rel in EXTERNAL_BINARIES if not (stage_dir / rel).is_file())
    # Verify index.html does NOT reference external cdn.socket.io
    html = (stage_dir / "web_ui" / "index.html").read_text(encoding="utf-8")
    if "cdn.socket.io" in html:
        missing.append("OFFLINE_VIOLATION: web_ui/index.html still references cdn.socket.io")
    # Verify all .bat / .cmd scripts use strict Windows CRLF line endings
    for bat_file in stage_dir.rglob("*"):
        if bat_file.is_file() and bat_file.suffix.lower() in (".bat", ".cmd"):
            raw = bat_file.read_bytes()
            if b"\n" in raw.replace(b"\r\n", b""):
                missing.append(f"LF_LINE_ENDING_IN_BAT: {bat_file.relative_to(stage_dir)}")
    return missing


def build_archives(stage_dir: Path, base_name: str, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    built: list[Path] = []
    archive_7z = out_dir / f"{base_name}.7z"
    archive_zip = out_dir / f"{base_name}.zip"
    for p in (archive_7z, archive_zip):
        if p.exists():
            p.unlink()

    if SEVEN_ZIP.is_file():
        subprocess.run(
            [str(SEVEN_ZIP), "a", "-t7z", "-mx=9", "-r", str(archive_7z), f"{stage_dir}\\*"],
            check=True,
        )
        built.append(archive_7z)
        subprocess.run(
            [str(SEVEN_ZIP), "a", "-tzip", "-mx=9", "-mcu=on", str(archive_zip), f"{stage_dir}\\*"],
            check=True,
        )
        built.append(archive_zip)
    else:
        made = shutil.make_archive(str(out_dir / base_name), "zip", root_dir=stage_dir)
        built.append(Path(made))
    return built


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build GitHub or Baidu Netdisk release packages")
    parser.add_argument("--target", choices=["github", "netdisk"], default="github")
    parser.add_argument("--version", default=RELEASE_VERSION)
    parser.add_argument("--stage-only", action="store_true", help="Stage and verify without compressing")
    parser.add_argument("--allow-missing-binaries", action="store_true")
    args = parser.parse_args(argv)

    stage_dir = PROJECT_ROOT / ("Release_Netdisk" if args.target == "netdisk" else "Release_Build")
    print(f"[1/3] Staging {args.target} release into {stage_dir} ...")
    warnings = stage_release(stage_dir, target=args.target)
    for w in warnings:
        print(f"  [WARN] {w}")

    print("[2/3] Verifying staged package integrity & offline readiness ...")
    errors = verify_staged_tree(stage_dir, require_binaries=not args.allow_missing_binaries)
    if errors:
        for err in errors:
            print(f"  [ERROR] Missing/Invalid: {err}", file=sys.stderr)
        return 1
    print("  - All required source files, engine workers, offline vendor JS, and Agent Skills verified!")

    if args.stage_only:
        print(f"[3/3] Stage-only complete at {stage_dir}")
        return 0

    pkg_base = f"ImmersiveChineseVoice_{'Netdisk' if args.target == 'netdisk' else 'WebUI'}_{args.version}"
    print(f"[3/3] Compressing {pkg_base} ...")
    built = build_archives(stage_dir, pkg_base, PROJECT_ROOT)
    for b in built:
        size_mb = b.stat().st_size / (1024 * 1024)
        print(f"  [OK] {b.name} ({size_mb:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
