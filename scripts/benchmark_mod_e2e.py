"""End-to-End Mod Localization Benchmark, Proof Tracker & Regression Gate.

Measures real-world Mandarin Born performance across all three project pillars:
  1. SPEED     - Cold/warm MO2 scan, ESP direct parsing, build_work_list,
                 TTS inference throughput, LIP+FUZ packing, total E2E time.
  2. QUALITY   - ASR pronunciation accuracy (SER/CER, zero-SER %, badcase %),
                 CAMPPlus timbre similarity & intra-speaker consistency,
                 LUFS loudness delta vs original, clipping, LIP & FUZ validity.
  3. USABILITY - Backend/UI default alignment, Step 2 auto-select safety,
                 root workspace cleanliness, automated regression gating.

All outputs are written to an isolated directory (`Temp/benchmarks/<run_id>/`)
and NEVER modify the user's live MO2 `ChineseVoicePack_Auto` folder.

Usage:
  # Run a benchmark snapshot (e.g. baseline or after an optimization)
  .venv\\Scripts\\python.exe scripts\\benchmark_mod_e2e.py run ^
      --id baseline_v4 ^
      --mo2 "g:\\AstralSkyrim\\SKYRIM SE\\MO2" ^
      --mod "【帕图纳克斯任务扩展】Paarthurnax - Quest Expansion" ^
      --subset 16 --with-scan

  # Run full 76-line mod benchmark
  .venv\\Scripts\\python.exe scripts\\benchmark_mod_e2e.py run ^
      --id final_full ^
      --mo2 "g:\\AstralSkyrim\\SKYRIM SE\\MO2" ^
      --mod "【帕图纳克斯任务扩展】Paarthurnax - Quest Expansion" ^
      --with-scan

  # Compare two or more snapshots and enforce regression gates
  .venv\\Scripts\\python.exe scripts\\benchmark_mod_e2e.py compare ^
      Temp\\benchmarks\\baseline_v4\\report.json ^
      Temp\\benchmarks\\opt_v5\\report.json
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import html
import json
import logging
import math
import os
import shutil
import statistics
import struct
import sys
import time
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

logger = logging.getLogger("bench_e2e")

DEFAULT_MO2 = r"g:\AstralSkyrim\SKYRIM SE\MO2"
DEFAULT_MOD = "【帕图纳克斯任务扩展】Paarthurnax - Quest Expansion"
BENCH_ROOT = PROJECT_ROOT / "Temp" / "benchmarks"


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] * (c - k) + s[c] * (k - f)


def _mean(values: list[float]) -> float | None:
    return (sum(values) / len(values)) if values else None


def inspect_fuz_integrity(fuz_path: Path) -> dict:
    """Verify Skyrim FUZ binary header, embedded LIP presence, and XWMA audio payload."""
    if not fuz_path.is_file():
        return {"exists": False, "valid_fuz": False, "has_lip": False, "lip_bytes": 0, "audio_bytes": 0}
    try:
        raw = fuz_path.read_bytes()
        if len(raw) < 16 or raw[:4] != b"FUZE":
            return {"exists": True, "valid_fuz": False, "has_lip": False, "lip_bytes": 0, "audio_bytes": 0}
        ver, lip_size = struct.unpack_from("<II", raw, 4)
        audio_off = 12 + lip_size
        has_riff = audio_off + 12 <= len(raw) and raw[audio_off: audio_off + 4] == b"RIFF"
        return {
            "exists": True,
            "valid_fuz": ver == 1 and has_riff,
            "has_lip": lip_size > 16,
            "lip_bytes": lip_size,
            "audio_bytes": max(0, len(raw) - audio_off),
        }
    except OSError:
        return {"exists": False, "valid_fuz": False, "has_lip": False, "lip_bytes": 0, "audio_bytes": 0}


def select_stratified_subset(work_list: list, limit: int) -> list:
    """Deterministically pick a length-diverse, multi-speaker subset of lines.

    Guarantees every speaker is represented and includes short, medium, and long
    lines so both short-clip stability (Voice Bank) and long-line cadence/RTF
    are measured identically across every run.
    """
    if limit <= 0 or len(work_list) <= limit:
        return list(work_list)

    by_spk: dict[tuple[str, str], list] = defaultdict(list)
    for item in work_list:
        by_spk[(item.plugin.lower(), item.voice_type.lower())].append(item)

    for key in by_spk:
        by_spk[key].sort(key=lambda it: (len(it.chinese_text), it.stem.lower()))

    speakers = sorted(by_spk.keys(), key=lambda k: (-len(by_spk[k]), k))
    total = len(work_list)

    # Allocate quota proportionally with at least 2 lines per speaker (if available)
    quotas: dict[tuple[str, str], int] = {}
    remaining = limit
    for spk in speakers:
        avail = len(by_spk[spk])
        q = min(avail, max(2, round(limit * avail / total)))
        quotas[spk] = q
        remaining -= q

    # Rebalance to hit exact limit
    while remaining > 0:
        changed = False
        for spk in speakers:
            if quotas[spk] < len(by_spk[spk]):
                quotas[spk] += 1
                remaining -= 1
                changed = True
                if remaining == 0:
                    break
        if not changed:
            break
    while remaining < 0:
        changed = False
        for spk in speakers:
            if quotas[spk] > 1:
                quotas[spk] -= 1
                remaining += 1
                changed = True
                if remaining == 0:
                    break
        if not changed:
            break

    picked = []
    for spk in speakers:
        arr = by_spk[spk]
        q = quotas[spk]
        if q >= len(arr):
            picked.extend(arr)
        elif q == 1:
            picked.append(arr[len(arr) // 2])
        else:
            idxs = [round(i * (len(arr) - 1) / (q - 1)) for i in range(q)]
            seen = set()
            for idx in idxs:
                while idx in seen and idx + 1 < len(arr):
                    idx += 1
                seen.add(idx)
                picked.append(arr[idx])
    return picked


def audit_usability_and_hygiene() -> dict:
    """Measure concrete UX, default-alignment, and codebase cleanliness indicators."""
    from voice_profiles import VoiceProfile

    def_prof = VoiceProfile()
    app_js = (PROJECT_ROOT / "web_ui" / "app.js").read_text(encoding="utf-8", errors="replace")
    index_html = (PROJECT_ROOT / "web_ui" / "index.html").read_text(encoding="utf-8", errors="replace")

    # 1. Backend defaults align with UI best-practice expectations (auto ref + LUFS on + auto FX)
    backend_defaults_optimal = (
        def_prof.reference_mode in ("auto", "voice_bank")
        and def_prof.loudness_match is True
    )

    # 2. Step 2 does NOT blindly auto-check all 50+ mods on scan
    blind_auto_check_all = (
        "(payload.loose_audio_mods || []).forEach(m => {\n    if (m.coverage_covered > 0) state.selectedLoose.add(m.name);"
        in app_js
    )

    # 3. Single-mod quick action & per-plugin archive export & MO2 auto-detect & lazy DOM rendering
    has_single_mod_quick = "quick-voice-mod" in app_js or "btn-quick-mod" in app_js
    has_mo2_autodetect = "/api/detect_mo2" in app_js
    has_plugin_export_filter = "export-plugin" in index_html or "export-plugins" in index_html
    has_lazy_step3_dom = "renderVoiceGroupRows" in app_js or "lazy" in app_js.lower() and "group-rows" in app_js

    # 4. Root directory clutter count (legacy .bat, stale .log, stray nul)
    legacy_bats = [
        p.name for p in PROJECT_ROOT.glob("*.bat")
        if p.name.lower() not in (
            "run_web_ui.bat", "install_dependencies.bat", "install_qa_model.bat", "create_release_package.bat"
        )
    ]
    stale_logs = [p.name for p in PROJECT_ROOT.glob("*.log")]
    stray_nul = "nul" in {p.name.lower() for p in PROJECT_ROOT.iterdir()}
    legacy_py = [
        p.name for p in PROJECT_ROOT.glob("*.py")
        if p.name in {
            "generate_voice.py", "generate_dbvo_voice.py", "generate_fx_voice.py",
            "pipeline.py", "check_and_fix_missing.py", "audit_english_files.py",
            "fix_voice.py", "fix_lip_duration.py", "tool_force_generate.py",
            "tool_fuz_to_wav.py", "tool_scan_fx_whisper.py", "run_voxcpm_comparison.py",
        }
    ]

    return {
        "backend_defaults": {
            "reference_mode": def_prof.reference_mode,
            "loudness_match": def_prof.loudness_match,
            "fx_preset": def_prof.fx_preset,
            "cfg_value": def_prof.cfg_value,
            "inference_timesteps": def_prof.inference_timesteps,
            "cloning_mode": def_prof.cloning_mode,
        },
        "backend_defaults_optimal": backend_defaults_optimal,
        "step2_auto_select_safe": not blind_auto_check_all,
        "has_single_mod_quick": has_single_mod_quick,
        "has_mo2_autodetect": has_mo2_autodetect,
        "has_plugin_export_filter": has_plugin_export_filter,
        "has_lazy_step3_dom": has_lazy_step3_dom,
        "root_legacy_bats_count": len(legacy_bats),
        "root_legacy_py_count": len(legacy_py),
        "root_stale_logs_count": len(stale_logs),
        "root_stray_nul_exists": stray_nul,
        "root_clutter_total": len(legacy_bats) + len(legacy_py) + len(stale_logs) + (1 if stray_nul else 0),
    }


def benchmark_mo2_scan(mo2_path: Path) -> dict:
    """Measure cold and warm full-MO2 scan + ESP direct coverage timings."""
    from mo2_integration.mo2_config import MO2Config
    from mo2_integration.mod_scanner import scan_all_mods
    import mo2_pipeline

    # Clear all in-memory caches for a true cold measurement
    mo2_pipeline._scan_cache.clear()
    mo2_pipeline._coverage_cache.clear()
    if hasattr(mo2_pipeline, "_esp_coverage_cache"):
        mo2_pipeline._esp_coverage_cache.clear()
    try:
        from mo2_integration import esp_parser
        esp_parser._BSA_STRINGS_CACHE.clear()
        if hasattr(esp_parser, "_STRINGS_ROOT_INDEX_CACHE"):
            esp_parser._STRINGS_ROOT_INDEX_CACHE.clear()
    except Exception:
        pass

    t0 = time.perf_counter()
    cfg = MO2Config.load(mo2_path)
    t1 = time.perf_counter()
    scans = mo2_pipeline.get_scan_all_mods_cached(cfg)
    t2 = time.perf_counter()
    all_loose_rels = [vf.relative_path for s in scans for vf in s.loose_voice_files]
    cov, _combat = mo2_pipeline.resolve_coverage_index(
        cfg, None, scans, all_loose_rels, include_english_fallback=False
    )
    t3 = time.perf_counter()

    # Warm pass (simulates Step 1 -> Step 2 -> Step 3 repeat calls in same server process)
    t4 = time.perf_counter()
    scans_w = mo2_pipeline.get_scan_all_mods_cached(cfg)
    cov_w, _ = mo2_pipeline.resolve_coverage_index(
        cfg, None, scans_w, all_loose_rels, include_english_fallback=False
    )
    t5 = time.perf_counter()

    return {
        "mod_count": len(scans),
        "loose_voice_files": len(all_loose_rels),
        "matched_cn_lines": len(cov),
        "cold_config_sec": round(t1 - t0, 3),
        "cold_scan_mods_sec": round(t2 - t1, 3),
        "cold_esp_coverage_sec": round(t3 - t2, 3),
        "cold_scan_total_sec": round(t3 - t0, 3),
        "warm_scan_total_sec": round(t5 - t4, 3),
    }


def run_benchmark(args: argparse.Namespace) -> int:
    from audio_fx import analyze_wav_acoustics
    from eval_audio import SpeakerEmbedder, Transcriber, char_error_rate, cosine, mean_pairwise_cosine, syllable_error_rate
    from mo2_pipeline import (
        build_work_list,
        output_fuz_path,
        run_generation,
    )
    from utils import convert_audio_to_wav, fast_audio_duration_seconds
    from voice_profiles import VoiceProfile, VoiceProfileStore

    mo2_path = Path(args.mo2)
    run_dir = BENCH_ROOT / args.id
    if run_dir.exists() and args.clean:
        shutil.rmtree(run_dir)
    out_mod_dir = run_dir / "output_mod"
    eval_wav_dir = run_dir / "eval_wavs"
    out_mod_dir.mkdir(parents=True, exist_ok=True)
    eval_wav_dir.mkdir(parents=True, exist_ok=True)

    logger.info("=== Benchmark Run: %s ===", args.id)
    logger.info("MO2: %s | Mod: %s | Engine: %s | Subset: %s",
                mo2_path, args.mod, args.engine, args.subset or "FULL")

    # Optional profile overrides (when None, uses actual codebase default VoiceProfile!)
    profile_override_applied: dict = {}
    if any(
        getattr(args, k, None) is not None
        for k in ("ref_mode", "cloning_mode", "cfg", "steps", "lufs", "fx", "cn_anchor", "control")
    ):
        store = VoiceProfileStore.load(out_mod_dir)
        d = store.default_profile.to_dict()
        if args.ref_mode is not None:
            d["reference_mode"] = args.ref_mode
        if args.cloning_mode is not None:
            d["cloning_mode"] = args.cloning_mode
        if args.cfg is not None:
            d["cfg_value"] = float(args.cfg)
        if args.steps is not None:
            d["inference_timesteps"] = int(args.steps)
        if args.lufs is not None:
            d["loudness_match"] = args.lufs.lower() == "true"
        if args.fx is not None:
            d["fx_preset"] = args.fx
        if args.cn_anchor is not None:
            d["use_cn_anchor"] = args.cn_anchor.lower() == "true"
        if args.control is not None:
            d["control"] = args.control
        store.default_profile = VoiceProfile.from_dict(d)
        store.save()
        profile_override_applied = d
        logger.info("Applied profile override: %s", json.dumps(d, ensure_ascii=False))

    # 1. Scan timing (optional full MO2 scan)
    scan_metrics: dict = {}
    if args.with_scan:
        logger.info("[1/4] Benchmarking full MO2 scan (cold & warm)...")
        scan_metrics = benchmark_mo2_scan(mo2_path)
        logger.info(
            "  cold_scan=%.2fs (mods=%.2fs, esp=%.2fs) | warm=%.2fs | %d mods, %d CN lines",
            scan_metrics["cold_scan_total_sec"],
            scan_metrics["cold_scan_mods_sec"],
            scan_metrics["cold_esp_coverage_sec"],
            scan_metrics["warm_scan_total_sec"],
            scan_metrics["mod_count"],
            scan_metrics["matched_cn_lines"],
        )

    # 2. Build work list for the target mod
    logger.info("[2/4] Building work list for target mod...")
    t_wl0 = time.perf_counter()
    full_work = build_work_list(
        mo2_root=mo2_path,
        csv_path=None,
        selected_mod_names=[args.mod],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=True,
    )
    t_wl1 = time.perf_counter()
    if not full_work:
        logger.error("No work items matched for mod %r!", args.mod)
        return 1

    work_items = select_stratified_subset(full_work, args.subset) if args.subset else full_work
    logger.info("  Work list built in %.2fs (%d total -> %d benchmarked)",
                t_wl1 - t_wl0, len(full_work), len(work_items))

    # 3. Run real end-to-end generation (TTS -> Post-DSP -> Runalip -> FUZ Pack)
    logger.info("[3/4] Running full generation pipeline (%d lines, engine=%s)...",
                len(work_items), args.engine)
    phase_durations: dict[str, float] = defaultdict(float)
    phase_state = {"name": "init", "t": time.perf_counter()}
    line_timestamps: list[float] = []

    def on_phase(phase_name: str) -> None:
        now = time.perf_counter()
        phase_durations[phase_state["name"]] += now - phase_state["t"]
        phase_state["name"] = phase_name
        phase_state["t"] = now

    def on_progress(_stem: str, _vt: str, _plugin: str) -> None:
        line_timestamps.append(time.perf_counter())

    t_gen0 = time.perf_counter()
    gen_summary = run_generation(
        work_list=work_items,
        output_mod_dir=out_mod_dir,
        on_progress=on_progress,
        on_phase_change=on_phase,
        engine_name=args.engine,
    )
    t_gen1 = time.perf_counter()
    phase_durations[phase_state["name"]] += t_gen1 - phase_state["t"]

    gen_wall_sec = t_gen1 - t_gen0
    per_line_deltas = [
        line_timestamps[i] - line_timestamps[i - 1]
        for i in range(1, len(line_timestamps))
    ]
    tts_first_line_sec = (line_timestamps[0] - t_gen0) if line_timestamps else None
    tts_steady_mean_sec = _mean(per_line_deltas)
    tts_steady_median_sec = statistics.median(per_line_deltas) if per_line_deltas else None
    lines_per_min = (gen_summary["generated"] / gen_wall_sec * 60.0) if gen_wall_sec > 0 else 0.0

    logger.info(
        "  Generated %d/%d in %.2fs (%.1f lines/min | steady=%.2fs/line | lip=%.2fs | pack=%.2fs)",
        gen_summary["generated"], len(work_items), gen_wall_sec, lines_per_min,
        tts_steady_mean_sec or 0.0, phase_durations.get("lip", 0.0), phase_durations.get("pack", 0.0),
    )

    # 4. Evaluate objective audio quality & FUZ/LIP game-readiness
    logger.info("[4/4] Evaluating FUZ/LIP integrity, acoustics, ASR (SER/CER), and CAMPPlus timbre...")
    eval_records: list[dict] = []
    for idx, it in enumerate(work_items):
        fuz_p = output_fuz_path(out_mod_dir, it)
        fuz_info = inspect_fuz_integrity(fuz_p)
        gen_wav = eval_wav_dir / f"{idx:03d}_{it.stem}_gen.wav"
        orig_wav = eval_wav_dir / f"{idx:03d}_{it.stem}_orig.wav"

        gen_ok = fuz_info["exists"] and convert_audio_to_wav(fuz_p, gen_wav, temp_dir=eval_wav_dir)
        orig_ok = it.source_path.exists() and convert_audio_to_wav(it.source_path, orig_wav, temp_dir=eval_wav_dir)

        gen_ac = analyze_wav_acoustics(gen_wav) if gen_ok else None
        orig_ac = analyze_wav_acoustics(orig_wav) if orig_ok else None

        dur_ratio = None
        if gen_ac and orig_ac and orig_ac["duration"] > 0:
            dur_ratio = round(gen_ac["duration"] / orig_ac["duration"], 3)
        loud_delta = None
        if gen_ac and orig_ac:
            loud_delta = round(abs(gen_ac["dbfs"] - orig_ac["dbfs"]), 2)

        eval_records.append({
            "index": idx,
            "key": it.key,
            "plugin": it.plugin,
            "voice_type": it.voice_type,
            "group": f"{it.plugin}/{it.voice_type}",
            "stem": it.stem,
            "text": it.chinese_text,
            "fuz_path": str(fuz_p),
            "generated_wav": str(gen_wav) if gen_ok else None,
            "original_wav": str(orig_wav) if orig_ok else None,
            "fuz_integrity": fuz_info,
            "gen_acoustics": gen_ac,
            "orig_acoustics": orig_ac,
            "duration_ratio": dur_ratio,
            "loudness_delta_db": loud_delta,
            "ser": None,
            "cer": None,
            "transcript": None,
            "timbre_similarity": None,
        })

    # ASR SER/CER
    if not args.no_asr:
        transcriber = Transcriber(device=args.asr_device)
        for rec in eval_records:
            if not rec["generated_wav"]:
                continue
            try:
                hyp = transcriber.transcribe(rec["generated_wav"]).strip()
                rec["transcript"] = hyp
                rec["cer"] = char_error_rate(rec["text"], hyp)
                rec["ser"] = syllable_error_rate(rec["text"], hyp)
            except Exception as exc:
                logger.warning("ASR failed for %s: %s", rec["stem"], exc)

    # CAMPPlus Timbre Similarity & Within-Speaker Consistency
    timbre_consistency_by_group: dict[str, float] = {}
    if not args.no_timbre:
        valid_recs = [r for r in eval_records if r["generated_wav"] and r["original_wav"]]
        if valid_recs:
            with SpeakerEmbedder() as embedder:
                gen_vecs = embedder.embed([r["generated_wav"] for r in valid_recs])
                ref_vecs = embedder.embed([r["original_wav"] for r in valid_recs])
            by_group: dict[str, list[list[float]]] = defaultdict(list)
            for rec, gv, rv in zip(valid_recs, gen_vecs, ref_vecs):
                rec["timbre_similarity"] = cosine(gv, rv)
                if gv:
                    by_group[rec["group"]].append(gv)
            for grp, vecs in by_group.items():
                c = mean_pairwise_cosine(vecs)
                if c is not None:
                    timbre_consistency_by_group[grp] = round(c, 4)

    # Aggregate Quality Summary
    n_total = len(eval_records)
    sers = [r["ser"] for r in eval_records if r["ser"] is not None]
    cers = [r["cer"] for r in eval_records if r["cer"] is not None]
    sims = [r["timbre_similarity"] for r in eval_records if r["timbre_similarity"] is not None]
    louds = [r["loudness_delta_db"] for r in eval_records if r["loudness_delta_db"] is not None]
    durs = [r["duration_ratio"] for r in eval_records if r["duration_ratio"] is not None]
    total_gen_audio_sec = sum(
        r["gen_acoustics"]["duration"] for r in eval_records if r["gen_acoustics"]
    )

    fuz_valid_cnt = sum(1 for r in eval_records if r["fuz_integrity"]["valid_fuz"])
    lip_valid_cnt = sum(1 for r in eval_records if r["fuz_integrity"]["has_lip"])
    clip_cnt = sum(
        1 for r in eval_records
        if r["gen_acoustics"] and r["gen_acoustics"]["clipping_ratio"] > 0.001
    )
    silent_cnt = sum(
        1 for r in eval_records
        if r["gen_acoustics"] and r["gen_acoustics"]["active_rms"] < 220
    )
    dur_outlier_cnt = sum(1 for d in durs if d > 2.8 or d < 0.25)
    badcase_cnt = sum(1 for s in sers if s > 0.35)
    zero_ser_cnt = sum(1 for s in sers if s == 0.0)

    quality_summary = {
        "n_items": n_total,
        "fuz_valid_rate": round(fuz_valid_cnt / max(1, n_total), 4),
        "lip_valid_rate": round(lip_valid_cnt / max(1, n_total), 4),
        "ser_mean": round(_mean(sers), 4) if sers else None,
        "ser_p90": round(_percentile(sers, 90), 4) if sers else None,
        "ser_max": round(max(sers), 4) if sers else None,
        "zero_ser_rate": round(zero_ser_cnt / len(sers), 4) if sers else None,
        "badcase_rate": round(badcase_cnt / len(sers), 4) if sers else None,
        "cer_mean": round(_mean(cers), 4) if cers else None,
        "timbre_similarity_mean": round(_mean(sims), 4) if sims else None,
        "timbre_consistency_mean": round(_mean(list(timbre_consistency_by_group.values())), 4)
        if timbre_consistency_by_group else None,
        "timbre_consistency_by_group": timbre_consistency_by_group,
        "loudness_delta_db_mean": round(_mean(louds), 2) if louds else None,
        "loudness_delta_db_p90": round(_percentile(louds, 90), 2) if louds else None,
        "clipping_rate": round(clip_cnt / max(1, n_total), 4),
        "near_silent_rate": round(silent_cnt / max(1, n_total), 4),
        "duration_ratio_mean": round(_mean(durs), 3) if durs else None,
        "duration_outlier_rate": round(dur_outlier_cnt / max(1, len(durs)), 4) if durs else None,
    }

    speed_summary = {
        "build_work_list_sec": round(t_wl1 - t_wl0, 3),
        "generation_wall_sec": round(gen_wall_sec, 3),
        "tts_first_line_sec": round(tts_first_line_sec, 3) if tts_first_line_sec is not None else None,
        "tts_steady_mean_sec": round(tts_steady_mean_sec, 3) if tts_steady_mean_sec is not None else None,
        "tts_steady_median_sec": round(tts_steady_median_sec, 3) if tts_steady_median_sec is not None else None,
        "lines_per_min": round(lines_per_min, 2),
        "total_audio_sec": round(total_gen_audio_sec, 2),
        "e2e_rtf": round(gen_wall_sec / total_gen_audio_sec, 3) if total_gen_audio_sec > 0 else None,
        "phase_durations_sec": {k: round(v, 3) for k, v in phase_durations.items()},
        "total_cold_e2e_sec": round(
            (scan_metrics.get("cold_scan_total_sec") or 0.0) + (t_wl1 - t_wl0) + gen_wall_sec, 3
        ),
    }

    usability_summary = audit_usability_and_hygiene()

    report = {
        "run_id": args.id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "mo2_path": str(mo2_path),
        "mod_name": args.mod,
        "engine": args.engine,
        "subset": args.subset or 0,
        "profile_override": profile_override_applied,
        "generation_counts": gen_summary,
        "scan": scan_metrics,
        "speed": speed_summary,
        "quality": quality_summary,
        "usability": usability_summary,
        "items": eval_records,
    }

    report_path = run_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    _print_single_summary(report)
    logger.info("Saved full proof report: %s", report_path)
    return 0


def _print_single_summary(r: dict) -> None:
    s = r["speed"]
    q = r["quality"]
    sc = r.get("scan") or {}
    u = r["usability"]
    print(f"\n================ BENCHMARK PROOF: {r['run_id']} ================")
    if sc:
        print(f"  [SCAN]    cold={sc['cold_scan_total_sec']:.2f}s (mods={sc['cold_scan_mods_sec']:.2f}s, "
              f"esp={sc['cold_esp_coverage_sec']:.2f}s) | warm={sc['warm_scan_total_sec']:.2f}s")
    print(f"  [SPEED]   work_list={s['build_work_list_sec']:.2f}s | gen_wall={s['generation_wall_sec']:.2f}s "
          f"| {s['lines_per_min']:.1f} lines/min | steady={s['tts_steady_mean_sec']}s/line | E2E_RTF={s['e2e_rtf']}")
    print(f"            phases={s['phase_durations_sec']}")
    print(f"  [QUALITY] SER={q['ser_mean']} (p90={q['ser_p90']}, max={q['ser_max']}, 0-err={q['zero_ser_rate']}, bad={q['badcase_rate']}) | CER={q['cer_mean']}")
    print(f"            timbre_sim={q['timbre_similarity_mean']} | timbre_consist={q['timbre_consistency_mean']} "
          f"| loud_delta={q['loudness_delta_db_mean']}dB | clip={q['clipping_rate']}")
    print(f"            FUZ_ok={q['fuz_valid_rate']} | LIP_ok={q['lip_valid_rate']} | dur_ratio={q['duration_ratio_mean']} (outliers={q['duration_outlier_rate']})")
    print(f"  [UX]      defaults_optimal={u['backend_defaults_optimal']} | auto_select_safe={u['step2_auto_select_safe']} "
          f"| quick_mod={u['has_single_mod_quick']} | mo2_detect={u['has_mo2_autodetect']} "
          f"| plugin_export={u['has_plugin_export_filter']} | root_clutter={u['root_clutter_total']}")
    print("=================================================================\n")


# Metrics spec: (label, getter_path, direction: "lower" | "higher", unit, reg_tol)
COMPARE_METRICS = [
    ("Cold MO2 Scan (1853 mods)", ("scan", "cold_scan_total_sec"), "lower", "s", 0.5),
    ("  - Mod Folder Walk", ("scan", "cold_scan_mods_sec"), "lower", "s", 0.3),
    ("  - ESP/STRINGS Direct Parse", ("scan", "cold_esp_coverage_sec"), "lower", "s", 0.3),
    ("Warm MO2 Scan", ("scan", "warm_scan_total_sec"), "lower", "s", 0.2),
    ("Build Work List", ("speed", "build_work_list_sec"), "lower", "s", 0.3),
    ("Generation Wall Time", ("speed", "generation_wall_sec"), "lower", "s", 1.0),
    ("Steady Mean / Line", ("speed", "tts_steady_mean_sec"), "lower", "s", 0.08),
    ("Throughput", ("speed", "lines_per_min"), "higher", "L/m", 0.5),
    ("E2E RTF", ("speed", "e2e_rtf"), "lower", "x", 0.03),
    ("Total Cold E2E Time", ("speed", "total_cold_e2e_sec"), "lower", "s", 1.0),
    ("SER (Pronunciation Error)", ("quality", "ser_mean"), "lower", "", 0.015),
    ("SER p90", ("quality", "ser_p90"), "lower", "", 0.03),
    ("Zero-SER Clean Lines", ("quality", "zero_ser_rate"), "higher", "%", 0.05),
    ("Badcase Rate (SER>0.35)", ("quality", "badcase_rate"), "lower", "%", 0.02),
    ("Timbre Similarity (CAMPPlus)", ("quality", "timbre_similarity_mean"), "higher", "", 0.02),
    ("Timbre Consistency (Intra-Spk)", ("quality", "timbre_consistency_mean"), "higher", "", 0.02),
    ("Loudness Delta vs Original", ("quality", "loudness_delta_db_mean"), "lower", "dB", 0.5),
    ("FUZ Valid Rate", ("quality", "fuz_valid_rate"), "higher", "%", 0.0),
    ("LIP Valid Rate", ("quality", "lip_valid_rate"), "higher", "%", 0.0),
    ("Clipping Rate", ("quality", "clipping_rate"), "lower", "%", 0.01),
    ("Root Clutter Count", ("usability", "root_clutter_total"), "lower", "", 0.0),
]


def _get_nested(d: dict, path: tuple[str, ...]):
    cur = d
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def _fmt_metric(v, unit: str) -> str:
    if v is None:
        return "—"
    if unit == "%":
        return f"{v * 100:.1f}%"
    if isinstance(v, float):
        return f"{v:.3f}{unit}" if abs(v) < 10 else f"{v:.2f}{unit}"
    return f"{v}{unit}"


def build_ab_html(reports: list[dict], out_html: Path) -> None:
    """Generate a self-contained A/B listening page comparing all runs side-by-side."""
    base = reports[0]
    by_run_key = {
        r["run_id"]: {it["key"]: it for it in r.get("items", [])}
        for r in reports
    }
    rows_html = []
    for it in base.get("items", []):
        key = it["key"]
        orig = it.get("original_wav") or ""
        cells = [
            f"<td><b>{html.escape(it['voice_type'])}</b><br><small>{html.escape(it['stem'])}</small></td>",
            f"<td>{html.escape(it['text'])}</td>",
            f"<td><audio controls preload='none' src='file:///{html.escape(orig.replace(chr(92), '/'))}'></audio></td>",
        ]
        for r in reports:
            rec = by_run_key[r["run_id"]].get(key)
            if not rec or not rec.get("generated_wav"):
                cells.append("<td>—</td>")
                continue
            gwav = rec["generated_wav"].replace("\\", "/")
            ser_s = f"SER={rec['ser']:.2f}" if rec.get("ser") is not None else ""
            sim_s = f"Sim={rec['timbre_similarity']:.2f}" if rec.get("timbre_similarity") is not None else ""
            ldb_s = f"Δ{rec['loudness_delta_db']}dB" if rec.get("loudness_delta_db") is not None else ""
            cells.append(
                f"<td><audio controls preload='none' src='file:///{html.escape(gwav)}'></audio>"
                f"<div class='m'>{ser_s} {sim_s} {ldb_s}</div></td>"
            )
        rows_html.append("<tr>" + "".join(cells) + "</tr>")

    headers = "".join(f"<th>{html.escape(r['run_id'])}</th>" for r in reports)
    page = f"""<!doctype html><html lang='zh'><head><meta charset='utf-8'>
