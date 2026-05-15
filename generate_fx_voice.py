import os
import csv
import shutil
import logging
from pathlib import Path
from utils import PROJECT_ROOT, convert_audio_to_wav, ProgressTracker
from tts_engine import create_engine

# ================= Configuration =================

INPUT_ROOT = PROJECT_ROOT / "Input"
CSV_FILE = INPUT_ROOT / "Fx_Transcriptions.csv"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
TEMP_DIR = PROJECT_ROOT / "temp_fx_processing"
MIXED_LOG_FILE = PROJECT_ROOT / "manual_fix_required.txt"

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def main(engine_name="indextts2"):
    OUTPUT_DIR.mkdir(exist_ok=True)
    TEMP_DIR.mkdir(exist_ok=True)

    if not CSV_FILE.exists():
        logger.error(f"CSV not found: {CSV_FILE}")
        logger.info("Run tool_scan_fx_whisper.py first to generate the CSV.")
        return

    # 1. Pre-read CSV for tasks
    rows_to_process = []
    try:
        with open(CSV_FILE, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get('TranslatedText') and row.get('TranslatedText').strip():
                    rows_to_process.append(row)
    except Exception as e:
        logger.error(f"Failed to read CSV: {e}")
        return

    if not rows_to_process:
        logger.info("No entries with 'TranslatedText' found.")
        logger.info("Open Input/Fx_Transcriptions.csv and fill in Chinese translations.")
        return

    # 2. Initialize TTS engine (only if there's work to do)
    try:
        engine = create_engine(engine_name)
        engine.initialize()
    except Exception as e:
        logger.error(f"Model loading failed: {e}")
        return

    logger.info(f"Processing {len(rows_to_process)} files...")
    success_count = 0
    mixed_logs = []
    progress = ProgressTracker(len(rows_to_process), "FX Generation")

    # 3. Process each file
    for i, row in enumerate(rows_to_process):
        rel_path_str = row.get('RelativePath', '')
        file_name = row.get('FileName', '')
        chinese_text = row.get('TranslatedText', '').strip()
        orig_text = row.get('OriginalText', '')

        if not rel_path_str:
            progress.advance()
            continue

        # Detect mixed text
        if '*' in orig_text or '(' in orig_text or '[' in orig_text:
            mixed_logs.append(f"FX | {file_name} | {orig_text}")

        rel_path = Path(rel_path_str.replace('\\', '/'))

        # Strip SkyrimVoice/ prefix if present
        output_rel_path = rel_path
        if rel_path.parts[0].lower() == 'skyrimvoice':
            output_rel_path = Path(*rel_path.parts[1:])

        src_path = INPUT_ROOT / rel_path
        if not src_path.exists():
            logger.warning(f"[{i + 1}] Source missing: {src_path}")
            progress.advance()
            continue

        target_file_path = OUTPUT_DIR / output_rel_path.with_suffix('.wav')
        target_file_path.parent.mkdir(parents=True, exist_ok=True)

        temp_prompt = TEMP_DIR / f"prompt_{i}_{file_name}.wav"

        try:
            # A. Convert prompt
            if not convert_audio_to_wav(src_path, temp_prompt, temp_dir=TEMP_DIR):
                progress.advance()
                continue

            # B. Generate voice
            logger.info(f"[{i + 1}/{len(rows_to_process)}] Generating: {file_name} -> {chinese_text}")

            if engine.generate(
                reference_audio=str(temp_prompt),
                text=chinese_text,
                output_path=str(target_file_path),
            ):
                success_count += 1

        except Exception as e:
            logger.error(f"  Error: {e}")
        finally:
            if temp_prompt.exists():
                try:
                    os.remove(temp_prompt)
                except OSError as e:
                    logger.debug(f"Cleanup failed for {temp_prompt}: {e}")

        progress.advance()

    # Cleanup
    try:
        shutil.rmtree(TEMP_DIR)
    except OSError as e:
        logger.debug(f"Temp dir cleanup failed: {e}")

    # Write mixed text log
    if mixed_logs:
        with open(MIXED_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write("\n=== FX Mixed Audio Logs ===\n")
            f.write("\n".join(mixed_logs))
            f.write("\n")
        logger.info(f"Logged {len(mixed_logs)} mixed audio entries: {MIXED_LOG_FILE}")

    logger.info(f"Complete! Generated: {success_count}/{len(rows_to_process)}")
    if success_count > 0:
        logger.info(f"Output: {OUTPUT_DIR}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description='Generate Chinese voice for FX audio')
    parser.add_argument('--engine', default='indextts2', choices=['indextts2', 'qwen', 'fish', 'voxcpm'],
                        help='TTS engine to use')
    args = parser.parse_args()
    main(engine_name=args.engine)
