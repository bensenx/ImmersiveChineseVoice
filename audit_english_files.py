import os
import shutil
import logging
from pathlib import Path
from utils import PROJECT_ROOT, convert_audio_to_wav

# ================= Configuration =================

SOURCE_VOICE_ROOT = PROJECT_ROOT / r"Input\SkyrimVoice\sound\voice"
OUTPUT_DIR = PROJECT_ROOT / "Output_CN"
TEMP_DIR = PROJECT_ROOT / "temp_audit"

# =================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def main():
    TEMP_DIR.mkdir(exist_ok=True)
    logger.info("Auditing Output_CN directory for untranslated files...")

    deleted_count = 0
    checked_count = 0

    output_voice_root = OUTPUT_DIR / "sound" / "voice"

    for root, _, files in os.walk(output_voice_root):
        for file in files:
            if not file.lower().endswith('.wav'):
                continue

            checked_count += 1
            if checked_count % 100 == 0:
                logger.info(f"Checked {checked_count} files...")

            output_wav_path = Path(root) / file

            try:
                rel_path = output_wav_path.relative_to(output_voice_root)
                source_dir = SOURCE_VOICE_ROOT / rel_path.parent
                stem = output_wav_path.stem

                # Find source file
                src_file = None
                for ext in ['.fuz', '.xwm', '.wav', '.mp3']:
                    probe = source_dir / (stem + ext)
                    if probe.exists():
                        src_file = probe
                        break

                if not src_file:
                    continue

                # Convert source to temp WAV for comparison
                ref_wav_path = TEMP_DIR / f"check_{stem}.wav"
                convert_audio_to_wav(src_file, ref_wav_path, temp_dir=TEMP_DIR)

                if not ref_wav_path.exists():
                    continue

                # Compare file sizes — if within 1KB, likely untranslated (copied original)
                out_size = output_wav_path.stat().st_size
                ref_size = ref_wav_path.stat().st_size

                if abs(out_size - ref_size) < 1024:
                    logger.warning(f"Suspected untranslated file (size diff={abs(out_size - ref_size)}): {rel_path}")
                    try:
                        os.remove(output_wav_path)
                        lip_path = output_wav_path.with_suffix('.lip')
                        if lip_path.exists():
                            os.remove(lip_path)
                        deleted_count += 1
                    except Exception as e:
                        logger.error(f"Delete failed: {e}")

                try:
                    os.remove(ref_wav_path)
                except Exception:
                    pass

            except Exception as e:
                logger.error(f"Error checking {file}: {e}")

    try:
        shutil.rmtree(TEMP_DIR)
    except Exception:
        pass

    logger.info(f"Audit complete. Checked: {checked_count}, Deleted: {deleted_count} suspected untranslated files.")
    logger.info("Run check_and_fix_missing.py to regenerate deleted files.")


if __name__ == "__main__":
    main()
