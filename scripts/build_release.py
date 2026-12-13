"""Deterministic release builder & verifier for GitHub (`--target github`) and
Baidu Netdisk (`--target netdisk`) distributions.

Replaces the error-prone robocopy exclusion list in `create_release_package.bat`
that previously stripped `qwen-tts/worker.py` and `index-tts/`, ensuring every
engine adapter, offline Web UI vendor asset, external tool, and Antigravity
Skill is verified before archiving.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEVEN_ZIP = PROJECT_ROOT / "Tools" / "7-Zip" / "7z.exe"

CORE_FILES = (
    "web_ui.py",
    "mo2_pipeline.py",
    "icv_ctl.py",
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
    ".agents",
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
    "cosyvoice/worker.py",
    "qwen-tts/worker.py",
)

EXTERNAL_BINARIES = (
    "Tools/Runalip/Runalip.exe",
    "Tools/uv/uv.exe",
    "ffmpeg/bin/ffmpeg.exe",
    "YakitoriAudioConverter/xWMAEncode.exe",
    "YakitoriAudioConverter/BmlFuzTools_1.0.0.0/BmlFuzEncode.exe",
)

NETDISK_GUIDE = """======================================================================
  上古卷轴 5：天际 — Immersive Chinese Voice (v4.1) 百度网盘玩家使用指南
======================================================================

【一、快速启动（普通玩家）】
1. 若下载了网盘内的「离线模型包」：
   - VoxCPM2 离线包请解压至：voxcpm\\hf_cache\\
   - IndexTTS2 离线包请解压至：index-tts\\checkpoints\\
   - Fun-CosyVoice3 离线包请解压至：cosyvoice\\checkpoints\\Fun-CosyVoice3-0.5B\\
   - Qwen3-TTS / VoiceDesign 铸声离线包请解压至：qwen-tts\\hf_cache\\
2. 首次运行请双击 `install_dependencies.bat`：
   - 本发布包已内置便携版 `Tools\\uv\\uv.exe`，无需预装 Python 即可引导；
   - 默认选 `[1] 中国大陆用户`（支持南大/阿里/全球 CDN/GitHub 四级自动换源回退）；
   - 若电脑已有 Python 3.10/3.11 或内网离线排障，可选 `[3] 跳过独立 Python 在线拉取`。
3. 双击 `启动中文配音工坊.bat`（或 `run_web_ui.bat`），浏览器将自动打开图形界面！
4. 填入你的 MO2 根目录即可扫描模组（免导出 CSV 直接解析 ESP / STRINGS / DSD，支持前导气声笑声无损拼接、魔神 48kHz 丝绒卷积长混响还原、无配音模组从零铸声与离线中英对比网页一键导出！）。

【二、Antigravity AI 配音导演全自动模式（进阶玩家）】
1. 使用 Google Antigravity 打开本项目文件夹。
2. 项目内置 `.agents/skills/skyrim-voice-director/SKILL.md` 技能包。
3. 直接对 AI 说：“帮我将 MO2 中的某某模组生成最高还原度的中文配音并导出对比试听网页”，
   Gemini 多模态引擎会自动试听原声、拦截剧本拟声误译、自动识湿还原混响、合成口型并完成质检！
======================================================================
"""


def _ignore_junk(_dir: str, names: list[str]) -> set[str]:
    ignored = {"__pycache__", ".pytest_cache", ".git", ".venv", "hf_cache", "checkpoints", "Generated"}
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
        (stage_dir / "百度网盘玩家必读说明.txt").write_text(NETDISK_GUIDE, encoding="utf-8")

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
            [str(SEVEN_ZIP), "a", "-tzip", "-mx=9", str(archive_zip), f"{stage_dir}\\*"],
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
    parser.add_argument("--version", default="v4.5.0")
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
