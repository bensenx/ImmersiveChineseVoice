"""Per-cast reference recordings, voice consistency checks and adaptive room sends."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
import tempfile

import numpy as np

import director_audio as da
from audio_fx import analyze_spatial_acoustics, apply_vocal_fx_preset, restore_reference_spatial_tail
from utils import PROJECT_ROOT, convert_audio_to_wav
from voice_profiles import VoiceProfileStore

BANK = PROJECT_ROOT / "VoicePackStorage" / "acting_refs"
SLOTS = ("base", "calm", "joy", "anger", "fear", "sad")
EMOTIONS = "line_emotions.json"


CONTROLS = ("age_note", "texture", "pitch_min", "pitch_max", "reverb_mix",
            "adaptive_room", "early_echo", "reuse_duplicates")


def configure(profile, settings):
    for k in CONTROLS:
        if k not in settings:
            continue
        value = settings[k]
        if k in ("age_note", "texture"):
            value = value.strip()[:80]
        elif k in ("pitch_min", "pitch_max", "reverb_mix"):
            value = float(value)
            if not 0 <= value <= (2 if k == "reverb_mix" else 500):
                raise ValueError("音高或混响超出范围")
        elif not isinstance(value, bool):
            raise ValueError("无效选项")
        setattr(profile, k, value)
    if profile.pitch_max and profile.pitch_min > profile.pitch_max:
        raise ValueError("音高上限低于下限")


def flag_pitch(row, prof):
    hz = row.get("pitch_hz")
    if hz and "pitch_drift" not in row["flags"] and (
            (prof.pitch_min and hz < prof.pitch_min) or (prof.pitch_max and hz > prof.pitch_max)):
        row["flags"].append("pitch_drift")
        row["suspicion_score"] += 10


def pitch(samples, rate):
    """Median voiced F0 in Hz using autocorrelation. Reject weak and unvoiced frames."""
    stride = max(1, rate // 8000)
    sr = rate / stride
    y = samples[::stride].astype(np.float32) / 32768
    width = int(.055*sr)
    if len(y) < width:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(y, width)[::int(.025*sr)]
    frames = frames[np.mean(frames**2, axis=1) > 1e-4]
    if len(frames) < 4:
        return None
    spec = np.fft.rfft((frames-frames.mean(1, keepdims=True))*np.hanning(width), n=2*width)
    corr = np.fft.irfft(np.abs(spec)**2)[:, :width]
    corr /= np.maximum(1e-10, corr[:, :1])
    lo, hi = int(sr/440), int(sr/65)
    values = []
    for row in corr:
        peaks = np.flatnonzero((row[1:-1]>row[:-2]) & (row[1:-1]>=row[2:]))+1
        peaks = peaks[(peaks>=lo) & (peaks<=hi)]
        if len(peaks):
            good = peaks[row[peaks] >= max(.42, .88*row[peaks].max())]
            if len(good):
                values.append(sr/good[0])
    return round(float(np.median(values)), 1) if len(values)>=4 else None


def capture(profile, slot, row, fuz):
    """Bind a snapshot, not a mutable reference to another installed line."""
    if slot not in SLOTS:
        raise ValueError("Unknown acting slot")
    if row["splice_prefix_sec"] or row["splice_tail_from_sec"]:
        raise ValueError("请选不含拼接的清晰中配，保证参考音频与台词一致")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work)/"clip.wav"
        if not convert_audio_to_wav(fuz, path, temp_dir=work):
            raise ValueError("参考音频解码失败")
        samples, rate = da.read_wav(path)
        if not row["spoken_text"] or not .6 <= len(samples)/rate <= 16:
            raise ValueError("请选择 0.6 至 16 秒且有台词的参考音频")
        h = da.fingerprint(path)
        da.atomic_write(BANK/f"{h}.wav", path.read_bytes())
        profile.acting_refs[slot] = dict(sha=h, key=row["key"], text=row["spoken_text"],
                                         pitch=pitch(samples, rate))


def ref_path(ref):
    if not ref:
        return None
    h = ref.get("sha", "")
    if not re.fullmatch("[a-f0-9]{64}", h):
        raise ValueError("Invalid reference ID")
    path = BANK/f"{h}.wav"
    if not path.is_file() or da.fingerprint(path) != h:
        raise ValueError("角色参考已丢失或被改动，请重新绑定")
    return path


def direct(profile, engine, slot, timbre, emotion, mode, transcript, control, anchor, *, neutral=False):
    """A VoxCPM continuation uses the emotion clip's exact transcript, never a spoken style tag."""
    if slot and (slot not in SLOTS[1:] or slot not in profile.acting_refs):
        raise ValueError(f"角色没有绑定 {slot} 参考")
    base = ref_path(profile.acting_refs.get("base"))
    if not base and profile.custom_ref_path:
        base = Path(profile.custom_ref_path)
        da.read_wav(base)
    acting = profile.acting_refs.get(slot)
    prompt = ref_path(acting)
    if not neutral and (profile.age_note or profile.texture):
        control = "，".join(s for s in (profile.age_note, profile.texture, control) if s)
    if base:
        timbre = base
        # A custom base cannot be paired with the original line's English transcript.
        mode, transcript, anchor = "controllable", None, False
    if prompt:
        if engine == "voxcpm":
            emotion, mode, transcript = prompt, "ultimate", acting["text"]
            control, anchor = "", False
        elif engine == "indextts2":
            emotion = prompt
        else:
            timbre, transcript = prompt, acting["text"]
    return timbre, emotion, mode, transcript, control, anchor


