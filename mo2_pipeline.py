"""Unified Core Orchestrator for Immersive Chinese Voice (Web UI + Agent CLI).

Ties together:
  - MO2 load-order scanning, BSA extraction, and conflict resolution
  - Hybrid translation lookup: LazyVoiceFinder CSV + direct ESP/ESM/ILSTRINGS parser
  - Special mod pipelines: DBVO (`DragonbornVoiceOver`) and `sound/fx`
  - Canonical 3-tuple keys (`plugin/voice_type/stem`) eliminating cross-speaker collisions
  - Stage direction cleaning (`*cough*`, `(sigh)`) + optional prefix vocalization splicing
  - Voice Bank aggregation + per-VoiceType `VoiceProfile` tuning (`voice_profiles.json`)
  - 4-stage pipelined synthesis: Async FFmpeg Producer || GPU TTS || Periodic Runalip || Parallel FUZ Pack
  - Auditioning, Post-Generation QA anomaly scoring, and standalone `.7z`/`.zip` archive export
"""
from __future__ import annotations

import concurrent.futures
import csv
import functools
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
import time
import director_perf as speedlog
import batch_tuning as tuning
import queue
import re
import shutil
import struct
import tempfile
import threading
from pathlib import Path
from typing import Callable

import director_audio as da
import director_cast as cast
from audio_fx import (
    analyze_spatial_acoustics,
    analyze_wav_acoustics,
    apply_vocal_fx_preset,
    detect_voicetype_fx_preset,
    inspect_fuz_header,
    match_loudness_to_reference,
    remix_ambient_bed,
    restore_reference_spatial_tail,
    splice_original_prefix,
    splice_original_suffix,
)
from filter_logic import extract_stage_directions, should_skip_voice
from mo2_integration.bsa_extractor import BSAExtractor, fast_list_bsa_voice_files, locate_bsa_tool
from mo2_integration.conflict_resolver import VANILLA_PRIORITY, VoiceSource, build_winning_files
from mo2_integration.csv_coverage import CSVCoverageIndex, build_coverage_index, _has_cjk
from mo2_integration.esp_parser import (
    build_esp_coverage_for_voice_files,
    canonical_plugin_filename,
    clear_strings_cache,
)
from mo2_integration.mo2_config import MO2Config
from mo2_integration.mod_scanner import ModContent, scan_all_mods, scan_mod_folder
from mo2_integration.user_selections import SelectionReason, UserSelections
from tts_engine import DEFAULT_ENGINE, create_engine, resolve_perf
from utils import (
    GenerationManifest,
    PROJECT_ROOT,
    check_path_part,
    convert_audio_to_wav,
    fast_audio_duration_seconds,
    get_audio_duration,
    get_pinyin_text,
    make_voice_key,
    read_state,
    run_runalip,
    split_voice_key,
)
from voice_bank import build_bank_from_files
from voice_profiles import (
    VoiceProfile,
    VoiceProfileStore,
    apply_tts_text_overrides,
    get_skyrim_pinyin,
)
from yakitori_pack import compress_folder, process_single_file

logger = logging.getLogger(__name__)

# ---------- Caches for expensive scan/parse operations ----------
_coverage_cache: dict[tuple[str, float, int], CSVCoverageIndex] = {}
_scan_cache: dict[tuple[str, float, int], list[ModContent]] = {}
_esp_coverage_cache: dict[tuple, tuple[CSVCoverageIndex, set[str]]] = {}

OUTPUT_MOD_NAME = "ChineseVoicePack_Auto"
SOURCE_MAP_FILENAME = "source_map.json"
TEXT_OVERRIDES_FILENAME = "text_overrides.json"
SPLICE_OVERRIDES_FILENAME = "splice_overrides.json"
SPLICE_TAIL_OVERRIDES_FILENAME = "splice_tail_overrides.json"
STYLE_OVERRIDES_FILENAME = "style_overrides.json"
REF_TRANSCRIPTS_FILENAME = "ref_transcripts.json"

MANIFEST_SAVE_INTERVAL = 25
DEFAULT_LIP_PACK_BATCH_SIZE = 100
PACK_MAX_WORKERS = min(8, os.cpu_count() or 4)
# For single-reference cloning engines (VoxCPM2 / CosyVoice3 / Qwen), clips >= 2.2s
# preserve line-level acting emotion best via per-line reference, while ultra-short
# clips (< 2.2s) benefit from the speaker's Voice Bank to stabilize timbre.
SHORT_REF_BANK_THRESHOLD_SEC = 2.2


def _resolve_designed_voice_entry(prof: VoiceProfile):
    """Resolve `(wav_path, DesignedVoice | None)` when `prof.reference_mode == 'designed'`."""
    if prof.reference_mode != "designed":
        return None, None
    if prof.custom_ref_path:
        cp = Path(prof.custom_ref_path)
        if cp.is_file():
            return cp, None
    if prof.designed_voice_id:
        from voice_design import DesignedVoiceStore
        dv = DesignedVoiceStore.load().get(prof.designed_voice_id)
        if dv and Path(dv.wav_path).is_file():
            return Path(dv.wav_path), dv
    return None, None


def _allows_auto_drone_ultimate(
    prof: VoiceProfile,
    effective_control: str | None,
) -> bool:
    """Allow ambient-drone auto-promotion from `controllable` -> `ultimate` ONLY on
    un-styled / auto-FX profiles. Explicit persona `control` or manual `fx_preset`
    must never be silently discarded or stalled behind CPU Whisper ASR.
    """
    if prof.cloning_mode == "ultimate":
        return True
    if not prof.spatial_match or prof.custom_ref_path:
        return False
    if (effective_control or "").strip():
        return False
    if prof.fx_preset not in ("", "none", "auto"):
        return False
    return True


def _select_reference_for_line(
    prof: VoiceProfile,
    active_engine_name: str,
    ref_wav: Path,
    bank_path: Path | None,
) -> tuple[Path, Path | None]:
    """Choose `(timbre_ref, emotion_ref)` according to `prof.reference_mode` and clip length."""
    if prof.reference_mode == "designed":
        designed_wav, _dv = _resolve_designed_voice_entry(prof)
        if designed_wav is not None:
            emo = ref_wav if (prof.use_line_emotion and active_engine_name == "indextts2") else None
            return designed_wav, emo

    # `ultimate` prosody continuation requires `prompt_wav` to match the line's `ref_text` 1:1
    if prof.cloning_mode == "ultimate":
        return ref_wav, None
    if bank_path is None or prof.reference_mode == "per_line":
        return ref_wav, None

    if prof.reference_mode == "voice_bank":
        emo = ref_wav if (prof.use_line_emotion and active_engine_name == "indextts2") else None
        return bank_path, emo

    # Smart `auto` mode:
    # - IndexTTS2 decouples timbre (bank) from acting emotion (per-line emo_ref).
    # - Single-reference engines (VoxCPM2 / CosyVoice3 / Qwen) keep per-line emotion
    #   on normal/long lines (>= 2.2s) and fall back to Voice Bank only on short clips!
    if active_engine_name == "indextts2":
        emo = ref_wav if prof.use_line_emotion else None
        return bank_path, emo

    orig_dur = fast_audio_duration_seconds(ref_wav)
    if orig_dur is not None and orig_dur < SHORT_REF_BANK_THRESHOLD_SEC:
        return bank_path, None
    return ref_wav, None

ProgressCallback = Callable[[str, str, str], None]  # (file_name, voice_type, plugin)


def get_coverage_index_cached(csv_path: Path) -> CSVCoverageIndex:
    """Return a CSVCoverageIndex, reusing the prior one when the CSV is unchanged."""
    csv_path = Path(csv_path)
    stat = csv_path.stat()
    key = (str(csv_path.resolve()), stat.st_mtime, stat.st_size)
    cached = _coverage_cache.get(key)
    if cached is not None:
        return cached
    _coverage_cache.clear()
    index = build_coverage_index(csv_path)
    _coverage_cache[key] = index
    return index


def get_scan_all_mods_cached(config: MO2Config) -> list[ModContent]:
    """Return scan_all_mods result, reusing when modlist.txt is unchanged."""
    modlist = config.profile_dir / "modlist.txt"
    stat = modlist.stat()
    key = (str(config.mo2_root.resolve()), stat.st_mtime, stat.st_size)
    cached = _scan_cache.get(key)
    if cached is not None:
        return cached
    _scan_cache.clear()
    scans = scan_all_mods(config)
    _scan_cache[key] = scans
    return scans


def refresh_scans() -> None:
    """Forget what is installed, so files changed inside an enabled mod are seen."""
    _scan_cache.clear()
    _esp_coverage_cache.clear()
    clear_strings_cache()


def _plugins_low_to_high(config: MO2Config, scans: list[ModContent]) -> list[Path]:
    """Every installed plugin, sorted so the one the game applies last comes last.

    MO2's mod order only decides which copy of a same-named plugin is used. Between
    different plugins the load order decides. Overridden copies and inactive plugins go
    first: they supply text only for lines no active plugin covers.
    """
    paths: list[Path] = []
    data_dir = config.game_path / "Data"
    if data_dir.is_dir():
        for ext in ("*.esm", "*.esl", "*.esp"):
            paths.extend(sorted(data_dir.glob(ext)))
    for scan in reversed(scans):
        paths.extend(scan.plugin_files)
    paths.extend(scan_mod_folder(config.mo2_root / "overwrite").plugin_files)

    rank = {name: n for n, name in enumerate(config.load_plugin_order())}
    used = {p.name.lower(): p for p in paths}
    return sorted(paths, key=lambda p: rank.get(p.name.lower(), -1) if used[p.name.lower()] is p else -1)


def _collect_english_only_plugin_paths(
    mods_dir: Path | None,
    enabled_mod_paths: set[Path],
    needed_owners: set[str],
) -> list[Path]:
    """Fast parallel `os.scandir` scan for original English `.esp`/`.esm`/`.esl` files in:
      1) Disabled MO2 mod folders (e.g. unchecked original English mod alongside an enabled CHS mod)
      2) `<mod>/optional/` folders (created by MO2 'Optional ESPs' when installing a CHS patch)
      3) `*.mohidden` / `*.bak` / `*.old` / `*.orig` plugin backups
    """
    if not mods_dir or not mods_dir.is_dir() or not needed_owners:
        return []
    try:
        mod_subdirs = [
            Path(e.path)
            for e in os.scandir(str(mods_dir))
            if e.is_dir(follow_symlinks=False) and e.name.lower() != OUTPUT_MOD_NAME.lower()
        ]
    except OSError:
        return []

    def _scan_one(mod_dir: Path) -> list[Path]:
        hits: list[Path] = []
        is_enabled = mod_dir in enabled_mod_paths
        opt_path: str | None = None
        try:
            with os.scandir(str(mod_dir)) as it:
                for entry in it:
                    low = entry.name.lower()
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if low == "optional":
                                opt_path = entry.path
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    canon = canonical_plugin_filename(entry.name).lower()
                    if not canon.endswith((".esp", ".esm", ".esl")) or canon not in needed_owners:
                        continue
                    if not is_enabled or low != canon:
                        hits.append(Path(entry.path))
        except OSError:
            return hits

        if opt_path:
            try:
                with os.scandir(opt_path) as oit:
                    for entry in oit:
                        try:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        canon = canonical_plugin_filename(entry.name).lower()
                        if canon.endswith((".esp", ".esm", ".esl")) and canon in needed_owners:
                            hits.append(Path(entry.path))
            except OSError:
                pass
        return hits

    if len(mod_subdirs) <= 16:
        out: list[Path] = []
        for md in mod_subdirs:
            out.extend(_scan_one(md))
        return out

    max_w = min(16, max(4, (os.cpu_count() or 4) * 2))
    out = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
        for res in pool.map(_scan_one, mod_subdirs):
            if res:
                out.extend(res)
    return out


def _enrich_english_from_sidecar_csvs(index: CSVCoverageIndex, primary_csv: Path | None = None) -> None:
    """Merge native English lines from `Input/LazyVoiceFinder_english.csv` (or sibling `*_english.csv`) if present."""
    candidates: list[Path] = [PROJECT_ROOT / "Input" / "LazyVoiceFinder_english.csv"]
    if primary_csv is not None:
        sibling = primary_csv.with_name(f"{primary_csv.stem}_english{primary_csv.suffix}")
        if sibling != primary_csv:
            candidates.insert(0, sibling)
    for cpath in candidates:
        if cpath.is_file():
            try:
                en_idx = get_coverage_index_cached(cpath)
                index.merge_from(en_idx, overwrite=False)
            except Exception as exc:
                logger.debug("Sidecar English CSV skipped (%s): %s", cpath, exc)


def resolve_coverage_index(
    config: MO2Config,
    csv_path: Path | str | None,
    scans: list[ModContent],
    voice_rel_paths: list[Path] | None = None,
    *,
    include_english_fallback: bool = True,
) -> tuple[CSVCoverageIndex, set[str]]:
    """Build coverage from LazyVoiceFinder CSV, direct ESP/BSA/DSD/backup parsing, or both!

    Caches ESP coverage per `(mo2_root, profile_stat, needed_owners, include_english_fallback)`
    so transitioning Step 1 -> Step 2 -> Step 3 -> Step 4 never re-parses 1,000+ plugins.
    """
    combat_keys: set[str] = set()
    csv_index: CSVCoverageIndex | None = None
    csv_file_obj: Path | None = None

    if csv_path and str(csv_path).strip():
        csv_file_obj = Path(csv_path)
        if csv_file_obj.is_file():
            csv_index = get_coverage_index_cached(csv_file_obj)
        else:
            raise FileNotFoundError(f"CSV not found: {csv_file_obj}")

    if voice_rel_paths is not None and (csv_index is None or len(voice_rel_paths) > 0):
        needed_owners = frozenset(
            Path(rel).parts[2].lower()
            for rel in voice_rel_paths
            if len(Path(rel).parts) >= 5 and Path(rel).parts[0].lower() == "sound"
        )
        covered_keys = frozenset(
            f"{Path(rel).parts[2].lower()}/{Path(rel).parts[3].lower()}/{Path(Path(rel).parts[-1]).stem.lower()}"
            for rel in voice_rel_paths
            if len(Path(rel).parts) >= 5 and Path(rel).parts[0].lower() == "sound"
        )
        ml_sig = []
        for name in ("modlist.txt", "loadorder.txt", "plugins.txt"):
            try:
                st = (config.profile_dir / name).stat()
                ml_sig.append((st.st_mtime_ns, st.st_size))
            except OSError:
                ml_sig.append((0, 0))
        ml_sig = (str(config.profile_dir), *ml_sig)

        esp_cache_key = (
            str(config.mo2_root.resolve()),
            ml_sig,
            covered_keys,
            bool(include_english_fallback),
        )
        cached_esp = _esp_coverage_cache.get(esp_cache_key)
        if cached_esp is None and covered_keys:
            # Subset reuse: ONLY reuse a cached ESP coverage index when every requested
            # `(plugin/voice_type/stem)` key was actually included in that cached run
            # (e.g. after a full-MO2 scan), preventing partial single-mod `Skyrim.esm`
            # subsets from shadowing other `Skyrim.esm` replacer mods!
            mo2_resolved = str(config.mo2_root.resolve())
            for ckey, cval in _esp_coverage_cache.items():
                c_mo2, c_ml, c_keys, c_en = ckey
                if (
                    c_mo2 == mo2_resolved
                    and c_ml == ml_sig
                    and covered_keys.issubset(c_keys)
                    and (c_en or not include_english_fallback)
                ):
                    cached_esp = cval
                    break
        esp_index: CSVCoverageIndex | None = None
        if cached_esp is not None:
            esp_index, combat_keys = cached_esp
        else:
            plugin_paths = _plugins_low_to_high(config, scans)
            data_dir = config.game_path / "Data"
            strings_roots = [config.mo2_root / "overwrite", *(s.path for s in scans)]
            if data_dir.is_dir():
                strings_roots.append(data_dir)

            enabled_paths = {s.path for s in scans}
            en_only_paths = (
                _collect_english_only_plugin_paths(config.mods_dir, enabled_paths, set(needed_owners))
                if include_english_fallback
                else []
            )

            if plugin_paths or en_only_paths:
                try:
                    esp_index, combat_keys = build_esp_coverage_for_voice_files(
                        plugin_paths,
                        voice_rel_paths,
                        strings_search_roots=strings_roots,
                        english_only_plugin_paths=en_only_paths,
                        downloads_dir=(config.mo2_root / "downloads") if include_english_fallback else None,
                        include_english_fallback=include_english_fallback,
                    )
                    if len(_esp_coverage_cache) > 8:
                        _esp_coverage_cache.clear()
                    _esp_coverage_cache[esp_cache_key] = (esp_index, combat_keys)
                except Exception as exc:
                    logger.warning("Direct ESP parsing skipped (%s)", exc)

        if esp_index is not None:
            if csv_index is None:
                if include_english_fallback:
                    _enrich_english_from_sidecar_csvs(esp_index, None)
                return esp_index, combat_keys
            merged = CSVCoverageIndex()
            merged.merge_from(csv_index, overwrite=True)
            merged.merge_from(esp_index, overwrite=False)
            if include_english_fallback:
                _enrich_english_from_sidecar_csvs(merged, csv_file_obj)
            return merged, combat_keys

    if csv_index is not None:
        if include_english_fallback:
            _enrich_english_from_sidecar_csvs(csv_index, csv_file_obj)
        return csv_index, combat_keys
    return CSVCoverageIndex(), combat_keys


