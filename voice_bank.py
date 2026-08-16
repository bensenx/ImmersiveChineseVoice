"""Aggregate a speaker's clips into one stable timbre reference.

Cloning from a single line means the voice inherits whatever that line happened
to be — shouted, whispered, clipped short. Across thousands of lines the result
drifts. In Skyrim one voice type is one voice actor, so pooling several clips
from the same voice type is a well-founded way to describe *the speaker* rather
than *one delivery*.

The bank is meant to be paired with a per-line emotion reference on IndexTTS2
(``spk_audio_prompt`` = bank, ``emo_audio_prompt`` = the original line), which
keeps the delivery of each line while stabilising the voice behind it.

Size matters: IndexTTS2 truncates the speaker prompt to 15 seconds
(``infer_v2.py`` ``_load_and_cut_audio(spk_audio_prompt, 15, ...)``), so audio
past that mark is discarded by the model and only costs encode time.
"""
from __future__ import annotations

import array
import hashlib
import json
import logging
import re
import wave
from pathlib import Path

from utils import PROJECT_ROOT, convert_audio_to_wav

logger = logging.getLogger(__name__)

#: Everything past this is thrown away by IndexTTS2's own prompt truncation.
TARGET_SECONDS = 14.0

#: Clips shorter than this are usually grunts or one-word barks and carry
#: little timbre; longer ones eat the budget one clip at a time.
MIN_CLIP_SECONDS = 2.0
MAX_CLIP_SECONDS = 8.0

#: Below this a voice type cannot describe a speaker any better than a single
#: line can, so callers should fall back to per-line referencing.
MIN_CLIPS = 3

#: Decoding is the expensive part, so only this many candidates are examined.
CANDIDATE_LIMIT = 48

#: How many clips the budget should ideally be split across. Several shorter
#: clips sample more of a speaker's range than one or two long ones, while
#: staying long enough each to carry timbre.
DESIRED_CLIPS = 4

SILENCE_SECONDS = 0.25
BANK_SAMPLE_RATE = 24000

DEFAULT_CACHE_DIR = PROJECT_ROOT / "Output_CN" / "_voice_bank"

#: FormID embedded in Skyrim voice filenames, e.g. `..._000130da_1`.
_FORMID_RE = re.compile(r"_([0-9a-f]{8})_\d+$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Candidate discovery and scoring
# ---------------------------------------------------------------------------

def list_source_clips(source_root: Path, plugin: str, voice_type: str) -> list[Path]:
    """Every voice file for one (plugin, voice_type), sorted for determinism."""
    folder = Path(source_root) / plugin / voice_type
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in {".fuz", ".wav", ".xwm", ".wem"}
    )


def _spread(items: list, limit: int) -> list:
    """Take `limit` items spread evenly across the list.

    Voice files are named by quest, so consecutive files tend to come from one
    scene and share its delivery. Sampling across the whole folder gets a
    broader picture of the speaker.
    """
    if len(items) <= limit:
        return list(items)
    step = len(items) / limit
    return [items[int(i * step)] for i in range(limit)]


def _measure(wav_path: Path) -> dict | None:
    """Duration, RMS and peak of a decoded WAV, or None if unreadable."""
    try:
        with wave.open(str(wav_path)) as wf:
            if wf.getsampwidth() != 2:
                return None
            frames = wf.getnframes()
            rate = wf.getframerate()
            if not frames or not rate:
                return None
            samples = array.array("h")
            samples.frombytes(wf.readframes(frames))
    except (wave.Error, EOFError, OSError):
        return None

    if not samples:
        return None
    peak = max(abs(min(samples)), abs(max(samples)))
    # Integer-domain RMS; exact value is irrelevant, only the ranking is.
    mean_square = sum(s * s for s in samples) / len(samples)
    return {
        "duration": len(samples) / rate,
        "rms": mean_square ** 0.5,
        "peak": peak,
        "rate": rate,
    }


def _score(stats: dict, ideal_seconds: float, stem: str = "") -> float | None:
    """Rank a candidate clip. None means reject outright."""
    if not (MIN_CLIP_SECONDS <= stats["duration"] <= MAX_CLIP_SECONDS):
        return None
    if stats["peak"] >= 32700:
        return None  # clipped — distortion would be baked into the timbre
    if stats["rms"] < 300:
        return None  # near-silence or a very distant/quiet take

    duration_penalty = abs(stats["duration"] - ideal_seconds) / ideal_seconds
    # Healthy level without being hot.
    level = min(stats["rms"] / 4000.0, 1.0)
    return level - 0.5 * duration_penalty + _speech_bonus(stem)


def _formid(path: Path) -> str:
    match = _FORMID_RE.search(path.stem)
    return match.group(1).lower() if match else path.stem


_ENGLISH_LOOKUP: dict | None = None
ENGLISH_LOOKUP_PATH = PROJECT_ROOT / "Input" / "english_dialogue_lookup.json"