<title>Mandarin Born A/B Benchmark Proof</title>
<style>
body{{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;padding:20px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border:1px solid #334155;padding:8px;vertical-align:top}}
th{{background:#1e293b;position:sticky;top:0}}
audio{{width:210px;height:32px}}
.m{{font-size:11px;color:#94a3b8;margin-top:4px}}
</style></head><body>
<h2>Mandarin Born Benchmark A/B Comparison ({' vs '.join(html.escape(r['run_id']) for r in reports)})</h2>
<table><thead><tr><th>Speaker / Stem</th><th>Chinese Text</th><th>Original EN</th>{headers}</tr></thead>
<tbody>{''.join(rows_html)}</tbody></table></body></html>"""
    out_html.write_text(page, encoding="utf-8")


def compare_reports(args: argparse.Namespace) -> int:
    reports = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.reports]
    if len(reports) < 2:
        print("Need at least 2 report.json files to compare.", file=sys.stderr)
        return 2

    base = reports[0]
    cand = reports[-1]

    print(f"\n### Mandarin Born Proof Diff: `{base['run_id']}` -> `{cand['run_id']}`\n")
    print(f"| Metric | {base['run_id']} | {cand['run_id']} | Delta | Status |")
    print("|---|---:|---:|---:|---|")

    regressions: list[str] = []
    improvements: list[str] = []

    for label, path, direction, unit, tol in COMPARE_METRICS:
        bv = _get_nested(base, path)
        cv = _get_nested(cand, path)
        if bv is None and cv is None:
            continue
        b_str = _fmt_metric(bv, unit)
        c_str = _fmt_metric(cv, unit)
        delta_str = "—"
        status = "—"
        if isinstance(bv, (int, float)) and isinstance(cv, (int, float)):
            diff = cv - bv
            pct = (diff / bv * 100.0) if bv != 0 else 0.0
            sign = "+" if diff > 0 else ""
            if unit == "%":
                delta_str = f"{sign}{diff * 100:.1f}pp"
            else:
                delta_str = f"{sign}{diff:.3f}{unit} ({sign}{pct:.1f}%)"

            if direction == "lower":
                if diff < -tol:
                    status = "IMPROVED"
                    improvements.append(label)
                elif diff > tol:
                    status = "REGRESSED"
                    regressions.append(f"{label}: {b_str} -> {c_str}")
                else:
                    status = "PASS (≈)"
            else:
                if diff > tol:
                    status = "IMPROVED"
                    improvements.append(label)
                elif diff < -tol:
                    status = "REGRESSED"
                    regressions.append(f"{label}: {b_str} -> {c_str}")
                else:
                    status = "PASS (≈)"

        print(f"| {label} | {b_str} | {c_str} | {delta_str} | {status} |")

    # Usability boolean comparison
    for flag in ("backend_defaults_optimal", "step2_auto_select_safe",
                 "has_single_mod_quick", "has_mo2_autodetect",
                 "has_plugin_export_filter", "has_lazy_step3_dom"):
        bv = _get_nested(base, ("usability", flag))
        cv = _get_nested(cand, ("usability", flag))
        st = "IMPROVED" if (not bv and cv) else ("REGRESSED" if (bv and not cv) else "PASS")
        print(f"| UX: `{flag}` | {bv} | {cv} | — | {st} |")

    if args.html:
        out_html = Path(args.html)
        build_ab_html(reports, out_html)
        print(f"\nA/B Listening Page: {out_html}")

    print(f"\nSummary: {len(improvements)} improved, {len(regressions)} regressed.")
    if regressions:
        print("Regressions detected:", file=sys.stderr)
        for reg in regressions:
            print(f"  - {reg}", file=sys.stderr)
        return 1 if args.strict else 0
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run an isolated E2E mod benchmark snapshot")
    p_run.add_argument("--id", required=True, help="Unique run identifier (e.g. baseline, opt1)")
    p_run.add_argument("--mo2", default=DEFAULT_MO2)
    p_run.add_argument("--mod", default=DEFAULT_MOD)
    p_run.add_argument("--engine", default="voxcpm")
    p_run.add_argument("--subset", type=int, default=0, help="Stratified subset size (0 = all lines)")
    p_run.add_argument("--with-scan", action="store_true", help="Benchmark full MO2 scan (cold & warm)")
    p_run.add_argument("--clean", action="store_true", help="Wipe previous run_dir before running")
    p_run.add_argument("--no-asr", action="store_true")
    p_run.add_argument("--no-timbre", action="store_true")
    p_run.add_argument("--asr-device", default="auto", choices=["auto", "cpu", "cuda"])
    # Optional profile overrides for parameter sweeps
    p_run.add_argument("--ref-mode", default=None)
    p_run.add_argument("--cloning-mode", default=None)
    p_run.add_argument("--cfg", type=float, default=None)
    p_run.add_argument("--steps", type=int, default=None)
    p_run.add_argument("--lufs", default=None, help="'true' or 'false'")
    p_run.add_argument("--fx", default=None)
    p_run.add_argument("--cn-anchor", default=None, help="'true' or 'false'")
    p_run.add_argument("--control", default=None)

    p_cmp = sub.add_parser("compare", help="Compare benchmark reports & check regression gates")
    p_cmp.add_argument("reports", nargs="+", help="report.json files (first = baseline, last = candidate)")
    p_cmp.add_argument("--html", default=None, help="Output A/B listening HTML path")
    p_cmp.add_argument("--strict", action="store_true", help="Exit non-zero on any metric regression")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)

    if args.cmd == "run":
        return run_benchmark(args)
    return compare_reports(args)


if __name__ == "__main__":
    sys.exit(main())
