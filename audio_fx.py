"""Local DSP acoustic analysis, loudness matching, non-verbal grunt detection,
prefix vocalization splicing (laugh/cough + Chinese speech), FX background bed
remixing, and Skyrim vocal FX chains (helmet / ghost / Daedric / cave).

Implemented with Python stdlib (`wave`, `array`, `math`) + bundled `ffmpeg` so
zero extra C/Rust audio extensions are required on player PCs.
"""
from __future__ import annotations

import array
import logging
import math
import os
import random
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

from utils import FFMPEG_EXE, PROJECT_ROOT, convert_audio_to_wav

logger = logging.getLogger(__name__)

# VoiceType substring heuristics for auto vocal FX presets
_GHOST_HINTS = (
    "ghost", "wispmother", "dragonpriest", "draugr", "shade",
    "spirit", "spectre", "azura", "meridia", "potema",
)
_DAEDRIC_HINTS = (
    "molagbal", "hermaeusmora", "mehrunesdagon", "daedra", "dremora",
    "alduin", "paarthurnax", "odahviing", "durnehviir", "nocturnal", "boethiah",
    "peryite", "mephala", "vaermina", "namira",
)
_HELMET_HINTS = ("centurion", "automaton", "dwarvensphere")

# Note: `ghost_ethereal`, `daedric_overlord`, and `cave_reverb` now execute via
# 100%-timbre-preserving parallel FFT convolution (`afir`) + Velvet-Noise Room IRs
# (zero dry pitch-shift, zero series comb-filtering, full 1.1s-2.1s natural decay tail).
FFMPEG_FX_CHAINS: dict[str, str] = {
    "helmet_muffled": "highpass=f=260,lowpass=f=3400,aecho=0.85:0.80:11|19:0.18|0.10",
    "ghost_ethereal": "parallel_afir:ghost_ethereal",
    "daedric_overlord": "parallel_afir:daedric_overlord",
    "cave_reverb": "parallel_afir:cave_reverb",
}

_VELVET_IR_SPECS: dict[str, dict] = {
    "daedric_overlord": {
        "rt60": 2.15,
        "pre_delay_ms": 42.0,
        "darkness": 0.78,
        "early_boost": 0.60,
        "seed": 666,
        "wet_gain": 1.08,
        "pad_sec": 1.70,
        "haas_chain": "aecho=0.9:0.82:27|43:0.32|0.22,",
    },
    "ghost_ethereal": {
        "rt60": 1.90,
        "pre_delay_ms": 34.0,
        "darkness": 0.62,
        "early_boost": 0.50,
        "seed": 777,
        "wet_gain": 0.94,
        "pad_sec": 1.40,
        "haas_chain": "aecho=0.9:0.80:23|38:0.26|0.18,",
    },
    "cave_reverb": {
        "rt60": 1.30,
        "pre_delay_ms": 24.0,
        "darkness": 0.70,
        "early_boost": 0.48,
        "seed": 888,
        "wet_gain": 0.68,
        "pad_sec": 1.05,
        "haas_chain": "",
    },
}


def detect_voicetype_fx_preset(voice_type: str, stem: str = "") -> str:
    """Infer an acoustic FX preset from Skyrim VoiceType / filename hints."""
    vt = (voice_type or "").lower()
    st = (stem or "").lower()
    if any(h in vt or h in st for h in _GHOST_HINTS):
        return "ghost_ethereal"
    if any(h in vt for h in _DAEDRIC_HINTS):
        return "daedric_overlord"
    if any(h in vt for h in _HELMET_HINTS):
        return "helmet_muffled"
    return "none"


def _read_pcm16_mono(wav_path: Path) -> tuple[array.array, int] | None:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            if wf.getsampwidth() != 2 or wf.getnchannels() < 1:
                return None
            rate = wf.getframerate()
            n_frames = wf.getnframes()
            if not rate or not n_frames:
                return None
            raw = wf.readframes(n_frames)
            samples = array.array("h")
            samples.frombytes(raw)
            if wf.getnchannels() > 1:
                ch = wf.getnchannels()
                samples = array.array("h", samples[0::ch])
            return samples, rate
    except (wave.Error, EOFError, OSError):
        return None


def _write_pcm16_mono(wav_path: Path, samples: array.array, rate: int) -> bool:
    try:
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(samples.tobytes())
        return True
    except (wave.Error, OSError) as exc:
        logger.warning("Failed writing WAV %s: %s", wav_path, exc)
        return False