def resolve_output_voices_coverage(
    mo2_path: Path | str | None,
    csv_path: Path | str | None,
    voice_rel_paths: list[Path],
) -> CSVCoverageIndex | None:
    """Resolve Chinese/English text coverage for already-generated `.fuz` files,
    supporting LazyVoiceFinder CSV, Direct-ESP/ILSTRINGS parsing, or bare test dirs.
    """
    csv_raw = str(csv_path).strip() if csv_path else ""
    mo2_dir = Path(mo2_path) if (mo2_path and str(mo2_path).strip()) else None

    if mo2_dir is not None and (mo2_dir / "ModOrganizer.ini").is_file():
        try:
            config = MO2Config.load(mo2_dir)
            # Fast path: only inspect top-level plugin files (.esp/.esm/.esl) per enabled mod
            # instead of walking `sound/voice/**` and `sound/fx/**` across 1000+ MO2 mods!
            modlist_file = config.profile_dir / "modlist.txt"
            st = modlist_file.stat()
            cache_key = (str(config.mo2_root.resolve()), st.st_mtime, st.st_size)
            cached_scans = _scan_cache.get(cache_key)
            if cached_scans is not None:
                scans = cached_scans
            else:
                scans = []
                for mod in config.load_modlist():
                    mc = ModContent(name=mod.name, path=mod.path)
                    if mod.path.is_dir():
                        try:
                            for entry in mod.path.iterdir():
                                if entry.is_file() and entry.suffix.lower() in (".esp", ".esm", ".esl"):
                                    mc.plugin_files.append(entry)
                        except OSError:
                            pass
                    scans.append(mc)
            cov, _ = resolve_coverage_index(
                config,
                csv_raw or None,
                scans,
                voice_rel_paths,
            )
            return cov
        except Exception as exc:
            logger.warning("MO2 Direct-ESP coverage fallback failed (%s)", exc)

    csv_idx: CSVCoverageIndex | None = None
    if csv_raw and Path(csv_raw).is_file():
        try:
            csv_idx = get_coverage_index_cached(Path(csv_raw))
        except Exception as exc:
            logger.warning("CSV load failed in coverage fallback: %s", exc)

    if mo2_dir is not None and voice_rel_paths and (mo2_dir / "mods").is_dir():
        try:
            mods_root = mo2_dir / "mods"
            plugin_paths: list[Path] = []
            strings_roots: list[Path] = []
            for sub in sorted(mods_root.iterdir()):
                if not sub.is_dir() or sub.name.lower() == OUTPUT_MOD_NAME.lower():
                    continue
                strings_roots.append(sub)
                for ext in ("*.esm", "*.esl", "*.esp"):
                    plugin_paths.extend(sorted(sub.glob(ext)))
            if plugin_paths:
                esp_idx, _ = build_esp_coverage_for_voice_files(
                    plugin_paths,
                    voice_rel_paths,
                    strings_search_roots=strings_roots,
                )
                if csv_idx is None:
                    return esp_idx
                merged = CSVCoverageIndex()
                merged.merge_from(csv_idx, overwrite=True)
                merged.merge_from(esp_idx, overwrite=False)
                return merged
        except Exception as exc:
            logger.warning("Standalone mods ESP scan skipped (%s)", exc)

    return csv_idx


@dataclass
class WorkItem:
    """A single voice/DBVO/FX file slated for TTS generation."""
    stem: str                   # filename without extension
    relative_path: Path         # e.g. sound/voice/<plugin>/<voice_type>/<file>.fuz
    source_path: Path           # absolute path to the winning file
    source_mod: str             # mod name (or "vanilla")
    voice_type: str             # e.g., "maleslycynical"
    plugin: str                 # e.g., "skyrim.esm"
    chinese_text: str           # cleaned spoken Chinese text for TTS & Runalip
    english_text: str = ""      # optional original English transcript (ref_text)
    raw_chinese_text: str = ""  # unstripped CSV/ESP text (for UI audit display)
    stage_notes: list[str] = field(default_factory=list)
    kind: str = "voice"         # "voice" | "dbvo" | "fx"
    splice_prefix_sec: float = 0.0
    splice_tail_from_sec: float = 0.0
    emotion: str = ""
    trim_tail: bool = False
    spoken_text: str = ""
    style_override: str | None = None  # None = inherit VoiceProfile.control; "" = force neutral

    @property
    def key(self) -> str:
        return make_voice_key(self.plugin, self.voice_type, self.stem)


def _build_bsa_extractor() -> BSAExtractor:
    return BSAExtractor(tool_path=locate_bsa_tool())


def _collect_bsa_sources(
    config: MO2Config,
    selected_vanilla_bsas: list[str],
    selected_bsa_mod_names: list[str],
    mod_priority: dict[str, int],
) -> list[VoiceSource]:
    sources: list[VoiceSource] = []
    if not selected_vanilla_bsas and not selected_bsa_mod_names:
        return sources

    extractor = _build_bsa_extractor()
    data_dir = config.game_path / "Data"
    for bsa_name in selected_vanilla_bsas:
        bsa_path = data_dir / bsa_name
        if not bsa_path.exists():
            continue
        cache_root = extractor.extract_voice_files(bsa_path)
        for rel_path in extractor.list_voice_files(bsa_path):
            abs_path = cache_root / rel_path
            if not abs_path.exists():
                continue
            sources.append(VoiceSource(
                relative_path=rel_path,
                source_mod="vanilla",
                priority=VANILLA_PRIORITY,
                absolute_path=abs_path,
                from_bsa=True,
            ))

    for mod_name in selected_bsa_mod_names:
        mod_scan = scan_mod_folder(config.mods_dir / mod_name)
        priority = mod_priority.get(mod_name, VANILLA_PRIORITY - 1)
        for bsa_path in mod_scan.bsa_files:
            cache_root = extractor.extract_voice_files(bsa_path)
            for rel_path in extractor.list_voice_files(bsa_path):
                abs_path = cache_root / rel_path
                if not abs_path.exists():
                    continue
                sources.append(VoiceSource(
                    relative_path=rel_path,
                    source_mod=mod_name,
                    priority=priority,
                    absolute_path=abs_path,
                    from_bsa=True,
                ))
    return sources


def _parse_voice_path(rel_path: Path) -> tuple[str, str]:
    parts = rel_path.parts
    if len(parts) >= 5 and parts[0].lower() == "sound" and parts[1].lower() == "voice":
        return parts[2], parts[3]
    return "", ""


def _load_dbvo_text_map(scans: list[ModContent]) -> tuple[dict[str, str], dict[str, str]]:
    """Collect DragonbornVoiceOver `(cn_by_stem, en_by_stem)` across all enabled MO2 mods."""
    cn_map: dict[str, str] = {}
    en_map: dict[str, str] = {}
    all_jsons: list[Path] = []
    # Low-to-high priority so higher-priority translation patches win
    for scan in reversed(scans):
        all_jsons.extend(scan.dbvo_json_files)
    en_jsons = [f for f in all_jsons if "zh" not in str(f).lower() and "cn" not in str(f).lower()]
    zh_jsons = [f for f in all_jsons if "zh" in str(f).lower() or "cn" in str(f).lower()]
    for jf in en_jsons + zh_jsons:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for line_text, fname in data.items():
                    if isinstance(fname, str) and isinstance(line_text, str):
                        clean_stem = Path(fname.strip()).stem
                        clean_txt = line_text.strip()
                        if not clean_stem or not clean_txt:
                            continue
                        if _has_cjk(clean_txt):
                            cn_map[clean_stem] = clean_txt
                        else:
                            en_map[clean_stem] = clean_txt
        except Exception as exc:
            logger.debug("Skipping DBVO JSON %s: %s", jf, exc)
    return cn_map, en_map


def _load_fx_transcriptions_map(fx_csv: Path | None = None) -> dict[str, tuple[str, str]]:
    """Load `Fx_Transcriptions.csv` -> `{normalized_suffix_or_name: (cn_text, en_text)}`."""
    csv_file = Path(fx_csv or (PROJECT_ROOT / "Input" / "Fx_Transcriptions.csv"))
    if not csv_file.is_file():
        return {}
    out: dict[str, tuple[str, str]] = {}
    try:
        with csv_file.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                cn = (row.get("TranslatedText") or "").strip()
                en = (row.get("OriginalText") or "").strip()
                rel = (row.get("RelativePath") or "").replace("\\", "/").strip()
                if not cn or not rel:
                    continue
                idx = rel.lower().find("sound/fx/")
                norm = rel[idx:].lower() if idx >= 0 else rel.lower()
                out[norm] = (cn, en)
    except Exception as exc:
        logger.debug("FX CSV load skipped: %s", exc)
    return out


# ---------------------------------------------------------------------------
# Canonical JSON sidecars (3-tuple keyed with bare-stem read fallback)
# ---------------------------------------------------------------------------

def _lookup_3tuple_or_stem(mapping: dict[str, str], plugin: str, voice_type: str, stem: str) -> str | None:
    key = make_voice_key(plugin, voice_type, stem)
    if key in mapping:
        return mapping[key]
    return mapping.get(stem) or mapping.get(stem.lower())


_sidecar_lock = threading.RLock()


