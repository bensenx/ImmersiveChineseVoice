import os
import shutil
import csv
import logging
from pathlib import Path
from filter_logic import clean_text_brackets
from utils import (
    PROJECT_ROOT, RUNALIP_EXE,
    convert_audio_to_wav, get_pinyin_text, run_runalip,
)
from tts_engine import create_engine

# ================= Configuration =================

SOURCE_VOICE_ROOT = PROJECT_ROOT / "Input" / "SkyrimVoice" / "sound" / "voice"
CSV_FILE = PROJECT_ROOT / "Input" / "LazyVoiceFinder_export.csv"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
TEMP_DIR = PROJECT_ROOT / "temp_fix_processing"
MIXED_LOG_FILE = PROJECT_ROOT / "manual_fix_required.txt"

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def main(engine_name="indextts2"):
    TEMP_DIR.mkdir(exist_ok=True)

    # Build simple file index (stem -> single path, for fix_voice's simpler matching)
    logger.info("Building source file index...")
    file_map = {}
    valid_exts = {'.xwm', '.wav', '.fuz', '.wmv', '.mp3'}
    for root, _, files in os.walk(SOURCE_VOICE_ROOT):
        for file in files:
            path = Path(root) / file
            if path.suffix.lower() in valid_exts:
                file_map[path.stem.lower()] = path

    rows_to_process = []
    runalip_rows = []
    mixed_audio_logs = []
    need_tts = False

    logger.info("Scanning CSV for entries needing fix (mixed audio with brackets)...")

    try:
        with open(CSV_FILE, 'r', encoding='utf-8-sig') as f:
            reader = list(csv.DictReader(f))
    except (UnicodeDecodeError, csv.Error) as e:
        logger.error(f"Failed to read CSV ({CSV_FILE}): {e}. Ensure the file is UTF-8 with BOM.")
        return

    for row in reader:
        state_val = row.get('State', '').lower()
        if 'bad file' in state_val or 'no voice' in state_val:
            continue

        raw_text = row.get('Dialogue 1 - English', '').strip()
        if not raw_text:
            continue

        if '(' in raw_text.replace('\uff08', '('):
            cleaned_text, is_pure_action = clean_text_brackets(raw_text)

            rows_to_process.append({
                'row': row,
                'cleaned': cleaned_text,
                'is_pure_action': is_pure_action,
                'raw': raw_text,
            })
            if not is_pure_action:
                need_tts = True

    if not rows_to_process:
        logger.info("No entries with brackets found, nothing to fix.")
        return

    logger.info(f"Found {len(rows_to_process)} entries to fix.")

    engine = None
    if need_tts:
        try:
            engine = create_engine(engine_name)
            engine.initialize()
        except Exception as e:
            logger.error(f"Model loading failed: {e}")
            return

    total_fix = 0

    for item in rows_to_process:
        row = item['row']
        file_name_raw = row['File Name']
        cleaned_text = item['cleaned']
        is_pure_action = item['is_pure_action']

        stem_name = Path(file_name_raw).stem.lower()
        if stem_name not in file_map:
            continue
        src_file_path = file_map[stem_name]

        try:
            rel_path_from_root = src_file_path.relative_to(SOURCE_VOICE_ROOT).parent
        except ValueError:
            rel_path_from_root = Path(".")

        target_folder = OUTPUT_DIR / "sound" / "voice" / rel_path_from_root
        target_wav_path = target_folder / Path(file_name_raw).with_suffix('.wav').name
        target_folder.mkdir(parents=True, exist_ok=True)

        logger.info(f"Fixing: {file_name_raw} | {item['raw']} -> {'[copy original]' if is_pure_action else cleaned_text}")

        if is_pure_action:
            # Pure action -> restore original audio
            convert_audio_to_wav(src_file_path, target_wav_path, temp_dir=TEMP_DIR)
        else:
            # Mixed text -> re-generate with TTS
            mixed_audio_logs.append(f"{file_name_raw} | {item['raw']}")

            ref_audio_path = TEMP_DIR / f"ref_{stem_name}.wav"
            convert_audio_to_wav(src_file_path, ref_audio_path, temp_dir=TEMP_DIR)

            if engine:
                engine.generate(
                    reference_audio=str(ref_audio_path),
                    text=cleaned_text,
                    output_path=str(target_wav_path),
                )

            try:
                os.remove(ref_audio_path)
            except OSError as e:
                logger.debug(f"Cleanup failed for {ref_audio_path}: {e}")

            runalip_rows.append({
                "State": "",
                "Plugin": row.get('Plugin', 'skyrim.esm'),
                "File Name": target_wav_path.name,
                "Voice Type": row.get('Voice Type', 'None'),
                "Dialogue 1": "",
                "Dialogue 2": get_pinyin_text(cleaned_text),
            })

        total_fix += 1

    logger.info(f"Fix complete, processed {total_fix} files.")

    # Write mixed audio log
    if mixed_audio_logs:
        with open(MIXED_LOG_FILE, 'w', encoding='utf-8') as f:
            f.write("File Name | Original Text (Contains SFX)\n")
            f.write("----------------------------------------\n")
            f.write("\n".join(mixed_audio_logs))
        logger.info(f"Mixed audio log: {MIXED_LOG_FILE}")

    if runalip_rows:
        run_runalip(runalip_rows, OUTPUT_DIR / "sound" / "voice", label="fix")

    try:
        shutil.rmtree(TEMP_DIR)
    except Exception:
        pass


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description='Fix mixed audio files (bracket content)')
    parser.add_argument('--engine', default='indextts2', choices=['indextts2', 'qwen', 'fish', 'voxcpm'],
                        help='TTS engine to use')
    args = parser.parse_args()
    main(engine_name=args.engine)