def _analyze_pcm16_samples(samples: array.array, rate: int) -> dict | None:
    """Fast acoustic analysis using numpy when available, with pure-Python fallback."""
    n = len(samples)
    if n == 0 or rate <= 0:
        return None
    duration = n / rate
    win = max(1, int(rate * 0.02))
    noise_gate = 280.0

    try:
        import numpy as np
        arr = np.frombuffer(samples, dtype=np.int16)
        arr_f = arr.astype(np.float32)
        peak = int(np.max(np.abs(arr.astype(np.int32))))
        clipped = int(np.count_nonzero(np.abs(arr.astype(np.int32)) >= 32600))
        overall_rms = float(np.sqrt(np.mean(arr_f * arr_f)))

        n_full = (n // win) * win
        if n_full > 0:
            frames = arr_f[:n_full].reshape(-1, win)
            frame_msq = np.mean(frames * frames, axis=1)
            active_mask = frame_msq >= (noise_gate * noise_gate)
            total_windows = len(frame_msq)
            silent_windows = int(total_windows - np.count_nonzero(active_mask))
            active_rms = (
                float(np.sqrt(np.mean(frame_msq[active_mask])))
                if np.any(active_mask)
                else overall_rms
            )
        else:
            total_windows = 1
            silent_windows = 0 if overall_rms >= noise_gate else 1
            active_rms = overall_rms

        sub = arr[::2]
        zcr = float(np.count_nonzero((sub[:-1] >= 0) != (sub[1:] >= 0))) / max(1, len(sub) - 1) if len(sub) > 1 else 0.0
    except Exception:
        peak = max(abs(min(samples)), abs(max(samples)))
        clipped = sum(1 for s in samples if abs(s) >= 32600)
        active_sq_sum = 0.0
        active_count = 0
        silent_windows = 0
        total_windows = 0
        for idx in range(0, n, win):
            chunk = samples[idx: idx + win]
            if not chunk:
                continue
            total_windows += 1
            msq = sum(s * s for s in chunk) / len(chunk)
            if msq >= noise_gate * noise_gate:
                active_sq_sum += msq * len(chunk)
                active_count += len(chunk)
            else:
                silent_windows += 1
        overall_rms = math.sqrt(sum(s * s for s in samples) / n)
        active_rms = math.sqrt(active_sq_sum / active_count) if active_count else overall_rms
        zcr_crossings = 0
        prev = samples[0]
        for s in samples[1::2]:
            if (prev >= 0 > s) or (prev < 0 <= s):
                zcr_crossings += 1
            prev = s
        zcr = zcr_crossings / max(1, n // 2)

    dbfs = 20.0 * math.log10(max(active_rms, 1.0) / 32768.0)
    return {
        "duration": round(duration, 3),
        "rms": round(overall_rms, 1),
        "active_rms": round(active_rms, 1),
        "dbfs": round(dbfs, 2),
        "peak": peak,
        "clipping_ratio": round(clipped / n, 5),
        "silence_ratio": round(silent_windows / max(1, total_windows), 3),
        "zcr": round(zcr, 4),
        "sample_rate": rate,
    }


def analyze_wav_acoustics(wav_path: Path) -> dict | None:
    """Measure duration, active RMS, dBFS, peak, clipping, silence ratio, and ZCR."""
    loaded = _read_pcm16_mono(Path(wav_path))
    if loaded is None:
        return None
    return _analyze_pcm16_samples(loaded[0], loaded[1])


COMBAT_STEM_HINTS = (
    "_attack", "_hit", "_death", "_bash", "_block", "_bleedout",
    "_powerattack", "_taunt_grunt", "_roar", "_scream",
)


def is_likely_nonverbal_combat(stats: dict | None, stem: str, chinese_text: str) -> tuple[bool, str]:
    """Detect combat grunts / clipped screams that text regex alone missed."""
    st = (stem or "").lower()
    clean_chars = [c for c in (chinese_text or "") if "\u4e00" <= c <= "\u9fff"]
    if any(h in st for h in COMBAT_STEM_HINTS) and len(clean_chars) <= 2:
        return True, "战斗受击/出招短音效"
    if stats is None:
        return False, ""
    if stats["active_rms"] < 150:
        return True, "原声近似静音"
    if stats["duration"] < 0.85 and len(clean_chars) <= 1 and stats["peak"] >= 31000:
        return True, "超短高能爆发喊叫"
    return False, ""


def normalize_to_target_dbfs(
    wav_path: Path,
    *,
    target_dbfs: float = -17.5,
    max_gain_db: float = 12.0,
) -> bool:
    """Normalize `wav_path` active speech RMS cleanly toward `target_dbfs` with soft peak guard.

    Used when synthesizing unrecorded Voice Studio lines or re-casting NPCs with a
    `designed` voice where the original mod audio is missing, near-silent, or distorted.
    """
    loaded = _read_pcm16_mono(Path(wav_path))
    if loaded is None:
        return False
    samples, rate = loaded
    stats = _analyze_pcm16_samples(samples, rate)
    if not stats or stats["active_rms"] < 50:
        return False

    target_rms = 32768.0 * (10.0 ** (target_dbfs / 20.0))
    raw_ratio = target_rms / stats["active_rms"]
    max_ratio = 10.0 ** (max_gain_db / 20.0)
    min_ratio = 10.0 ** (-max_gain_db / 20.0)
    gain = max(min_ratio, min(max_ratio, raw_ratio))
    if abs(gain - 1.0) < 0.05:
        return True

    if stats["peak"] * gain > 31200 and stats["peak"] > 0:
        gain = min(gain, 31200.0 / stats["peak"])

    try:
        import numpy as np
        arr = np.frombuffer(samples, dtype=np.int16).astype(np.float32)
        scaled_np = np.clip(arr * gain, -32767.0, 32767.0).astype(np.int16)
        scaled = array.array("h")
        scaled.frombytes(scaled_np.tobytes())
    except Exception:
        scaled = array.array(
            "h",
            (max(-32767, min(32767, int(s * gain))) for s in samples),
        )
    return _write_pcm16_mono(Path(wav_path), scaled, rate)


def match_loudness_to_reference(
    generated_wav: Path,
    reference_wav: Path,
    *,
    max_gain_db: float = 8.0,
    clamp_dialogue_band: bool = False,
) -> bool:
    """Scale `generated_wav` active RMS toward `reference_wav` with soft limiting (single-read).

    When `clamp_dialogue_band=True` (e.g., `designed` voice re-casting), clamps extreme
    source levels into the safe Skyrim dialogue band `[-21.5, -14.0] dBFS` so poorly mixed
    mod originals never pull a studio-designed voice into whispers or clipping.
    """
    gen_loaded = _read_pcm16_mono(Path(generated_wav))
    ref_stats = analyze_wav_acoustics(Path(reference_wav))
    if gen_loaded is None or not ref_stats:
        return False
    samples, rate = gen_loaded
    gen_stats = _analyze_pcm16_samples(samples, rate)
    if not gen_stats or gen_stats["active_rms"] < 50 or ref_stats["active_rms"] < 50:
        return False

    target_ref_rms = float(ref_stats["active_rms"])
    if clamp_dialogue_band:
        min_rms = 32768.0 * (10.0 ** (-21.5 / 20.0))
        max_rms = 32768.0 * (10.0 ** (-14.0 / 20.0))
        target_ref_rms = max(min_rms, min(max_rms, target_ref_rms))

    raw_ratio = target_ref_rms / gen_stats["active_rms"]
    max_ratio = 10.0 ** (max_gain_db / 20.0)
    min_ratio = 10.0 ** (-max_gain_db / 20.0)
    gain = max(min_ratio, min(max_ratio, raw_ratio))

    if abs(gain - 1.0) < 0.06:
        return True

    # Prevent digital clipping via soft ceiling at 31500
    peak_after = gen_stats["peak"] * gain
    if peak_after > 31500 and gen_stats["peak"] > 0:
        gain = min(gain, 31500.0 / gen_stats["peak"])

    try:
        import numpy as np
        arr = np.frombuffer(samples, dtype=np.int16).astype(np.float32)
        scaled_np = np.clip(arr * gain, -32767.0, 32767.0).astype(np.int16)
        scaled = array.array("h")
        scaled.frombytes(scaled_np.tobytes())
    except Exception:
        scaled = array.array(
            "h",
            (max(-32767, min(32767, int(s * gain))) for s in samples),
        )
    return _write_pcm16_mono(Path(generated_wav), scaled, rate)


def analyze_spatial_acoustics(wav_path: Path | str) -> dict:
    """Detect reverberant tail decay and continuous Oblivion/spectral ambient drone beds
    on an original reference WAV (`< 5 ms` pure-Python 50ms frame envelope analysis).

    Allows the cloning pipeline to:
      1) Automatically bypass `use_cn_anchor` (which otherwise washes out dark/wet timbres),
      2) Engage `VoxCPM2` `ultimate` acoustic continuation when an ambient drone bed is present,
      3) Restore natural late reverb decay tails truncated by neural TTS vocoders.
    """
    default = {
        "is_wet": False,
        "has_ambient_drone": False,
        "tail_decay_sec": 0.0,
        "wet_floor_ratio": 0.0,
        "valley_p25": 0.0,
        "suggested_intensity": 0.0,
    }
    loaded = _read_pcm16_mono(Path(wav_path))
    if loaded is None:
        return default
    samples, sr = loaded
    win = max(1, int(sr * 0.05))
    if len(samples) < win * 6:
        return default

    rms_list: list[float] = []
    for i in range(0, len(samples) - win + 1, win):
        chunk = samples[i: i + win]
        rms_list.append(math.sqrt(sum(int(x) * int(x) for x in chunk) / win))
    if len(rms_list) < 6:
        return default

    mean_r = sum(rms_list) / len(rms_list)
    if mean_r < 80.0:
        return default
    variance = sum((r - mean_r) ** 2 for r in rms_list) / len(rms_list)
    cv = math.sqrt(variance) / mean_r
    # Guard: synthetic constant-amplitude test tones (`cv < 0.14`) are NOT reverberant speech
    if cv < 0.14:
        return default

    ordered = sorted(rms_list)
    p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
    if p90 < 350.0:
        return default

    speech_thresh = p90 * 0.38
    floor_thresh = max(60.0, p90 * 0.04)
    first_audible = next((i for i, r in enumerate(rms_list) if r >= floor_thresh), 0)
    last_speech = max((i for i, r in enumerate(rms_list) if r >= speech_thresh), default=0)
    last_audible = max((i for i, r in enumerate(rms_list) if r >= floor_thresh), default=last_speech)
    tail_sec = round(max(0.0, (last_audible - last_speech) * 0.05), 2)

    active_span = rms_list[first_audible: max(first_audible + 1, last_audible + 1)]
    span_sorted = sorted(active_span)
    vp10 = span_sorted[int(len(span_sorted) * 0.10)]
    vp25 = span_sorted[int(len(span_sorted) * 0.25)]
    wet_ratio = round(vp25 / max(1.0, p90), 4)
    floor_p10_ratio = vp10 / max(1.0, p90)

    # True continuous Oblivion/spectral ambient drone beds keep even the quietest 10%
    # inter-word/stop-consonant frames elevated across sustained clips (>= 1.6s), whereas
    # short/energetic dry shouts have high p25 from vowels but drop near zero at p10.
    has_drone = bool(
        len(active_span) >= 32
        and vp25 >= 1050.0
        and wet_ratio >= 0.185
        and vp10 >= 620.0
        and floor_p10_ratio >= 0.095
    )
    is_wet = bool(
        tail_sec >= 0.50
        or has_drone
        or (tail_sec >= 0.38 and wet_ratio >= 0.19 and vp25 >= 480.0)
    )
    intensity = 0.0
    if is_wet:
        intensity = min(1.25, max(0.65, tail_sec / 1.05 if tail_sec >= 0.50 else 0.85))
    return {
        "is_wet": is_wet,
        "has_ambient_drone": has_drone,
        "tail_decay_sec": tail_sec,
        "wet_floor_ratio": wet_ratio,
        "valley_p25": round(vp25, 1),
        "suggested_intensity": round(intensity, 2),
    }


def _get_or_build_velvet_ir(preset: str, sample_rate: int = 48000) -> tuple[Path, dict]:
    """Synthesize and cache a deterministic Velvet-Noise + Prime-Early-Reflection Room IR."""
    spec = _VELVET_IR_SPECS[preset]
    ir_dir = PROJECT_ROOT / "Temp" / "_ir_cache"
    ir_dir.mkdir(parents=True, exist_ok=True)
    ir_path = ir_dir / f"velvet_ir_v2_{preset}_{sample_rate}.wav"
    if ir_path.is_file() and ir_path.stat().st_size > 1024:
        return ir_path, spec

    rt60 = float(spec["rt60"])
    pre_ms = float(spec["pre_delay_ms"])
    darkness = float(spec["darkness"])
    early_boost = float(spec["early_boost"])
    rng = random.Random(int(spec["seed"]))

    n_samples = int(sample_rate * (rt60 * 1.15 + pre_ms / 1000.0))
    buf = [0.0] * n_samples
    pre_idx = int(sample_rate * (pre_ms / 1000.0))
    decay_rate = 6.907755 / max(0.2, rt60)

    early_taps_ms = (0.0, 11.3, 19.7, 29.3, 41.9, 56.3, 73.9, 94.1, 117.7)
    early_gains = (0.85, -0.62, 0.54, -0.47, 0.41, -0.35, 0.30, -0.25, 0.21)
    for tap_ms, g in zip(early_taps_ms, early_gains):
        idx = pre_idx + int(sample_rate * (tap_ms / 1000.0))
        if 0 <= idx < n_samples:
            buf[idx] += g * early_boost

    lp1 = 0.0
    lp2 = 0.0
    for i in range(pre_idx, n_samples):
        t = (i - pre_idx) / sample_rate
        bloom = min(1.0, t / 0.045)
        env = math.exp(-decay_rate * t) * bloom
        white = rng.gauss(0.0, 1.0)
        alpha = min(0.94, darkness + 0.18 * min(1.0, t / rt60))
        lp1 = alpha * lp1 + (1.0 - alpha) * white
        lp2 = (alpha * 0.7) * lp2 + (1.0 - alpha * 0.7) * lp1
        buf[i] += lp2 * env * 0.42

    peak = max(max(abs(x) for x in buf), 1e-6)
    scale = 0.75 / peak
    pcm = array.array("h", (max(-32767, min(32767, int(x * scale * 32767.0))) for x in buf))
    _write_pcm16_mono(ir_path, pcm, sample_rate)
    return ir_path, spec


def apply_vocal_fx_preset(
    wav_path: Path,
    preset: str,
    *,
    intensity: float = 1.0,
    suppress_haas: bool = False,
) -> bool:
    """Apply a Skyrim acoustic FX preset in-place via FFmpeg.

    For reverberant presets (`daedric_overlord`, `ghost_ethereal`, `cave_reverb`), uses
    100%-timbre-preserving parallel FFT convolution (`afir`) + `apad` natural tail decay
    so dry vocal formants never shift or comb-filter.
    """
    if not preset or preset in ("none", "auto") or intensity <= 0.02:
        return True
    chain = FFMPEG_FX_CHAINS.get(preset)
    if not chain:
        logger.warning("Unknown FX preset %r; skipping.", preset)
        return False

    wav_path = Path(wav_path)
    loaded = _read_pcm16_mono(wav_path)
    orig_sr = loaded[1] if loaded else 48000

    fd, tmp_str = tempfile.mkstemp(suffix=".wav", dir=str(wav_path.parent))
    os.close(fd)
    tmp_out = Path(tmp_str)
    try:
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        if preset in _VELVET_IR_SPECS:
            ir_wav, spec = _get_or_build_velvet_ir(preset, sample_rate=orig_sr)
            wet_gain = max(0.05, min(2.2, float(spec["wet_gain"]) * float(intensity)))
            pad_sec = max(0.35, min(2.4, float(spec["pad_sec"]) * min(1.2, max(0.65, float(intensity)))))
            haas = "" if suppress_haas else str(spec["haas_chain"])
            fc = (
                f"[0:a]apad=pad_dur={pad_sec:.2f}[dry_pad];"
                f"[dry_pad]asplit=2[dry][send];"
                f"[send]{haas}highpass=f=125,lowpass=f=5000[wet_in];"
                f"[wet_in][1:a]afir=dry=10:wet=10[wet_raw];"
                f"[wet_raw]highpass=f=135,lowpass=f=3850,volume={wet_gain:.3f}[wet];"
                f"[dry][wet]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out_a]"
            )
            cmd = [
                str(FFMPEG_EXE), "-y",
                "-i", str(wav_path),
                "-i", str(ir_wav),
                "-filter_complex", fc,
                "-map", "[out_a]",
                "-ac", "1", "-ar", str(orig_sr), "-c:a", "pcm_s16le",
                str(tmp_out),
                "-loglevel", "error",
            ]
        else:
            cmd = [
                str(FFMPEG_EXE), "-y",
                "-i", str(wav_path),
                "-af", chain,
                "-ac", "1", "-ar", str(orig_sr), "-c:a", "pcm_s16le",
                str(tmp_out),
                "-loglevel", "error",
            ]

        subprocess.run(cmd, check=True, startupinfo=startupinfo)
        shutil.move(str(tmp_out), str(wav_path))
        return True
    except Exception as exc:
        logger.warning("FX preset %s failed on %s: %s", preset, wav_path.name, exc)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        return False


def restore_reference_spatial_tail(
    generated_wav: Path,
    reference_wav: Path,
    *,
    voice_type: str = "",
    stem: str = "",
    intensity: float = 1.0,
    already_ultimate: bool = False,
    suppress_haas: bool = False,
    precomputed_spatial: dict | None = None,
) -> str:
    """Automatically restore reverberant space & decay tail when `reference_wav` is wet,
    leaving dry conversational voices 100% untouched.

    Returns the preset name applied (`"daedric_overlord"` / `"ghost_ethereal"` / `"cave_reverb"`),
    or `"none"` when the reference is dry.
    """
    if intensity <= 0.02:
        return "none"
    spatial = precomputed_spatial or analyze_spatial_acoustics(reference_wav)
    if not spatial.get("is_wet"):
        return "none"

    hinted = detect_voicetype_fx_preset(voice_type, stem)
    if hinted in _VELVET_IR_SPECS:
        chosen = hinted
    elif spatial.get("has_ambient_drone"):
        chosen = "ghost_ethereal"
    elif float(spatial.get("tail_decay_sec") or 0.0) >= 0.95:
        chosen = "daedric_overlord"
    else:
        chosen = "cave_reverb"

    eff_mult = float(spatial.get("suggested_intensity") or 0.85) * float(intensity)
    # When VoxCPM2 Ultimate already cloned early wetness + ambient drone natively,
    # scale down wet gain and omit extra Haas doubling so only the smooth late decay tail blooms.
    if already_ultimate:
        eff_mult *= 0.72
    ok = apply_vocal_fx_preset(
        generated_wav,
        chosen,
        intensity=eff_mult,
        suppress_haas=suppress_haas or already_ultimate,
    )
    return chosen if ok else "none"


def detect_leading_burst_split(
    wav_path: Path,
    *,
    max_search_sec: float = 2.8,
    frame_ms: float = 50.0,
    active_rms: float = 420.0,
    valley_rms: float = 240.0,
) -> float | None:
    """Locate the first clean silence valley after a leading vocal burst (laugh/sigh/cough)
    so the Dubbing Director gets an accurate candidate `splice_prefix_sec` to verify by ear.
    """
    loaded = _read_pcm16_mono(Path(wav_path))
    if loaded is None:
        return None
    samples, rate = loaded
    win = max(1, int(rate * (frame_ms / 1000.0)))
    max_frames = min(len(samples) // win, int((max_search_sec * 1000.0) / frame_ms))
    if max_frames < 6:
        return None

    rms_vals: list[float] = []
    for f_idx in range(max_frames):
        chunk = samples[f_idx * win: (f_idx + 1) * win]
        rms_vals.append(math.sqrt(sum(s * s for s in chunk) / len(chunk)))

    # 1. Find first active burst
    burst_start = None
    for i, r in enumerate(rms_vals):
        if r >= active_rms:
            burst_start = i
            break
    if burst_start is None:
        return None

    # 2. After burst lasts at least 150ms, find first silence valley followed by speech.
    # Allow up to 3 transition frames (soft consonant onset ramp between valley_rms and active_rms)
    # without discarding the silence valley!
    min_burst_end = burst_start + max(2, int(150.0 / frame_ms))
    valley_start: int | None = None
    valley_last: int | None = None
    ramp_frames = 0
    for i in range(min_burst_end, len(rms_vals)):
        if rms_vals[i] <= valley_rms:
            if valley_start is None:
                valley_start = i
            valley_last = i
            ramp_frames = 0
        elif valley_start is not None:
            if rms_vals[i] >= active_rms:
                end_v = (valley_last if valley_last is not None else i - 1) + 1
                valley_len = max(1, end_v - valley_start)
                mid_frame = valley_start + valley_len * 0.55
                return round(mid_frame * (frame_ms / 1000.0), 2)
            ramp_frames += 1
            if ramp_frames > 3:
                valley_start = None
                valley_last = None
                ramp_frames = 0
    return None


def inspect_fuz_header(fuz_path: Path | str) -> dict:
    """Inspect a Skyrim `.fuz` binary header (`FUZE` + uint32 version + uint32 lip_size)
    to verify valid packing and non-empty embedded FaceFX `.lip` data.
    """
    p = Path(fuz_path)
    try:
        st_size = p.stat().st_size
        with p.open("rb") as f:
            hdr = f.read(12)
        if len(hdr) < 12 or hdr[:4] != b"FUZE":
            return {
                "valid_fuz": False,
                "has_lip": False,
                "version": 0,
                "lip_bytes": 0,
                "audio_bytes": 0,
                "total_bytes": st_size,
            }
        version, lip_size = struct.unpack("<II", hdr[4:12])
        audio_bytes = max(0, st_size - 12 - lip_size)
        return {
            "valid_fuz": audio_bytes > 0,
            "has_lip": lip_size > 0 and audio_bytes > 0,
            "version": int(version),
            "lip_bytes": int(lip_size),
            "audio_bytes": int(audio_bytes),
            "total_bytes": int(st_size),
        }
    except OSError:
        return {
            "valid_fuz": False,
            "has_lip": False,
            "version": 0,
            "lip_bytes": 0,
            "audio_bytes": 0,
            "total_bytes": 0,
        }


def splice_original_prefix(
    original_wav: Path,
    generated_wav: Path,
    split_sec: float,
    *,
    crossfade_ms: float = 35.0,
) -> bool:
    """Prepend `0..split_sec` (e.g., original laugh/cough/sigh) onto `generated_wav`
    with an equal-power cosine crossfade.
    """
    if split_sec <= 0.05:
        return False
    gen_loaded = _read_pcm16_mono(Path(generated_wav))
    if gen_loaded is None:
        return False
    gen_samples, target_sr = gen_loaded

    with tempfile.TemporaryDirectory() as tmp_str:
        resampled_orig = Path(tmp_str) / "orig_matched.wav"
        if not convert_audio_to_wav(original_wav, resampled_orig, temp_dir=Path(tmp_str), sample_rate=target_sr):
            return False
        orig_loaded = _read_pcm16_mono(resampled_orig)
        if orig_loaded is None:
            return False
        orig_samples, _ = orig_loaded

    cut_idx = min(len(orig_samples), int(split_sec * target_sr))
    if cut_idx < int(0.05 * target_sr):
        return False
    prefix = orig_samples[:cut_idx]

    xfade = min(int(crossfade_ms * target_sr / 1000.0), len(prefix) // 2, len(gen_samples) // 2)
    merged = array.array("h")
    if xfade > 0:
        merged.extend(prefix[:-xfade])
        for i in range(xfade):
            theta = (i / xfade) * (math.pi / 2.0)
            val = int(prefix[-xfade + i] * math.cos(theta) + gen_samples[i] * math.sin(theta))
            merged.append(max(-32767, min(32767, val)))
        merged.extend(gen_samples[xfade:])
    else:
        merged.extend(prefix)
        merged.extend(gen_samples)

    return _write_pcm16_mono(Path(generated_wav), merged, target_sr)


def _trim_quiet_edges_for_suffix_splice(
    gen_samples: array.array,
    suffix_samples: array.array,
    sr: int,
    *,
    max_gen_tail_sec: float = 0.28,
    max_suffix_lead_sec: float = 0.10,
) -> tuple[array.array, array.array]:
    """Trim excess post-reverb `apad` decay from `gen_samples` and excess pre-onset valley
    from `suffix_samples` so trailing laughs/sobs enter on a natural ~0.35s beat instead
    of waiting out a 2.1s convolution tail.
    """
    win = max(1, int(sr * 0.025))

    def _frame_rms(buf: array.array) -> list[float]:
        out: list[float] = []
        for i in range(0, len(buf) - win + 1, win):
            chunk = buf[i: i + win]
            out.append(math.sqrt(sum(int(x) * int(x) for x in chunk) / win))
        return out

    gen_rms = _frame_rms(gen_samples)
    if len(gen_rms) >= 6:
        g_sorted = sorted(gen_rms)
        g_p90 = g_sorted[min(len(g_sorted) - 1, int(len(g_sorted) * 0.90))]
        if g_p90 >= 400.0:
            active_th = max(220.0, g_p90 * 0.16)
            last_active_frame = max((idx for idx, r in enumerate(gen_rms) if r >= active_th), default=len(gen_rms) - 1)
            keep_end = min(len(gen_samples), (last_active_frame + 1) * win + int(max_gen_tail_sec * sr))
            if keep_end >= int(0.25 * sr) and keep_end < len(gen_samples):
                gen_samples = gen_samples[:keep_end]

    suf_rms = _frame_rms(suffix_samples)
    if len(suf_rms) >= 6:
        s_sorted = sorted(suf_rms)
        s_p90 = s_sorted[min(len(s_sorted) - 1, int(len(s_sorted) * 0.90))]
        if s_p90 >= 400.0:
            onset_th = max(180.0, s_p90 * 0.12)
            first_onset_frame = next((idx for idx, r in enumerate(suf_rms) if r >= onset_th), 0)
            trim_start = max(0, first_onset_frame * win - int(max_suffix_lead_sec * sr))
            if 0 < trim_start < len(suffix_samples) - int(0.15 * sr):
                suffix_samples = suffix_samples[trim_start:]

    return gen_samples, suffix_samples


def splice_original_suffix(
    original_wav: Path,
    generated_wav: Path,
    tail_start_sec: float,
    *,
    crossfade_ms: float = 45.0,
) -> bool:
    """Append `tail_start_sec..end` (e.g., original trailing demonic laugh/cough/sob)
    onto the end of `generated_wav` with automatic dead-tail tightening and an
    equal-power cosine crossfade.
    """
    if tail_start_sec <= 0.05:
        return False
    gen_loaded = _read_pcm16_mono(Path(generated_wav))
    if gen_loaded is None:
        return False
    gen_samples, target_sr = gen_loaded

    with tempfile.TemporaryDirectory() as tmp_str:
        resampled_orig = Path(tmp_str) / "orig_tail_matched.wav"
        if not convert_audio_to_wav(original_wav, resampled_orig, temp_dir=Path(tmp_str), sample_rate=target_sr):
            return False
        orig_loaded = _read_pcm16_mono(resampled_orig)
        if orig_loaded is None:
            return False
        orig_samples, _ = orig_loaded

    start_idx = int(tail_start_sec * target_sr)
    if start_idx <= 0 or start_idx >= len(orig_samples) - int(0.05 * target_sr):
        return False
    suffix = orig_samples[start_idx:]
    gen_samples, suffix = _trim_quiet_edges_for_suffix_splice(gen_samples, suffix, target_sr)

    xfade = min(int(crossfade_ms * target_sr / 1000.0), len(suffix) // 2, len(gen_samples) // 2)
    merged = array.array("h")
    if xfade > 0:
        merged.extend(gen_samples[:-xfade])
        for i in range(xfade):
            theta = (i / xfade) * (math.pi / 2.0)
            val = int(gen_samples[-xfade + i] * math.cos(theta) + suffix[i] * math.sin(theta))
            merged.append(max(-32767, min(32767, val)))
        merged.extend(suffix[xfade:])
    else:
        merged.extend(gen_samples)
        merged.extend(suffix)

    return _write_pcm16_mono(Path(generated_wav), merged, target_sr)


def remix_ambient_bed(
    original_source: Path,
    generated_vocal_wav: Path,
    *,
    bed_attenuation_db: float = -12.0,
) -> bool:
    """Mix a subtle speech-notched ambient bed from `original_source` under `generated_vocal_wav`.

    Useful for `sound/fx` lines that carry wind, magic crackle, or room tone.
    """
    generated_vocal_wav = Path(generated_vocal_wav)
    fd, tmp_str = tempfile.mkstemp(suffix=".wav", dir=str(generated_vocal_wav.parent))
    os.close(fd)
    tmp_out = Path(tmp_str)
    # Attenuate the 350Hz-3400Hz speech formant core from the original to retain
    # low-end rumble and high-frequency magic/air ambience, then mix under vocal.
    filter_complex = (
        f"[1:a]bandreject=f=1100:width_type=h:w=2200,volume={bed_attenuation_db}dB[bed];"
        f"[0:a][bed]amix=inputs=2:duration=first:dropout_transition=0.1[out]"
    )
    try:
        cmd = [
            str(FFMPEG_EXE), "-y",
            "-i", str(generated_vocal_wav),
            "-i", str(original_source),
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            str(tmp_out),
            "-loglevel", "error",
        ]
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.run(cmd, check=True, startupinfo=startupinfo)
        shutil.move(str(tmp_out), str(generated_vocal_wav))
        return True
    except Exception as exc:
        logger.debug("Ambient bed remix skipped for %s: %s", generated_vocal_wav.name, exc)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        return False
