"""Throughput benchmark for the TTS engines.

Answers "is this configuration actually faster?" with numbers, and — because
it writes its audio to a directory scripts/eval_audio.py can score — makes it
hard to accept a speedup that quietly cost quality.

Reports per configuration:
  first     time for the first generate() call (includes warm-up/compile)
  steady    mean of the remaining calls, which is what a 10k-file run pays
  median    steady-state median, robust to a single stalled call
  RTF       real-time factor: seconds of compute per second of audio produced
  VRAM      peak allocation, measured in-process where the engine allows it

Usage:
  uv run scripts/bench_engine.py --engine indextts2
  uv run scripts/bench_engine.py --engine indextts2 --perf fp16
  uv run scripts/bench_engine.py --engine indextts2 --perf none fp16 --samples 20
  uv run scripts/eval_audio.py --items <outdir>/eval_items.json   # quality check

--perf takes preset names: none, fp16, cuda_kernel, fp16+cuda_kernel.
Configurations run in separate subprocesses so each gets a clean model load
and an uncontaminated VRAM reading.
"""
from __future__ import annotations

import argparse
import json
import logging
import statistics
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger("bench")

PERF_PRESETS = {
    "none": {},
    "fp16": {"fp16": True},
    "cuda_kernel": {"cuda_kernel": True},
    "fp16+cuda_kernel": {"fp16": True, "cuda_kernel": True},
}


def _peak_vram_mb() -> float | None:
    """Peak CUDA allocation in this process, if torch is importable here.

    Engines that run behind a subprocess worker allocate in *their* process,
    so this returns None for them rather than a misleading 0.
    """
    try:
        import torch
        if not torch.cuda.is_available():
            return None
        return torch.cuda.max_memory_allocated() / (1024 ** 2)
    except Exception:
        return None


def _reset_vram_peak() -> None:
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()
    except Exception:
        pass


def run_one(engine_name: str, perf_name: str, samples: list[dict],
            out_dir: Path) -> dict:
    """Benchmark a single (engine, perf) configuration in this process."""
    from tts_engine import create_engine
    from utils import convert_audio_to_wav, get_audio_duration

    perf = PERF_PRESETS[perf_name]
    out_dir.mkdir(parents=True, exist_ok=True)

    logger.info("Loading %s (perf=%s)...", engine_name, perf_name)
    _reset_vram_peak()
    load_start = time.perf_counter()
    engine = create_engine(engine_name, perf=perf)
    engine.initialize()
    load_seconds = time.perf_counter() - load_start
    logger.info("  loaded in %.1fs", load_seconds)

    ref_dir = out_dir / "_refs"
    ref_dir.mkdir(exist_ok=True)

    timings: list[float] = []
    audio_seconds: list[float] = []
    items: list[dict] = []
    failures = 0

    for i, sample in enumerate(samples):
        # Samples taken from a comparison run arrive with their reference
        # already decoded; only the CSV path needs FFmpeg.
        if sample.get("ref_wav"):
            ref_wav = Path(sample["ref_wav"])
        else:
            ref_wav = ref_dir / f"{i:02d}_ref.wav"
            if not ref_wav.exists() and not convert_audio_to_wav(sample["source_audio"], ref_wav):
                logger.warning("  reference decode failed: %s", sample["source_audio"])
                failures += 1
                continue

        out_wav = out_dir / f"{i:02d}_{sample['filename']}.wav"
        start = time.perf_counter()
        ok = engine.generate(
            reference_audio=str(ref_wav), text=sample["text"],
            output_path=str(out_wav), speed=1.0,
            ref_text=sample.get("english_text") or None,
        )
        elapsed = time.perf_counter() - start

        if not ok or not out_wav.exists():
            logger.warning("  generation failed: %s", sample["filename"])
            failures += 1
            continue

        timings.append(elapsed)
        audio_seconds.append(get_audio_duration(out_wav) or 0.0)
        items.append({
            "label": f"{engine_name}:{perf_name}",
            "generated": str(out_wav),
            "text": sample["text"],
            "reference": str(ref_wav),
            "group": f"{sample.get('plugin', '')}/{sample.get('voice_type', '')}",
            "id": sample["filename"],
            "seconds": round(elapsed, 3),
        })
        logger.info("  [%d/%d] %.2fs  %s", i + 1, len(samples), elapsed, sample["filename"])

    shutdown = getattr(engine, "shutdown", None)
    if callable(shutdown):
        shutdown()

    # The first call carries warm-up (kernel autotuning, torch.compile, lazy
    # weight init). Reporting it inside the mean would flatter or damn a
    # configuration depending only on sample count.
    steady = timings[1:] if len(timings) > 1 else timings
    total_audio = sum(audio_seconds[1:]) if len(audio_seconds) > 1 else sum(audio_seconds)

    return {
        "engine": engine_name,
        "perf": perf_name,
        "perf_flags": perf,
        "n_ok": len(timings),
        "n_failed": failures,
        "load_seconds": round(load_seconds, 2),
        "first_seconds": round(timings[0], 3) if timings else None,
        "steady_mean": round(statistics.mean(steady), 3) if steady else None,
        "steady_median": round(statistics.median(steady), 3) if steady else None,
        "steady_total": round(sum(steady), 2) if steady else None,
        "audio_seconds": round(total_audio, 2),
        "rtf": round(sum(steady) / total_audio, 3) if steady and total_audio else None,
        "peak_vram_mb": (round(v, 1) if (v := _peak_vram_mb()) is not None else None),
        "items": items,
    }


