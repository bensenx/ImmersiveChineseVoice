import os
import csv
import shutil
import logging
import re
import threading
import queue
from pathlib import Path
from filter_logic import should_skip_voice
from whitelist_logic import is_in_whitelist
from utils import (
    PROJECT_ROOT, FFPROBE_EXE,
    convert_audio_to_wav, get_audio_duration, get_pinyin_text,
    build_file_index, match_source_file, run_runalip,
    ProgressTracker, GenerationManifest,
)
from tts_engine import create_engine, DEFAULT_ENGINE

# ================= Configuration =================

SOURCE_VOICE_ROOT = PROJECT_ROOT / r"Input\SkyrimVoice\sound\voice"
CSV_FILE = PROJECT_ROOT / r"Input\LazyVoiceFinder_export.csv"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
TEMP_DIR = PROJECT_ROOT / "temp_processing"

MIXED_LOG_FILE = PROJECT_ROOT / "manual_fix_required.txt"

RUNALIP_BATCH_SIZE = 500  # Run Runalip every N files for crash safety

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def calculate_dynamic_speed(text, original_duration):
    """Calculate recommended speech speed.

    Strategy: natural speed priority, no forced duration matching.
    - Estimate natural Chinese reading duration.
    - If required speed is in [0.9, 1.15], use it (lip-sync matching).
    - If outside that range, clamp to near-natural (0.95 or 1.1).
    """
    if not original_duration or original_duration <= 0:
        return 1.0

    clean_text = re.sub(r'[^\w\s]', '', text)
    char_count = len(clean_text)
    punct_count = len(text) - char_count

    # ~0.24s per Chinese character, ~0.15s per punctuation, 0.3s base buffer
    natural_duration = (char_count * 0.24) + (punct_count * 0.15) + 0.3
    required_speed = natural_duration / original_duration

    if 0.9 <= required_speed <= 1.15:
        return required_speed
    if required_speed < 0.9:
        return 0.95
    if required_speed > 1.15:
        return 1.1
    return 1.0


# ============ Producer-Consumer Audio Conversion ============

class AudioConversionProducer:
    """Background thread that pre-converts reference audio to WAV.

    Stays ~2-3 items ahead of the TTS consumer, overlapping FFmpeg I/O
    with GPU inference to save ~100-200ms per file.
    """

    def __init__(self, temp_dir, max_ahead=3):
        self._temp_dir = temp_dir
        self._queue = queue.Queue(maxsize=max_ahead)
        self._thread = None
        self._tasks = []
        self._stop_event = threading.Event()

    def submit(self, src_path, ref_audio_path):
        """Queue a conversion task."""
        self._tasks.append((src_path, ref_audio_path))

    def start(self):
        """Start the background conversion thread."""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        for src_path, ref_audio_path in self._tasks:
            if self._stop_event.is_set():
                break
            success = convert_audio_to_wav(src_path, ref_audio_path, temp_dir=self._temp_dir)
            self._queue.put((ref_audio_path, success))

    def get_next(self, timeout=60):
        """Get next converted audio. Blocks until ready."""
        return self._queue.get(timeout=timeout)

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)


