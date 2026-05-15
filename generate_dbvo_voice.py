import os
import json
import shutil
import logging
import csv
import subprocess
from pathlib import Path
from filter_logic import clean_text_brackets
from utils import (
    PROJECT_ROOT, RUNALIP_EXE,
    convert_audio_to_wav, get_pinyin_text, ProgressTracker,
)
from tts_engine import create_engine

# ================= Configuration =================

DBVO_ROOT = PROJECT_ROOT / "Input/DBVO_Voice"
DBVO_JSON_ROOT = DBVO_ROOT / "DragonbornVoiceOver"
DBVO_SOUND_DIR = DBVO_ROOT / "Sound/DBVO"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN/Sound/DBVO"
TEMP_DIR = PROJECT_ROOT / "temp_dbvo_processing"

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def load_text_map(json_dir):
    """Load all JSON files and build Filename -> ChineseText mapping.
    Prioritizes files with 'zh' or 'cn' in their path.
    """
    text_map = {}
    if not json_dir.exists():
        logger.error(f"JSON directory not found: {json_dir}")
        return text_map

    logger.info(f"Scanning JSON mappings: {json_dir}")
    all_json_files = list(json_dir.glob("**/*.json"))

    zh_files = [f for f in all_json_files if 'zh' in str(f).lower() or 'cn' in str(f).lower()]
    target_files = zh_files if zh_files else all_json_files

    if not target_files:
        logger.warning("No JSON files found")
        return {}

    logger.info(f"Loading {len(target_files)} JSON files")

    for jf in target_files:
        try:
            with open(jf, 'r', encoding='utf-8') as f:
                data = json.load(f)
                for cn_text, filename in data.items():
                    clean_name = filename.strip()
                    if clean_name:
                        text_map[clean_name] = cn_text
        except Exception as e:
            logger.error(f"Failed to read JSON {jf}: {e}")

    logger.info(f"Loaded {len(text_map)} mapping entries")
    return text_map


def run_runalip_dbvo(csv_rows):
    """Generate LIP files for DBVO using a fake Skyrim directory structure.

    DBVO has a flat directory layout that doesn't match Runalip's expected
    Plugin/VoiceType/Filename structure, so we create a temporary workspace
    that mimics the standard layout.
    """
    if not RUNALIP_EXE.exists():
        logger.error(f"Runalip not found: {RUNALIP_EXE}")
        return

    if not csv_rows:
        return

    # 1. Set up temp workspace mimicking standard Skyrim voice structure
    workplace_dir = PROJECT_ROOT / "Temp_Runalip_Workplace_DBVO"
    voice_root = workplace_dir / "sound" / "voice"
    if workplace_dir.exists():
        shutil.rmtree(workplace_dir)
    voice_root.mkdir(parents=True, exist_ok=True)

    logger.info("Preparing Runalip temporary workspace...")

    # 2. Copy files and build mapping
    final_csv_rows = []
    file_mapping = {}  # fake_lip_path -> real_lip_path

    for row in csv_rows:
        real_wav_path = Path(row["_real_path"])
        if not real_wav_path.exists():
            continue

        fake_plugin = row["Plugin"]
        fake_voicetype = row["Voice Type"]

        target_dir = voice_root / fake_plugin / fake_voicetype
        target_dir.mkdir(parents=True, exist_ok=True)

        fake_wav_path = target_dir / row["File Name"]

        try:
            shutil.copy2(str(real_wav_path), str(fake_wav_path))

            file_mapping[str(fake_wav_path.with_suffix('.lip'))] = str(real_wav_path.with_suffix('.lip'))

            clean_row = row.copy()
            del clean_row["_real_path"]
            final_csv_rows.append(clean_row)
        except Exception as e:
            logger.warning(f"Failed to copy file: {e}")

    # 3. Write Runalip CSV
    runalip_csv_path = workplace_dir / "runalip_list.csv"
    csv_headers = ["State", "Plugin", "File Name", "Voice Type", "Dialogue 1", "Dialogue 2"]

    with open(runalip_csv_path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=csv_headers, lineterminator='\r\n')
        writer.writeheader()
        writer.writerows(final_csv_rows)

    # 4. Temp output directory for generated LIPs
    lip_gen_dir = PROJECT_ROOT / "Temp_DBVO_Lip_Output"
    if lip_gen_dir.exists():
        shutil.rmtree(lip_gen_dir)
    lip_gen_dir.mkdir(exist_ok=True)

    cmd = [
        str(RUNALIP_EXE), "-genlips", "SSE",
        str(runalip_csv_path),
        str(voice_root),
        str(lip_gen_dir),
    ]

    logger.info("Running Runalip for LIP generation...")
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', cwd=str(workplace_dir),
        )

        count = 0
        for line in proc.stdout:
            count += 1
            if count < 10 or count % 100 == 0:
                print(f"[Runalip] {line.strip()}")
        try:
            proc.wait(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            logger.error("Runalip timed out after 300s, killed process.")
            return

        # 5. Move generated LIPs back to real locations
        logger.info("Deploying LIP files to output directory...")
        move_count = 0

        for generated_lip in lip_gen_dir.rglob("*.lip"):
            rel_path = generated_lip.relative_to(lip_gen_dir)
            expected_fake_lip = voice_root / rel_path
            real_lip_path_str = file_mapping.get(str(expected_fake_lip))

            if real_lip_path_str:
                target_lip = Path(real_lip_path_str)
                target_lip.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(generated_lip), str(target_lip))
                move_count += 1

        logger.info(f"Runalip complete: {move_count} LIP files deployed.")

    except Exception as e:
        logger.error(f"Runalip error: {e}")
    finally:
        if workplace_dir.exists():
            shutil.rmtree(workplace_dir)
        if lip_gen_dir.exists():
            shutil.rmtree(lip_gen_dir)


