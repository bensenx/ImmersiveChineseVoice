"""
Unified pipeline orchestrator for ChineseVoiceProject.

Replaces manual batch-file workflows with a single entry point.
TTS-dependent steps run as subprocesses in the correct venv
(IndexTTS2 uses index-tts/.venv/, Qwen uses root .venv/).

Usage:
    uv run pipeline.py --full                     # generate → fix → audit → fix → pack
    uv run pipeline.py --generate                 # Main voice generation only
    uv run pipeline.py --generate --fx            # Main + FX generation
    uv run pipeline.py --generate --dbvo          # Main + DBVO generation
    uv run pipeline.py --fix                      # Fix missing + fix mixed audio
    uv run pipeline.py --audit                    # Audit untranslated + fix missing
    uv run pipeline.py --pack                     # Pack to FUZ + 7z archive
    uv run pipeline.py --pack --pack-mode xwm     # Pack as XWM (separate LIP)
    uv run pipeline.py --engine qwen              # Use Qwen TTS engine
    uv run pipeline.py --engine qwen --english-csv Input\\LazyVoiceFinder_english.csv
    uv run pipeline.py --full --speed-match       # Enable dynamic speed matching
"""
import sys
import logging
import argparse
import subprocess
import time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger("pipeline")

SEPARATOR = "=" * 60
PROJECT_ROOT = Path(__file__).resolve().parent
INDEXTTS_DIR = PROJECT_ROOT / "index-tts"
FISH_DIR = PROJECT_ROOT / "fish-speech"


def _get_engine_cwd(engine):
    """Return working directory for TTS-dependent subprocess calls.

    IndexTTS2 must run from index-tts/ so uv picks up its .venv/ (has torch, CUDA).
    Fish Speech must run from fish-speech/ so uv picks up its .venv/.
    Qwen runs from project root (root .venv/); TTS itself uses a subprocess worker.
    """
    if engine == "indextts2":
        return str(INDEXTTS_DIR)
    if engine == "fish":
        return str(FISH_DIR)
    # Qwen and VoxCPM run from project root; TTS isolation handled by subprocess workers
    return str(PROJECT_ROOT)


