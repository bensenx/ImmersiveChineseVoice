"""
A/B comparison test between TTS engines.

Selects diverse test samples from the CSV, runs both engines on identical inputs,
collects timing metrics, and generates a side-by-side HTML listening page.

Usage:
    uv run compare_engines.py                              # IndexTTS2 vs Fish Speech
    uv run compare_engines.py --engines indextts2 voxcpm   # IndexTTS2 vs VoxCPM2
    uv run compare_engines.py --engines indextts2 qwen     # IndexTTS2 vs Qwen
    uv run compare_engines.py --engines indextts2 qwen fish voxcpm  # All four
"""
import csv
import json
import logging
import os
import re
import time
import argparse
from pathlib import Path
from html import escape

from utils import PROJECT_ROOT, convert_audio_to_wav, build_file_index, match_source_file
from tts_engine import create_engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

CSV_FILE = PROJECT_ROOT / r"Input\LazyVoiceFinder_export.csv"
# Try both common layouts for Skyrim voice extraction
_VOICE_ROOT_A = PROJECT_ROOT / r"Input\SkyrimVoice\sound\voice"
_VOICE_ROOT_B = PROJECT_ROOT / r"Input\SkyrimVoice\voice"
SOURCE_VOICE_ROOT = _VOICE_ROOT_A if _VOICE_ROOT_A.exists() else _VOICE_ROOT_B
COMPARISON_DIR = PROJECT_ROOT / "Output_CN" / "_comparison"

ENGLISH_CSV_FILE = PROJECT_ROOT / r"Input\LazyVoiceFinder_english.csv"
ENGLISH_LOOKUP_JSON = PROJECT_ROOT / r"Input\english_dialogue_lookup.json"

# Target sample distribution
SAMPLE_TARGETS = {
    "short": 3,    # 5-10 chars (avoid single-word utterances)
    "medium": 4,   # 10-30 chars
    "long": 3,     # 40+ chars
}


def classify_length(text):
    clean = re.sub(r"[^\w]", "", text)
    n = len(clean)
    if 5 <= n < 10:
        return "short"
    elif 10 <= n <= 30:
        return "medium"
    elif n > 40:
        return "long"
    return None  # skip very short (<5) and gap (31-40)


