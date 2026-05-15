"""
Quick comparison: run VoxCPM2 on the same samples from the previous comparison.

Reuses existing reference audio files in Output_CN/_comparison/_refs/ and
sample metadata from Output_CN/_comparison/results.json.
Generates VoxCPM2 output and rebuilds the HTML comparison page.

Usage:
    uv run run_voxcpm_comparison.py
"""
import json
import logging
import time
from pathlib import Path

from tts_engine import create_engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
COMPARISON_DIR = PROJECT_ROOT / "Output_CN" / "_comparison"
RESULTS_JSON = COMPARISON_DIR / "results.json"


def main():
    # Load previous comparison data
    if not RESULTS_JSON.exists():
        logger.error("No previous results.json found. Run compare_engines.py first.")
        return

    data = json.loads(RESULTS_JSON.read_text(encoding="utf-8"))
    samples = data["samples"]
    prev_results = data.get("results", {})

    logger.info(f"Loaded {len(samples)} samples from previous comparison.")

    # Check reference audio exists
    refs_dir = COMPARISON_DIR / "_refs"
    for i in range(len(samples)):
        ref_path = refs_dir / f"{i:02d}_ref.wav"
        if not ref_path.exists():
            logger.error(f"Reference audio missing: {ref_path}")
            return

    # Run VoxCPM2
    voxcpm_dir = COMPARISON_DIR / "voxcpm"
    voxcpm_dir.mkdir(parents=True, exist_ok=True)

    logger.info("Initializing VoxCPM2 engine...")
    engine = create_engine("voxcpm")
    engine.initialize()

    voxcpm_results = []
    for i, sample in enumerate(samples):
        ref_wav = refs_dir / f"{i:02d}_ref.wav"
        out_path = voxcpm_dir / f"{i:02d}_{sample['filename']}.wav"
        logger.info(f"  [{i+1}/{len(samples)}] {sample['text'][:40]}...")

        start = time.time()
        success = engine.generate(
            reference_audio=str(ref_wav),
            text=sample["text"],
            output_path=str(out_path),
            speed=1.0,
            ref_text=sample.get("english_text"),
        )
        elapsed = time.time() - start

        result = {
            "index": i,
            "success": success,
            "generation_time": round(elapsed, 2),
            "output_path": str(out_path) if success else None,
        }

        if success and out_path.exists():
            try:
                import wave
                with wave.open(str(out_path), "r") as wf:
                    frames = wf.getnframes()
                    rate = wf.getframerate()
                    result["duration"] = round(frames / rate, 2)
            except Exception:
                result["duration"] = None

        voxcpm_results.append(result)
        logger.info(f"    {'OK' if success else 'FAIL'} ({elapsed:.1f}s)")

    if hasattr(engine, "shutdown"):
        engine.shutdown()

    # Merge results
    prev_results["voxcpm"] = voxcpm_results

    # Save updated results
    updated_data = {"samples": samples, "results": prev_results}
    RESULTS_JSON.write_text(
        json.dumps(updated_data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info(f"Results saved to: {RESULTS_JSON}")

    # Regenerate HTML with all engines
    from compare_engines import generate_html
    html_path = COMPARISON_DIR / "comparison.html"
    generate_html(samples, prev_results, html_path)

    logger.info("Done! Open comparison.html to listen and compare.")


if __name__ == "__main__":
    main()