def _ensure_deps(engine):
    """Install extra dependencies in the target venv if needed."""
    if engine == "indextts2":
        logger.info("Ensuring pypinyin is available in IndexTTS2 venv...")
        subprocess.run(
            ["uv", "pip", "install", "pypinyin"],
            cwd=str(INDEXTTS_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def run_step(name, func, **kwargs):
    """Run a pipeline step as a direct Python function call."""
    logger.info(f"\n{SEPARATOR}")
    logger.info(f"  STEP: {name}")
    logger.info(SEPARATOR)
    start = time.time()
    try:
        func(**kwargs)
    except SystemExit:
        logger.warning(f"  {name} called sys.exit (likely a missing dependency). Continuing...")
    except Exception as e:
        logger.error(f"  {name} failed: {e}")
    elapsed = time.time() - start
    logger.info(f"  {name} completed in {elapsed:.0f}s")


def run_step_subprocess(name, script_name, cli_args=None, cwd=None):
    """Run a pipeline step as a subprocess with uv run.

    Used for TTS-dependent scripts that need a specific venv.
    stdout/stderr are inherited so output is visible in real-time.
    """
    logger.info(f"\n{SEPARATOR}")
    logger.info(f"  STEP: {name}")
    logger.info(SEPARATOR)
    start = time.time()

    script_path = str(PROJECT_ROOT / script_name)
    cmd = ["uv", "run", script_path]
    if cli_args:
        cmd.extend(cli_args)

    result = subprocess.run(cmd, cwd=cwd or str(PROJECT_ROOT))

    elapsed = time.time() - start
    if result.returncode != 0:
        logger.error(f"  {name} failed with exit code {result.returncode}")
    else:
        logger.info(f"  {name} completed in {elapsed:.0f}s")


def main():
    parser = argparse.ArgumentParser(
        description="Unified pipeline for ChineseVoiceProject",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    # Step selectors
    parser.add_argument("--full", action="store_true",
                        help="Run full pipeline: generate → fix → audit → fix → pack")
    parser.add_argument("--generate", action="store_true",
                        help="Run main voice generation (generate_voice.py)")
    parser.add_argument("--fx", action="store_true",
                        help="Also run FX voice generation")
    parser.add_argument("--dbvo", action="store_true",
                        help="Also run DBVO voice generation")
    parser.add_argument("--fix", action="store_true",
                        help="Run fix_voice.py + check_and_fix_missing.py")
    parser.add_argument("--audit", action="store_true",
                        help="Run audit_english_files.py + check_and_fix_missing.py")
    parser.add_argument("--force", action="store_true",
                        help="Run whitelist force-generation (tool_force_generate.py)")
    parser.add_argument("--pack", action="store_true",
                        help="Run yakitori_pack.py (WAV → FUZ/XWM + 7z)")

    # Global options
    parser.add_argument("--engine", default="indextts2", choices=["indextts2", "qwen", "fish", "voxcpm"],
                        help="TTS engine to use (default: indextts2)")
    parser.add_argument("--speed-match", action="store_true",
                        help="Enable dynamic speed matching for main voice generation")
    parser.add_argument("--pack-mode", default="fuz", choices=["fuz", "xwm"],
                        help="Pack format: fuz (default) or xwm")
    parser.add_argument("--plugin", nargs="+", default=None,
                        help="Only pack files from these plugin directories (e.g. seranadialogueexpansion.esp)")
    parser.add_argument("--archive-name", default=None,
                        help="Custom archive filename (e.g. MyMod_ChineseVoice_v1.0.7z)")
    parser.add_argument("--english-csv", type=str, default=None,
                        help="CSV with English dialogue for Qwen voice clone ref_text")

    args = parser.parse_args()

    # If nothing specified, show help
    if not any([args.full, args.generate, args.fx, args.dbvo,
                args.fix, args.audit, args.force, args.pack]):
        parser.print_help()
        return

    pipeline_start = time.time()
    engine = args.engine
    engine_cwd = _get_engine_cwd(engine)

    # --full = everything
    if args.full:
        args.generate = True
        args.fx = True
        args.dbvo = True
        args.fix = True
        args.audit = True
        args.pack = True

    # Ensure dependencies in target venv for TTS steps
    needs_tts = any([args.generate, args.fx, args.dbvo, args.force, args.fix])
    if needs_tts:
        _ensure_deps(engine)

    # Step 1: Main voice generation (TTS-dependent → subprocess)
    if args.generate:
        cli = ["--engine", engine]
        if args.speed_match:
            cli.append("--speed-match")
        if args.english_csv:
            cli.extend(["--english-csv", args.english_csv])
        run_step_subprocess("Main Voice Generation", "generate_voice.py", cli, cwd=engine_cwd)

    # Step 2: FX voice generation (TTS-dependent → subprocess)
    if args.fx:
        run_step_subprocess("FX Voice Generation", "generate_fx_voice.py",
                            ["--engine", engine], cwd=engine_cwd)

    # Step 3: DBVO voice generation (TTS-dependent → subprocess)
    if args.dbvo:
        run_step_subprocess("DBVO Voice Generation", "generate_dbvo_voice.py",
                            ["--engine", engine], cwd=engine_cwd)

    # Step 4: Whitelist force-generation (TTS-dependent → subprocess)
    if args.force:
        run_step_subprocess("Whitelist Force Generation", "tool_force_generate.py",
                            ["--engine", engine], cwd=engine_cwd)

    # Step 5: Fix mixed audio (TTS-dependent → subprocess)
    if args.fix:
        run_step_subprocess("Fix Mixed Audio", "fix_voice.py",
                            ["--engine", engine], cwd=engine_cwd)

    # Step 6: Fix missing files (TTS-dependent → subprocess)
    if args.fix or args.audit:
        run_step_subprocess("Fix Missing Files", "check_and_fix_missing.py",
                            ["--engine", engine], cwd=engine_cwd)

    # Step 7: Audit untranslated files (no TTS needed → direct import)
    if args.audit:
        from audit_english_files import main as audit_main
        run_step("Audit Untranslated Files", audit_main)

        # Re-run fix missing after audit deletes suspected untranslated files
        run_step_subprocess("Fix Missing (post-audit)", "check_and_fix_missing.py",
                            ["--engine", engine], cwd=engine_cwd)

    # Step 8: Pack and compress (no TTS needed → direct import)
    if args.pack:
        from yakitori_pack import main as pack_main
        run_step("Pack & Compress", pack_main, pack_mode=args.pack_mode,
                 plugin_filter=args.plugin, archive_name=args.archive_name)

    total_elapsed = time.time() - pipeline_start
    minutes = int(total_elapsed // 60)
    seconds = int(total_elapsed % 60)
    logger.info(f"\n{SEPARATOR}")
    logger.info(f"  PIPELINE COMPLETE — Total time: {minutes}m {seconds}s")
    logger.info(SEPARATOR)


if __name__ == "__main__":
    main()
