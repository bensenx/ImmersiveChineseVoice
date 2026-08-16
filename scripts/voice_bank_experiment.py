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

Lines are drawn in two length bands (see BANDS). Short lines are sampled
deliberately: they are the weakest part of the current output, and they are
also where a per-line reference is least able to describe a speaker — a
one-second bark carries almost no timbre, so if the bank helps anywhere it
should help most here. Reporting only long lines would hide that.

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
from collections import defaultdict, namedtuple
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from filter_logic import should_skip_voice  # noqa: E402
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

#: Length bands to sample lines from. `chars` is the translated Chinese text,
#: `ref` the decoded original audio in seconds.
#:
#: The two bands are different problems, not two points on one scale. A long
#: line gives the cloner several seconds of the speaker to work from and enough
#: text to settle into a rhythm; a short line gives it neither, which is where
#: the current output is weakest. Averaging them together would let the long
#: ones carry the score.
Band = namedtuple("Band", "name min_chars max_chars min_ref max_ref")

BANDS = {
    "short": Band("short", 2, 6, 0.4, 2.2),
    "long": Band("long", 10, 10**6, 3.0, 30.0),
}


#: `呢` is a normal particle ("你呢？"), so filter_logic cannot treat it as a
#: tone character — but "呢啊啊啊！" (Nnyyyaarrgghh!) still reaches generation.
#: Scoring pinyin error against a target like that is meaningless, and with
#: only five short lines per voice type one such line would dominate the band's
#: average. Excluded here rather than in filter_logic, which is production
#: behaviour and not this script's to change.
_EXTRA_TONE_CHARS = frozenset("呢喏呐嘶噜咕嘟啧")


def _has_semantic_content(text: str, minimum: int = 2) -> bool:
    from filter_logic import _TONE_CHARS, _TONE_PATTERNS
    stripped = text
    for pattern in _TONE_PATTERNS:
        stripped = stripped.replace(pattern, "")
    kept = [c for c in stripped
            if "一" <= c <= "鿿"
            and c not in _TONE_CHARS and c not in _EXTRA_TONE_CHARS]
    return len(kept) >= minimum


def _english_for(stem: str) -> str:
    """Original English line, for judging whether the translation and the
    cloned delivery match the source. Empty when not in the lookup."""
    from voice_bank import _load_english_lookup
    return _load_english_lookup().get(stem.lower(), "")


