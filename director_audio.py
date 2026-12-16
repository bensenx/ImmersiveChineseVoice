"""Local dialogue analysis and content-addressed PCM decoding."""
from __future__ import annotations

import difflib
import logging
import re
import shutil
import subprocess
import sys
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import wave

import numpy as np


def fingerprint(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()



log = logging.getLogger(__name__)
CACHE = Path(__file__).resolve().parent / "Temp" / "director"


def digest(data) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def replace_file(source, target):
    """Windows refuses to replace a file while a player, scanner or reader has it open."""
    for delay in (.05, .1, .2, .4, .8):
        try:
            Path(source).replace(target)
            return
        except PermissionError:
            time.sleep(delay)
    Path(source).replace(target)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        part = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            part.unlink(missing_ok=True)
            raise
    try:
        replace_file(part, path)
    finally:
        part.unlink(missing_ok=True)


def save_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2).encode())


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf8"))
    except FileNotFoundError:
        return {} if default is None else default


def trim_folder(folder, limit):
    """Delete the oldest files until the folder is within `limit` bytes. Returns bytes freed."""
    files = []
    for path, _, names in os.walk(folder):
        for name in names:
            try:
                st = os.stat(os.path.join(path, name))
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, os.path.join(path, name)))
    excess = sum(size for _, size, _ in files) - limit
    freed = 0
    for _, size, path in sorted(files):
        if freed >= excess:
            break
        try:
            os.unlink(path)
            freed += size
        except OSError:
            continue  # in use
    return freed


def wav_bytes(samples, rate):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, rate, 0, "NONE", "NONE"))
        wf.writeframes(np.asarray(samples, dtype="<i2").tobytes())
    return buf.getvalue()


