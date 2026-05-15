import os
import csv
import shutil
import logging
import re
from pathlib import Path
from filter_logic import should_skip_voice
from whitelist_logic import is_in_whitelist
from utils import (
    PROJECT_ROOT,
    convert_audio_to_wav, get_pinyin_text, run_runalip, ProgressTracker,
)
from tts_engine import create_engine

# ================= Configuration =================

SOURCE_VOICE_ROOT = PROJECT_ROOT / r"Input\SkyrimVoice\sound\voice"
CSV_FILE = PROJECT_ROOT / r"Input\LazyVoiceFinder_export.csv"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
TEMP_DIR = PROJECT_ROOT / "temp_fix_missing"

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

VALID_AUDIO_EXTENSIONS = {'.xwm', '.wav', '.fuz', '.wmv', '.mp3'}


def main(engine_name="indextts2"):
    TEMP_DIR.mkdir(exist_ok=True)

    logger.info("Reading CSV data...")
    csv_data = {}
    try:
        f = open(CSV_FILE, 'r', encoding='utf-8-sig')
    except (UnicodeDecodeError, OSError) as e:
        logger.error(f"Failed to read CSV ({CSV_FILE}): {e}. Ensure the file is UTF-8 with BOM.")
        return
    with f:
        reader = csv.DictReader(f)
        for row in reader:
            file_name = row.get('File Name', '').strip()
            if not file_name:
                continue
            stem = Path(file_name).stem.lower()
            if stem not in csv_data:
                csv_data[stem] = []
            csv_data[stem].append(row)

    logger.info(f"CSV loaded: {len(csv_data)} unique file stem entries.")

    logger.info("Scanning for missing files...")

    missing_files = []
    bad_state_pattern = re.compile(r'bad file|no voice', re.IGNORECASE)

    for root, _, files in os.walk(SOURCE_VOICE_ROOT):
        for file in files:
            src_path = Path(root) / file
            if src_path.suffix.lower() not in VALID_AUDIO_EXTENSIONS:
                continue

            try:
                rel_parts = src_path.relative_to(SOURCE_VOICE_ROOT).parts
                rel_path = src_path.relative_to(SOURCE_VOICE_ROOT).parent
            except ValueError:
                continue

            target_dir = OUTPUT_DIR / "sound" / "voice" / rel_path
            target_wav_path = target_dir / (src_path.stem + ".wav")
            target_lip_path = target_dir / (src_path.stem + ".lip")

            if not target_wav_path.exists() or not target_lip_path.exists():
                stem_name = src_path.stem.lower()
                if stem_name not in csv_data:
                    continue

                current_plugin = rel_parts[0].lower() if len(rel_parts) > 0 else ""
                current_voice_type = rel_parts[1].lower() if len(rel_parts) > 1 else ""

                matched_row = None
                rows = csv_data[stem_name]

                # 1. Exact match (Plugin + VoiceType)
                for r in rows:
                    if r.get('Plugin', '').strip().lower() == current_plugin and \
                       r.get('Voice Type', '').strip().lower() == current_voice_type:
                        matched_row = r
                        break

                # 2. VoiceType only
                if not matched_row:
                    for r in rows:
                        if r.get('Voice Type', '').strip().lower() == current_voice_type:
                            matched_row = r
                            break

                # 3. Single candidate
                if not matched_row and len(rows) == 1:
                    matched_row = rows[0]

                if not matched_row:
                    continue

                row = matched_row
                state = row.get('State', '')
                if bad_state_pattern.search(state):
                    continue

                raw_text = row.get('Dialogue 1 - English', '').strip()
                if not raw_text:
                    continue

                should_skip, skip_reason, cleaned_text = should_skip_voice(
                    row.get('File Name', src_path.name),
                    raw_text,
                    row.get('Voice Type', ''),
                    row.get('Dialogue 2', ''),
                )

                if should_skip:
                    if is_in_whitelist(row.get('File Name', src_path.name), row.get('Voice Type', ''), row.get('Plugin', '')):
                        logger.info(f"Whitelist hit, force-fixing: {src_path.name}")
                        should_skip = False
                    else:
                        continue

                missing_files.append({
                    'src_path': src_path,
                    'target_wav_path': target_wav_path,
                    'target_lip_path': target_lip_path,
                    'text': cleaned_text,
                    'row_data': row,
                })

    if not missing_files:
        logger.info("No missing voice or LIP files found.")
        return

    logger.info(f"Found {len(missing_files)} entries to fix (voice or LIP missing)...")

    # Check if TTS is needed
    need_tts_init = any(not item['target_wav_path'].exists() for item in missing_files)

    engine = None
    if need_tts_init:
        try:
            engine = create_engine(engine_name)
            engine.initialize()
        except Exception as e:
            logger.error(f"TTS model initialization failed: {e}")
            return

    runalip_rows = []
    success_count = 0
    skipped_tts_count = 0
    progress = ProgressTracker(len(missing_files), "Fix Missing")

    for idx, item in enumerate(missing_files):
        src_path = item['src_path']
        target_wav_path = item['target_wav_path']
        text = item['text']
        row = item['row_data']

        target_wav_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Ensure WAV exists
        if not target_wav_path.exists():
            logger.info(f"[{idx+1}/{len(missing_files)}] Generating: {src_path.name}")
            try:
                if engine:
                    safe_plugin = src_path.parent.parent.name
                    safe_voicetype = src_path.parent.name
                    ref_audio_filename = f"ref_fix_{safe_plugin}_{safe_voicetype}_{src_path.stem}_{os.getpid()}.wav"
                    ref_audio_path = TEMP_DIR / ref_audio_filename

                    convert_audio_to_wav(src_path, ref_audio_path, temp_dir=TEMP_DIR)

                    engine.generate(
                        reference_audio=str(ref_audio_path),
                        text=text,
                        output_path=str(target_wav_path),
                    )

                    try:
                        os.remove(ref_audio_path)
                    except OSError as e:
                        logger.debug(f"Cleanup failed for {ref_audio_path}: {e}")
                else:
                    logger.warning(f"TTS not initialized, skipping: {src_path.name}")
                    progress.advance()
                    continue
            except Exception as e:
                logger.error(f"Generation failed {src_path.name}: {e}")
                progress.advance()
                continue
        else:
            skipped_tts_count += 1

        # 2. Prepare Runalip data
        path_parts = src_path.relative_to(SOURCE_VOICE_ROOT).parts
        actual_plugin = path_parts[0] if len(path_parts) >= 2 else "skyrim.esm"
        actual_voicetype = path_parts[1] if len(path_parts) >= 2 else "None"

        runalip_rows.append({
            "State": "",
            "Plugin": actual_plugin,
            "File Name": target_wav_path.name,
            "Voice Type": actual_voicetype,
            "Dialogue 1": "",
            "Dialogue 2": get_pinyin_text(text),
        })

        success_count += 1
        progress.advance()

    logger.info(f"Complete. Generated: {success_count - skipped_tts_count}, Skipped (existed): {skipped_tts_count}")

    if runalip_rows:
        logger.info(f"Running Runalip for {len(runalip_rows)} files...")
        run_runalip(runalip_rows, OUTPUT_DIR / "sound" / "voice", label="missing")

    try:
        shutil.rmtree(TEMP_DIR)
    except Exception:
        pass


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description='Fix missing voice and LIP files')
    parser.add_argument('--engine', default='indextts2', choices=['indextts2', 'qwen', 'fish', 'voxcpm'],
                        help='TTS engine to use')
    args = parser.parse_args()
    main(engine_name=args.engine)