def load_samples(num_samples: int, csv_path: Path | None,
                 from_comparison: Path | None = None) -> list[dict]:
    """Pick the clips to benchmark on.

    Prefers an existing compare_engines run: its `_refs/` hold already-decoded
    reference WAVs, so the benchmark needs no access to the raw Skyrim voice
    files (which the slim package no longer ships) and every configuration is
    measured on an identical, reproducible sample set.

    Falls back to compare_engines' CSV picker, which requires
    Input/SkyrimVoice/ to be populated.
    """
    if from_comparison:
        data = json.loads((Path(from_comparison) / "results.json")
                          .read_text(encoding="utf-8"))
        refs_dir = Path(from_comparison) / "_refs"
        samples = []
        for idx, sample in enumerate(data["samples"]):
            ref = refs_dir / f"{idx:02d}_ref.wav"
            if not ref.exists():
                continue
            samples.append({**sample, "ref_wav": str(ref.resolve())})
            if len(samples) >= num_samples:
                break
        return samples

    import compare_engines
    samples = compare_engines.select_samples(
        csv_path or compare_engines.CSV_FILE,
        compare_engines.SOURCE_VOICE_ROOT,
        num_samples=num_samples,
    )
    if not samples:
        logger.error(
            "No samples from the CSV. Input/SkyrimVoice/ is empty in the slim "
            "package — pass --samples-from Output_CN/_comparison to reuse the "
            "reference clips from an existing comparison run.")
    return samples


def print_table(results: list[dict]) -> None:
    def fmt(v, spec="{:.3f}"):
        return spec.format(v) if isinstance(v, (int, float)) else "  -  "

    header = (f"{'engine':<12}{'perf':<16}{'ok':>4}{'load':>8}{'first':>8}"
              f"{'steady':>9}{'median':>9}{'RTF':>8}{'VRAM MB':>10}")
    print("\n" + header)
    print("-" * len(header))
    baseline = None
    for r in results:
        print(f"{r['engine']:<12}{r['perf']:<16}{r['n_ok']:>4}"
              f"{fmt(r['load_seconds'], '{:.1f}'):>8}{fmt(r['first_seconds']):>8}"
              f"{fmt(r['steady_mean']):>9}{fmt(r['steady_median']):>9}"
              f"{fmt(r['rtf']):>8}{fmt(r['peak_vram_mb'], '{:.0f}'):>10}")
        if baseline is None and r.get("steady_mean"):
            baseline = r

    if baseline:
        print()
        for r in results:
            if r is baseline or not r.get("steady_mean"):
                continue
            speedup = baseline["steady_mean"] / r["steady_mean"]
            print(f"  {r['perf']:<16} {speedup:.2f}x vs {baseline['perf']} "
                  f"(steady-state mean)")
    print("\nsteady = mean excluding the first call (warm-up). "
          "RTF = compute seconds per second of audio; lower is faster.")
    print("Speed alone proves nothing — score the audio with eval_audio.py "
          "before adopting a configuration.\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engine", default="indextts2",
                        help="engine name, or 'mock' to exercise this script itself")
    parser.add_argument("--perf", nargs="+", default=["none"], choices=list(PERF_PRESETS),
                        help="one or more performance presets to compare")
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--csv", type=Path, help="override the source CSV")
    parser.add_argument("--samples-from", type=Path,
                        help="reuse the samples and decoded references from a "
                             "compare_engines output directory")
    parser.add_argument("-o", "--out-dir", type=Path,
                        default=PROJECT_ROOT / "Output_CN" / "_bench")
    parser.add_argument("--child", help=argparse.SUPPRESS)  # internal: run one config
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s", force=True)

    samples = load_samples(args.samples, args.csv, args.samples_from)
    if not samples:
        print("No samples selected — check the CSV and source voice root.")
        return 1

    if args.child:
        result = run_one(args.engine, args.child, samples,
                         args.out_dir / args.engine / args.child)
        (args.out_dir / f"_result_{args.engine}_{args.child}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for perf_name in args.perf:
        logger.info("=== %s / %s ===", args.engine, perf_name)
        # Separate process per configuration: a model loaded with one set of
        # flags cannot be reconfigured, and VRAM peaks would otherwise carry
        # over from the previous run.
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()),
             "--engine", args.engine, "--child", perf_name,
             "--samples", str(args.samples), "-o", str(args.out_dir)]
            + (["--csv", str(args.csv)] if args.csv else [])
            + (["--samples-from", str(args.samples_from)] if args.samples_from else []),
            cwd=str(PROJECT_ROOT),
        )
        result_path = args.out_dir / f"_result_{args.engine}_{perf_name}.json"
        if proc.returncode != 0 or not result_path.exists():
            logger.error("Configuration %r failed (exit %d)", perf_name, proc.returncode)
            continue
        results.append(json.loads(result_path.read_text(encoding="utf-8")))

    if not results:
        print("No configuration completed.")
        return 1

    report = args.out_dir / f"bench_{args.engine}.json"
    report.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    # Everything eval_audio needs to score every configuration in one pass.
    eval_items = [item for r in results for item in r["items"]]
    items_path = args.out_dir / "eval_items.json"
    items_path.write_text(json.dumps(eval_items, ensure_ascii=False, indent=2),
                          encoding="utf-8")

    print_table(results)
    print(f"Benchmark: {report}")
    print(f"Quality check: uv run scripts/eval_audio.py --items {items_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