def read_wav(path):
    with wave.open(str(path), "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2 or not w.getnframes():
            raise ValueError("Expected nonempty mono PCM16")
        raw = w.readframes(w.getnframes())
        if len(raw) != w.getnframes() * 2:
            raise ValueError("Truncated WAV")
        return np.frombuffer(raw, "<i2"), w.getframerate()


def av_decode(source, rate=44100, *, cache=True):
    """Decode compressed audio in-process. No decoder or cache writes required for WAV input."""
    import av
    raw = Path(source).read_bytes()
    if raw.startswith(b"FUZE"):
        raw = raw[12 + struct.unpack_from("<I", raw, 8)[0]:]
    dest = CACHE / "pcm" / f"{hashlib.sha256(raw).hexdigest()}-{rate}-v1.wav"
    if cache and dest.exists():
        try:
            read_wav(dest)
            return dest.read_bytes()
        except (OSError, EOFError, ValueError, wave.Error):
            pass
    with av.open(io.BytesIO(raw)) as container:
        res = av.AudioResampler(format="s16", layout="mono", rate=rate)
        frames = [f.to_ndarray().reshape(-1) for frame in container.decode(audio=0)
                  for f in res.resample(frame)]
        frames.extend(f.to_ndarray().reshape(-1) for f in res.resample(None))
    if not frames:
        raise ValueError("No audio frames")
    data = wav_bytes(np.concatenate(frames), rate)
    if cache:
        try:
            atomic_write(dest, data)
        except OSError:
            log.debug("PCM cache unavailable", exc_info=True)
    return data


def timing(samples, rate):
    """Return timestamps in the original playback clock, never cut audio implicitly."""
    win = max(1, rate // 50)
    if len(samples) < win:
        return {"head": 0, "tail": 0, "gaps": [], "marks": [], "peak_db": -120}
    frames = samples[:len(samples)//win*win].astype(np.float32).reshape(-1, win) / 32768
    db = 10 * np.log10(1e-12 + (frames * frames).mean(axis=1))
    peak = float(db.max())
    audible = np.flatnonzero(db > -55)
    head = int(audible[0]) * win / rate if audible.size else len(samples) / rate
    tail = (len(samples) - (int(audible[-1]) + 1) * win) / rate if audible.size else 0
    active = np.flatnonzero(db > max(-55, peak - 30))
    gaps, marks = [], []
    if head >= .7:
        marks.append({"reason": "late_onset", "at": 0, "end": round(head, 3)})
    if tail >= .8:
        marks.append({"reason": "long_tail", "at": round(len(samples)/rate-tail, 3),
                      "end": round(len(samples)/rate, 3)})
    for k in np.flatnonzero(np.diff(active) >= 61):
        start, stop = int(active[k]+1), int(active[k+1])
        a, b = round(start*win/rate, 3), round(stop*win/rate, 3)
        gaps.append([a, b])
        marks.append({"reason": "long_pause", "at": a, "end": b})
    return dict(head=round(head, 3), tail=round(tail, 3), gaps=gaps,
                marks=marks, peak_db=round(peak, 2))


TRIMS = "trim_tail_overrides.json"


def trim_silence(path):
    """Opt-in edit before lip sync. Preserve a 350 ms pause and any audible room decay."""
    samples, rate = read_wav(path)
    stats = timing(samples, rate)
    if stats["tail"] < .8 or stats["peak_db"] < -48:
        return 0.
    # Also retain isolated consonants and soft breath impulses between RMS windows.
    peaks = np.flatnonzero(np.abs(samples.astype(np.int32)) > 100)
    if not peaks.size:
        return 0.
    keep = int(max(len(samples)-stats["tail"]*rate, peaks[-1]+1)+.35*rate)
    if keep >= len(samples):
        return 0.
    trimmed = samples[:keep].copy()
    fade = max(1, int(.02*rate))
    trimmed[-fade:] = trimmed[-fade:]*np.linspace(1., 0., fade)
    atomic_write(path, wav_bytes(trimmed, rate))
    return (len(samples)-keep)/rate


def syllables(text):
    from voice_profiles import get_skyrim_pinyin
    return get_skyrim_pinyin(re.sub(r"[^\u4e00-\u9fff]", "", text)).lower().split()


def ending_issue(expected, heard):
    """Require a repeated phrase or a restarted opening. Mid-line insertions are unrelated."""
    if len(heard) >= 8 and len(set(heard[-8:])) == 1 and heard[-8:] != expected[-8:]:
        return "asr_loop"
    if (len(heard) > len(expected) >= 3 and heard[-2:] == expected[:2]
            and heard[-2:] != expected[-2:] and heard[:2] == expected[:2]):
        return "repeated_ending"
    for n in range(2, min(7, len(heard)//2+1)):
        phrase = heard[-n:]
        if phrase == heard[-2*n:-n] and expected[-n:] != expected[-2*n:-n]:
            if set(phrase) <= {"ha", "he", "hei"} and expected and expected[-1] in phrase:
                continue
            return "repeated_ending"
    return None


def refresh_ending(row):
    """Reclassify pre-fix caches without re-running Whisper or changing installed audio."""
    if "repeated_ending" not in row.get("asr_flags", []):
        return
    issue = ending_issue(syllables(row["spoken_text"]), syllables(row["asr_text"]))
    if issue == "repeated_ending":
        return
    row["suspicion_score"] -= 35
    for field in ("flags", "asr_flags"):
        row[field] = [f for f in row[field] if f != "repeated_ending"]
        if issue:
            row[field].append(issue)
    if not row["asr_flags"]:
        row["suspicion_score"] -= 22
    row["qa_flags"] = row["flags"]


def compare_script(text, heard, names=()):
    a, b = syllables(text), syllables(heard)
    flags = []
    if not a:
        return {"asr_text": heard, "asr_flags": flags, "syllable_error": None}
    prev = list(range(len(b)+1))
    for j, u in enumerate(a):
        cur = [j+1]
        for k, v in enumerate(b):
            cur.append(min(prev[k]+(u != v), prev[k+1]+1, cur[k]+1))
        prev = cur
    err = prev[-1] / len(a)
    if not b or err > .22:
        flags.append("asr_mismatch")
    if len(a)-len(b) >= 2:
        flags.append("possible_omission")
    if len(b)-len(a) >= 2:
        flags.append("possible_insertion")
    issue = ending_issue(a, b)
    if issue:
        flags.append(issue)
    for name in names:
        expected = syllables(name)
        if name in text and expected and not any(b[i:i+len(expected)] == expected for i in range(len(b))):
            flags.append("name_check:" + name)
    changes = [{"kind": kind, "expected": " ".join(a[i:j]), "heard": " ".join(b[k:m])[:140]}
               for kind, i, j, k, m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
               if kind != "equal"]
    return dict(asr_text=heard, syllable_error=round(err, 3), asr_flags=flags, differences=changes)


def local_model():
    configured = os.getenv("ICV_QA_MODEL")
    if configured:
        root = Path(configured)
        if not (root / "model.bin").is_file():
            raise FileNotFoundError("ICV_QA_MODEL 缺少 model.bin")
        return root
    hub = Path(os.getenv("HF_HUB_CACHE") or Path(os.getenv("HF_HOME") or Path.home()/".cache/huggingface")/"hub")
    for variant in ("large-v3-turbo", "large-v3", "medium", "small", "base"):
        for path in sorted(hub.glob(f"models--*--faster-whisper-{variant}/snapshots/*/model.bin")):
            return path.parent
    raise FileNotFoundError("未找到本地中文 faster-whisper 模型，请配置 ICV_QA_MODEL。")


def whisper_worker(model_path, device):
    # Use a dedicated process so a native CUDA failure cannot take down Flask.
    from faster_whisper import WhisperModel
    model = WhisperModel(model_path, device=device, compute_type="float16" if device == "cuda" else "int8",
                         local_files_only=True)
    for line in sys.stdin:
        try:
            job = json.loads(line)
            samples, rate = read_wav(job["path"])
            start, end = round(job["prefix"]*rate), len(samples)-round(job["suffix"]*rate)
            if end <= start:
                raise ValueError("拼接区间覆盖整句")
            import av
            frame = av.AudioFrame.from_ndarray(samples[start:end].reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = rate
            res = av.AudioResampler(format="fltp", layout="mono", rate=16000)
            x = np.concatenate([f.to_ndarray().ravel() for f in res.resample(frame)+res.resample(None)])
            parts, _ = model.transcribe(x, language="zh", beam_size=1, temperature=0,
                                        without_timestamps=True, condition_on_previous_text=False)
            result = {"text": "".join(p.text for p in parts)}
        except Exception as exc:
            result = {"error": str(exc)}
        print(json.dumps(result), flush=True)


class LocalASR:
    def __init__(self, device="auto"):
        if device not in ("auto", "cuda", "cpu"):
            raise ValueError("ASR device")
        self.model = local_model()
        self.proc = None
        self.device = device
        self.env = dict(os.environ, HF_HUB_OFFLINE="1")
        if device == "auto":
            import ctranslate2
            self.device = "cuda" if ctranslate2.get_cuda_device_count() else "cpu"
        if os.name == "nt" and self.device == "cuda":
            libs = Path(__file__).parent.glob("*/.venv/Lib/site-packages/torch/lib/cudnn_ops64_9.dll")
            lib = next(libs, None)
            if lib:
                self.env["PATH"] = str(lib.parent)+os.pathsep+self.env["PATH"]

    def close(self):
        if self.proc:
            if self.proc.poll() is None:
                self.proc.stdin.close()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            self.proc.stdout.close()
            self.proc = None

    def transcribe(self, path, prefix=0, suffix=0):
        stamp = (self.model / "model.bin").stat().st_mtime_ns
        key = digest(["zh1", str(self.model), stamp, self.device, fingerprint(path), prefix, suffix])
        cache = CACHE / "asr" / (key+".json")
        if cache.exists():
            return read_json(cache)["text"]
        if self.proc is None:
            self.proc = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()),
                                          str(self.model), self.device], env=self.env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.proc.stdin.write(json.dumps(dict(path=str(path), prefix=prefix, suffix=suffix))+"\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"本地转写进程退出 ({self.device})")
        result = json.loads(line)
        if "error" in result:
            raise RuntimeError(result["error"])
        save_json(cache, result)
        return result["text"]




def audible(wav):
    """Reject digital silence and quantization noise, including long empty generations."""
    samples, _ = read_wav(wav)
    return bool(samples.size and (samples.max() > 16 or samples.min() < -16))


def publish_checked(wav, target, lip, encode):
    """Never replace an installed voice until its new container is complete and decodable."""
    from audio_fx import inspect_fuz_header
    wav, target = Path(wav), Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".icv-") as tmp:
        tmp = Path(tmp)
        staged = tmp / target.name
        kind = target.suffix.lower()
        if kind == ".fuz" and (not lip or not Path(lip).is_file() or not Path(lip).stat().st_size):
            raise ValueError("Runalip 未产生非空口型")
        if kind == ".wav":
            if not audible(wav):
                raise ValueError("合成结果接近静音")
            shutil.copyfile(wav, staged)
            if lip and Path(lip).is_file():
                shutil.copyfile(lip, staged.with_suffix(".lip"))
        else:
            if not encode(wav_path=wav, output_path=staged, lip_path=lip, mode=kind[1:]):
                raise ValueError("封装器报告失败")
            if kind == ".fuz":
                head = inspect_fuz_header(staged)
                if not head["has_lip"] or head["version"] != 1:
                    raise ValueError("FUZ 头或口型无效")
            from utils import convert_audio_to_wav
            check = tmp / "check.wav"
            if not convert_audio_to_wav(staged, check, temp_dir=tmp):
                raise ValueError("封装后音频无法解码")
            if not audible(check):
                raise ValueError("封装后音频接近静音")
        replace_file(staged, target)
        if staged.with_suffix(".lip").exists():
            replace_file(staged.with_suffix(".lip"), target.with_suffix(".lip"))


def analyse_line(path, entry, asr, names):
    data, rate = read_wav(path)
    stats = timing(data, rate)
    entry["timing"] = stats
    flags = entry["flags"]
    for mark in stats["marks"]:
        reason = mark["reason"]
        if reason not in flags:
            flags.append(reason)
            entry["suspicion_score"] += 5 if reason == "long_tail" else 12
    pre = entry["splice_prefix_sec"]
    start = entry["splice_tail_from_sec"]
    if asr:
        if start and not entry["orig_duration"]:
            entry["asr_error"] = "缺少句尾拼接原声时长"
            return
        suffix = max(0, entry["orig_duration"]-start) if start else 0
        heard = asr.transcribe(path, pre, suffix)
        result = compare_script(entry["spoken_text"], heard, names)
        entry.update(result)
        flags.extend(result["asr_flags"])
        if result["asr_flags"]:
            entry["suspicion_score"] += 22
        if "repeated_ending" in flags:
            entry["suspicion_score"] += 35


if __name__ == "__main__":
    whisper_worker(*sys.argv[1:])