def _locked_sidecar(fn):
    """Overlapping edits from the Web UI must not drop each other's lines."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with _sidecar_lock:
            return fn(*args, **kwargs)
    return run


def load_source_map(output_mod_dir: Path) -> dict[str, str]:
    path = Path(output_mod_dir) / SOURCE_MAP_FILENAME
    return read_state(path)


def save_source_map(output_mod_dir: Path, mapping: dict[str, str]) -> None:
    path = Path(output_mod_dir) / SOURCE_MAP_FILENAME
    da.save_json(path, mapping)


def resolve_source_path(source_map: dict[str, str], plugin: str, voice_type: str, stem: str) -> str:
    return _lookup_3tuple_or_stem(source_map, plugin, voice_type, stem) or ""


def load_text_overrides(output_mod_dir: Path) -> dict[str, str]:
    path = Path(output_mod_dir) / TEXT_OVERRIDES_FILENAME
    return read_state(path)


@_locked_sidecar
def save_text_override(
    output_mod_dir: Path,
    stem: str,
    text: str,
    *,
    plugin: str = "",
    voice_type: str = "",
) -> None:
    overrides = load_text_overrides(output_mod_dir)
    key = make_voice_key(plugin, voice_type, stem) if (plugin or voice_type) else stem
    overrides[key] = text
    path = Path(output_mod_dir) / TEXT_OVERRIDES_FILENAME
    da.save_json(path, overrides)


@_locked_sidecar
def remove_text_override(
    output_mod_dir: Path,
    stem: str,
    *,
    plugin: str = "",
    voice_type: str = "",
) -> None:
    overrides = load_text_overrides(output_mod_dir)
    changed = False
    for candidate in {make_voice_key(plugin, voice_type, stem), stem, stem.lower()}:
        if candidate in overrides:
            del overrides[candidate]
            changed = True
    if changed:
        path = Path(output_mod_dir) / TEXT_OVERRIDES_FILENAME
        da.save_json(path, overrides)


def load_splice_overrides(output_mod_dir: Path) -> dict[str, float]:
    path = Path(output_mod_dir) / SPLICE_OVERRIDES_FILENAME
    return {k: float(v) for k, v in read_state(path).items()}


@_locked_sidecar
def save_splice_override(output_mod_dir: Path, plugin: str, voice_type: str, stem: str, split_sec: float) -> None:
    splices = load_splice_overrides(output_mod_dir)
    key = make_voice_key(plugin, voice_type, stem)
    if split_sec <= 0:
        splices.pop(key, None)
    else:
        splices[key] = round(float(split_sec), 3)
    path = Path(output_mod_dir) / SPLICE_OVERRIDES_FILENAME
    da.save_json(path, splices)


def load_splice_tail_overrides(output_mod_dir: Path) -> dict[str, float]:
    path = Path(output_mod_dir) / SPLICE_TAIL_OVERRIDES_FILENAME
    return {k: float(v) for k, v in read_state(path).items()}


@_locked_sidecar
def save_splice_tail_override(output_mod_dir: Path, plugin: str, voice_type: str, stem: str, tail_start_sec: float) -> None:
    splices = load_splice_tail_overrides(output_mod_dir)
    key = make_voice_key(plugin, voice_type, stem)
    if tail_start_sec <= 0:
        splices.pop(key, None)
    else:
        splices[key] = round(float(tail_start_sec), 3)
    path = Path(output_mod_dir) / SPLICE_TAIL_OVERRIDES_FILENAME
    da.save_json(path, splices)


def load_style_overrides(output_mod_dir: Path) -> dict[str, str]:
    path = Path(output_mod_dir) / STYLE_OVERRIDES_FILENAME
    return {k: str(v) for k, v in read_state(path).items() if isinstance(v, str)}


@_locked_sidecar
def save_style_override(
    output_mod_dir: Path,
    plugin: str,
    voice_type: str,
    stem: str,
    style: str | None,
) -> None:
    """Save or clear (`style=None`) a per-line acting style override.
    Note: `style=""` explicitly suppresses a speaker's default `VoiceProfile.control` for a neutral line.
    """
    styles = load_style_overrides(output_mod_dir)
    key = make_voice_key(plugin, voice_type, stem)
    if style is None:
        styles.pop(key, None)
    else:
        styles[key] = style.strip()
    path = Path(output_mod_dir) / STYLE_OVERRIDES_FILENAME
    da.save_json(path, styles)


def load_ref_transcripts(output_mod_dir: Path) -> dict[str, str]:
    path = Path(output_mod_dir) / REF_TRANSCRIPTS_FILENAME
    return {k: str(v) for k, v in read_state(path).items() if v}


def save_ref_transcripts(output_mod_dir: Path, transcripts: dict[str, str]) -> None:
    path = Path(output_mod_dir) / REF_TRANSCRIPTS_FILENAME
    da.save_json(path, transcripts)


_whisper_cpu_lock = threading.Lock()
_whisper_cpu_model: object | None = None
_whisper_cpu_unavailable: bool = False


def _transcribe_english_ref_cpu(wav_path: Path) -> str:
    """Fast CPU `faster-whisper` (`base.en` int8, ~40ms/clip, zero GPU VRAM) fallback
    used when `cloning_mode == "ultimate"` needs an English transcript in Direct-ESP mode.
    """
    global _whisper_cpu_model, _whisper_cpu_unavailable
    if _whisper_cpu_unavailable:
        return ""
    with _whisper_cpu_lock:
        if _whisper_cpu_model is None:
            try:
                from faster_whisper import WhisperModel
                try:
                    _whisper_cpu_model = WhisperModel("base.en", device="cpu", compute_type="int8", local_files_only=True)
                except Exception:
                    _whisper_cpu_model = WhisperModel("base.en", device="cpu", compute_type="int8")
            except Exception as exc:
                logger.info("faster-whisper CPU auto-ASR unavailable (%s); continuing without ref_text.", exc)
                _whisper_cpu_unavailable = True
                return ""
        try:
            segs, _ = _whisper_cpu_model.transcribe(str(wav_path), language="en", beam_size=1)
            return " ".join(s.text.strip() for s in segs if s.text).strip()
        except Exception as exc:
            logger.debug("Whisper ref transcription failed for %s: %s", wav_path.name, exc)
            return ""


def resolve_mod_owned_voice_keys(
    mo2_root: Path | str,
    mod_names: list[str] | None = None,
    bsa_mod_names: list[str] | None = None,
) -> set[str]:
    """Resolve canonical `plugin/voicetype/stem` keys belonging to the given loose and/or BSA mods.

    Enables surgical `--mods` / `--bsa-mods` filtering in `qa`, `repair-lips`,
    `export-showcase`, and `pack` even when multiple mods share `skyrim.esm`!
    """
    keys: set[str] = set()
    mods_dir = Path(mo2_root) / "mods"
    extractor: BSAExtractor | None = None

    def _add_bsa_keys(mscan: ModContent) -> None:
        nonlocal extractor
        for bsa_p in mscan.bsa_files:
            rels = fast_list_bsa_voice_files(bsa_p)
            if rels is None:
                if extractor is None:
                    extractor = _build_bsa_extractor()
                try:
                    rels = extractor.list_voice_files(bsa_p)
                except Exception as exc:
                    logger.debug("BSA key listing skipped for %s: %s", bsa_p.name, exc)
                    continue
            for rp in rels:
                plg, vt = _parse_voice_path(rp)
                if plg and vt:
                    keys.add(make_voice_key(plg, vt, rp.stem))

    bsa_seen: set[str] = set()
    for mname in (mod_names or []):
        mdir = mods_dir / mname
        if not mdir.is_dir():
            continue
        mscan = scan_mod_folder(mdir)
        for vf in mscan.loose_voice_files:
            plg, vt = _parse_voice_path(vf.relative_path)
            if plg and vt:
                keys.add(make_voice_key(plg, vt, vf.relative_path.stem))
        if mscan.bsa_files:
            _add_bsa_keys(mscan)
            bsa_seen.add(mname)

    for mname in (bsa_mod_names or []):
        if mname in bsa_seen:
            continue
        mdir = mods_dir / mname
        if not mdir.is_dir():
            continue
        mscan = scan_mod_folder(mdir)
        _add_bsa_keys(mscan)

    return keys


def normalize_voicetype_filters(voice_types: list[str] | None) -> tuple[set[str], set[str]]:
    """Parse `--voice-types` entries into `(bare_vt_set, plugin_slash_vt_set)` (all lowercase)."""
    bare: set[str] = set()
    scoped: set[str] = set()
    for raw in (voice_types or []):
        val = (raw or "").strip().lower().replace("\\", "/")
        if not val:
            continue
        if "/" in val:
            scoped.add(val)
        else:
            bare.add(val)
    return bare, scoped


def matches_voice_entry_filter(
    plugin: str,
    vt: str,
    key: str,
    *,
    plugin_filter: set[str] | None = None,
    vt_bare_filter: set[str] | None = None,
    vt_scoped_filter: set[str] | None = None,
    allowed_keys: set[str] | None = None,
) -> bool:
    if plugin_filter and plugin.lower() not in plugin_filter:
        return False
    if vt_bare_filter or vt_scoped_filter:
        vt_l = vt.lower()
        scoped_l = f"{plugin.lower()}/{vt_l}"
        if vt_l not in (vt_bare_filter or ()) and scoped_l not in (vt_scoped_filter or ()):
            return False
    if allowed_keys is not None and key.lower() not in allowed_keys:
        return False
    return True


def build_work_list(
    mo2_root: Path,
    csv_path: Path | str | None,
    selected_mod_names: list[str],
    selected_vanilla_bsas: list[str],
    selected_bsa_mod_names: list[str],
    user_selections: UserSelections | None = None,
    apply_legacy_filter: bool = True,
    *,
    selected_dbvo_mod_names: list[str] | None = None,
    selected_fx_mod_names: list[str] | None = None,
    prefer_load_order_winners: bool = True,
) -> list[WorkItem]:
    """Build the unified list of voice, DBVO, and FX items to generate."""
    config = MO2Config.load(Path(mo2_root))
    all_scans: list[ModContent] = get_scan_all_mods_cached(config)

    if apply_legacy_filter:
        try:
            from filter_logic import BLOCKED_TEXTS, load_blocklist
            import whitelist_logic
            BLOCKED_TEXTS.clear()
            load_blocklist()
            whitelist_logic._WHITELIST_DATA = None
            whitelist_logic.load_whitelist()
        except Exception as exc:
            logger.warning("Failed to reload legacy filter caches: %s", exc)

    selected_set = set(selected_mod_names)
    selected_scans = [s for s in all_scans if s.name in selected_set]

    sources: list[VoiceSource] = []
    mod_priority = {mod.name: mod.priority for mod in config.load_modlist()}
    hybrid_bsa_mods: list[str] = []
    for mod in selected_scans:
        priority = mod_priority.get(mod.name, VANILLA_PRIORITY - 1)
        for vf in mod.loose_voice_files:
            sources.append(VoiceSource(
                relative_path=vf.relative_path,
                source_mod=mod.name,
                priority=priority,
                absolute_path=vf.absolute_path,
                from_bsa=False,
            ))
        # Hybrid mods carry BOTH loose `sound/voice/` overrides/patches AND voice `.bsa` archives
        # in the same mod folder (e.g. Kaidan, Amorous Adventures Extended). Include their voiced
        # BSAs automatically; `build_winning_files` guarantees loose files beat BSA at equal priority.
        if mod.bsa_files:
            has_voiced_bsa = False
            for bsa_p in mod.bsa_files:
                fast_rels = fast_list_bsa_voice_files(bsa_p)
                if fast_rels is None or len(fast_rels) > 0:
                    has_voiced_bsa = True
                    break
            if has_voiced_bsa:
                hybrid_bsa_mods.append(mod.name)

    effective_bsa_mod_names = list(dict.fromkeys([*selected_bsa_mod_names, *hybrid_bsa_mods]))
    sources.extend(_collect_bsa_sources(
        config, selected_vanilla_bsas, effective_bsa_mod_names, mod_priority,
    ))

    # Automatically upgrade any selected file that is overridden by a higher-priority
    # active MO2 voice replacer (e.g. `MBVUP - House of Horrors` overriding `House of Horrors`,
    # or `ASLAL Voice Pack` overriding `Alternate Start.bsa`), excluding our own output mod!
    if prefer_load_order_winners and sources:
        target_canon_paths = {
            src.relative_path.with_suffix("").as_posix().lower()
            for src in sources
        }
        upgraded_candidates = 0
        for scan in all_scans:
            if scan.name in selected_set or scan.name.lower() == OUTPUT_MOD_NAME.lower():
                continue
            if not scan.loose_voice_files:
                continue
            prio = mod_priority.get(scan.name, VANILLA_PRIORITY - 1)
            for vf in scan.loose_voice_files:
                ck = vf.relative_path.with_suffix("").as_posix().lower()
                if ck in target_canon_paths:
                    sources.append(VoiceSource(
                        relative_path=vf.relative_path,
                        source_mod=scan.name,
                        priority=prio,
                        absolute_path=vf.absolute_path,
                        from_bsa=False,
                    ))
                    upgraded_candidates += 1
        if upgraded_candidates:
            logger.info(
                "Load-order override check added %d higher-priority active replacer candidate(s).",
                upgraded_candidates,
            )

    winners, _conflicts = build_winning_files(sources)

    coverage, esp_combat_keys = resolve_coverage_index(
        config,
        csv_path,
        all_scans,
        voice_rel_paths=[w.relative_path for w in winners],
    )

    output_dir_for_overrides = Path(mo2_root) / "mods" / OUTPUT_MOD_NAME
    text_overrides = load_text_overrides(output_dir_for_overrides)
    splice_overrides = load_splice_overrides(output_dir_for_overrides)
    splice_tail_overrides = load_splice_tail_overrides(output_dir_for_overrides)
    style_overrides = load_style_overrides(output_dir_for_overrides)
    emotions = da.read_json(output_dir_for_overrides / cast.EMOTIONS)
    trims = da.read_json(output_dir_for_overrides / da.TRIMS)

    # Unify display casing for `plugin` and `voice_type` across BSA (all-lowercase) + Loose
    # (Mixed/TitleCase) merges so VoiceBank, Runalip folders, and Speaker cards never split!
    canon_plugin_case: dict[str, str] = {}
    canon_vt_case: dict[tuple[str, str], str] = {}
    for s in all_scans:
        for pf in s.plugin_files:
            pl_low = pf.name.lower()
            if pl_low not in canon_plugin_case or canon_plugin_case[pl_low].islower():
                canon_plugin_case[pl_low] = pf.name
    for w in winners:
        pl, vt = _parse_voice_path(w.relative_path)
        if pl:
            pl_low = pl.lower()
            if pl_low not in canon_plugin_case or (canon_plugin_case[pl_low].islower() and not pl.islower()):
                canon_plugin_case[pl_low] = pl
        if pl and vt:
            vt_key = (pl.lower(), vt.lower())
            if vt_key not in canon_vt_case or (canon_vt_case[vt_key].islower() and not vt.islower()):
                canon_vt_case[vt_key] = vt

    items: list[WorkItem] = []

    # 1. Standard Skyrim NPC Voice items
    for w in winners:
        stem = w.relative_path.stem
        raw_plugin, raw_vt = _parse_voice_path(w.relative_path)
        plugin = canon_plugin_case.get(raw_plugin.lower(), raw_plugin)
        voice_type = canon_vt_case.get((raw_plugin.lower(), raw_vt.lower()), raw_vt)
        item_key = make_voice_key(plugin, voice_type, stem)

        raw_cn = (
            _lookup_3tuple_or_stem(text_overrides, plugin, voice_type, stem)
            or coverage.get_chinese(stem, plugin=plugin, voice_type=voice_type)
        )
        if not raw_cn:
            continue
        if user_selections and user_selections.is_skipped(stem, voice_type=voice_type, plugin=plugin):
            continue

        cleaned_cn, stage_notes, is_pure_action = extract_stage_directions(raw_cn)
        en_text = coverage.get_english(stem, plugin=plugin, voice_type=voice_type) or ""

        if apply_legacy_filter:
            forced = bool(
                user_selections and user_selections.is_force_generated(
                    stem, voice_type=voice_type, plugin=plugin
                )
            )
            try:
                from whitelist_logic import is_in_whitelist
                whitelisted = is_in_whitelist(stem, voice_type, plugin)
            except Exception:
                whitelisted = False
            if not (forced or whitelisted):
                if item_key in esp_combat_keys and len(cleaned_cn) <= 2:
                    continue
                try:
                    skip, _reason, _cleaned = should_skip_voice(
                        file_name=stem,
                        raw_text=raw_cn,
                        voice_type=voice_type,
                        dialogue_2=raw_cn,
                    )
                    if skip:
                        continue
                except Exception as exc:
                    logger.warning("Filter check failed for %s: %s", stem, exc)

        # Never feed bracketed stage directions (e.g. "(轻笑)" or "*咳嗽*") into TTS!
        spoken_cn = cleaned_cn if (cleaned_cn and not is_pure_action) else raw_cn
        splice_sec = float(splice_overrides.get(item_key, 0.0))
        splice_tail_sec = float(splice_tail_overrides.get(item_key, 0.0))
        line_style = style_overrides.get(item_key)

        items.append(WorkItem(
            stem=stem,
            relative_path=w.relative_path,
            source_path=w.absolute_path,
            source_mod=w.source_mod,
            voice_type=voice_type,
            plugin=plugin,
            chinese_text=spoken_cn,
            english_text=en_text,
            raw_chinese_text=coverage.get_chinese(stem, plugin=plugin, voice_type=voice_type) or raw_cn,
            stage_notes=stage_notes,
            kind="voice",
            splice_prefix_sec=splice_sec,
            splice_tail_from_sec=splice_tail_sec,
            style_override=line_style,
            emotion=emotions.get(item_key, ""),
            trim_tail=bool(trims.get(item_key)),
        ))

    # 2. DBVO Special Mod items
    if selected_dbvo_mod_names:
        dbvo_set = set(selected_dbvo_mod_names)
        dbvo_cn_map, dbvo_en_map = _load_dbvo_text_map(all_scans)
        for scan in all_scans:
            if scan.name not in dbvo_set:
                continue
            for vf in scan.dbvo_audio_files:
                stem = vf.relative_path.stem
                pack_group = vf.relative_path.parts[2] if len(vf.relative_path.parts) > 2 else scan.name
                plugin_tag = "DBVO"
                raw_cn = (
                    _lookup_3tuple_or_stem(text_overrides, plugin_tag, pack_group, stem)
                    or dbvo_cn_map.get(stem)
                )
                if not raw_cn:
                    continue
                if user_selections and user_selections.is_skipped(stem, voice_type=pack_group, plugin=plugin_tag):
                    continue
                cleaned_cn, stage_notes, is_pure_action = extract_stage_directions(raw_cn)
                if apply_legacy_filter and is_pure_action:
                    continue
                items.append(WorkItem(
                    stem=stem,
                    relative_path=vf.relative_path,
                    source_path=vf.absolute_path,
                    source_mod=scan.name,
                    voice_type=pack_group,
                    plugin=plugin_tag,
                    chinese_text=cleaned_cn or raw_cn,
                    english_text=dbvo_en_map.get(stem, ""),
                    raw_chinese_text=raw_cn,
                    stage_notes=stage_notes,
                    kind="dbvo",
                ))

    # 3. `sound/fx` Spoken Audio items
    if selected_fx_mod_names:
        fx_set = set(selected_fx_mod_names)
        fx_map = _load_fx_transcriptions_map()
        for scan in all_scans:
            if scan.name not in fx_set:
                continue
            for vf in scan.fx_audio_files:
                norm_rel = vf.relative_path.as_posix().lower()
                stem = vf.relative_path.stem
                sub_vt = vf.relative_path.parent.name or "fx"
                plugin_tag = f"FX_{scan.name}"
                override_cn = _lookup_3tuple_or_stem(text_overrides, plugin_tag, sub_vt, stem)
                fx_entry = fx_map.get(norm_rel)
                raw_cn = override_cn or (fx_entry[0] if fx_entry else "")
                en_txt = fx_entry[1] if fx_entry else ""
                if not raw_cn:
                    continue
                if user_selections and user_selections.is_skipped(stem, voice_type=sub_vt, plugin=plugin_tag):
                    continue
                cleaned_cn, stage_notes, is_pure_action = extract_stage_directions(raw_cn)
                if apply_legacy_filter and is_pure_action:
                    continue
                items.append(WorkItem(
                    stem=stem,
                    relative_path=vf.relative_path,
                    source_path=vf.absolute_path,
                    source_mod=scan.name,
                    voice_type=sub_vt,
                    plugin=plugin_tag,
                    chinese_text=cleaned_cn or raw_cn,
                    english_text=en_txt,
                    raw_chinese_text=raw_cn,
                    stage_notes=stage_notes,
                    kind="fx",
                ))

    return items


META_INI_TEMPLATE = """[General]
modid=0
version=d{version}
newestVersion=
category="44,"
installationFile=
repository=
gameName=SkyrimSE
notes=Auto-generated Chinese voice pack by ImmersiveChineseVoice
"""


def calculate_dynamic_speed(text: str, original_duration: float | None) -> float:
    """Estimate natural Chinese duration (~0.24s/char) and clamp speed to [0.9, 1.15]."""
    if not original_duration or original_duration <= 0:
        return 1.0
    clean_text = re.sub(r"[^\w\s]", "", text)
    char_count = len(clean_text)
    punct_count = len(text) - char_count
    natural_duration = (char_count * 0.24) + (punct_count * 0.15) + 0.3
    required = natural_duration / original_duration
    if 0.9 <= required <= 1.15:
        return round(required, 3)
    return 0.95 if required < 0.9 else 1.1


def _manifest_params(
    engine_name: str,
    perf: dict | None = None,
    profile: VoiceProfile | None = None,
    style_override: str | None = None,
    splice_prefix_sec: float = 0.0,
    splice_tail_from_sec: float = 0.0,
) -> dict:
    flags = resolve_perf(perf)
    effective_engine = (profile.engine if (profile and profile.engine) else engine_name)
    params: dict = {"engine": effective_engine}
    params.update({k: v for k, v in flags.items() if v})
    if profile is not None:
        params.update(profile.manifest_signature())
    if style_override is not None:
        params["line_style"] = style_override
    if splice_prefix_sec > 0:
        params["splice_prefix_sec"] = round(float(splice_prefix_sec), 3)
    if splice_tail_from_sec > 0:
        params["splice_tail_from_sec"] = round(float(splice_tail_from_sec), 3)
    return params


def output_fuz_path(output_mod_dir: Path, item: WorkItem) -> Path:
    """Final surviving artifact on disk for `item` (`.fuz` for voice, original suffix for DBVO/FX)."""
    out_root = Path(output_mod_dir)
    if item.kind == "fx":
        out_ext = ".xwm" if item.source_path.suffix.lower() == ".xwm" else ".wav"
        return out_root / item.relative_path.with_suffix(out_ext)
    if item.kind == "dbvo":
        out_ext = ".wav" if item.source_path.suffix.lower() == ".wav" else ".fuz"
        return out_root / item.relative_path.with_suffix(out_ext)
    return (out_root / "sound" / "voice" / item.plugin
            / item.voice_type / f"{item.stem}.fuz")


def working_wav_path(output_mod_dir: Path, item: WorkItem) -> Path:
    safe_plugin = re.sub(r'[<>:"/\\|?*]', "_", item.plugin or "_root")
    safe_vt = re.sub(r'[<>:"/\\|?*]', "_", item.voice_type or "_default")
    if item.kind == "voice":
        return (Path(output_mod_dir) / "_wav" / "sound" / "voice" / item.plugin
                / item.voice_type / f"{item.stem}.wav")
    return (Path(output_mod_dir) / "_wav" / "sound" / "voice" / safe_plugin
            / safe_vt / f"{item.stem}.wav")


def filter_completed(
    work_list: list[WorkItem],
    output_mod_dir: Path,
    *,
    engine_name: str = DEFAULT_ENGINE,
    perf: dict | None = None,
) -> tuple[list[WorkItem], int]:
    """Split a work list into `(still_to_do, count_already_done)`."""
    manifest = GenerationManifest(manifest_path=Path(output_mod_dir) / "generation_manifest.json")
    profile_store = VoiceProfileStore.load(Path(output_mod_dir))

    todo: list[WorkItem] = []
    for item in work_list:
        profile = tuning.batch_profile(profile_store.resolve(item.plugin, item.voice_type), engine_name, perf)
        params = _work_params(item, profile, profile_store, engine_name, perf)
        key = GenerationManifest.make_key(item.plugin, item.voice_type, item.stem)
        if manifest.should_generate(
            key,
            item.chinese_text,
            output_fuz_path(output_mod_dir, item),
            params=params,
        ):
            todo.append(item)

    return todo, len(work_list) - len(todo)


def _build_runalip_csv_rows(work_list: list[WorkItem]) -> list[dict]:
    """Build Runalip CSV rows using polyphone-disambiguated toneless pinyin."""
    rows = []
    for item in work_list:
        plugin_col = item.plugin if item.kind == "voice" else re.sub(r'[<>:"/\\|?*]', "_", item.plugin or "_root")
        vt_col = item.voice_type if item.kind == "voice" else re.sub(r'[<>:"/\\|?*]', "_", item.voice_type or "_default")
        rows.append({
            "State": "",
            "Plugin": plugin_col,
            "File Name": f"{item.stem}.wav",
            "Voice Type": vt_col,
            "Dialogue 1": "",
            "Dialogue 2": get_skyrim_pinyin(item.spoken_text or item.chinese_text),
        })
    return rows


def _lip_and_pack(
    items: list[WorkItem],
    voice_wav_root: Path,
    output_mod_dir: Path,
    on_phase_change: Callable[[str], None] | None = None,
) -> list[WorkItem]:
    """Run Runalip once for the entire batch and pack WAV(+LIP) to target output concurrently."""
    if not items:
        return []

    lip_items = [it for it in items if it.kind in ("voice", "dbvo")]
    if lip_items:
        for it in lip_items:
            working_wav_path(output_mod_dir, it).with_suffix(".lip").unlink(missing_ok=True)
        if on_phase_change:
            on_phase_change("lip")

        # Single Runalip invocation for all plugins/voice-types in the batch (CSV carries both columns)
        first_p = lip_items[0].plugin
        safe_label = re.sub(r"[^A-Za-z0-9_\-]", "_", f"batch_{first_p}_{len(lip_items)}")[:60]
        run_runalip(
            csv_rows=_build_runalip_csv_rows(lip_items),
            src_voice_root=str(voice_wav_root),
            label=safe_label,
        )

    if on_phase_change:
        on_phase_change("pack")

    # Pre-create target directories on the main thread to avoid Windows NTFS
    # concurrent Path.mkdir(parents=True) WinError 5 races across worker threads.
    for pdir in {output_fuz_path(output_mod_dir, it).parent for it in items}:
        pdir.mkdir(parents=True, exist_ok=True)

    def _pack_one(it: WorkItem) -> WorkItem | None:
        wav_path = working_wav_path(output_mod_dir, it)
        if not wav_path.exists():
            return None
        lip_path = wav_path.with_suffix(".lip")
        final_out = output_fuz_path(output_mod_dir, it)

        try:
            da.publish_checked(wav_path, final_out, lip_path, process_single_file)
            return it
        except Exception:
            logger.exception("Pack rejected for %s. Keeping previous file and working WAV.", it.key)
            return None

    packed: list[WorkItem] = []
    if len(items) <= 4:
        for it in items:
            res = _pack_one(it)
            if res is not None:
                packed.append(res)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=PACK_MAX_WORKERS) as pool:
            for res in pool.map(_pack_one, items):
                if res is not None:
                    packed.append(res)
    return packed


def _splice(ref, out, pre, tail):
    if not (pre or tail):
        return
    duration = fast_audio_duration_seconds(ref) or 0
    if not (0 <= pre < duration and 0 <= tail < duration) or (tail and tail <= pre):
        raise ValueError("原声切点越界或重叠")
    if pre and not splice_original_prefix(ref, out, pre):
        raise ValueError("句首拼接失败")
    if tail and not splice_original_suffix(ref, out, tail):
        raise ValueError("句尾拼接失败")


def _work_params(item, profile, store, engine_name, perf):
    item.spoken_text = apply_tts_text_overrides(item.chinese_text, store.pronunciation_overrides)
    params = _manifest_params(engine_name, perf, profile, item.style_override,
                              item.splice_prefix_sec, item.splice_tail_from_sec)
    models = vars(store).setdefault("_model_ids", {})
    if params["engine"] not in models:
        models[params["engine"]] = speedlog.model_id(params["engine"])
    designed, _ = _resolve_designed_voice_entry(profile)
    params["inputs"] = speedlog.inputs(item.source_path, profile, models[params["engine"]], designed)
    if item.trim_tail:
        params["trim_tail"] = True
    if item.emotion:
        params["acting"] = [item.emotion, profile.acting_refs.get(item.emotion, {}).get("sha")]
    if item.spoken_text != item.chinese_text:
        params["spoken_text"] = item.spoken_text
    return params


def _stage_key(item, params, wav):
    return {"key": item.key, "text": item.spoken_text, "params": params,
            "source": da.fingerprint(item.source_path), "wav": da.fingerprint(wav)}


def _can_recover(item, params, wav):
    if not wav.is_file():
        return False
    try:
        return da.audible(wav) and da.read_json(wav.with_suffix(".stage.json")) == _stage_key(item, params, wav)
    except Exception:
        return False


class EngineFailure(RuntimeError):
    """The TTS engine itself broke, so later lines would fail as well."""


class WorkerStartFailure(EngineFailure):
    """One GPU worker could not load its model."""


class _ReferenceDecodeProducer:
    """Async CPU producer pre-decoding `.fuz`/`.xwm` -> `.wav` (plus optional CPU Whisper ASR) ahead of GPU TTS."""

    def __init__(
        self,
        items: list[WorkItem],
        temp_dir: Path,
        max_ahead: int = 6,
        *,
        asr_needed_keys: set[str] | None = None,
    ):
        self._items = items
        self._temp_dir = Path(temp_dir)
        self._temp_dir.mkdir(parents=True, exist_ok=True)
        self._asr_needed = asr_needed_keys or set()
        self._queue: queue.Queue[tuple[WorkItem, Path | None, bool, str]] = queue.Queue(maxsize=max_ahead)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        for idx, item in enumerate(self._items):
            if self._stop.is_set():
                break
            ref_wav = self._temp_dir / f"ref_{idx}_{item.stem}.wav"
            ok, auto_en = False, ""
            try:
                ok = convert_audio_to_wav(item.source_path, ref_wav, temp_dir=self._temp_dir)
                if ok and item.key in self._asr_needed and not self._stop.is_set():
                    auto_en = _transcribe_english_ref_cpu(ref_wav)
            except Exception:
                # A dead producer would leave the GPU thread waiting on an empty queue.
                logger.exception("Reference decode failed for %s", item.source_path)
            self._queue.put((item, ref_wav if ok else None, ok, auto_en))

    def next_decoded(self, timeout: float = 120.0) -> tuple[WorkItem, Path | None, bool, str]:
        return self._queue.get(timeout=timeout)

    def stop(self) -> None:
        self._stop.set()
        try:
            while not self._queue.empty():
                _it, p, _ok, _en = self._queue.get_nowait()
                if p and p.exists():
                    p.unlink(missing_ok=True)
        except queue.Empty:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=3.0)


def build_or_get_mo2_voice_bank(
    source_paths: list[Path],
    plugin: str,
    voice_type: str,
    output_mod_dir: Path,
    *,
    custom_stems: list[str] | None = None,
) -> Path | None:
    """Build a speaker Voice Bank once from MO2 conflict-resolved source files, then keep it.

    The bank defines how a character sounds. Rebuilding it whenever the candidate list
    changes would shift the voice between lines of one character. Only a different
    hand-picked clip list replaces it.
    """
    if not source_paths:
        return None
    bank_dir = Path(output_mod_dir) / "_voice_bank" / (plugin or "_root")
    safe_vt = re.sub(r'[<>:"/\\|?*]', "_", voice_type or "_default")
    bank_wav = bank_dir / f"{safe_vt}.wav"
    meta_json = bank_wav.with_suffix(".json")

    candidates = source_paths
    if custom_stems:
        wanted = {s.lower() for s in custom_stems}
        filtered = [p for p in source_paths if p.stem.lower() in wanted]
        if filtered:
            candidates = filtered

    picked = sorted({s.lower() for s in custom_stems or []})
    if bank_wav.exists() and meta_json.exists():
        try:
            if json.loads(meta_json.read_text(encoding="utf-8")).get("picked", []) == picked:
                return bank_wav
        except (OSError, ValueError, AttributeError):
            pass

    min_needed = 1 if custom_stems else 2
    if len(candidates) < min_needed:
        return bank_wav if bank_wav.is_file() and not custom_stems else None

    built = build_bank_from_files(
        candidates,
        bank_wav,
        min_clips=min_needed,
        temp_dir=Path(output_mod_dir) / "_voice_bank_tmp",
    )
    if built and built.exists():
        meta_json.write_text(
            json.dumps({"picked": picked, "plugin": plugin, "voice_type": voice_type}, indent=2),
            encoding="utf-8",
        )
        return built
    return None


def _resolve_gpu_worker_count(engine_name: str, pending_count: int, perf: dict | None = None) -> int:
    return tuning.live_plan(engine_name, pending_count, perf)["workers"]


def plan_jobs(jobs, perf=None):
    """Use the actual actor engines and most frequent step count after resume filtering."""
    from collections import Counter
    engines = {name for name, _, _ in jobs}
    if len(engines) != 1:
        return tuning.plan("mixed" if engines else "idle", len(jobs), perf)
    steps = Counter(profile.inference_timesteps for _, profile, _ in jobs)
    result = tuning.live_plan(next(iter(engines)), len(jobs), perf, steps=steps.most_common(1)[0][0])
    if result["engine"] == "voxcpm" and len(steps) > 1:
        result.update(step_options=sorted(steps), estimated_seconds=None)
    return result


def _shard_pending_by_speaker(
    pending_items: list[tuple[WorkItem, VoiceProfile, dict]],
    num_workers: int,
) -> list[list[tuple[WorkItem, VoiceProfile, dict]]]:
    """Distribute items across `num_workers` preserving speaker locality for VRAM cache hits.

    Splits any single speaker exceeding 60% of the batch so single-character follower
    mods (e.g. Auri) still get full multi-worker speedup!
    """
    if num_workers <= 1 or len(pending_items) <= 1:
        return [list(pending_items)]

    by_spk: dict[tuple[str, str], list[tuple[WorkItem, VoiceProfile, dict]]] = {}
    for entry in pending_items:
        it = entry[0]
        by_spk.setdefault((it.plugin.lower(), it.voice_type.lower()), []).append(entry)

    chunks: list[list[tuple[WorkItem, VoiceProfile, dict]]] = []
    max_chunk = max(6, (len(pending_items) + num_workers - 1) // num_workers)
    for group in sorted(by_spk.values(), key=len, reverse=True):
        if len(group) > max_chunk * 1.4:
            # Slice large single-speaker groups evenly so all workers stay busy
            step = max(1, (len(group) + num_workers - 1) // num_workers)
            for i in range(0, len(group), step):
                chunks.append(group[i: i + step])
        else:
            chunks.append(group)

    shards: list[list[tuple[WorkItem, VoiceProfile, dict]]] = [[] for _ in range(num_workers)]
    for chunk in sorted(chunks, key=len, reverse=True):
        lightest = min(range(num_workers), key=lambda idx: len(shards[idx]))
        shards[lightest].extend(chunk)
    return [s for s in shards if s]


def run_generation(
    work_list: list[WorkItem],
    output_mod_dir: Path,
    on_progress: ProgressCallback | None = None,
    on_phase_change: Callable[[str], None] | None = None,
    should_pause: Callable[[], bool] | None = None,
    *,
    engine_name: str = DEFAULT_ENGINE,
    perf: dict | None = None,
    lip_pack_batch_size: int = DEFAULT_LIP_PACK_BATCH_SIZE,
    on_verified: Callable[[str], None] | None = None,
    benchmark_seed: int | None = None,
    on_plan: Callable[[dict, list], None] | None = None,
    reference_pool: list[WorkItem] | None = None,
) -> dict:
    """4-Stage pipelined synthesis + incremental async LIP/FUZ packing.

    `reference_pool` is the full line list before finished lines were filtered out. New
    voice banks are sampled from it, so a resumed run hears the same speaker material.
    """
    output_mod_dir = Path(output_mod_dir)
    output_mod_dir.mkdir(parents=True, exist_ok=True)

    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    profile_store = VoiceProfileStore.load(output_mod_dir)

    wav_root = output_mod_dir / "_wav"
    wav_root.mkdir(exist_ok=True)
    voice_wav_root = wav_root / "sound" / "voice"

    source_map: dict[str, str] = load_source_map(output_mod_dir)
    ref_transcripts: dict[str, str] = load_ref_transcripts(output_mod_dir)
    ref_transcripts_dirty = False
    state_lock = threading.Lock()

    line_errors: list[dict] = []

    def flush(final: bool = False) -> None:
        nonlocal ref_transcripts_dirty
        with state_lock:
            try:
                manifest.save()
                save_source_map(output_mod_dir, source_map)
                if ref_transcripts_dirty:
                    save_ref_transcripts(output_mod_dir, ref_transcripts)
                    ref_transcripts_dirty = False
            except PermissionError:
                if final:
                    raise
                # Another program has the file open. Progress stays in memory for the next flush.
                logger.warning("Progress file is busy, retrying at the next save", exc_info=True)

    def fail_line(item: WorkItem, reason) -> None:
        nonlocal skipped_error
        with state_lock:
            skipped_error += 1
            line_errors.append({"key": item.key, "message": str(reason) or type(reason).__name__})

    subtitles = da.read_json(output_mod_dir / "original_subtitles.json")
    subtitles.update({it.key: it.raw_chinese_text for it in work_list if it.raw_chinese_text})
    if subtitles:
        da.save_json(output_mod_dir / "original_subtitles.json", subtitles)
    ready = {}
    delivered = []
    failed_pack = []
    recovered = []
    timing = speedlog.Batch(1)
    skipped_error = 0

    def finish_batch(batch, notify=False, recovering=False):
        started = time.monotonic()
        packed = _lip_and_pack(batch, voice_wav_root, output_mod_dir,
                               on_phase_change if notify else None)
        timing.pack += time.monotonic()-started
        success = {i.key for i in packed}
        with state_lock:
            for it in batch:
                params = ready[it.key]
                if it.key not in success:
                    failed_pack.append(it.key)
                    continue
                manifest.record(it.key, it.chinese_text, params=params)
                source_map[it.key] = str(it.source_path)
                delivered.append(it.key)
                if recovering:
                    recovered.append(it)
                wav = working_wav_path(output_mod_dir, it)
                wav.with_suffix(".stage.json").unlink(missing_ok=True)
                if on_verified:
                    on_verified(it.key)
        flush()

    if on_phase_change:
        on_phase_change("recover")
    stranded = []
    for item in work_list:
        prof = tuning.batch_profile(profile_store.resolve(item.plugin, item.voice_type), engine_name, perf)
        params = _work_params(item, prof, profile_store, engine_name, perf)
        if _can_recover(item, params, working_wav_path(output_mod_dir, item)):
            ready[item.key] = params
            stranded.append(item)
    # Runalip has a fixed time limit per call, so a large backlog must go through in pieces.
    step = lip_pack_batch_size if lip_pack_batch_size > 0 else DEFAULT_LIP_PACK_BATCH_SIZE
    for start in range(0, len(stranded), step):
        if should_pause and should_pause():
            break  # the finished takes stay on disk for the next run
        finish_batch(stranded[start:start + step], recovering=True)

    # Pre-filter remaining items & cluster by (plugin, voice_type) for maximum GPU speaker cache hits
    pending_items: list[tuple[WorkItem, VoiceProfile, dict]] = []
    skipped_existing = 0
    speaker_sources: dict[tuple[str, str], list[Path]] = {}

    for item in reference_pool or work_list:
        speaker_sources.setdefault((item.plugin.lower(), item.voice_type.lower()), []).append(item.source_path)

    for item in work_list:
        prof = tuning.batch_profile(profile_store.resolve(item.plugin, item.voice_type), engine_name, perf)
        if item.key in ready:
            continue
        params = _work_params(item, prof, profile_store, engine_name, perf)
        key = GenerationManifest.make_key(item.plugin, item.voice_type, item.stem)
        if not manifest.should_generate(
            key, item.chinese_text, output_fuz_path(output_mod_dir, item), params=params
        ):
            skipped_existing += 1
            continue
        pending_items.append((item, prof, params))

    # Cluster by (plugin, voice_type) while preserving deterministic intra-speaker order
    pending_items.sort(key=lambda t: (t[0].plugin.lower(), t[0].voice_type.lower(), t[0].stem.lower()))

    if on_phase_change:
        on_phase_change("generate")

    # Pre-build Voice Banks upfront for speakers that need them (thread-safe, once per speaker)
    bank_cache: dict[tuple[str, str], Path | None] = {}
    bank_lock = threading.Lock()

    def get_voice_bank(item: WorkItem, prof: VoiceProfile) -> Path | None:
        if (prof.acting_refs.get("base") or prof.custom_ref_path or prof.cloning_mode == "ultimate"
                or prof.reference_mode not in ("auto", "voice_bank") or item.kind != "voice"):
            return None
        spk_key = (item.plugin.lower(), item.voice_type.lower())
        with bank_lock:
            if spk_key not in bank_cache:
                bank_cache[spk_key] = build_or_get_mo2_voice_bank(
                    speaker_sources.get(spk_key, []),
                    item.plugin,
                    item.voice_type,
                    output_mod_dir,
                    custom_stems=prof.custom_bank_stems or None,
                )
            return bank_cache[spk_key]

    # Decide single-worker vs multi-worker parallel GPU synthesis
    all_engines_used = {(pr.engine or engine_name) for _it, pr, _pm in pending_items} or {engine_name}
    single_engine_homogenous = len(all_engines_used) == 1
    if single_engine_homogenous:
        engine_name = next(iter(all_engines_used))
    if pending_items and (not single_engine_homogenous or tuning.may_parallelize(len(pending_items), perf)):
        # A resident interactive engine would understate memory available for the batch.
        shutdown_cached_engines()
    jobs = [(prof.engine or engine_name, prof, it.spoken_text) for it, prof, _ in pending_items]
    batch_plan = plan_jobs(jobs, perf)
    num_gpu_workers = batch_plan["workers"]
    logger.info("Batch plan: %s", batch_plan)
    if on_plan:
        on_plan(batch_plan, jobs)
    if batch_plan["reason"] == "low":
        logger.warning("Low free VRAM. A single worker may still need additional memory.")

    timing.workers = num_gpu_workers
    generated_count = 0
    unpacked_batch: list[WorkItem] = []
    decode_tmp_dir = wav_root / "_ref_decode"
    decode_tmp_dir.mkdir(parents=True, exist_ok=True)
    asr_needed_keys = {
        it.key
        for it, pr, _pm in pending_items
        if pr.cloning_mode == "ultimate" and not it.english_text and it.key not in ref_transcripts
        and not (pr.acting_refs.get("base") or pr.custom_ref_path or it.emotion)
    }

    # Async background LIP + FUZ packer so GPU never stalls between batches
    pack_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    pending_pack_futures: list[concurrent.futures.Future] = []

    def submit_pack_batch(batch: list[WorkItem], notify_phase: bool = False) -> None:
        if not batch:
            return
        fut = pack_executor.submit(finish_batch, list(batch), notify_phase)
        pending_pack_futures.append(fut)

    def _synthesize(
        get_engine,
        active_engine_name: str,
        item: WorkItem,
        prof: VoiceProfile,
        item_params: dict,
        ref_wav: Path,
        auto_en: str,
    ) -> tuple[bool, float, float] | None:
        """Render one finished WAV. Returns `(cache_hit, tts_seconds, post_seconds)`."""
        nonlocal ref_transcripts_dirty
        if auto_en and not item.english_text:
            with state_lock:
                ref_transcripts[item.key] = auto_en
                ref_transcripts_dirty = True

        bank_path = get_voice_bank(item, prof)
        timbre_ref, emo_ref = _select_reference_for_line(
            prof, active_engine_name, ref_wav, bank_path
        )

        if prof.speed_mode == "dynamic":
            orig_dur = fast_audio_duration_seconds(ref_wav) or get_audio_duration(ref_wav)
            spd = calculate_dynamic_speed(item.chinese_text, orig_dur)
        else:
            spd = prof.speed

        tts_text = item.spoken_text
        out_wav = working_wav_path(output_mod_dir, item)
        out_wav.parent.mkdir(parents=True, exist_ok=True)

        designed_wav, designed_meta = _resolve_designed_voice_entry(prof)
        using_designed = designed_wav is not None and timbre_ref == designed_wav

        fx_to_apply = (
            detect_voicetype_fx_preset(item.voice_type, item.stem)
            if prof.fx_preset == "auto"
            else (
                designed_meta.recommended_fx
                if (using_designed and designed_meta and prof.fx_preset in ("", "none"))
                else prof.fx_preset
            )
        )
        ref_spatial = (
            {"is_wet": False, "has_ambient_drone": False}
            if using_designed
            else analyze_spatial_acoustics(ref_wav)
        )

        default_ctrl = prof.control or (designed_meta.recommended_control if designed_meta else "")
        effective_control = (
            item.style_override if item.style_override is not None else default_ctrl
        )
        allow_auto_ult = (
            not using_designed
            and active_engine_name == "voxcpm"
            and ref_spatial.get("has_ambient_drone")
            and _allows_auto_drone_ultimate(prof, effective_control)
        )
        effective_ref_text = (
            None
            if using_designed
            else (item.english_text or ref_transcripts.get(item.key) or None)
        )
        # If reference carries a continuous Oblivion/spectral ambient drone on an un-styled profile,
        # try CPU Whisper fallback if transcript wasn't pre-extracted so VoxCPM2 Ultimate can
        # natively preserve the exact non-speech ambient drone + actress chorus!
        if prof.acting_refs.get("base") or prof.custom_ref_path or item.emotion:
            allow_auto_ult = False
        if allow_auto_ult and not effective_ref_text:
            auto_drone_en = _transcribe_english_ref_cpu(ref_wav)
            if auto_drone_en:
                effective_ref_text = auto_drone_en
                with state_lock:
                    ref_transcripts[item.key] = auto_drone_en
                    ref_transcripts_dirty = True

        effective_cloning_mode = "controllable" if using_designed else prof.cloning_mode
        eff_timbre_ref = timbre_ref
        if allow_auto_ult and effective_ref_text:
            effective_cloning_mode = "ultimate"
            eff_timbre_ref = ref_wav

        # Critical timbre-fidelity rule: NEVER merge the dry cheerful Chinese anchor sentence
        # into wet/reverberant or FX-bearing references — doing so washes out dark/ethereal
        # room acoustics and shifts speaker formants toward conversational dry speech!
        is_wet_or_fx = bool(
            ref_spatial.get("is_wet")
            or (fx_to_apply and fx_to_apply != "none")
            or detect_voicetype_fx_preset(item.voice_type, item.stem) != "none"
        )
        effective_cn_anchor = bool(
            not using_designed
            and prof.use_cn_anchor
            and not is_wet_or_fx
            and (
                (bank_path is not None and eff_timbre_ref == bank_path)
                or ((fast_audio_duration_seconds(eff_timbre_ref) or 9.9) < SHORT_REF_BANK_THRESHOLD_SEC)
            )
        )

        eff_timbre_ref, emo_ref, effective_cloning_mode, effective_ref_text, effective_control, effective_cn_anchor = cast.direct(
            prof, active_engine_name, item.emotion, eff_timbre_ref, emo_ref, effective_cloning_mode,
            effective_ref_text, effective_control, effective_cn_anchor, neutral=item.style_override == "")
        item_params["inputs"] = speedlog.inputs(item.source_path, prof, item_params["inputs"]["model"], designed_wav)
        tts_start = time.monotonic()
        # A stable per-line seed allows paired benchmark runs in any queue order.
        extra = {}
        if benchmark_seed is not None and active_engine_name == "voxcpm":
            extra["seed"] = int(da.digest([benchmark_seed, item.key])[:8], 16)
        try:
            ok, hit = speedlog.render(
                get_engine, output_mod_dir, item.key, item_params["inputs"]["model"], perf,
                prof.reuse_duplicates, fresh=out_wav.with_suffix(".stage.json").exists(),
                reference_audio=str(eff_timbre_ref),
                text=tts_text,
                output_path=str(out_wav),
                speed=spd,
                ref_text=effective_ref_text,
                emotion_audio=str(emo_ref) if emo_ref else None,
                emotion_alpha=prof.emotion_alpha,
                control=effective_control or None,
                cloning_mode=effective_cloning_mode,
                emo_vector=prof.emo_vector,
                cfg_value=prof.cfg_value,
                inference_timesteps=prof.inference_timesteps,
                denoise=prof.denoise,
                use_cn_anchor=effective_cn_anchor,
                **extra,
            )
        except EngineFailure:
            raise
        except Exception as exc:
            raise EngineFailure(str(exc)) from exc
        if not ok or not out_wav.exists():
            logger.warning("TTS failed for %s", item.key)
            return None

        post_start = time.monotonic()
        already_ult_wet = bool(effective_cloning_mode == "ultimate" and ref_spatial.get("is_wet"))
        cast.mix_room(prof, out_wav, ref_wav, fx_to_apply, ref_spatial, already_ult_wet,
                      using_designed, item.voice_type, item.stem)

        if item.kind == "fx":
            remix_ambient_bed(ref_wav, out_wav)

        if prof.loudness_match:
            match_loudness_to_reference(out_wav, ref_wav, clamp_dialogue_band=using_designed)

        if item.trim_tail and not item.splice_tail_from_sec:
            da.trim_silence(out_wav)
        _splice(ref_wav, out_wav, item.splice_prefix_sec, item.splice_tail_from_sec)

        da.save_json(out_wav.with_suffix(".stage.json"), _stage_key(item, item_params, out_wav))
        return hit, post_start - tts_start, time.monotonic() - post_start

    def _process_one_item(get_engine, active_engine_name, item, prof, item_params, ref_wav, auto_en) -> None:
        """One bad line (splice point, missing reference, effect) is reported. The batch goes on."""
        nonlocal generated_count, ref_transcripts_dirty
        try:
            done = _synthesize(get_engine, active_engine_name, item, prof, item_params, ref_wav, auto_en)
        except EngineFailure:
            raise
        except Exception as exc:
            logger.exception("Line failed: %s", item.key)
            fail_line(item, exc)
            return
        if done is None:
            fail_line(item, "TTS 生成失败或近乎静音")
            return
        hit, tts_seconds, post_seconds = done
        batch_to_pack: list[WorkItem] | None = None
        need_flush = False
        with state_lock:
            timing.add(active_engine_name, prof, item.spoken_text, hit, tts_seconds, post_seconds)
            ready[item.key] = item_params
            if item.english_text:
                ref_transcripts[item.key] = item.english_text
                ref_transcripts_dirty = True
            if not output_fuz_path(output_mod_dir, item).exists():
                manifest.record(item.key, item.chinese_text, status="synthesized", params=item_params)
            unpacked_batch.append(item)
            generated_count += 1
            if generated_count % MANIFEST_SAVE_INTERVAL == 0:
                need_flush = True
            if lip_pack_batch_size > 0 and len(unpacked_batch) >= lip_pack_batch_size:
                batch_to_pack = list(unpacked_batch)
                unpacked_batch.clear()
                need_flush = True

        if need_flush:
            flush()
        if on_progress:
            on_progress(item.stem, item.voice_type, item.plugin)
        if batch_to_pack:
            submit_pack_batch(batch_to_pack, notify_phase=False)

    # Reuse warm interactive engine when K==1 and engine+perf match (avoids 15s cold reload)
    reused_cached_engine = False
    engines_pool: dict[str, object] = {}
    extra_workers: list[object] = []

    if num_gpu_workers > 1:
        # Shut down any idle interactive worker before spawning parallel batch workers
        shutdown_cached_engines()
        # Longest-text-first ordering within speakers on a shared dynamic pull queue:
        # eliminates static shard tail-stragglers while preserving speaker locality!
        by_spk_groups: dict[tuple[str, str], list[tuple[WorkItem, VoiceProfile, dict]]] = {}
        for entry in pending_items:
            it = entry[0]
            by_spk_groups.setdefault((it.plugin.lower(), it.voice_type.lower()), []).append(entry)
        ordered_dynamic: list[tuple[WorkItem, VoiceProfile, dict]] = []
        for grp in sorted(by_spk_groups.values(), key=len, reverse=True):
            grp.sort(key=lambda t: (-len(t[0].chinese_text), t[0].stem.lower()))
            ordered_dynamic.extend(grp)

        # Pre-build voice banks once on main thread so workers never race
        for item, prof, _pm in ordered_dynamic:
            get_voice_bank(item, prof)

        # Single shared async reference decoder feeding all GPU workers dynamically
        producer = _ReferenceDecodeProducer(
            [t[0] for t in ordered_dynamic],
            decode_tmp_dir,
            max_ahead=max(8, num_gpu_workers * 4),
            asr_needed_keys=asr_needed_keys,
        )
        item_meta_by_id = {id(it): (pr, pm) for it, pr, pm in ordered_dynamic}
        producer.start()

        logger.info(
            "Launching %d parallel %s GPU workers across %d items (%s MiB free)...",
            num_gpu_workers, engine_name, len(ordered_dynamic), batch_plan["free_mib"],
        )

        work_remaining = {"n": len(ordered_dynamic)}
        returned: list[tuple] = []
        start_errors: list[WorkerStartFailure] = []

        def _pull_next():
            with state_lock:
                if returned:
                    return returned.pop()
                if work_remaining["n"] <= 0:
                    return None
                work_remaining["n"] -= 1
            return producer.next_decoded()

        def _spawn_and_run_worker(worker_idx: int) -> None:
            w_eng = None

            def worker_engine():
                nonlocal w_eng
                if w_eng is None:
                    w_eng = create_engine(engine_name, perf=perf)
                    with state_lock:
                        extra_workers.append(w_eng)
                if not w_eng.is_initialized():
                    # First use, or the worker was stopped after a timeout or crash.
                    try:
                        timing.initialize(w_eng, engine_name)
                    except Exception as exc:
                        raise WorkerStartFailure(str(exc)) from exc
                return w_eng

            try:
                while True:
                    if should_pause and should_pause():
                        break
                    pulled = _pull_next()
                    if pulled is None:
                        break
                    item, ref_wav, decode_ok, auto_en = pulled
                    prof, item_params = item_meta_by_id[id(item)]
                    if not decode_ok or ref_wav is None:
                        fail_line(item, "原声解码失败")
                        continue
                    try:
                        _process_one_item(worker_engine, engine_name, item, prof, item_params, ref_wav, auto_en)
                    except WorkerStartFailure as exc:
                        # Usually not enough VRAM for one more model. Leave the line to the others.
                        logger.warning("GPU worker %d could not start: %s", worker_idx + 1, exc)
                        with state_lock:
                            returned.append(pulled)
                            start_errors.append(exc)
                        ref_wav = None
                        return
                    finally:
                        if ref_wav is not None:
                            ref_wav.unlink(missing_ok=True)
            finally:
                try:
                    if hasattr(w_eng, "shutdown"):
                        w_eng.shutdown()
                except Exception:
                    pass

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=num_gpu_workers) as gpu_pool:
                futs = [gpu_pool.submit(_spawn_and_run_worker, idx) for idx in range(num_gpu_workers)]
                for fut in futs:
                    fut.result()
            if returned and not (should_pause and should_pause()):
                # The others had finished before the line came back. Their VRAM is free now.
                if len(start_errors) < num_gpu_workers:
                    _spawn_and_run_worker(0)
                if returned and not (should_pause and should_pause()):
                    raise start_errors[-1]
        finally:
            producer.stop()
            pack_executor.shutdown(wait=True)
            for w_eng in extra_workers:
                try:
                    if hasattr(w_eng, "shutdown"):
                        w_eng.shutdown()
                except Exception:
                    pass
            shutil.rmtree(decode_tmp_dir, ignore_errors=True)
            shutil.rmtree(output_mod_dir / "_voice_bank_tmp", ignore_errors=True)
            flush()
    else:
        # Single-worker path: reuse warm cached engine if matching real engine & default perf
        can_reuse = (
            engine_name != "mock"
            and not any(resolve_perf(perf).values())
            and engine_name in _cached_engine_by_name
            and _cached_engine_by_name[engine_name].is_initialized()
        )
        if can_reuse:
            shutdown_cached_engines(except_engine=engine_name)
            engines_pool[engine_name] = _cached_engine_by_name[engine_name]
            reused_cached_engine = True
            logger.info("Reusing warm %s worker (0s cold load).", engine_name)
        else:
            shutdown_cached_engines()

        def get_active_engine(target_engine_name: str):
            if not single_engine_homogenous and target_engine_name not in engines_pool:
                for cached in engines_pool.values():
                    if hasattr(cached, "shutdown"):
                        cached.shutdown()
                engines_pool.clear()
            eng = engines_pool.get(target_engine_name)
            if eng is None:
                eng = create_engine(target_engine_name, perf=perf)
                timing.initialize(eng, target_engine_name)
                engines_pool[target_engine_name] = eng
            elif not eng.is_initialized():
                logger.info("Re-initializing %s worker after restart...", target_engine_name)
                timing.initialize(eng, target_engine_name)
            return eng

        producer = _ReferenceDecodeProducer(
            [t[0] for t in pending_items],
            decode_tmp_dir,
            asr_needed_keys=asr_needed_keys,
        )
        if pending_items:
            producer.start()

        try:
            for item, prof, item_params in pending_items:
                if should_pause and should_pause():
                    logger.info("Pause requested — stopping generation loop")
                    break

                _queued_item, ref_wav, decode_ok, auto_en = producer.next_decoded()
                if not decode_ok or ref_wav is None:
                    logger.warning("Failed to decode reference audio: %s", item.source_path)
                    fail_line(item, "原声解码失败")
                    continue
                try:
                    active_engine_name = prof.engine or engine_name
                    _process_one_item(lambda: get_active_engine(active_engine_name), active_engine_name,
                                      item, prof, item_params, ref_wav, auto_en)
                finally:
                    if ref_wav.exists():
                        ref_wav.unlink(missing_ok=True)
        finally:
            producer.stop()
            pack_executor.shutdown(wait=True)
            # Keep primary real engine warm in cache for immediate QA regen / next mod!
            for ename, pooled_eng in list(engines_pool.items()):
                if (
                    ename == engine_name
                    and ename != "mock"
                    and not any(resolve_perf(perf).values())
                    and pooled_eng.is_initialized()
                ):
                    _cached_engine_by_name[ename] = pooled_eng
                else:
                    try:
                        if hasattr(pooled_eng, "shutdown"):
                            pooled_eng.shutdown()
                    except Exception:
                        pass
            engines_pool.clear()
            shutil.rmtree(decode_tmp_dir, ignore_errors=True)
            shutil.rmtree(output_mod_dir / "_voice_bank_tmp", ignore_errors=True)
            flush()

    paused = bool(should_pause and should_pause())

    # Wait for any in-flight async LIP+Pack batches, then pack the final tail
    for fut in pending_pack_futures:
        fut.result()
    if unpacked_batch:
        finish_batch(unpacked_batch, notify=True)
    flush(final=True)

    if on_phase_change:
        on_phase_change("deploy")
    meta_ini = output_mod_dir / "meta.ini"
    meta_ini.write_text(
        META_INI_TEMPLATE.format(version=datetime.now().strftime("%Y.%m.%d")),
        encoding="utf-8",
    )

    if not paused and not failed_pack and not skipped_error and not any(wav_root.rglob("*.stage.json")):
        shutil.rmtree(wav_root, ignore_errors=True)

    return {
        "generated": len(delivered) - len(recovered),
        "synthesized": generated_count,
        "verified_keys": delivered,
        "pack_failed": failed_pack,
        "errors": line_errors[:50],
        "skipped_error": skipped_error + len(failed_pack),
        "skipped_existing": skipped_existing,
        "recovered": len(recovered),
        "paused": paused,
        "gpu_workers": num_gpu_workers,
        "batch_plan": batch_plan,
        "performance": timing.finish(learn=not (paused or skipped_error or failed_pack or recovered)),
    }


# ---------------------------------------------------------------------------
# Single-file regeneration, Profile Auditioning, QA Inspection & Archive Export
# ---------------------------------------------------------------------------

_cached_engine_by_name: dict[str, object] = {}


def shutdown_cached_engines(except_engine: str | None = None) -> None:
    """Shut down cached interactive TTS workers to prevent VRAM contention or orphan processes."""
    for name in list(_cached_engine_by_name.keys()):
        if except_engine and name == except_engine:
            continue
        eng = _cached_engine_by_name.pop(name, None)
        if eng is not None and hasattr(eng, "shutdown"):
            try:
                eng.shutdown()
            except Exception:
                pass


import atexit as _atexit
_atexit.register(shutdown_cached_engines)


def _get_engine(engine_name: str = DEFAULT_ENGINE):
    # Ensure at most ONE interactive engine occupies GPU VRAM at a time when switching models
    shutdown_cached_engines(except_engine=engine_name)
    eng = _cached_engine_by_name.get(engine_name)
    if eng is None or not eng.is_initialized():
        logger.info("Loading TTS engine %r for interactive synthesis...", engine_name)
        eng = create_engine(engine_name)
        eng.initialize()
        _cached_engine_by_name[engine_name] = eng
    return eng


def _resolve_single_line_english(
    output_mod_dir: Path,
    plugin: str,
    voice_type: str,
    stem: str,
    ref_wav: Path | None = None,
    *,
    allow_whisper_fallback: bool = True,
) -> str | None:
    """Resolve original English transcript for a single line using native game files first
    (ESP / BSA `.ilstrings` / DSD / disabled or backup ESPs / downloads `.zip` / sidecar CSV),
    relegating CPU Whisper ASR strictly to last-resort fallback when no game file has English text!
    """
    item_key = make_voice_key(plugin, voice_type, stem)
    cached_tr = load_ref_transcripts(output_mod_dir)
    if item_key in cached_tr and cached_tr[item_key]:
        return cached_tr[item_key]

    inferred_mo2 = output_mod_dir.parent.parent if output_mod_dir.parent.name.lower() == "mods" else None
    rel_voice = Path("sound/voice") / (plugin or "_root") / (voice_type or "_default") / f"{stem}.wav"
    cov = resolve_output_voices_coverage(inferred_mo2, None, [rel_voice])
    native_en = cov.get_english(stem, plugin=plugin, voice_type=voice_type) if cov else None
    if native_en:
        cached_tr[item_key] = native_en
        save_ref_transcripts(output_mod_dir, cached_tr)
        return native_en

    if allow_whisper_fallback and ref_wav is not None and ref_wav.is_file():
        asr_en = _transcribe_english_ref_cpu(ref_wav)
        if asr_en:
            cached_tr[item_key] = asr_en
            save_ref_transcripts(output_mod_dir, cached_tr)
            return asr_en
    return None


def regenerate_single_file(
    *,
    stem: str,
    voice_type: str,
    plugin: str,
    source_path: Path,
    new_text: str,
    output_mod_dir: Path,
    engine_name: str = DEFAULT_ENGINE,
    profile_override: VoiceProfile | None = None,
    splice_prefix_sec: float | None = None,
    splice_tail_from_sec: float | None = None,
    take_dir: Path | None = None,
    acting_slot: str | None = None,
    trim_tail: bool | None = None,
    style_override: str | None = ...,  # type: ignore[assignment]
) -> Path:
    """Regenerate one voice file with updated Chinese text, splice, and/or style override."""
    for part in (plugin, voice_type, stem):
        check_path_part(part)
    output_mod_dir = Path(output_mod_dir)
    source_path = Path(source_path)
    if not source_path.exists():
        raise FileNotFoundError(f"Source audio missing: {source_path}")

    profile_store = VoiceProfileStore.load(output_mod_dir)
    prof = profile_override or profile_store.resolve(plugin, voice_type)
    active_engine = prof.engine or engine_name
    engine = _get_engine(active_engine)

    item_key = make_voice_key(plugin, voice_type, stem)
    if acting_slot is None:
        acting_slot = da.read_json(output_mod_dir / cast.EMOTIONS).get(item_key, "")
    existing_styles = load_style_overrides(output_mod_dir)
    eff_line_style = (
        existing_styles.get(item_key)
        if style_override is Ellipsis
        else style_override
    )
    effective_control = eff_line_style if eff_line_style is not None else prof.control

    cleaned_cn, _notes, is_pure_action = extract_stage_directions(new_text)
    spoken_text = apply_tts_text_overrides(
        cleaned_cn if (cleaned_cn and not is_pure_action) else new_text,
        profile_store.pronunciation_overrides,
    )

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        voice_root = tmp / "sound" / "voice"
        safe_plugin = plugin or "_root"
        safe_vt = voice_type or "_default"
        wav_dir = voice_root / safe_plugin / safe_vt
        wav_dir.mkdir(parents=True, exist_ok=True)

        ref_wav = tmp / f"{stem}_ref.wav"
        if not convert_audio_to_wav(source_path, ref_wav, temp_dir=tmp):
            raise RuntimeError(f"Failed to decode reference audio: {source_path}")

        bank_path: Path | None = None
        if prof.reference_mode in ("auto", "voice_bank"):
            clean_vt_file = re.sub(r'[<>:"/\\|?*]', "_", safe_vt)
            existing_bank = output_mod_dir / "_voice_bank" / safe_plugin / f"{clean_vt_file}.wav"
            if existing_bank.exists():
                bank_path = existing_bank
        timbre_ref, emo_ref = _select_reference_for_line(
            prof, active_engine, ref_wav, bank_path
        )

        designed_wav, designed_meta = _resolve_designed_voice_entry(prof)
        using_designed = designed_wav is not None and timbre_ref == designed_wav
        if using_designed and eff_line_style is None and not prof.control and designed_meta:
            effective_control = designed_meta.recommended_control

        spd = (
            calculate_dynamic_speed(spoken_text, get_audio_duration(ref_wav))
            if prof.speed_mode == "dynamic"
            else prof.speed
        )

        fx_to_apply = (
            detect_voicetype_fx_preset(voice_type, stem)
            if prof.fx_preset == "auto"
            else (
                designed_meta.recommended_fx
                if (using_designed and designed_meta and prof.fx_preset in ("", "none"))
                else prof.fx_preset
            )
        )
        ref_spatial = (
            {"is_wet": False, "has_ambient_drone": False}
            if using_designed
            else analyze_spatial_acoustics(ref_wav)
        )

        allow_regen_ult = (
            not using_designed
            and active_engine == "voxcpm"
            and ref_spatial.get("has_ambient_drone")
            and _allows_auto_drone_ultimate(prof, effective_control)
        )
        eff_ref_text: str | None = (
            None
            if using_designed or prof.acting_refs.get("base") or prof.custom_ref_path or acting_slot
            else _resolve_single_line_english(
                output_mod_dir,
                plugin,
                voice_type,
                stem,
                ref_wav,
                allow_whisper_fallback=bool(prof.cloning_mode == "ultimate" or allow_regen_ult),
            )
        )
        eff_cloning_mode = "controllable" if using_designed else prof.cloning_mode
        eff_timbre_ref = timbre_ref
        if allow_regen_ult and eff_ref_text:
            eff_cloning_mode = "ultimate"
            eff_timbre_ref = ref_wav

        is_wet_or_fx = bool(
            ref_spatial.get("is_wet")
            or (fx_to_apply and fx_to_apply != "none")
            or detect_voicetype_fx_preset(voice_type, stem) != "none"
        )
        eff_cn_anchor = bool(not using_designed and prof.use_cn_anchor and not is_wet_or_fx)

        out_wav = wav_dir / f"{stem}.wav"
        eff_timbre_ref, emo_ref, eff_cloning_mode, eff_ref_text, effective_control, eff_cn_anchor = cast.direct(
            prof, active_engine, acting_slot, eff_timbre_ref, emo_ref, eff_cloning_mode,
            eff_ref_text, effective_control, eff_cn_anchor, neutral=eff_line_style == "")
        ok = engine.generate(
            reference_audio=str(eff_timbre_ref),
            text=spoken_text,
            output_path=str(out_wav),
            speed=spd,
            ref_text=eff_ref_text,
            emotion_audio=str(emo_ref) if emo_ref else None,
            emotion_alpha=prof.emotion_alpha,
            control=effective_control or None,
            cloning_mode=eff_cloning_mode,
            emo_vector=prof.emo_vector,
            cfg_value=prof.cfg_value,
            inference_timesteps=prof.inference_timesteps,
            denoise=prof.denoise,
            use_cn_anchor=eff_cn_anchor,
        )
        if not ok or not out_wav.exists():
            detail = getattr(engine, "last_error", "") or "unknown error"
            raise RuntimeError(f"TTS generation failed ({active_engine}): {detail}")

        already_ult_wet = bool(eff_cloning_mode == "ultimate" and ref_spatial.get("is_wet"))
        cast.mix_room(prof, out_wav, ref_wav, fx_to_apply, ref_spatial, already_ult_wet,
                      using_designed, voice_type, stem)

        if prof.loudness_match:
            match_loudness_to_reference(out_wav, ref_wav, clamp_dialogue_band=using_designed)

        splices = load_splice_overrides(output_mod_dir)
        eff_splice = (
            splice_prefix_sec
            if splice_prefix_sec is not None
            else splices.get(make_voice_key(plugin, voice_type, stem), 0.0)
        )


        tail_splices = load_splice_tail_overrides(output_mod_dir)
        eff_tail_splice = (
            splice_tail_from_sec
            if splice_tail_from_sec is not None
            else tail_splices.get(make_voice_key(plugin, voice_type, stem), 0.0)
        )
        if trim_tail is None:
            trim_tail = da.read_json(output_mod_dir/da.TRIMS).get(item_key, False)
        if trim_tail and not eff_tail_splice:
            da.trim_silence(out_wav)
        _splice(ref_wav, out_wav, eff_splice, eff_tail_splice)

        csv_rows = [{
            "State": "",
            "Plugin": safe_plugin,
            "File Name": f"{stem}.wav",
            "Voice Type": safe_vt,
            "Dialogue 1": "",
            "Dialogue 2": get_skyrim_pinyin(spoken_text),
        }]
        run_runalip(
            csv_rows=csv_rows,
            src_voice_root=str(voice_root),
            label=f"regen_{stem}",
        )
        lip_path = out_wav.with_suffix(".lip")
        final_fuz = output_mod_dir / "sound" / "voice" / plugin / voice_type / f"{stem}.fuz"
        if take_dir is not None:
            final_fuz = Path(take_dir) / "voice.fuz"
        da.publish_checked(out_wav, final_fuz, lip_path, process_single_file)

    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    logical_text = cleaned_cn if cleaned_cn and not is_pure_action else new_text
    params = _manifest_params(active_engine, None, prof, eff_line_style, eff_splice, eff_tail_splice)
    params["inputs"] = speedlog.inputs(source_path, prof, speedlog.model_id(active_engine), designed_wav)
    params["manual"] = True
    if trim_tail:
        params["trim_tail"] = True
    if acting_slot:
        params["acting"] = [acting_slot, prof.acting_refs[acting_slot]["sha"]]
    if spoken_text != logical_text:
        params["spoken_text"] = spoken_text
    if take_dir is not None:
        staged = GenerationManifest(manifest_path=Path(take_dir)/"unused.json")
        staged.record(item_key, logical_text, params=params)
        da.save_json(Path(take_dir)/"entry.json", staged.entry(item_key))
        return final_fuz
    save_text_override(output_mod_dir, stem, new_text, plugin=plugin, voice_type=voice_type)
    if splice_prefix_sec is not None:
        save_splice_override(output_mod_dir, plugin, voice_type, stem, splice_prefix_sec)
    if splice_tail_from_sec is not None:
        save_splice_tail_override(output_mod_dir, plugin, voice_type, stem, splice_tail_from_sec)
    if style_override is not Ellipsis:
        save_style_override(output_mod_dir, plugin, voice_type, stem, style_override)

    manifest.record(item_key, logical_text, params=params)
    manifest.save()
    return final_fuz


AUDITION_HISTORY_MAX_PER_SPEAKER = 25


def _audition_history_file(audition_dir: Path) -> Path:
    return Path(audition_dir) / "audition_history.json"


def _read_raw_audition_history(audition_dir: Path) -> list[dict]:
    path = _audition_history_file(audition_dir)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_raw_audition_history(audition_dir: Path, records: list[dict]) -> None:
    path = _audition_history_file(audition_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def load_audition_history(
    audition_dir: Path | None = None,
    plugin: str = "",
    voice_type: str = "",
) -> list[dict]:
    """Return existing audition take records (newest first) whose WAV files still exist."""
    aud_dir = Path(audition_dir or (PROJECT_ROOT / "Temp" / "audition"))
    raw = _read_raw_audition_history(aud_dir)
    p_low = plugin.strip().lower()
    vt_low = voice_type.strip().lower()

    valid: list[dict] = []
    for rec in raw:
        gen_p = rec.get("generated_wav") or ""
        if not gen_p or not Path(gen_p).is_file():
            continue
        if p_low and (rec.get("plugin") or "").strip().lower() != p_low:
            continue
        if vt_low and (rec.get("voice_type") or "").strip().lower() != vt_low:
            continue
        valid.append(rec)
    return list(reversed(valid))


def delete_audition_history(
    audition_dir: Path | None = None,
    *,
    plugin: str = "",
    voice_type: str = "",
    take_id: str = "",
) -> int:
    """Remove a single `take_id` or all takes for `(plugin, voice_type)` and unlink temp WAVs."""
    aud_dir = Path(audition_dir or (PROJECT_ROOT / "Temp" / "audition"))
    raw = _read_raw_audition_history(aud_dir)
    p_low = plugin.strip().lower()
    vt_low = voice_type.strip().lower()

    kept: list[dict] = []
    removed: list[dict] = []
    for rec in raw:
        match = False
        if take_id:
            match = rec.get("take_id") == take_id
        elif p_low or vt_low:
            match = (
                (not p_low or (rec.get("plugin") or "").strip().lower() == p_low)
                and (not vt_low or (rec.get("voice_type") or "").strip().lower() == vt_low)
            )
        else:
            match = True
        if match:
            removed.append(rec)
        else:
            kept.append(rec)

    still_used = {r.get("generated_wav") for r in kept}
    for rec in removed:
        gen_p = rec.get("generated_wav")
        if gen_p and gen_p not in still_used:
            try:
                Path(gen_p).unlink(missing_ok=True)
            except OSError:
                pass

    _write_raw_audition_history(aud_dir, kept)
    return len(removed)


def _record_audition_take(audition_dir: Path, take: dict) -> dict:
    raw = [
        r for r in _read_raw_audition_history(audition_dir)
        if r.get("generated_wav") and Path(r["generated_wav"]).is_file()
    ]
    p_low = (take.get("plugin") or "").strip().lower()
    vt_low = (take.get("voice_type") or "").strip().lower()
    same_spk = [
        r for r in raw
        if (r.get("plugin") or "").strip().lower() == p_low
        and (r.get("voice_type") or "").strip().lower() == vt_low
    ]
    next_seq = max((int(r.get("seq") or 0) for r in same_spk), default=0) + 1
    take["seq"] = next_seq
    raw.append(take)

    # Prune oldest takes for this speaker if exceeding AUDITION_HISTORY_MAX_PER_SPEAKER
    spk_indices = [
        idx for idx, r in enumerate(raw)
        if (r.get("plugin") or "").strip().lower() == p_low
        and (r.get("voice_type") or "").strip().lower() == vt_low
    ]
    if len(spk_indices) > AUDITION_HISTORY_MAX_PER_SPEAKER:
        drop_set = set(spk_indices[: len(spk_indices) - AUDITION_HISTORY_MAX_PER_SPEAKER])
        pruned: list[dict] = []
        for idx, r in enumerate(raw):
            if idx in drop_set:
                try:
                    Path(r["generated_wav"]).unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                pruned.append(r)
        raw = pruned

    _write_raw_audition_history(audition_dir, raw)
    return take


def audition_voice_profile(
    *,
    source_path: Path,
    text: str,
    plugin: str,
    voice_type: str,
    output_mod_dir: Path,
    profile: VoiceProfile,
    engine_name: str = DEFAULT_ENGINE,
    candidate_sources: list[Path] | None = None,
    audition_dir: Path | None = None,
    tag: str = "trial",
) -> dict:
    """Synthesize an audition WAV (without overwriting game `.fuz` files) for A/B
    listening in the Web UI Voice Lab or Antigravity Gemini `read_file` loop.
    """
    aud_dir = Path(audition_dir or (PROJECT_ROOT / "Temp" / "audition"))
    aud_dir.mkdir(parents=True, exist_ok=True)

    safe_tag = re.sub(r"[^A-Za-z0-9_\-]", "_", tag)[:40]
    orig_wav = aud_dir / f"{source_path.stem}_orig.wav"
    gen_wav = aud_dir / f"{source_path.stem}_{safe_tag}.wav"
    if gen_wav.exists():
        ms_suffix = int(datetime.now().timestamp() * 1000) % 10000000
        gen_wav = aud_dir / f"{source_path.stem}_{safe_tag}_{ms_suffix}.wav"

    if not convert_audio_to_wav(source_path, orig_wav, temp_dir=aud_dir):
        raise RuntimeError(f"Cannot decode reference audio: {source_path}")

    active_engine = profile.engine or engine_name
    eng = _get_engine(active_engine)

    bank_path: Path | None = None
    if profile.reference_mode in ("auto", "voice_bank") and candidate_sources:
        bank_path = build_or_get_mo2_voice_bank(
            candidate_sources, plugin, voice_type, output_mod_dir,
            custom_stems=profile.custom_bank_stems or None,
        )
    timbre_ref, emo_ref = _select_reference_for_line(
        profile, active_engine, orig_wav, bank_path
    )

    cleaned_cn, _notes, is_pure = extract_stage_directions(text)
    spoken = cleaned_cn if (cleaned_cn and not is_pure) else text
    orig_stats = analyze_wav_acoustics(orig_wav)
    spd = (
        calculate_dynamic_speed(spoken, orig_stats["duration"] if orig_stats else None)
        if profile.speed_mode == "dynamic"
        else profile.speed
    )

    designed_wav, designed_meta = _resolve_designed_voice_entry(profile)
    using_designed = designed_wav is not None and timbre_ref == designed_wav
    eff_aud_ctrl = profile.control or (designed_meta.recommended_control if (using_designed and designed_meta) else "")

    fx_to_apply = (
        detect_voicetype_fx_preset(voice_type, source_path.stem)
        if profile.fx_preset == "auto"
        else (
            designed_meta.recommended_fx
            if (using_designed and designed_meta and profile.fx_preset in ("", "none"))
            else profile.fx_preset
        )
    )
    ref_spatial = (
        {"is_wet": False, "has_ambient_drone": False}
        if using_designed
        else analyze_spatial_acoustics(orig_wav)
    )

    allow_aud_ult = (
        not using_designed
        and active_engine == "voxcpm"
        and ref_spatial.get("has_ambient_drone")
        and _allows_auto_drone_ultimate(profile, eff_aud_ctrl)
    )
    aud_ref_text: str | None = (
        None
        if using_designed
        else _resolve_single_line_english(
            output_mod_dir,
            plugin,
            voice_type,
            source_path.stem,
            orig_wav,
            allow_whisper_fallback=bool(profile.cloning_mode == "ultimate" or allow_aud_ult),
        )
    )
    eff_cloning_mode = "controllable" if using_designed else profile.cloning_mode
    eff_timbre_ref = timbre_ref
    if allow_aud_ult and aud_ref_text:
        eff_cloning_mode = "ultimate"
        eff_timbre_ref = orig_wav

    is_wet_or_fx = bool(
        ref_spatial.get("is_wet")
        or (fx_to_apply and fx_to_apply != "none")
        or detect_voicetype_fx_preset(voice_type, source_path.stem) != "none"
    )
    eff_cn_anchor = bool(not using_designed and profile.use_cn_anchor and not is_wet_or_fx)

    eff_timbre_ref, emo_ref, eff_cloning_mode, aud_ref_text, eff_aud_ctrl, eff_cn_anchor = cast.direct(
        profile, active_engine, "", eff_timbre_ref, emo_ref, eff_cloning_mode, aud_ref_text,
        eff_aud_ctrl, eff_cn_anchor)
    ok = eng.generate(
        reference_audio=str(eff_timbre_ref),
        text=spoken,
        output_path=str(gen_wav),
        speed=spd,
        ref_text=aud_ref_text,
        emotion_audio=str(emo_ref) if emo_ref else None,
        emotion_alpha=profile.emotion_alpha,
        control=eff_aud_ctrl or None,
        cloning_mode=eff_cloning_mode,
        emo_vector=profile.emo_vector,
        cfg_value=profile.cfg_value,
        inference_timesteps=profile.inference_timesteps,
        denoise=profile.denoise,
        use_cn_anchor=eff_cn_anchor,
    )
    if not ok or not gen_wav.exists():
        detail = getattr(eng, "last_error", "") or "unknown error"
        raise RuntimeError(f"Audition synthesis failed ({active_engine}): {detail}")

    already_ult_wet = bool(eff_cloning_mode == "ultimate" and ref_spatial.get("is_wet"))
    cast.mix_room(profile, gen_wav, orig_wav, fx_to_apply, ref_spatial, already_ult_wet,
                  using_designed, voice_type, source_path.stem)
    if profile.loudness_match:
        match_loudness_to_reference(gen_wav, orig_wav, clamp_dialogue_band=using_designed)

    gen_stats = analyze_wav_acoustics(gen_wav)
    now = datetime.now()
    take_record = _record_audition_take(
        aud_dir,
        {
            "take_id": f"take_{int(now.timestamp() * 1000)}_{os.getpid()}",
            "created_at": now.strftime("%H:%M:%S"),
            "plugin": plugin,
            "voice_type": voice_type,
            "stem": source_path.stem,
            "source_path": str(source_path),
            "text": text,
            "engine": active_engine,
            "fx_applied": fx_to_apply if (fx_to_apply and fx_to_apply != "none") else "none",
            "profile": profile.to_dict(),
            "original_wav": str(orig_wav),
            "generated_wav": str(gen_wav),
            "original_stats": orig_stats,
            "generated_stats": gen_stats,
        },
    )
    return {
        "ok": True,
        "engine": active_engine,
        "original_wav": str(orig_wav),
        "generated_wav": str(gen_wav),
        "timbre_reference": str(timbre_ref),
        "original_stats": orig_stats,
        "generated_stats": gen_stats,
        "take": take_record,
    }


def installed_files(voice_root: Path, keys) -> list[Path] | None:
    """Locate a few voice files without listing the whole mod. None means list it instead."""
    if len(keys) > 200:
        return None
    root = Path(voice_root).resolve()
    found = []
    for key in keys:
        plugin, vt, stem = split_voice_key(key)
        path = (root / plugin / vt / f"{stem}.fuz").resolve()  # also restores the real letter case
        if not (plugin and vt and path.is_file() and path.is_relative_to(root)):
            return None
        found.append(Path(voice_root) / path.relative_to(root))
    return found


def inspect_output_qa(
    output_mod_dir: Path,
    coverage: CSVCoverageIndex | None = None,
    *,
    mo2_path: Path | str | None = None,
    csv_path: Path | str | None = None,
    decode_audio_stats: bool = False,
    transcribe: bool = False,
    asr_device: str = "auto",
    check_speakers: bool = False,
    progress=None,
    limit: int = 200,
    plugins: list[str] | None = None,
    voice_types: list[str] | None = None,
    allowed_keys: set[str] | None = None,
) -> list[dict]:
    """Scan generated `.fuz` files and compute fast QA suspicion scores so human
    users and Antigravity can focus immediately on the worst 1-3% outliers.
    """
    output_mod_dir = Path(output_mod_dir)
    voice_root = output_mod_dir / "sound" / "voice"
    if not voice_root.exists():
        return []

    plugin_filter = {p.strip().lower() for p in plugins if p and p.strip()} if plugins else None
    vt_bare, vt_scoped = normalize_voicetype_filters(voice_types)
    norm_keys = {k.lower() for k in allowed_keys} if allowed_keys is not None else None

    source_map = load_source_map(output_mod_dir)
    text_overrides = load_text_overrides(output_mod_dir)
    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")

    fuz_entries: list[tuple[Path, Path, str, str, str, str]] = []
    needs_coverage = False
    chosen = installed_files(voice_root, norm_keys) if norm_keys else None
    for fuz_path in voice_root.rglob("*.fuz") if chosen is None else chosen:
        rel = fuz_path.relative_to(voice_root)
        if len(rel.parts) < 3:
            continue
        plugin, vt = rel.parts[0], rel.parts[1]
        stem = fuz_path.stem
        key = make_voice_key(plugin, vt, stem)
        if not matches_voice_entry_filter(
            plugin, vt, key,
            plugin_filter=plugin_filter,
            vt_bare_filter=vt_bare,
            vt_scoped_filter=vt_scoped,
            allowed_keys=norm_keys,
        ):
            continue
        fuz_entries.append((fuz_path, rel, plugin, vt, stem, key))
        if (
            coverage is None
            and _lookup_3tuple_or_stem(text_overrides, plugin, vt, stem) is None
            and not manifest.get_text(key)
        ):
            needs_coverage = True

    if coverage is None and needs_coverage:
        inferred_mo2 = mo2_path
        if inferred_mo2 is None and output_mod_dir.parent.name.lower() == "mods":
            inferred_mo2 = output_mod_dir.parent.parent
        coverage = resolve_output_voices_coverage(
            inferred_mo2,
            csv_path,
            [Path("sound/voice") / rel for _, rel, _, _, _, _ in fuz_entries],
        )

    results: list[dict] = []
    backfilled_any = False

    from contextlib import ExitStack
    profiles = VoiceProfileStore.load(output_mod_dir)
    originals = da.read_json(output_mod_dir / "original_subtitles.json")
    prefix, suffix = load_splice_overrides(output_mod_dir), load_splice_tail_overrides(output_mod_dir)
    styles = load_style_overrides(output_mod_dir)
    transcripts = load_ref_transcripts(output_mod_dir)
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        recognizer = None
        if transcribe and fuz_entries:
            recognizer = da.LocalASR(asr_device)
            stack.callback(recognizer.close)
        for fuz_path, _rel, plugin, vt, stem, key in fuz_entries:
            orig_path_str = resolve_source_path(source_map, plugin, vt, stem)
            override_val = _lookup_3tuple_or_stem(text_overrides, plugin, vt, stem)
            manifest_val = manifest.get_text(key)
            cov_val = (
                coverage.get_chinese(stem, plugin=plugin, voice_type=vt)
                if (coverage and not override_val and not manifest_val)
                else None
            )
            if cov_val and not manifest_val:
                if manifest.backfill_text(key, cov_val):
                    backfilled_any = True
            cn_text = override_val or manifest_val or cov_val or ""

            fuz_size = fuz_path.stat().st_size
            fuz_hdr = inspect_fuz_header(fuz_path)
            gen_dur = fast_audio_duration_seconds(fuz_path)
            orig_dur = (
                fast_audio_duration_seconds(orig_path_str)
                if (orig_path_str and Path(orig_path_str).exists())
                else None
            )
            flags: list[str] = []
            suspicion = 0.0

            if not fuz_hdr["valid_fuz"]:
                flags.append("corrupt_fuz_header")
                suspicion += 60.0
            elif not fuz_hdr["has_lip"]:
                flags.append("missing_lip_sync")
                suspicion += 35.0
            if fuz_size < 900 or (gen_dur is not None and gen_dur < 0.22):
                flags.append("tiny_fuz_size")
                suspicion += 50.0
            if gen_dur is not None and orig_dur is not None and orig_dur >= 1.0:
                ratio = gen_dur / orig_dur
                if ratio > 2.8 or ratio < 0.25:
                    flags.append(f"duration_ratio_{ratio:.2f}x")
                    suspicion += min(40.0, abs(ratio - 1.0) * 15.0)
            if "(" in cn_text or "（" in cn_text or "*" in cn_text:
                flags.append("has_stage_brackets")
                suspicion += 10.0

            acoustics = None
            if decode_audio_stats or transcribe:
                dec_wav = tmp / "current.wav"
                if convert_audio_to_wav(fuz_path, dec_wav, temp_dir=tmp):
                    acoustics = analyze_wav_acoustics(dec_wav)
                    if acoustics:
                        if acoustics["active_rms"] < 220:
                            flags.append("near_silent_output")
                            suspicion += 60.0
                        if acoustics["clipping_ratio"] > 0.01:
                            flags.append("clipped_output")
                            suspicion += 30.0
                else:
                    flags.append("decode_failed")
                    suspicion += 60

            cleaned, _, _ = extract_stage_directions(cn_text)
            spoken = apply_tts_text_overrides(cleaned or cn_text, profiles.pronunciation_overrides)
            row = {
                "source_path": str(fuz_path),
                "spoken_text": spoken,
                "subtitle": originals.get(key, manifest_val or cn_text),
                "english_text": transcripts.get(key, ""),
                "has_override": override_val is not None or key in styles or key in prefix or key in suffix,
                "style_override": styles.get(key),
                "splice_prefix_sec": prefix.get(key, 0.0),
                "splice_tail_from_sec": suffix.get(key, 0.0),
                "qa_flags": flags,
                "key": key,
                "plugin": plugin,
                "voice_type": vt,
                "stem": stem,
                "chinese_text": cn_text,
                "fuz_path": str(fuz_path),
                "original_path": orig_path_str,
                "fuz_bytes": fuz_size,
                "has_lip": fuz_hdr["has_lip"],
                "lip_bytes": fuz_hdr["lip_bytes"],
                "gen_duration": gen_dur,
                "orig_duration": orig_dur,
                "suspicion_score": round(suspicion, 1),
                "flags": flags,
                "acoustics": acoustics,
            }
            if decode_audio_stats or transcribe:
                if "decode_failed" not in flags:
                    names = ["天际", "莫拉格", "波耶西亚", "信标", "海尔吉", "龙裔", "阿祖拉",
                             "湮灭", "河木镇", *profiles.pronunciation_overrides.values()]
                    da.analyse_line(dec_wav, row, recognizer, names)
                dec_wav.unlink(missing_ok=True)
            results.append(row)
            if progress:
                progress(len(results), len(fuz_entries))

    if backfilled_any:
        manifest.save()

    if check_speakers:
        cast.audit_voices(output_mod_dir, results, progress)
    results.sort(key=lambda r: (-r["suspicion_score"], r["plugin"], r["voice_type"], r["stem"]))
    return results[:limit] if limit > 0 else results


def repair_missing_fuz_lips(
    output_mod_dir: Path,
    *,
    mo2_path: Path | str | None = None,
    csv_path: Path | str | None = None,
    plugins: list[str] | None = None,
    voice_types: list[str] | None = None,
    allowed_keys: set[str] | None = None,
) -> dict:
    """Losslessly generate and mux missing FaceFX `.lip` mouth-movement data into
    existing `.fuz` files (`lip_bytes == 0`) WITHOUT re-running TTS or re-encoding XWMA.

    Essential when synthesis ran in an environment where 32-bit `FaceFXWrapper.exe`
    could not spawn (e.g. Windows AppContainer `WinError 623`) or after an edited text
    lip-sync pass.
    """
    output_mod_dir = Path(output_mod_dir)
    voice_root = output_mod_dir / "sound" / "voice"
    if not voice_root.is_dir():
        return {"ok": True, "scanned": 0, "missing_before": 0, "repaired": 0, "still_missing": 0}

    plugin_filter = {p.strip().lower() for p in plugins if p and p.strip()} if plugins else None
    vt_bare, vt_scoped = normalize_voicetype_filters(voice_types)
    norm_keys = {k.lower() for k in allowed_keys} if allowed_keys is not None else None

    text_overrides = load_text_overrides(output_mod_dir)
    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    profile_store = VoiceProfileStore.load(output_mod_dir)

    missing_entries: list[tuple[Path, Path, str, str, str, str]] = []
    scanned = 0
    needs_cov = False
    for fuz_path in sorted(voice_root.rglob("*.fuz")):
        rel = fuz_path.relative_to(voice_root)
        if len(rel.parts) < 3:
            continue
        plugin, vt, stem = rel.parts[0], rel.parts[1], fuz_path.stem
        key = make_voice_key(plugin, vt, stem)
        if not matches_voice_entry_filter(
            plugin, vt, key,
            plugin_filter=plugin_filter,
            vt_bare_filter=vt_bare,
            vt_scoped_filter=vt_scoped,
            allowed_keys=norm_keys,
        ):
            continue
        scanned += 1
        hdr = inspect_fuz_header(fuz_path)
        if not hdr["valid_fuz"] or hdr["has_lip"]:
            continue
        missing_entries.append((fuz_path, rel, plugin, vt, stem, key))
        if _lookup_3tuple_or_stem(text_overrides, plugin, vt, stem) is None and not manifest.get_text(key):
            needs_cov = True

    if not missing_entries:
        return {"ok": True, "scanned": scanned, "missing_before": 0, "repaired": 0, "still_missing": 0}

    coverage: CSVCoverageIndex | None = None
    if needs_cov:
        inferred_mo2 = mo2_path
        if inferred_mo2 is None and output_mod_dir.parent.name.lower() == "mods":
            inferred_mo2 = output_mod_dir.parent.parent
        coverage = resolve_output_voices_coverage(
            inferred_mo2,
            csv_path,
            [Path("sound/voice") / rel for _, rel, _, _, _, _ in missing_entries],
        )

    repaired = 0
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        tmp_voice_root = tmp / "sound" / "voice"

        def _decode_job(entry: tuple[Path, Path, str, str, str, str]) -> tuple[Path, Path, dict] | None:
            fuz_p, _rel, plg, vt, stm, key = entry
            raw_txt = (
                _lookup_3tuple_or_stem(text_overrides, plg, vt, stm)
                or manifest.get_text(key)
                or (coverage.get_chinese(stm, plugin=plg, voice_type=vt) if coverage else "")
                or ""
            )
            cleaned, _notes, is_pure = extract_stage_directions(raw_txt)
            spoken = apply_tts_text_overrides(
                cleaned if (cleaned and not is_pure) else raw_txt,
                profile_store.pronunciation_overrides,
            )
            pinyin = get_skyrim_pinyin(spoken) or "a"
            wav_dst = tmp_voice_root / plg / vt / f"{stm}.wav"
            wav_dst.parent.mkdir(parents=True, exist_ok=True)
            if not convert_audio_to_wav(fuz_p, wav_dst, temp_dir=tmp, sample_rate=44100):
                return None
            row = {
                "State": "",
                "Plugin": plg,
                "File Name": f"{stm}.wav",
                "Voice Type": vt,
                "Dialogue 1": "",
                "Dialogue 2": pinyin,
            }
            return (fuz_p, wav_dst, row)

        max_w = min(12, max(2, os.cpu_count() or 4))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
            decoded_jobs = [r for r in pool.map(_decode_job, missing_entries) if r is not None]

        if decoded_jobs:
            # Batch Runalip by 250 items per invocation for reliability
            for start in range(0, len(decoded_jobs), 250):
                chunk = decoded_jobs[start: start + 250]
                run_runalip(
                    csv_rows=[job[2] for job in chunk],
                    src_voice_root=str(tmp_voice_root),
                    label=f"repair_lips_{start}",
                )

            for fuz_p, wav_dst, _row in decoded_jobs:
                lip_p = wav_dst.with_suffix(".lip")
                if not lip_p.is_file():
                    continue
                lip_bytes = lip_p.read_bytes()
                if not lip_bytes:
                    continue
                raw_fuz = fuz_p.read_bytes()
                if len(raw_fuz) < 12 or raw_fuz[:4] != b"FUZE":
                    continue
                _ver, old_lip_len = struct.unpack("<II", raw_fuz[4:12])
                xwm_bytes = raw_fuz[12 + old_lip_len:]
                if not xwm_bytes:
                    continue
                new_blob = struct.pack("<4sII", b"FUZE", 1, len(lip_bytes)) + lip_bytes + xwm_bytes
                tmp_fuz = fuz_p.with_suffix(".fuz.tmp")
                tmp_fuz.write_bytes(new_blob)
                tmp_fuz.replace(fuz_p)
                repaired += 1

    still_missing = len(missing_entries) - repaired
    return {
        "ok": still_missing == 0,
        "scanned": scanned,
        "missing_before": len(missing_entries),
        "repaired": repaired,
        "still_missing": still_missing,
    }


def pack_output_archive(
    output_mod_dir: Path,
    archive_path: Path | None = None,
    *,
    plugins: list[str] | None = None,
    voice_types: list[str] | None = None,
    allowed_keys: set[str] | None = None,
    accept: Callable[[str, Path], bool] | None = None,
) -> Path:
    """Package generated voice files from `output_mod_dir` into a `.7z` or `.zip` release.

    `accept` sees each copied file, so a check on it holds for exactly the bytes that ship.
    """
    output_mod_dir = Path(output_mod_dir)
    if not output_mod_dir.exists():
        raise FileNotFoundError(f"Output directory does not exist: {output_mod_dir}")

    if archive_path is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        archive_path = PROJECT_ROOT / "Output_CN" / f"ChineseVoicePack_{stamp}.7z"
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    plugin_filter = {p.strip().lower() for p in plugins if p and p.strip()} if plugins else None
    vt_bare, vt_scoped = normalize_voicetype_filters(voice_types)
    norm_keys = {k.lower() for k in allowed_keys} if allowed_keys is not None else None
    has_subfilter = bool(vt_bare or vt_scoped or norm_keys is not None or accept)

    with tempfile.TemporaryDirectory() as stage_str:
        stage = Path(stage_str)

        voice_src = output_mod_dir / "sound" / "voice"
        if voice_src.is_dir():
            if not has_subfilter:
                for pdir in voice_src.iterdir():
                    if not pdir.is_dir():
                        continue
                    if plugin_filter and pdir.name.lower() not in plugin_filter:
                        continue
                    shutil.copytree(pdir, stage / "sound" / "voice" / pdir.name, dirs_exist_ok=True)
            else:
                for fuz_p in voice_src.rglob("*.fuz"):
                    rel = fuz_p.relative_to(voice_src)
                    if len(rel.parts) < 3:
                        continue
                    plg, vt = rel.parts[0], rel.parts[1]
                    key = make_voice_key(plg, vt, fuz_p.stem)
                    if not matches_voice_entry_filter(
                        plg, vt, key,
                        plugin_filter=plugin_filter,
                        vt_bare_filter=vt_bare,
                        vt_scoped_filter=vt_scoped,
                        allowed_keys=norm_keys,
                    ):
                        continue
                    dst = stage / "sound" / "voice" / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fuz_p, dst)
                    if accept and not accept(key, dst):
                        dst.unlink()

        for extra_sub in (("Sound", "DBVO"), ("sound", "fx")):
            extra_src = output_mod_dir.joinpath(*extra_sub)
            if extra_src.is_dir() and not plugin_filter and not has_subfilter:
                shutil.copytree(extra_src, stage.joinpath(*extra_sub), dirs_exist_ok=True)

        if not any(p.is_file() for p in stage.rglob("*")):
            raise ValueError("没有符合筛选条件的语音")
        with tempfile.TemporaryDirectory(dir=archive_path.parent) as out:
            packed = Path(out)/archive_path.name
            compress_folder(stage, str(packed))
            if not packed.exists():
                packed = packed.with_suffix(".zip")
            if packed.suffix.lower() == ".zip":
                import zipfile
                with zipfile.ZipFile(packed) as z:
                    if not z.namelist() or z.testzip() is not None:
                        raise ValueError("ZIP 校验失败")
            else:
                from yakitori_pack import SEVEN_ZIP_EXE
                import subprocess
                subprocess.run([str(SEVEN_ZIP_EXE), "t", str(packed)], check=True, capture_output=True)
            target = archive_path.with_suffix(packed.suffix)
            packed.replace(target)
            return target


def delete_generated_voice(
    *,
    stem: str,
    voice_type: str,
    plugin: str,
    output_mod_dir: Path,
    user_selections: UserSelections,
) -> bool:
    """Delete a generated FUZ file and mark `(plugin, voice_type, stem)` as skipped."""
    for part in (plugin, voice_type, stem):
        check_path_part(part)
    output_mod_dir = Path(output_mod_dir)
    fuz = output_mod_dir / "sound" / "voice" / plugin / voice_type / f"{stem}.fuz"
    deleted = False
    if fuz.exists():
        fuz.unlink()
        deleted = True

    user_selections.mark_skip(
        stem, voice_type=voice_type, plugin=plugin, reason=SelectionReason.USER
    )
    user_selections.save()

    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    if manifest.forget(GenerationManifest.make_key(plugin, voice_type, stem)):
        manifest.save()

    remove_text_override(output_mod_dir, stem, plugin=plugin, voice_type=voice_type)

    smap = load_source_map(output_mod_dir)
    changed = False
    for k in (make_voice_key(plugin, voice_type, stem), stem):
        if k in smap:
            del smap[k]
            changed = True
    if changed:
        save_source_map(output_mod_dir, smap)

    return deleted
