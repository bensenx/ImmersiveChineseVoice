"""Does an aggregated speaker reference actually stabilise the voice?

Generates the same lines three ways and scores them, so the idea can be
adopted or dropped on evidence rather than on impression:

  per-line          reference = that line's own original audio (current behaviour)
  voice-bank        reference = clips pooled from the same voice type
  voice-bank+emo    reference = the bank, plus the line's own audio as a
                    separate emotion prompt (IndexTTS2 only)

The number that decides it is `consist` from eval_audio: mean pairwise cosine
similarity between generated clips *within* one voice type. If pooling does
not raise it, it is not stabilising anything and the idea should be dropped
before a feature is built around it.

Two controls matter:
  * lines under test are excluded from the bank built for them, so the bank
    never contains the answer;
  * every mode generates the identical set of lines, so `consist` differences
    cannot come from the text.

Usage:
  uv run --project index-tts scripts/voice_bank_experiment.py
  ... then: uv run scripts/eval_audio.py --items Output_CN/_voice_bank_exp/eval_items.json
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from collections import defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from utils import convert_audio_to_wav, get_audio_duration  # noqa: E402
from voice_bank import build_voice_bank, list_source_clips  # noqa: E402

logger = logging.getLogger("vb-exp")

SOURCE_ROOT = PROJECT_ROOT / "Input" / "SkyrimVoice" / "sound" / "voice"
CSV_PATH = PROJECT_ROOT / "Input" / "LazyVoiceFinder_export.csv"
OUT_DIR = PROJECT_ROOT / "Output_CN" / "_voice_bank_exp"

#: A generic type shared by many NPCs, a second generic one, and a unique NPC.
#: Consistency only means something across several lines of the same speaker,
#: which is why each voice type contributes a block of lines rather than one.
DEFAULT_VOICE_TYPES = [
    ("skyrim.esm", "maleeventoned"),
    ("skyrim.esm", "femaleeventoned"),
    ("skyrim.esm", "femaleuniquedelphine"),
]

MODES = ("per-line", "voice-bank", "voice-bank+emo")

DEFAULT_EMO_ALPHAS = (0.0, 0.4, 0.8, 1.0)


def _english_for(stem: str) -> str:
    """Original English line, for judging whether the translation and the
    cloned delivery match the source. Empty when not in the lookup."""
    from voice_bank import _load_english_lookup
    return _load_english_lookup().get(stem.lower(), "")


def collect_lines(voice_types, per_type: int, ref_dir: Path,
                  min_ref_seconds: float = 0.0) -> dict[tuple[str, str], list[dict]]:
    """Find translated lines that also have source audio, grouped by voice type.

    `min_ref_seconds` filters on the *decoded* reference length. It matters:
    Skyrim is full of one-second barks, and a speaker embedding taken from
    0.65s of audio is mostly noise. Without this knob an experiment can only
    ever see the short-clip regime and would not know it.
    """
    wanted = {(p.lower(), v.lower()) for p, v in voice_types}
    available = {
        (p.lower(), v.lower()): {c.stem.lower(): c for c in list_source_clips(SOURCE_ROOT, p, v)}
        for p, v in voice_types
    }
    ref_dir.mkdir(parents=True, exist_ok=True)

    found: dict[tuple[str, str], list[dict]] = defaultdict(list)
    with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            plugin = (row.get("Plugin") or "").strip()
            vtype = (row.get("Voice Type") or "").strip()
            key = (plugin.lower(), vtype.lower())
            if key not in wanted or len(found[key]) >= per_type:
                continue
            text = (row.get("Dialogue 1 - English") or "").strip()
            stem = Path((row.get("File Name") or "").strip()).stem.lower()
            # Very short lines carry too little audio to judge a voice by.
            if not text or not stem or len(text) < 8:
                continue
            source = available[key].get(stem)
            if not source:
                continue

            # Decode here rather than in a later pass: the duration filter
            # needs the decoded file, and it doubles as the per-line reference.
            own = ref_dir / f"{vtype}__{stem}.wav"
            if not own.exists() and not convert_audio_to_wav(source, own):
                continue
            if min_ref_seconds and (get_audio_duration(own) or 0) < min_ref_seconds:
                continue

            found[key].append({
                "stem": stem, "plugin": plugin, "voice_type": vtype,
                "text": text, "source": source, "own_ref": own,
            })
            if all(len(found[k]) >= per_type for k in wanted):
                break
    return found


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--per-type", type=int, default=6,
                        help="lines per voice type (>=3 for a meaningful consistency figure)")
    parser.add_argument("--emo-alphas", type=float, nargs="+", default=list(DEFAULT_EMO_ALPHAS),
                        help="emotion strengths to sweep for voice-bank+emo")
    parser.add_argument("--min-ref-seconds", type=float, default=0.0,
                        help="only use lines whose original audio is at least this "
                             "long; short barks make speaker embeddings unreliable")
    parser.add_argument("--modes", nargs="+", default=list(MODES), choices=list(MODES))
    parser.add_argument("-o", "--out-dir", type=Path, default=OUT_DIR)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s", force=True)

    if not SOURCE_ROOT.is_dir():
        logger.error("Source voices not found at %s", SOURCE_ROOT)
        return 1

    # IndexTTS2Engine.generate() chdir's into index-tts/, so any relative path
    # handed to it would resolve against the wrong directory.
    args.out_dir = args.out_dir.resolve()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    ref_dir = args.out_dir / "_refs"

    logger.info("Collecting lines (min reference %.1fs)...", args.min_ref_seconds)
    by_type = collect_lines(DEFAULT_VOICE_TYPES, args.per_type, ref_dir,
                            args.min_ref_seconds)
    for (plugin, vtype), lines in by_type.items():
        durations = sorted(get_audio_duration(ln["own_ref"]) or 0 for ln in lines)
        logger.info("  %s/%s: %d lines, ref %.2f-%.2fs (median %.2fs)",
                    plugin, vtype, len(lines),
                    durations[0], durations[-1], durations[len(durations) // 2])
    lines_flat = [ln for lines in by_type.values() for ln in lines]
    if not lines_flat:
        logger.error("No usable lines found.")
        return 1

    # Build one bank per voice type, excluding every line under test so the
    # bank cannot contain the very audio it is being compared against.
    banks = {}
    for (plugin, vtype), lines in by_type.items():
        banks[(plugin, vtype)] = build_voice_bank(
            SOURCE_ROOT, lines[0]["plugin"], lines[0]["voice_type"],
            cache_dir=args.out_dir / "_banks",
            exclude={ln["stem"] for ln in lines},
        )
        logger.info("  bank %s/%s -> %s", plugin, vtype, banks[(plugin, vtype)])

    from tts_engine import create_engine
    logger.info("Loading IndexTTS2...")
    engine = create_engine("indextts2")
    engine.initialize()

    # Expand voice-bank+emo into one run per alpha. Alpha controls how much of
    # the line's own delivery is layered onto the steady voice, and the useful
    # setting is the point where expressiveness returns without the timbre
    # drifting back — a curve, not a single value.
    runs: list[tuple[str, float]] = []
    for mode in args.modes:
        if mode == "voice-bank+emo":
            runs.extend((f"voice-bank+emo@{a:g}", a) for a in args.emo_alphas)
        else:
            runs.append((mode, 0.0))

    items = []
    for label, alpha in runs:
        logger.info("=== %s ===", label)
        mode_dir = args.out_dir / label.replace("+", "_").replace("@", "_")
        mode_dir.mkdir(parents=True, exist_ok=True)
        uses_bank = label != "per-line"
        uses_emotion = label.startswith("voice-bank+emo")

        for n, line in enumerate(lines_flat, 1):
            if not line["own_ref"]:
                continue
            key = (line["plugin"].lower(), line["voice_type"].lower())
            bank = banks.get(key)
            if uses_bank and not bank:
                logger.warning("  no bank for %s; skipping", key)
                continue

            reference = bank if uses_bank else line["own_ref"]
            emotion = line["own_ref"] if uses_emotion else None

            out_wav = mode_dir / f"{line['voice_type']}__{line['stem']}.wav"
            start = time.perf_counter()
            ok = engine.generate(
                reference_audio=str(reference), text=line["text"],
                output_path=str(out_wav), speed=1.0,
                emotion_audio=str(emotion) if emotion else None,
                emotion_alpha=alpha,
            )
            if not ok or not out_wav.exists():
                logger.warning("  generation failed: %s", line["stem"])
                continue

            items.append({
                "label": label,
                "generated": str(out_wav),
                "text": line["text"],
                # Scored against the line's own original audio in every mode,
                # so timbre similarity stays comparable across modes.
                "reference": str(line["own_ref"]),
                "group": f"{line['plugin']}/{line['voice_type']}",
                "id": f"{line['voice_type']}/{line['stem']}",
                "english": _english_for(line["stem"]),
                "emo_alpha": alpha if uses_emotion else None,
                "seconds": round(time.perf_counter() - start, 2),
            })
            logger.info("  [%d/%d] %s", n, len(lines_flat), line["stem"])

    items_path = args.out_dir / "eval_items.json"
    items_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nGenerated {len(items)} clips across {len(args.modes)} mode(s).")
    print(f"Now score them:\n  uv run scripts/eval_audio.py --items {items_path}")
    print("\nDecision rule: 'consist' must rise for voice-bank over per-line. "
          "If it does not,\nthe aggregated reference is not stabilising the voice "
          "and the idea should be dropped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
