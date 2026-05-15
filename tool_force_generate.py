import os
import csv
import shutil
import logging
from pathlib import Path
from filter_logic import clean_text_brackets
from utils import (
    PROJECT_ROOT,
    convert_audio_to_wav, get_pinyin_text,
    build_file_index, match_source_file, run_runalip,
)
from tts_engine import create_engine

# ================= Configuration =================

SOURCE_VOICE_ROOT = PROJECT_ROOT / r"Input\SkyrimVoice\sound\voice"
CSV_FILE = PROJECT_ROOT / r"Input\Whitelist.csv"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
TEMP_DIR = PROJECT_ROOT / "temp_processing_force"

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def main(engine_name="indextts2"):
    OUTPUT_DIR.mkdir(exist_ok=True)
    TEMP_DIR.mkdir(exist_ok=True)

    if not CSV_FILE.exists():
        logger.error(f"Whitelist file not found: {CSV_FILE}")
        return

    # 1. Initialize TTS engine
    try:
        engine = create_engine(engine_name)
        engine.initialize()
    except Exception as e:
        logger.error(f"Model loading failed: {e}")
        return

    # 2. Build file index
    file_map = build_file_index(SOURCE_VOICE_ROOT)

    # 3. Process whitelist CSV
    runalip_rows = []
    logger.info(f"Processing whitelist: {CSV_FILE} ...")
    success_count = 0
    skip_count = 0

    try:
        f = open(CSV_FILE, 'r', encoding='utf-8-sig')
    except (UnicodeDecodeError, OSError) as e:
        logger.error(f"Failed to read CSV ({CSV_FILE}): {e}. Ensure the file is UTF-8 with BOM.")
        return
    with f:
        reader = csv.DictReader(f)

        for i, row in enumerate(reader):
            file_name_raw = row.get('File Name', '').strip()
            raw_text = row.get('Dialogue 1 - English', '').strip()

            if not file_name_raw or not raw_text:
                continue

            # Clean text (remove bracket content)
            cleaned_text, _ = clean_text_brackets(raw_text)
            is_empty_text = not cleaned_text
            chinese_text = cleaned_text

            stem_name = Path(file_name_raw).stem.lower()

            # A. Find source file
            possible_paths = file_map.get(stem_name, [])
            if not possible_paths:
                logger.warning(f"Source file not found: {file_name_raw}")
                skip_count += 1
                continue

            csv_plugin = row.get('Plugin', '').strip()
            csv_voice_type = row.get('Voice Type', '').strip()
            src_file_path = match_source_file(possible_paths, csv_plugin, csv_voice_type, SOURCE_VOICE_ROOT)

            if not src_file_path:
                logger.warning(f"Cannot locate unique source: {file_name_raw} (candidates: {len(possible_paths)})")
                skip_count += 1
                continue

            # B. Determine output path
            try:
                rel_path = src_file_path.relative_to(SOURCE_VOICE_ROOT).parent
            except ValueError:
                rel_path = Path(".")

            target_folder = OUTPUT_DIR / "sound" / "voice" / rel_path
            target_folder.mkdir(parents=True, exist_ok=True)

            target_wav_name = Path(file_name_raw).with_suffix('.wav').name
            target_wav_path = target_folder / target_wav_name

            try:
                # Force regenerate (overwrite)
                safe_plugin = csv_plugin.replace('.', '_').lower()
                ref_audio_filename = f"ref_force_{safe_plugin}_{csv_voice_type.lower()}_{stem_name}.wav"
                ref_audio_path = TEMP_DIR / ref_audio_filename
                convert_audio_to_wav(src_file_path, ref_audio_path, temp_dir=TEMP_DIR)

                if is_empty_text:
                    logger.info(f"[{success_count+1}] Empty text, copying original: {file_name_raw}")
                    shutil.copy2(str(ref_audio_path), str(target_wav_path))
                else:
                    logger.info(f"[{success_count+1}] Force generating: {file_name_raw}")
                    if not engine.generate(
                        reference_audio=str(ref_audio_path),
                        text=chinese_text,
                        output_path=str(target_wav_path),
                    ):
                        # Fallback: copy original
                        shutil.copy2(str(ref_audio_path), str(target_wav_path))

                try:
                    os.remove(ref_audio_path)
                except Exception:
                    pass

                # E. Prepare Runalip data
                pinyin_text = get_pinyin_text(chinese_text) if chinese_text else ""

                runalip_rows.append({
                    "State": "",
                    "Plugin": row.get('Plugin', 'skyrim.esm'),
                    "File Name": target_wav_name,
                    "Voice Type": row.get('Voice Type', 'None'),
                    "Dialogue 1": "",
                    "Dialogue 2": pinyin_text,
                })
                success_count += 1

            except Exception as e:
                logger.error(f"Processing failed {file_name_raw}: {e}")

    logger.info(f"Whitelist generation complete. Success: {success_count}, Skipped: {skip_count}")

    # 5. Runalip LIP generation
    if runalip_rows:
        run_runalip(runalip_rows, OUTPUT_DIR / "sound" / "voice", label="whitelist")

    try:
        shutil.rmtree(TEMP_DIR)
    except Exception:
        pass

    logger.info("Whitelist task complete!")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description='Force-generate voice for whitelist entries')
    parser.add_argument('--engine', default='indextts2', choices=['indextts2', 'qwen', 'fish', 'voxcpm'],
                        help='TTS engine to use')
    args = parser.parse_args()
    main(engine_name=args.engine)