#: Filenames whose dialogue is a noise rather than speech. Level and duration
#: cannot tell a groan from a sentence, but a grunt has no transcript and its
#: filename usually says so.
_NOISE_HINTS = ("groan", "grunt", "sigh", "laugh", "cough", "scream", "shout",
                "yell", "pain", "death", "breath", "gasp", "cry", "moan")


def _load_english_lookup() -> dict:
    """stem -> original English line, for telling speech from noise."""
    global _ENGLISH_LOOKUP
    if _ENGLISH_LOOKUP is None:
        try:
            _ENGLISH_LOOKUP = json.loads(
                ENGLISH_LOOKUP_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.warning("English dialogue lookup unavailable (%s); "
                           "voice banks will rely on filename hints only.", e)
            _ENGLISH_LOOKUP = {}
    return _ENGLISH_LOOKUP


def _speech_bonus(stem: str) -> float:
    """Reward clips that are known to be real spoken lines.

    Coverage is partial (~34k of the corpus), so a missing transcript is a
    mild demotion rather than a rejection — otherwise most voice types would
    lose too many candidates to build a bank at all.
    """
    lowered = stem.lower()
    if any(hint in lowered for hint in _NOISE_HINTS):
        return -0.6
    text = _load_english_lookup().get(lowered)
    if not text:
        return 0.0
    words = len(text.split())
    if words < 3:
        return -0.2   # "Hmm?", "You there!" — little sustained voicing
    return 0.4


# ---------------------------------------------------------------------------
# Bank construction
# ---------------------------------------------------------------------------

def select_bank_clips(
    source_root: Path,
    plugin: str,
    voice_type: str,
    *,
    exclude: set[str] | None = None,
    temp_dir: Path | None = None,
    target_seconds: float = TARGET_SECONDS,
    candidate_limit: int = CANDIDATE_LIMIT,
) -> list[tuple[Path, Path, dict]]:
    """Pick the clips that go into the bank for one game voice type.

    Returns (source_path, decoded_wav_path, stats) in the order they should be
    concatenated. `exclude` holds stems to leave out — an experiment must keep
    the lines it is going to score out of the reference built for them.
    """
    exclude = {s.lower() for s in (exclude or set())}
    clips = [p for p in list_source_clips(source_root, plugin, voice_type)
             if p.stem.lower() not in exclude]
    return select_clips(clips, temp_dir=temp_dir, target_seconds=target_seconds,
                        candidate_limit=candidate_limit, prefix=voice_type)


def select_clips(
    clips: list[Path],
    *,
    temp_dir: Path | None = None,
    target_seconds: float = TARGET_SECONDS,
    candidate_limit: int = CANDIDATE_LIMIT,
    prefix: str = "bank",
) -> list[tuple[Path, Path, dict]]:
    """The selection itself, over any list of audio files.

    Split out from `select_bank_clips` so the same rules apply to a folder of
    recordings someone supplies for a custom voice — the scoring has nothing to
    do with where the audio came from.
    """
    temp_dir = Path(temp_dir or (PROJECT_ROOT / "temp_processing" / "voice_bank"))
    temp_dir.mkdir(parents=True, exist_ok=True)

    if not clips:
        return []

    # Aim for DESIRED_CLIPS pieces sharing the budget, minus the gaps between
    # them, rather than a fixed clip length independent of how much room there is.
    ideal_seconds = max(
        MIN_CLIP_SECONDS,
        (target_seconds - SILENCE_SECONDS * (DESIRED_CLIPS - 1)) / DESIRED_CLIPS,
    )

    scored: list[tuple[float, Path, Path, dict]] = []
    for src in _spread(clips, candidate_limit):
        # The decode cache is shared across banks, so the name has to identify
        # the source folder too. Game filenames are unique, but "take1.wav"
        # from two different recording sessions is not, and reusing the wrong
        # decode would silently build a bank from someone else's audio.
        folder_tag = hashlib.md5(
            str(src.resolve().parent).encode("utf-8")).hexdigest()[:8]
        decoded = temp_dir / f"{prefix}_{folder_tag}_{src.stem}.wav"
        if not decoded.exists() and not convert_audio_to_wav(
                src, decoded, temp_dir=temp_dir, sample_rate=BANK_SAMPLE_RATE):
            continue
        stats = _measure(decoded)
        if not stats:
            continue
        score = _score(stats, ideal_seconds, src.stem)
        if score is None:
            continue
        scored.append((score, src, decoded, stats))

    scored.sort(key=lambda t: -t[0])

    # Fill the budget, taking at most one clip per FormID so a single
    # multi-part line cannot dominate the reference.
    chosen: list[tuple[Path, Path, dict]] = []
    seen_formids: set[str] = set()
    total = 0.0
    for _score_value, src, decoded, stats in scored:
        formid = _formid(src)
        if formid in seen_formids:
            continue
        if total + stats["duration"] > target_seconds and chosen:
            continue
        seen_formids.add(formid)
        chosen.append((src, decoded, stats))
        total += stats["duration"] + SILENCE_SECONDS
        if total >= target_seconds:
            break
    return chosen


def _concatenate(parts: list[Path], out_path: Path) -> bool:
    """Join decoded WAVs with short silences into one mono 16-bit file."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    silence = array.array("h", [0] * int(SILENCE_SECONDS * BANK_SAMPLE_RATE))

    merged = array.array("h")
    for i, part in enumerate(parts):
        try:
            with wave.open(str(part)) as wf:
                if wf.getframerate() != BANK_SAMPLE_RATE or wf.getsampwidth() != 2:
                    logger.warning("Skipping %s: unexpected WAV format", part)
                    continue
                chunk = array.array("h")
                chunk.frombytes(wf.readframes(wf.getnframes()))
        except (wave.Error, EOFError, OSError) as e:
            logger.warning("Skipping %s: %s", part, e)
            continue
        if i:
            merged.extend(silence)
        merged.extend(chunk)

    if not merged:
        return False

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(BANK_SAMPLE_RATE)
        wf.writeframes(merged.tobytes())
    return True


def build_bank_from_files(
    clips: list[Path],
    out_path: Path,
    *,
    target_seconds: float = TARGET_SECONDS,
    min_clips: int = 1,
    temp_dir: Path | None = None,
) -> Path | None:
    """Build a timbre reference from recordings someone supplies directly.

    `min_clips` defaults to 1 here, unlike the game-voice-type path: if a user
    hands over a single 20-second recording that is all the material there is,
    and refusing it would be refusing the whole request. The quality rules
    (length window, clipping, silence) still apply, so a folder of unusable
    audio returns None rather than a bad reference.
    """
    chosen = select_clips(clips, temp_dir=temp_dir, target_seconds=target_seconds,
                          prefix=out_path.stem)
    if len(chosen) < min_clips:
        logger.info("Custom voice bank not built: %d usable clip(s) of %d",
                    len(chosen), len(clips))
        return None
    if not _concatenate([decoded for _src, decoded, _stats in chosen], out_path):
        return None
    logger.info("Custom voice bank: %d clips, %.1fs -> %s", len(chosen),
                sum(s["duration"] for _s, _d, s in chosen), out_path)
    return out_path


def build_voice_bank(
    source_root: Path,
    plugin: str,
    voice_type: str,
    *,
    cache_dir: Path | None = None,
    exclude: set[str] | None = None,
    target_seconds: float = TARGET_SECONDS,
    min_clips: int = MIN_CLIPS,
    force: bool = False,
) -> Path | None:
    """Build (or reuse) the aggregated timbre reference for one voice type.

    Returns the WAV path, or None when the voice type has too little usable
    material — a unique NPC with two lines cannot be described better by
    pooling than by its own line, so callers fall back to per-line references.
    """
    cache_dir = Path(cache_dir or DEFAULT_CACHE_DIR)
    safe_type = voice_type.replace("/", "_").replace("\\", "_")
    out_path = cache_dir / plugin / f"{safe_type}.wav"
    meta_path = out_path.with_suffix(".json")

    # Cache key covers the inputs that change the result, so an edited exclude
    # list or a new target length rebuilds instead of silently reusing.
    key_source = json.dumps({
        "root": str(Path(source_root).resolve()),
        "exclude": sorted(exclude or []),
        "target": target_seconds,
    }, sort_keys=True)
    key = hashlib.md5(key_source.encode("utf-8")).hexdigest()[:12]

    if out_path.exists() and meta_path.exists() and not force:
        try:
            if json.loads(meta_path.read_text(encoding="utf-8")).get("key") == key:
                return out_path
        except (OSError, ValueError):
            pass

    chosen = select_bank_clips(
        source_root, plugin, voice_type,
        exclude=exclude, target_seconds=target_seconds,
    )
    if len(chosen) < min_clips:
        logger.info("Voice bank skipped for %s/%s: only %d usable clip(s)",
                    plugin, voice_type, len(chosen))
        return None

    if not _concatenate([decoded for _src, decoded, _stats in chosen], out_path):
        logger.warning("Voice bank concatenation failed for %s/%s", plugin, voice_type)
        return None

    total = sum(stats["duration"] for _s, _d, stats in chosen)
    meta_path.write_text(json.dumps({
        "key": key,
        "plugin": plugin,
        "voice_type": voice_type,
        "clips": [src.name for src, _d, _s in chosen],
        "n_clips": len(chosen),
        "audio_seconds": round(total, 2),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info("Voice bank for %s/%s: %d clips, %.1fs -> %s",
                plugin, voice_type, len(chosen), total, out_path)
    return out_path