def room_settings(profile, output, spatial, continuation):
    """Reduce the send on already wet and short lines, without time-stretching the voice."""
    mix = float(profile.reverb_mix)
    suppress = not profile.early_echo or continuation
    if profile.adaptive_room:
        wet = analyze_spatial_acoustics(output)
        attenuation = 1.
        if wet.get("is_wet") or wet.get("has_ambient_drone"):
            attenuation *= .7
        if spatial.get("has_ambient_drone") or wet.get("has_ambient_drone"):
            suppress = True
        x, sr = da.read_wav(output)
        if len(x) < 2.5 * sr:
            attenuation *= .8
        mix *= attenuation
    return mix, suppress


def mix_room(profile, output, reference, preset, spatial, continued, designed, voice, stem):
    if not (preset and preset != "none") and not (
            profile.spatial_match and not designed and spatial.get("is_wet")):
        return
    mix, suppress = room_settings(profile, output, spatial, continued)
    if mix <= .02:
        return
    if preset and preset != "none":
        ok = apply_vocal_fx_preset(output, preset, intensity=mix*(.72 if continued else 1),
                                   suppress_haas=suppress)
    else:
        ok = restore_reference_spatial_tail(
            output, reference, voice_type=voice, stem=stem, intensity=mix, already_ultimate=continued,
            suppress_haas=suppress, precomputed_spatial=spatial) != "none"
    if not ok:
        raise RuntimeError(f"混响处理失败 {voice}/{stem}")


def drift_weight(row):
    # Very short utterances provide little phonetic coverage for the embedding model.
    return 5 if 0 < (row.get("gen_duration") or 0) < 1.1 else 20


def drift(rows, vectors):
    """Score each voice against the other lines for this plugin and voice, excluding itself."""
    groups = defaultdict(list)
    for row in rows:
        if row["key"] in vectors:
            groups[tuple(row["key"].split("/")[:2])].append(row)
    for group in groups.values():
        if len(group) < 4:
            continue
        X = np.array([vectors[r["key"]] for r in group], dtype=float)
        X /= np.maximum(np.linalg.norm(X, axis=1, keepdims=True), 1e-8)
        others = X.sum(axis=0)-X
        scores = (X*others).sum(axis=1)/np.maximum(np.linalg.norm(others, axis=1), 1e-8)
        center = np.median(scores)
        cutoff = center-max(.12, 3.5*float(np.median(np.abs(scores-center))))
        for r, score in zip(group, scores):
            r["speaker_similarity"] = round(float(score), 4)
            if score < cutoff:
                r["flags"].append("speaker_drift")
                r["suspicion_score"] += drift_weight(r)


def audit_voices(root, rows, progress=None):
    from scripts.eval_audio import SpeakerEmbedder
    store = VoiceProfileStore.load(root)
    vectors = {}
    with tempfile.TemporaryDirectory() as td, SpeakerEmbedder() as worker:
        for start in range(0, len(rows), 24):
            jobs = []
            for row in rows[start:start+24]:
                if row["splice_prefix_sec"] or row["splice_tail_from_sec"]:
                    # Original English laughter must not raise the apparent similarity.
                    row["speaker_skip"] = "splice"
                    continue
                cache = da.CACHE/"timbre"/(da.fingerprint(row["fuz_path"])+"-camp-v1.json")
                if cache.exists():
                    data = da.read_json(cache)
                    row["pitch_hz"] = data["pitch"]
                    vectors[row["key"]] = data["embedding"]
                    continue
                wav = Path(td)/f"{len(jobs)}.wav"
                if not convert_audio_to_wav(row["fuz_path"], wav, temp_dir=td):
                    row["speaker_skip"] = "decode"
                    continue
                row["pitch_hz"] = pitch(*da.read_wav(wav))
                jobs.append((row, cache, str(wav)))
            if jobs:
                for (row, cache, _), vec in zip(jobs, worker.embed([j[2] for j in jobs])):
                    if vec:
                        vectors[row["key"]] = vec
                        da.save_json(cache, dict(pitch=row["pitch_hz"], embedding=vec))
                    else:
                        row["speaker_skip"] = "embedding"
            if progress:
                progress(min(start+24, len(rows)), len(rows))
    if not vectors and any(r.get("speaker_skip") != "splice" for r in rows):
        raise RuntimeError("没有可用的声纹。请检查本机 IndexTTS2 和 CAMPPlus 权重。")
    for row in rows:
        prof = store.resolve(row["plugin"], row["voice_type"])
        flag_pitch(row, prof)
    drift(rows, vectors)