def collect_lines(voice_types, bands: list[Band], per_band: int, ref_dir: Path,
                  ) -> dict[tuple[str, str, str], list[dict]]:
    """Find translated lines that also have source audio, keyed by
    (plugin, voice_type, band).

    Two filters do real work here:

    * `should_skip_voice` is the production filter. Without it the short band
      fills up with shouts and grunts ("呀啊啊啊啊！", the Thu'um words) which
      the pipeline never generates, so the experiment would be measuring audio
      no user will ever hear.
    * the band's `ref` window applies to the *decoded* length. Skyrim is full
      of one-second barks, and a speaker embedding taken from 0.65s of audio is
      mostly noise — a fact that has to be visible in the results rather than
      averaged away.
    """
    available = {
        (p.lower(), v.lower()): {c.stem.lower(): c for c in list_source_clips(SOURCE_ROOT, p, v)}
        for p, v in voice_types
    }
    wanted = {(p, v, b.name) for p, v in available for b in bands}
    ref_dir.mkdir(parents=True, exist_ok=True)

    found: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            plugin = (row.get("Plugin") or "").strip()
            vtype = (row.get("Voice Type") or "").strip()
            vkey = (plugin.lower(), vtype.lower())
            if vkey not in available:
                continue
            raw = (row.get("Dialogue 1 - English") or "").strip()
            name = (row.get("File Name") or "").strip()
            stem = Path(name).stem.lower()
            if not raw or not stem:
                continue

            skip, _reason, text = should_skip_voice(name, raw, vtype,
                                                    row.get("Dialogue 2 - English"))
            if skip or not text or not _has_semantic_content(text):
                continue

            band = next((b for b in bands if b.min_chars <= len(text) <= b.max_chars), None)
            if band is None or len(found[(*vkey, band.name)]) >= per_band:
                continue
            source = available[vkey].get(stem)
            if not source:
                continue

            # Decode here rather than in a later pass: the duration filter
            # needs the decoded file, and it doubles as the per-line reference.
            own = ref_dir / f"{vtype}__{stem}.wav"
            if not own.exists() and not convert_audio_to_wav(source, own):
                continue
            duration = get_audio_duration(own) or 0
            if not (band.min_ref <= duration <= band.max_ref):
                continue

            found[(*vkey, band.name)].append({
                "stem": stem, "plugin": plugin, "voice_type": vtype, "band": band.name,
                "text": text, "source": source, "own_ref": own, "ref_seconds": duration,
            })
            if all(len(found[k]) >= per_band for k in wanted):
                break

    for key in wanted:
        if len(found[key]) < per_band:
            logger.warning("Only %d/%d lines for %s", len(found[key]), per_band, key)
    return {k: v for k, v in found.items() if v}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--per-band", type=int, default=5,
                        help="lines per voice type per length band "
                             "(>=3 for a meaningful consistency figure)")
    parser.add_argument("--bands", nargs="+", default=list(BANDS), choices=list(BANDS),
                        help="which length bands to sample")
    parser.add_argument("--emo-alphas", type=float, nargs="+", default=list(DEFAULT_EMO_ALPHAS),
                        help="emotion strengths to sweep for voice-bank+emo")
    parser.add_argument("--modes", nargs="+", default=list(MODES), choices=list(MODES))
    parser.add_argument("--dry-run", action="store_true",
                        help="select lines and build banks, but load no model — "
                             "checks the sampling without paying for a GPU run")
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

    bands = [BANDS[name] for name in args.bands]
    logger.info("Collecting lines in bands: %s", ", ".join(b.name for b in bands))
    by_group = collect_lines(DEFAULT_VOICE_TYPES, bands, args.per_band, ref_dir)
    for (plugin, vtype, band), lines in sorted(by_group.items()):
        durations = sorted(ln["ref_seconds"] for ln in lines)
        chars = sorted(len(ln["text"]) for ln in lines)
        logger.info("  %s/%s [%s]: %d lines, ref %.2f-%.2fs, %d-%d chars",
                    plugin, vtype, band, len(lines),
                    durations[0], durations[-1], chars[0], chars[-1])
    lines_flat = [ln for lines in by_group.values() for ln in lines]
    if not lines_flat:
        logger.error("No usable lines found.")
        return 1

    # One bank per voice type, shared by both bands, excluding every line under
    # test — including the other band's — so the bank cannot contain the very
    # audio it is being compared against.
    excluded_by_type: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (plugin, vtype, _band), lines in by_group.items():
        excluded_by_type[(plugin, vtype)].update(ln["stem"] for ln in lines)

    banks = {}
    for key, exclude in excluded_by_type.items():
        sample = next(ln for (p, v, _b), lines in by_group.items()
                      if (p, v) == key for ln in lines)
        banks[key] = build_voice_bank(
            SOURCE_ROOT, sample["plugin"], sample["voice_type"],
            cache_dir=args.out_dir / "_banks", exclude=exclude,
        )
        logger.info("  bank %s/%s -> %s", *key, banks[key])

    if args.dry_run:
        for (plugin, vtype, band), lines in sorted(by_group.items()):
            print(f"\n{plugin}/{vtype} [{band}]")
            for ln in lines:
                print(f"  {ln['ref_seconds']:5.2f}s  {len(ln['text']):>2}字  "
                      f"{ln['text']}    <- {_english_for(ln['stem'])}")
        return 0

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
                # The band is part of the group so eval_audio computes timbre
                # consistency within a band. Pooling the two would compare a
                # one-second bark against a five-second speech and read the
                # difference as instability.
                "group": f"{line['plugin']}/{line['voice_type']} [{line['band']}]",
                "band": line["band"],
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