def main(engine_name="indextts2"):
    OUTPUT_DIR.parent.mkdir(parents=True, exist_ok=True)
    TEMP_DIR.mkdir(exist_ok=True)

    # 1. Load text mapping
    filename_to_text = load_text_map(DBVO_JSON_ROOT)
    if not filename_to_text:
        logger.error("No valid text mappings found.")
        return

    # 2. Scan source audio files
    logger.info(f"Scanning source audio: {DBVO_SOUND_DIR}")
    tasks = []

    if not DBVO_SOUND_DIR.exists():
        logger.error(f"Source audio directory not found: {DBVO_SOUND_DIR}")
        return

    for file_path in DBVO_SOUND_DIR.rglob("*"):
        if file_path.suffix.lower() not in ['.fuz', '.wav']:
            continue
        if file_path.is_file():
            stem = file_path.stem
            cn_text = filename_to_text.get(stem)
            if cn_text:
                tasks.append({
                    'src_path': file_path,
                    'text': cn_text,
                    'stem': stem,
                })

    if not tasks:
        logger.info("No files to process (no filename matches or directory empty).")
        return

    logger.info(f"Found {len(tasks)} files to process.")

    # 3. Initialize TTS engine
    try:
        engine = create_engine(engine_name)
        engine.initialize()
    except Exception as e:
        logger.error(f"Model loading failed: {e}")
        return

    success_count = 0
    runalip_rows = []
    progress = ProgressTracker(len(tasks), "DBVO Generation")

    # 4. Generate voice
    for i, task in enumerate(tasks):
        src_path = task['src_path']
        cn_text = task['text']
        stem = task['stem']

        rel_path = src_path.relative_to(DBVO_SOUND_DIR)

        # Clean text (remove action descriptions)
        cleaned_text, is_pure_action = clean_text_brackets(cn_text)
        if is_pure_action or not cleaned_text:
            logger.info(f"[{i+1}/{len(tasks)}] Skipping (pure action/no text): {stem}")
            progress.advance()
            continue

        target_wav_path = OUTPUT_DIR / rel_path.with_suffix('.wav')
        target_wav_path.parent.mkdir(parents=True, exist_ok=True)

        # Prepare Runalip data
        group_id = rel_path.parts[0] if len(rel_path.parts) > 1 else "Root"
        pinyin_text = get_pinyin_text(cleaned_text)

        runalip_rows.append({
            "State": "",
            "Plugin": "DBVO_Fake_Plugin",
            "File Name": target_wav_path.name,
            "Voice Type": group_id,
            "Dialogue 1": "",
            "Dialogue 2": pinyin_text,
            "_real_path": str(target_wav_path),
        })

        # Skip if already generated
        if target_wav_path.exists():
            success_count += 1
            progress.advance()
            continue

        temp_prompt = TEMP_DIR / f"prompt_{i}.wav"

        try:
            # A. Convert prompt
            if not convert_audio_to_wav(src_path, temp_prompt, temp_dir=TEMP_DIR):
                progress.advance()
                continue

            # B. Generate voice
            logger.info(f"[{i+1}/{len(tasks)}] Generating: {stem} -> {cleaned_text}")

            if engine.generate(
                reference_audio=str(temp_prompt),
                text=cleaned_text,
                output_path=str(target_wav_path),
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

    # 5. Batch generate LIP files
    if runalip_rows:
        logger.info(f"Generating LIP files for {len(runalip_rows)} entries...")
        run_runalip_dbvo(runalip_rows)

    # Cleanup
    try:
        shutil.rmtree(TEMP_DIR)
    except Exception:
        pass

    logger.info(f"Complete! Generated: {success_count}/{len(tasks)}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description='Generate Chinese voice for DBVO mods')
    parser.add_argument('--engine', default='indextts2', choices=['indextts2', 'qwen', 'fish', 'voxcpm'],
                        help='TTS engine to use')
    args = parser.parse_args()
    main(engine_name=args.engine)