def load_english_lookup(english_csv_path=None):
    """Build {file_stem_lower: english_text} lookup.

    Tries JSON lookup first (built from Skyrim dialogue data + FormID matching),
    falls back to English CSV.
    """
    lookup = {}

    # Primary: JSON lookup from skyrim_dialogue.csv + FormID cross-reference
    if ENGLISH_LOOKUP_JSON.exists():
        import json as _json
        lookup = _json.loads(ENGLISH_LOOKUP_JSON.read_text(encoding="utf-8"))
        return lookup

    # Fallback: English CSV from LazyVoiceFinder
    csv_path = english_csv_path or ENGLISH_CSV_FILE
    if csv_path.exists():
        with open(csv_path, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                fn = row.get("File Name", "").strip()
                eng = row.get("Dialogue 1 - English", "").strip()
                if fn and eng:
                    lookup[Path(fn).stem.lower()] = eng
    return lookup


def select_samples(csv_path, source_root, english_csv_path=None, num_samples=10):
    """Select diverse test samples from the CSV."""
    logger.info("Selecting test samples from CSV...")

    file_index = build_file_index(source_root)
    english_lookup = load_english_lookup(english_csv_path or ENGLISH_CSV_FILE)
    logger.info(f"English transcript lookup: {len(english_lookup)} entries")
    buckets = {"short": [], "medium": [], "long": []}

    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            # Chinese text is in "Dialogue 1 - English" (despite the header name)
            text = row.get("Dialogue 1 - English", "").strip()
            if not text or len(text) < 2:
                continue

            filename = row.get("File Name", "").strip()
            voice_type = row.get("Voice Type", "").strip()
            plugin = row.get("Plugin", "").strip()

            if not filename or not voice_type or not plugin:
                continue

            # Find source audio via file index
            stem = Path(filename).stem.lower()
            possible_paths = file_index.get(stem, [])
            if not possible_paths:
                continue

            source = match_source_file(possible_paths, plugin, voice_type, source_root)
            if not source or not os.path.exists(source):
                continue

            category = classify_length(text)
            if category is None:
                continue

            # Look up actual English transcript for the reference audio.
            # Fish Speech needs the English transcript to separate voice
            # identity from language — without it, cross-lingual cloning
            # (English ref → Chinese target) produces English output.
            english_text = english_lookup.get(stem, "")

            buckets[category].append({
                "filename": stem,
                "voice_type": voice_type,
                "plugin": plugin,
                "text": text,
                "source_audio": str(source),
                "english_text": english_text,
                "_has_english": bool(english_text),
            })

    # Select from each bucket, preferring samples WITH English transcripts
    samples = []
    for cat, target in SAMPLE_TARGETS.items():
        pool = buckets[cat]
        if not pool:
            logger.warning(f"No samples found for category '{cat}'")
            continue
        # Prefer samples with English transcripts (needed for Fish Speech)
        with_eng = [s for s in pool if s.get("_has_english")]
        without_eng = [s for s in pool if not s.get("_has_english")]
        # Pick evenly spaced for diversity
        selected = []
        if with_eng:
            step = max(1, len(with_eng) // (target * 3))
            selected = with_eng[::step][:target]
        # Fill remaining from pool without English if needed
        if len(selected) < target and without_eng:
            step = max(1, len(without_eng) // ((target - len(selected)) * 3))
            selected.extend(without_eng[::step][:target - len(selected)])
        samples.extend(selected)
        n_eng = sum(1 for s in selected if s.get("_has_english"))
        logger.info(f"  {cat}: selected {len(selected)}/{target} ({n_eng} with English ref) (pool: {len(pool)})")

    logger.info(f"Total samples selected: {len(samples)}")
    return samples


def run_engine_on_samples(engine_name, samples, output_dir):
    """Run a TTS engine on all samples, return timing results."""
    output_dir.mkdir(parents=True, exist_ok=True)
    logger.info(f"Running engine '{engine_name}' on {len(samples)} samples...")

    engine = create_engine(engine_name)
    engine.initialize()

    results = []
    try:
        for i, sample in enumerate(samples):
            out_path = output_dir / f"{i:02d}_{sample['filename']}.wav"
            logger.info(f"  [{i+1}/{len(samples)}] {sample['text'][:30]}...")

            # Convert reference audio to WAV if needed
            ref_wav = output_dir / f"_ref_{i:02d}.wav"
            convert_audio_to_wav(sample["source_audio"], str(ref_wav))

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

            results.append(result)
            logger.info(f"    {'OK' if success else 'FAIL'} ({elapsed:.1f}s)")
    finally:
        if hasattr(engine, "shutdown"):
            engine.shutdown()

    return results


def generate_html(samples, engine_results, output_path):
    """Generate side-by-side HTML comparison page."""
    engines = list(engine_results.keys())

    html_parts = ["""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>TTS Engine A/B Comparison | 语音引擎对比测试</title>
<style>
body { font-family: -apple-system, "Microsoft YaHei", sans-serif; max-width: 1200px; margin: 0 auto; padding: 20px; background: #f5f5f5; }
h1 { text-align: center; color: #333; }
.sample { background: white; border-radius: 8px; padding: 20px; margin: 20px 0; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
.sample h3 { margin-top: 0; color: #555; }
.text { font-size: 1.1em; padding: 10px; background: #f0f7ff; border-radius: 4px; margin-bottom: 15px; }
.audio-row { display: flex; gap: 20px; flex-wrap: wrap; margin: 10px 0; }
.audio-col { flex: 1; min-width: 250px; }
.audio-col label { font-weight: bold; display: block; margin-bottom: 5px; color: #444; }
audio { width: 100%; }
.metrics { font-size: 0.9em; color: #666; margin-top: 5px; }
table { width: 100%; border-collapse: collapse; margin-top: 20px; }
th, td { padding: 8px 12px; border: 1px solid #ddd; text-align: center; }
th { background: #f0f0f0; }
.summary { background: white; border-radius: 8px; padding: 20px; margin-top: 30px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
</style>
</head>
<body>
<h1>TTS Engine A/B Comparison | 语音引擎对比测试</h1>
"""]

    for i, sample in enumerate(samples):
        text_esc = escape(sample["text"])
        html_parts.append(f"""
<div class="sample">
<h3>Sample {i+1}: {escape(sample['voice_type'])} — {escape(sample['plugin'])}</h3>
<div class="text">📝 {text_esc}</div>
<div class="audio-row">
<div class="audio-col">
<label>🎯 Original Reference</label>
<audio controls preload="none"><source src="../_comparison/_refs/{i:02d}_ref.wav" type="audio/wav"></audio>
</div>
""")

        for eng in engines:
            res = engine_results[eng][i]
            if res["success"] and res["output_path"]:
                rel_path = os.path.relpath(res["output_path"], str(output_path.parent))
                metrics = f"⏱ {res['generation_time']}s"
                if res.get("duration"):
                    metrics += f" | 📏 {res['duration']}s"
                html_parts.append(f"""
<div class="audio-col">
<label>🔊 {escape(eng)}</label>
<audio controls preload="none"><source src="{escape(rel_path)}" type="audio/wav"></audio>
<div class="metrics">{metrics}</div>
</div>
""")
            else:
                html_parts.append(f"""
<div class="audio-col">
<label>🔊 {escape(eng)}</label>
<div style="color:red">Generation failed</div>
</div>
""")

        html_parts.append("</div></div>")

    # Summary table
    html_parts.append("""
<div class="summary">
<h2>Summary | 总结</h2>
<table>
<tr><th>Sample</th><th>Text</th>""")
    for eng in engines:
        html_parts.append(f"<th>{escape(eng)} Time</th><th>{escape(eng)} Duration</th>")
    html_parts.append("</tr>")

    for i, sample in enumerate(samples):
        html_parts.append(f"<tr><td>{i+1}</td><td>{escape(sample['text'][:30])}</td>")
        for eng in engines:
            res = engine_results[eng][i]
            t = f"{res['generation_time']}s" if res["success"] else "FAIL"
            d = f"{res.get('duration', '-')}s" if res.get("duration") else "-"
            html_parts.append(f"<td>{t}</td><td>{d}</td>")
        html_parts.append("</tr>")

    html_parts.append("</table></div></body></html>")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("".join(html_parts), encoding="utf-8")
    logger.info(f"HTML comparison page written to: {output_path}")


def main():
    parser = argparse.ArgumentParser(description="A/B comparison between TTS engines")
    parser.add_argument("--engines", nargs="+", default=["voxcpm", "indextts2"],
                        help="Engines to compare (e.g. voxcpm indextts2 cosyvoice3 qwen)")
    parser.add_argument("--samples", type=int, default=10,
                        help="Number of test samples (default: 10)")
    parser.add_argument("--english-csv", type=str, default=None,
                        help="CSV with English dialogue for ref_text")
    args = parser.parse_args()

    # Select test samples
    eng_csv = Path(args.english_csv) if args.english_csv else ENGLISH_CSV_FILE
    samples = select_samples(CSV_FILE, SOURCE_VOICE_ROOT, eng_csv, args.samples)
    if not samples:
        logger.error("No valid samples found. Check Input/ directory.")
        return

    # Copy reference audio to comparison dir for HTML playback
    refs_dir = COMPARISON_DIR / "_refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    for i, sample in enumerate(samples):
        ref_out = refs_dir / f"{i:02d}_ref.wav"
        convert_audio_to_wav(sample["source_audio"], str(ref_out))

    # Run each engine
    engine_results = {}
    for eng_name in args.engines:
        eng_dir = COMPARISON_DIR / eng_name
        try:
            results = run_engine_on_samples(eng_name, samples, eng_dir)
            engine_results[eng_name] = results
        except Exception as e:
            logger.error(f"Engine '{eng_name}' failed: {e}")
            engine_results[eng_name] = [
                {"index": i, "success": False, "generation_time": 0, "output_path": None}
                for i in range(len(samples))
            ]

    # Generate comparison HTML
    html_path = COMPARISON_DIR / "comparison.html"
    generate_html(samples, engine_results, html_path)

    # Save raw results as JSON
    json_path = COMPARISON_DIR / "results.json"
    json_path.write_text(json.dumps({
        "samples": samples,
        "results": {k: v for k, v in engine_results.items()},
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info(f"Raw results saved to: {json_path}")

    logger.info("Comparison complete! Open comparison.html to listen and score.")


if __name__ == "__main__":
    main()
