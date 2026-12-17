"""Project-local dry takes and empirical estimates. Never share audio between projects."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import logging
import math
from pathlib import Path
import threading
import time
import wave

import director_audio as da
from tts_engine import cosyvoice3_model, resolve_hf_snapshot, resolve_perf

ROOT = Path(__file__).resolve().parent
HISTORY = da.CACHE / "throughput-v2.json"
LOCKS = [threading.Lock() for _ in range(97)]
HISTORY_LOCK = threading.Lock()
log = logging.getLogger(__name__)


# Raise an engine's number only when a code change alters its audio enough to redo finished lines.
ENGINE_REVISION = {"voxcpm": 1, "qwen": 1, "qwen_design": 1, "cosyvoice3": 1, "indextts2": 1, "fish": 1}

# Before 4.6 a CosyVoice3 model in checkpoints/ was not looked at, and finished lines carry the ID
# of an empty list. The released weights keep that ID, so upgrading redoes nothing.
COSYVOICE3_RELEASE = [("flow.pt", 1329116148), ("hift.pt", 83202622), ("llm.pt", 2024669519)]


def model_id(engine):
    """Identify the weights by name and size. App updates, moves and copies keep finished work valid."""
    folder, repo = {
        "voxcpm": ("voxcpm", "openbmb--VoxCPM2"),
        "qwen": ("qwen-tts", "Qwen--Qwen3-TTS-12Hz-1.7B-Base"),
        "qwen_design": ("qwen-tts", "Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign"),
        "cosyvoice3": ("cosyvoice", "FunAudioLLM--Fun-CosyVoice3-0.5B-2512"),
        "indextts2": ("index-tts", ""),
        "fish": ("fish-speech", ""),
    }.get(engine, ("", ""))
    if not folder:
        return engine
    home = ROOT / folder
    if engine == "cosyvoice3":
        weights = cosyvoice3_model(home)[0]
    else:
        weights = resolve_hf_snapshot(home/"hf_cache", "models--"+repo)[0] if repo else home/"checkpoints"
    stamps = []
    if weights:
        for path in sorted(weights.glob("*")):
            if path.suffix.lower() in (".safetensors", ".bin", ".pt", ".pth") and path.is_file():
                stamps.append((path.name, path.stat().st_size))
    if engine == "cosyvoice3" and weights == home/"checkpoints"/"Fun-CosyVoice3-0.5B":
        stamps = [s for s in stamps if s[0] in ("flow.pt", "hift.pt", "llm.pt")]
        if stamps == COSYVOICE3_RELEASE:
            stamps = []
    return f"{engine}:r{ENGINE_REVISION[engine]}:{da.digest(stamps)[:16]}"


@lru_cache(maxsize=512)
def _content(path, size, mtime, ctime):
    return da.fingerprint(path)


def content(path):
    if not path or not Path(path).is_file():
        return None
    p = Path(path).resolve()
    st = p.stat()
    return _content(p, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def inputs(source, profile, model, designed=None):
    ref = profile.custom_ref_path or designed
    if profile.acting_refs.get("base"):
        reference = None  # fingerprint is already in the profile signature
    elif not ref and profile.reference_mode in ("auto", "voice_bank") and profile.cloning_mode != "ultimate":
        # The automatic bank is derived data. Its selected clips are in the profile signature.
        reference = "bank"
    else:
        reference = content(ref)
    return dict(model=model, source=content(source), reference=reference,
                line_emotion=profile.use_line_emotion, alpha=profile.emotion_alpha)


def dry_root(root):
    return da.CACHE / "dry" / da.digest(str(Path(root).resolve()).casefold())[:24]


def generate_audible(engine, **kwargs):
    """Retry a near-silent dry take once, before normalisation, caching or packing."""
    output = Path(kwargs["output_path"])
    for attempt in range(2):
        if not engine.generate(**kwargs) or not output.is_file():
            return False
        try:
            if da.audible(output):
                return True
        except (ValueError, EOFError, OSError, wave.Error):
            log.warning("Unreadable dry take %s", output.name)
        log.warning("Silent or invalid dry take %s (attempt %d/2)", output.name, attempt+1)
        if kwargs.get("seed") is not None:
            kwargs["seed"] = (kwargs["seed"]+1) % 2**32
    return False


def render(get_engine, root, key, model, perf, shared, *, output_path, fresh=False, **kwargs):
    """Serialize duplicate misses and keep the immutable dry WAV separate from all post-FX."""
    params = dict(kwargs)
    for name in ("reference_audio", "emotion_audio"):
        if params.get(name):
            params[name] = da.fingerprint(params[name])
    scope = key.rsplit("/", 1)[0] if shared else key
    signature = da.digest([2, scope, model, resolve_perf(perf), params])
    path = dry_root(root) / signature[:2] / (signature+".wav")
    output = Path(output_path)
    with LOCKS[int(signature[:5], 16) % len(LOCKS)]:
        if not fresh and path.is_file():
            try:
                if not da.audible(path):
                    raise ValueError("Near-silent cached WAV")
                data = path.read_bytes()
                if da.read_json(path.with_suffix(".json")).get("sha") == da.fingerprint(path):
                    da.atomic_write(output, data)
                    return True, True
            except (ValueError, EOFError, OSError, wave.Error):
                log.warning("Ignoring invalid dry take %s", signature)
        engine = get_engine()
        if not generate_audible(engine, output_path=output_path, **kwargs):
            return False, False
        try:
            da.atomic_write(path, output.read_bytes())
            da.save_json(path.with_suffix(".json"), {"sha": da.fingerprint(output)})
        except OSError:
            log.warning("Could not persist dry take", exc_info=True)
        return True, False


def bucket(engine, workers, profile, text):
    length = "short" if len(text) <= 9 else "medium" if len(text) <= 24 else "long"
    fx = int(profile.fx_preset not in ("", "none") or profile.spatial_match)
    steps = profile.inference_timesteps if engine == "voxcpm" else 0
    return f"{engine}/{workers}/{steps}/{length}/{fx}"


def history():
    try:
        return da.read_json(HISTORY)
    except (ValueError, OSError):
        return {}


def estimate(engine, workers=0, jobs=None, count=0):
    """Use observed wall seconds per line. Fall back to same engine if a bucket is sparse."""
    data = history()
    def rate(prefix):
        matches = [v for k, v in data.items() if k.startswith(prefix)]
        n = sum(v["n"] for v in matches)
        return sum(v["seconds"] for v in matches)/n if n else None

    def startup(name):
        return rate(f"_load/{name}/") or 0.

    def fallback(name):
        return (rate(f"{name}/{workers}/") if workers else None) or rate(name+"/")

    if jobs is None:
        avg = fallback(engine)
        return startup(engine)+avg*count if avg and count else None
    total = 0
    loaded = set()
    for name, profile, text in jobs:
        if name not in loaded:
            loaded.add(name)
            total += startup(name)
        avg = rate(bucket(name, workers, profile, text)) or fallback(name)
        if not avg:
            return None
        total += avg
    return total or None


class Batch:
    def __init__(self, workers):
        self.start = time.monotonic()
        self.workers = workers
        self.calls = []
        self.hits = 0
        self.pack = 0.
        self.local = threading.local()
        self.load_seconds = {}
        self.load_lock = threading.Lock()

    def initialize(self, engine, name):
        started = time.monotonic()
        engine.initialize()
        elapsed = time.monotonic()-started
        self.local.load = elapsed
        with self.load_lock:
            # Parallel workers overlap during model startup.
            self.load_seconds[name] = max(elapsed, self.load_seconds.get(name, 0.))

    def add(self, engine, profile, text, hit, tts, post):
        tts = max(0., tts-getattr(self.local, "load", 0.))
        self.local.load = 0.
        self.hits += int(hit)
        self.calls.append((bucket(engine, self.workers, profile, text), hit, tts, post))

    def finish(self, learn=True):
        wall = time.monotonic()-self.start
        costs = defaultdict(list)
        samples = []
        for name, hit, tts, post in self.calls:
            if not hit:
                samples.append(tts)
                if not name.startswith("mock/"):
                    costs[name].append(tts+post)
        samples.sort()
        # Allocate observed end-to-end wall time proportionally. Cached batches would bias
        # the predicted rate for new lines. Never train on those or on test engines.
        startup = sum(self.load_seconds.values())
        if costs and not self.hits and learn:
            scale = max(.001, wall-startup)/max(.00001, sum(map(sum, costs.values())))
            with HISTORY_LOCK:
                data = history()
                for model, seconds in self.load_seconds.items():
                    if model != "mock":
                        data["_load/"+model+"/startup"] = {"n": 1, "seconds": seconds}
                for name, times in costs.items():
                    old = data.get(name, dict(n=0, seconds=0.))
                    weight = min(1., 300/max(1, old["n"]))
                    data[name] = dict(n=weight*old["n"]+len(times),
                                      seconds=weight*old["seconds"]+sum(times)*scale)
                try:
                    da.save_json(HISTORY, data)
                except OSError:
                    log.warning("Could not save throughput history", exc_info=True)
        return dict(dry_hits=self.hits, tts_calls=len(samples), wall_seconds=round(wall, 3),
                    tts_p95=round(samples[math.ceil(.95*len(samples))-1], 3) if samples else None,
                    pack_seconds=round(self.pack, 3), startup_seconds=round(startup, 3),
                    post_seconds=round(sum(r[3] for r in self.calls), 3))
