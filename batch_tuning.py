"""Local batch planning. Memory figures are measured in MiB before starting workers."""
from __future__ import annotations

from dataclasses import replace
import math
import os
import re
import statistics
import subprocess

import director_audio as da


# Minimum free memory for 1/2/3 workers, rounded up from sampled peaks with headroom.
# CosyVoice3 baseline uses CPU speech tokenization and GPU synthesis.
# Recalibrate using the largest observed extra allocation for this GPU, never total VRAM.
MIN_FREE = {
    "voxcpm": (9728, 18944, 26624),
    "cosyvoice3": (4608, 8704, 12288),
}
CALIBRATION = da.CACHE / "batch-calibration.json"
STEP_OPTIONS = (4, 6, 8, 10, 12, 14, 16)


def gpu_memory():
    """Probe the first visible CUDA device on each plan. Unknown is distinct from zero."""
    device = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",")[0].strip()
    if not re.fullmatch(r"(?:[0-9]+|GPU-[0-9a-fA-F-]+)", device):
        return None
    try:
        result = subprocess.run(
            ["nvidia-smi", "--id="+device, "--query-gpu=uuid,name,memory.total,memory.free,memory.used",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=4, check=True)
        uuid, name, total, free, used = (s.strip() for s in result.stdout.strip().split(","))
        if not uuid or not 0 <= int(free) <= int(total) or int(used) < 0:
            return None
        return dict(uuid=uuid, name=name, total_mib=int(total), free_mib=int(free), used_mib=int(used))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def batch_profile(profile, engine, perf):
    """Keep stored actor recipes unchanged. Only VoxCPM uses the diffusion step override."""
    steps = (perf or {}).get("batch_steps", 0)
    if (profile.engine or engine) == "voxcpm" and steps in STEP_OPTIONS:
        return replace(profile, inference_timesteps=int(steps))
    return profile


def read_calibration():
    try:
        result = da.read_json(CALIBRATION)
        if not isinstance(result, dict):
            return {}
        return {device: {k: [r for r in rows if _valid_sample(r)] for k, rows in groups.items()
                         if isinstance(rows, list)}
                for device, groups in result.items() if isinstance(groups, dict)}
    except (OSError, ValueError):
        return {}


def _valid_sample(r):
    return isinstance(r, dict) and all(
        type(r.get(k)) in (int, float) and math.isfinite(r[k]) and r[k] > 0
        for k in ("peak_extra_mib", "steady_lpm", "first_seconds", "wall_seconds", "count"))


def add_samples(samples, records):
    """Only full cold batches qualify. Re-reading a report must not bias the median."""
    for record in records:
        engine, workers = record.get("engine"), record.get("workers")
        if (engine not in MIN_FREE or workers not in (1, 2, 3) or not _valid_sample(record)
                or record.get("mix") is not None or record["count"] < 12 or record.get("dry_hits")
                or record.get("actual_workers") != workers or record.get("tts_calls") != record["count"]):
            continue
        key = f"{engine}/{workers}/{record.get('steps') or 0}"
        series = samples.setdefault(key, [])
        row = {k: record[k] for k in ("peak_extra_mib", "steady_lpm", "first_seconds", "wall_seconds", "count")}
        if row not in series:
            series.append(row)
            del series[:-5]


def calibrate(gpu, records):
    """Persist measurements for the current physical device, keeping its ID local."""
    if not gpu:
        return
    data = read_calibration()
    add_samples(data.setdefault(gpu["uuid"], {}), records)
    da.save_json(CALIBRATION, data)


def _project(sample, count):
    # Extrapolate only the steady segment. Preserve the measured load and final pack time.
    steady = 60 / sample["steady_lpm"]
    fixed = max(sample["first_seconds"], sample["wall_seconds"] - (sample["count"]-1)*steady)
    return fixed + max(0, count-1)*steady


def plan(engine, count, perf=None, *, steps=None, gpu=None, samples=None):
    """Select workers given a fresh memory reading, a queue and optional overrides."""
    perf = perf or {}
    requested = perf.get("gpu_workers", 0)
    if type(requested) is not int or requested < 0:
        requested = 0
    count = max(0, count)
    if steps is None:
        steps = perf.get("batch_steps") if perf.get("batch_steps") in STEP_OPTIONS else 0
    if engine != "voxcpm":
        steps = 0
    free = gpu["free_mib"] if gpu else None
    minima = list(MIN_FREE.get(engine, ()))
    if samples is None:
        samples = read_calibration().get(gpu["uuid"], {}) if gpu and minima else {}
    estimates = {}
    for n, minimum in enumerate(minima, 1):
        prefix = f"{engine}/{n}/"
        peaks = [r["peak_extra_mib"] for k, series in samples.items() if k.startswith(prefix) for r in series]
        if peaks:
            minima[n-1] = max(minimum, math.ceil(max(peaks)*1.10)+512)
        if n > 1:
            minima[n-1] = max(minima[n-1], minima[n-2])
        # The configuration preview uses the default actor recipe when no override is selected.
        series = samples.get(prefix+str(steps or (8 if engine == "voxcpm" else 0)), [])
        if series:
            estimates[n] = statistics.median(_project(r, count) for r in series)
    capacity = sum(free >= minimum for minimum in minima) if free is not None else 0
    limit = max(1, min(capacity, count))
    if not minima:
        workers, reason = 1, "single_engine"
    elif free is None:
        workers, reason = 1, "unknown"
    elif not capacity:
        workers, reason = 1, "low"
    elif requested:
        workers, reason = min(requested, limit), "limited" if requested > limit else "manual"
    elif count <= 12:
        workers, reason = 1, "small"
    elif limit == 1:
        workers, reason = 1, "memory"
    elif all(n in estimates for n in range(1, limit+1)):
        # Retain the lower footprint when projected completion times are within 5%.
        best = min(estimates[n] for n in range(1, limit+1))
        workers = next(n for n in range(1, limit+1) if estimates[n] <= best*1.05)
        reason = "measured"
    else:
        workers, reason = (1 if count < 24 else min(2, limit)), "default"
    return dict(engine=engine, workers=workers, requested=requested, free_mib=free,
                capacity=capacity if minima and gpu else None, required_mib=minima,
                reason=reason, steps=steps, count=count,
                estimated_seconds=round(estimates[workers], 1) if workers in estimates else None)


def may_parallelize(count, perf=None):
    """Only release an idle matching engine when the queue could use multiple workers."""
    requested = (perf or {}).get("gpu_workers")
    return count > 1 and (requested in (2, 3) or (requested != 1 and count > 12))


def live_plan(engine, count, perf=None, *, steps=None):
    return plan(engine, count, perf, steps=steps, gpu=gpu_memory() if engine in MIN_FREE else None)