def _load_english_lookup(english_csv_path):
    """Load English dialogue CSV as a (plugin, voice_type, stem) → text lookup."""
    lookup = {}
    try:
        with open(english_csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                plugin = row.get('Plugin', '').strip().lower()
                voice_type = row.get('Voice Type', '').strip().lower()
                file_name = row.get('File Name', '').strip()
                english_text = row.get('Dialogue 1 - English', '').strip()
                if file_name and english_text:
                    stem = Path(file_name).stem.lower()
                    lookup[(plugin, voice_type, stem)] = english_text
        logger.info(f"Loaded {len(lookup)} English ref_text entries from {english_csv_path}")
        if not lookup:
            logger.warning(
                "No ref_text entries loaded. Check that the CSV has columns: "
                "'Plugin', 'Voice Type', 'File Name', 'Dialogue 1 - English'"
            )
    except Exception as e:
        logger.warning(f"Failed to load English CSV ({english_csv_path}): {e}")
    return lookup


def main(engine_name=DEFAULT_ENGINE, speed_match=False, english_csv=None):
    OUTPUT_DIR.mkdir(exist_ok=True)
    TEMP_DIR.mkdir(exist_ok=True)

    # 1. Load manifest for incremental generation
    manifest = GenerationManifest()
    # Recorded alongside each entry so that switching engines re-generates
    # instead of silently reusing the previous engine's output.
    manifest_params = {"engine": engine_name}

    # Load English ref_text lookup (for Qwen voice cloning quality)
    english_lookup = {}
    if english_csv:
        english_lookup = _load_english_lookup(english_csv)

    # 2. Read CSV and pre-filter
    logger.info("Reading CSV and pre-filtering...")
    try:
        with open(CSV_FILE, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            all_rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as e:
        logger.error(f"Failed to read CSV ({CSV_FILE}): {e}. Ensure the file is UTF-8 with BOM.")
        return

    # Build file index
    file_map = build_file_index(SOURCE_VOICE_ROOT)

    # Pre-filter: resolve all rows and check manifest BEFORE loading TTS
    tasks = []
    skip_count = 0
    manifest_skip_count = 0
    mixed_audio_logs = []

    for row in all_rows:
        file_name_raw = row.get('File Name', '').strip()
        raw_text = row.get('Dialogue 1 - English', '').strip()

        if not file_name_raw or not raw_text:
            continue

        state_val = row.get('State', '').lower()
        if 'bad file' in state_val or 'no voice' in state_val:
            skip_count += 1
            continue

        # Unified filter logic
        should_skip, skip_reason, chinese_text = should_skip_voice(
            file_name_raw, raw_text,
            row.get('Voice Type', ''),
            row.get('Dialogue 2', ''),
        )

        if should_skip:
            current_plugin = row.get('Plugin', 'skyrim.esm')
            if is_in_whitelist(file_name_raw, row.get('Voice Type', ''), current_plugin):
                should_skip = False
            else:
                skip_count += 1
                continue

        stem_name = Path(file_name_raw).stem.lower()

        # Find source file
        possible_paths = file_map.get(stem_name, [])
        if not possible_paths:
            skip_count += 1
            continue

        csv_plugin = row.get('Plugin', '').strip()
        csv_voice_type = row.get('Voice Type', '').strip()
        src_file_path = match_source_file(possible_paths, csv_plugin, csv_voice_type, SOURCE_VOICE_ROOT)

        if not src_file_path:
            skip_count += 1
            continue

        # Determine output path
        try:
            rel_path = src_file_path.relative_to(SOURCE_VOICE_ROOT).parent
        except ValueError:
            rel_path = Path(".")

        target_folder = OUTPUT_DIR / "sound" / "voice" / rel_path
        target_wav_name = Path(file_name_raw).with_suffix('.wav').name
        target_wav_path = target_folder / target_wav_name
        target_lip_path = target_folder / Path(file_name_raw).with_suffix('.lip').name

        # Manifest key: Plugin/VoiceType/filename
        manifest_key = GenerationManifest.make_key(csv_plugin, csv_voice_type, stem_name)

        # Check manifest — skip if already generated with same text and params
        if not manifest.should_generate(manifest_key, chinese_text, target_wav_path,
                                        target_lip_path, params=manifest_params):
            manifest_skip_count += 1
            continue

        # Log mixed text
        if raw_text != chinese_text:
            mixed_audio_logs.append(f"{file_name_raw} | {raw_text}")

        # Look up English ref_text for voice cloning
        ref_text = english_lookup.get((csv_plugin.lower(), csv_voice_type.lower(), stem_name))

        tasks.append({
            'row': row,
            'file_name_raw': file_name_raw,
            'chinese_text': chinese_text,
            'src_file_path': src_file_path,
            'target_wav_path': target_wav_path,
            'target_folder': target_folder,
            'target_wav_name': target_wav_name,
            'stem_name': stem_name,
            'manifest_key': manifest_key,
            'ref_text': ref_text,
        })

    logger.info(f"Pre-filter: {len(tasks)} to generate, {manifest_skip_count} manifest hits, {skip_count} filtered")

    # Early exit: if nothing to generate, don't load TTS model
    if not tasks:
        logger.info("Nothing to generate. All files up to date.")
        manifest.save()
        return

    # 3. Initialize TTS engine (only after confirming work exists)
    try:
        engine = create_engine(engine_name)
        engine.initialize()
    except Exception as e:
        error_msg = str(e).lower()
        if '_kaldifst' not in error_msg and 'dll load failed' not in error_msg:
            logger.error(f"Model loading failed: {e}")
        return

    # 4. Set up producer-consumer audio conversion
    producer = AudioConversionProducer(TEMP_DIR)
    for task in tasks:
        ref_audio_filename = f"ref_{task['src_file_path'].parent.parent.name}_{task['src_file_path'].parent.name}_{task['stem_name']}.wav"
        task['ref_audio_path'] = TEMP_DIR / ref_audio_filename
        producer.submit(task['src_file_path'], task['ref_audio_path'])

    producer.start()

    # 5. Process tasks with periodic Runalip batching
    success_count = 0
    runalip_rows = []
    runalip_total_lip_count = 0
    progress = ProgressTracker(len(tasks), "Voice Generation")

    for i, task in enumerate(tasks):
        file_name_raw = task['file_name_raw']
        chinese_text = task['chinese_text']
        target_wav_path = task['target_wav_path']
        target_wav_name = task['target_wav_name']
        row = task['row']
        manifest_key = task['manifest_key']

        task['target_folder'].mkdir(parents=True, exist_ok=True)

        try:
            # Get pre-converted audio from producer thread
            ref_audio_path, conversion_ok = producer.get_next(timeout=120)

            if not conversion_ok:
                manifest.record_failure(manifest_key, chinese_text, params=manifest_params)
                progress.advance()
                continue

            # Calculate speed
            if speed_match:
                orig_duration = get_audio_duration(ref_audio_path)
                dynamic_speed = calculate_dynamic_speed(chinese_text, orig_duration)
            else:
                dynamic_speed = 1.0

            # Generate audio
            success = engine.generate(
                reference_audio=str(ref_audio_path),
                text=chinese_text,
                output_path=str(target_wav_path),
                speed=dynamic_speed,
                ref_text=task.get('ref_text'),
            )

            if not success:
                shutil.copy2(str(ref_audio_path), str(target_wav_path))

            logger.info(f"[{success_count + 1}] Generated: {file_name_raw} (Spd: {dynamic_speed:.2f})")

            # Clean up reference audio
            try:
                os.remove(ref_audio_path)
            except OSError as e:
                logger.debug(f"Cleanup failed for {ref_audio_path}: {e}")

            pinyin_text = get_pinyin_text(chinese_text)

            runalip_rows.append({
                "State": "",
                "Plugin": row.get('Plugin', 'skyrim.esm'),
                "File Name": target_wav_name,
                "Voice Type": row.get('Voice Type', 'None'),
                "Dialogue 1": "",
                "Dialogue 2": pinyin_text,
            })

            manifest.record(manifest_key, chinese_text, params=manifest_params)
            success_count += 1

        except Exception as e:
            logger.error(f"Processing failed {file_name_raw}: {e}")
            manifest.record_failure(task['manifest_key'], chinese_text, params=manifest_params)

        progress.advance()

        # Periodic Runalip batching (crash safety)
        if len(runalip_rows) >= RUNALIP_BATCH_SIZE:
            logger.info(f"Running periodic Runalip batch ({len(runalip_rows)} files)...")
            batch_label = f"main_batch{runalip_total_lip_count}"
            run_runalip(runalip_rows, OUTPUT_DIR / "sound" / "voice", label=batch_label)
            runalip_total_lip_count += len(runalip_rows)
            runalip_rows = []

    producer.stop()

    logger.info(f"Voice synthesis complete. Success: {success_count}, Skipped: {skip_count}")

    # Write mixed audio log
    if mixed_audio_logs:
        with open(MIXED_LOG_FILE, 'w', encoding='utf-8') as f:
            f.write("File Name | Original Text (Contains SFX)\n")
            f.write("----------------------------------------\n")
            f.write("\n".join(mixed_audio_logs))
        logger.info(f"Mixed audio log: {MIXED_LOG_FILE}")

    # Final Runalip batch for remaining files
    if runalip_rows:
        logger.info(f"Running final Runalip batch ({len(runalip_rows)} files)...")
        run_runalip(runalip_rows, OUTPUT_DIR / "sound" / "voice", label="main_final")

    # Save manifest
    manifest.save()

    # Cleanup
    try:
        shutil.rmtree(TEMP_DIR)
    except Exception:
        pass

    logger.info("All tasks complete!")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description='Generate Chinese voice for Skyrim')
    parser.add_argument('--engine', default='indextts2', choices=['indextts2', 'qwen', 'fish', 'voxcpm'],
                        help='TTS engine to use')
    parser.add_argument('--speed-match', action='store_true',
                        help='Enable dynamic speed matching to original audio duration')
    parser.add_argument('--english-csv', type=str, default=None,
                        help='CSV with English dialogue for voice clone ref_text (improves Qwen TTS quality)')
    args = parser.parse_args()
    main(engine_name=args.engine, speed_match=args.speed_match, english_csv=args.english_csv)
