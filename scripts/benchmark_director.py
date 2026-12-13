"""Measure real VoxCPM + LIP + FUZ runs in fresh, project-local benchmark directories."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import director_audio as da
import mo2_pipeline as pipe
from voice_profiles import VoiceProfileStore


def select(rows, count):
    ordered = sorted(rows, key=lambda r: (len(r["chinese_text"]), r["key"]))
    if len(ordered) <= count:
        return ordered
    return [ordered[(2*i+1)*len(ordered)//(2*count)] for i in range(count)]


def measure(lines, out, workers):
    """Record end-to-end first voice latency and optional total device memory."""
    start = time.monotonic()
    ticks, samples = [], []
    stop = threading.Event()

    def sample():
        exe = shutil.which("nvidia-smi")
        while exe and not stop.is_set():
            try:
                value = subprocess.check_output(
                    [exe, "--id=0", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                    timeout=4, stderr=subprocess.DEVNULL)
                samples.append(int(value.strip()))
            except (OSError, ValueError, subprocess.SubprocessError):
                return
            stop.wait(2)

    def tick(*_):
        ticks.append(time.monotonic()-start)
        if len(ticks) == 1 or len(ticks) % 12 == 0:
            print(out.name, len(ticks), "/", len(lines), flush=True)

    monitor = threading.Thread(target=sample, daemon=True)
    monitor.start()
    try:
        summary = pipe.run_generation(lines, out, engine_name="voxcpm", perf={"gpu_workers": workers},
                                      on_progress=tick)
    finally:
        stop.set()
        monitor.join(5)
        pipe.shutdown_cached_engines()
    summary["performance"].update(
        first_seconds=round(ticks[0], 2) if ticks else None,
        peak_total_gpu_mib=max(samples, default=None),
        steady_lpm=round(60*(len(ticks)-1)/(ticks[-1]-ticks[0]), 2)
        if len(ticks) > 1 and ticks[-1] > ticks[0] else None)
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pack", type=Path, required=True, help="Existing ChineseVoicePack_Auto directory")
    p.add_argument("--steps", type=int, nargs="+", choices=range(4, 26), default=[16])
    p.add_argument("--workers", type=int, nargs="+", choices=(1, 2, 3), default=[1])
    p.add_argument("--count", type=int, default=36)
    p.add_argument("--room-key", help="Render a single key at 1.05, 0.70, 0.55 from exactly one dry take")
    p.add_argument("--asr", action="store_true")
    args = p.parse_args()
    if args.count < 1:
        p.error("--count must be positive")
    pack = args.pack.resolve()
    base = ROOT/"Temp"/"director-bench"
    base.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(dir=base))
    print("Benchmark", run, flush=True)
    # Reading a manifest can backfill legacy text. Run even the index scan on a private copy.
    snapshot = run/"snapshot"
    shutil.copytree(pack/"sound"/"voice", snapshot/"sound"/"voice")
    for meta in pack.glob("*.json"):
        shutil.copy2(meta, snapshot/meta.name)
    rows = pipe.inspect_output_qa(snapshot, limit=0)
    rows = [r for r in rows if r["original_path"] and Path(r["original_path"]).is_file()
            and r["chinese_text"] and not r["splice_prefix_sec"] and not r["splice_tail_from_sec"]]
    if args.room_key:
        rows = [r for r in rows if r["key"] == args.room_key.lower()]
    if not rows:
        p.error("No matching unspliced lines with resolvable originals")
    lines = []
    for r in select(rows, args.count):
        path = Path(r["original_path"])
        text, _, pure = pipe.extract_stage_directions(r["chinese_text"])
        if pure or not text:
            continue
        lines.append(pipe.WorkItem(stem=r["stem"], relative_path=Path(r["fuz_path"]).relative_to(snapshot),
                                   source_path=path, source_mod="benchmark", voice_type=r["voice_type"],
                                   plugin=r["plugin"], chinese_text=text, english_text=r["english_text"],
                                   style_override=r["style_override"]))
    if not lines:
        p.error("No spoken lines")
    results = []
    for workers in args.workers:
        for steps in args.steps:
            out = run/f"w{workers}-s{steps}"
            out.mkdir()
            store = VoiceProfileStore.load(snapshot)
            store.path = out/store.path.name
            for gain, echo in ([(1.05, True), (.70, True), (.55, False)] if args.room_key else [(None, True)]):
                for profile in [store.default_profile, *store.profiles.values()]:
                    profile.engine = "voxcpm"
                    profile.inference_timesteps = steps
                    profile.reuse_duplicates = False
                    if gain is not None:
                        profile.fx_preset = "daedric_overlord"
                        profile.reverb_mix = gain
                        profile.early_echo = echo
                        profile.adaptive_room = False
                store.save()
                summary = measure(lines, out, workers)
                stats = summary["performance"]
                if summary["generated"] != len(lines) or summary["skipped_error"]:
                    raise RuntimeError(summary)
                if gain is not None:
                    if gain < 1 and stats["dry_hits"] != 1:
                        raise RuntimeError("Room test did not reuse exactly one dry take")
                    target = out/f"mix-{gain:.2f}.wav"
                    target.write_bytes(da.av_decode(pipe.output_fuz_path(out, lines[0])))
                record = dict(workers=workers, steps=steps, count=len(lines), mix=gain, early_echo=echo,
                              lines_per_minute=round(60*len(lines)/max(.001, stats["wall_seconds"]), 2), **stats)
                if args.asr:
                    checks = pipe.inspect_output_qa(out, transcribe=True, limit=0)
                    record["asr_flagged"] = sum(bool(r.get("asr_flags")) for r in checks)
                    da.save_json(out/f"qa-{gain}.json", checks)
                print(json.dumps(record), flush=True)
                results.append(record)
                da.save_json(run/"results.json", results)


if __name__ == "__main__":
    main()
