"""MO2 Web UI Orchestrator.

Top-level entry point that ties together:
  - mo2_integration.mo2_config        (MO2 ini + modlist parsing)
  - mo2_integration.mod_scanner       (walk mod folders)
  - mo2_integration.bsa_extractor     (BSA extraction with cache)
  - mo2_integration.conflict_resolver (priority-based winning files)
  - mo2_integration.csv_coverage      (CSV translation lookup)
  - mo2_integration.user_selections   (persistent skip/whitelist)
  - mo2_integration.session_state     (pause/resume)
  - mo2_integration.progress_tracker  (ETA)
  - tts_engine                        (existing TTS abstraction)
  - filter_logic / whitelist_logic    (existing filter rules)
  - utils                             (existing FUZ/audio utilities)
  - yakitori_pack                     (existing WAV->FUZ packer)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from mo2_integration.mo2_config import MO2Config
from mo2_integration.mod_scanner import scan_all_mods, ModContent
from mo2_integration.conflict_resolver import VoiceSource, build_winning_files, VANILLA_PRIORITY
from mo2_integration.csv_coverage import build_coverage_index, CSVCoverageIndex
from mo2_integration.user_selections import UserSelections
from mo2_integration.bsa_extractor import BSAExtractor, locate_bsa_tool
from mo2_integration.mod_scanner import scan_mod_folder

logger = logging.getLogger(__name__)


# ---------- Caches for expensive scan/parse operations ----------
# Both caches are invalidated when the source file's (mtime, size) change.
# The wizard hits build_work_list 2-3 times per session; without caching,
# a 147k-row CSV gets re-parsed and a 1000+ mod tree re-walked each time.

_coverage_cache: dict[tuple[str, float, int], CSVCoverageIndex] = {}
_scan_cache: dict[tuple[str, float, int], list[ModContent]] = {}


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


@dataclass
class WorkItem:
    """A single voice file slated for TTS generation."""
    stem: str                   # filename without extension
    relative_path: Path         # sound/voice/<plugin>/<voice_type>/<file>.fuz
    source_path: Path           # absolute path to the winning file
    source_mod: str             # mod name (or "vanilla")
    voice_type: str             # e.g., "maleslycinical"
    plugin: str                 # e.g., "skyrim.esm"
    chinese_text: str           # translated text from CSV


def _build_bsa_extractor() -> BSAExtractor:
    """Factory for the BSA extractor (overrideable in tests via monkeypatch)."""
    return BSAExtractor(tool_path=locate_bsa_tool())


def _collect_bsa_sources(
    config: MO2Config,
    selected_vanilla_bsas: list[str],
    selected_bsa_mod_names: list[str],
    mod_priority: dict[str, int],
) -> list[VoiceSource]:
    """Extract selected BSAs and produce VoiceSource entries."""
    sources: list[VoiceSource] = []
    if not selected_vanilla_bsas and not selected_bsa_mod_names:
        return sources

    extractor = _build_bsa_extractor()

    # Vanilla BSAs live in the game Data folder. archives.txt may also list
    # mod BSAs (which live inside mod folders, not Data) — silently skip any
    # that aren't in Data, since those are handled by the BSA-mod path instead.
    data_dir = config.game_path / "Data"
    for bsa_name in selected_vanilla_bsas:
        bsa_path = data_dir / bsa_name
        if not bsa_path.exists():
            logger.debug(f"Archive not in game Data (probably a mod BSA): {bsa_path}")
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

    # Mod BSAs live inside the mod folder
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
    """From sound/voice/<plugin>/<voice_type>/<file>.fuz → (plugin, voice_type)."""
    parts = rel_path.parts
    # Expect: sound, voice, <plugin>, <voice_type>, <file>
    if len(parts) >= 5 and parts[0].lower() == "sound" and parts[1].lower() == "voice":
        return parts[2], parts[3]
    return "", ""


def build_work_list(
    mo2_root: Path,
    csv_path: Path,
    selected_mod_names: list[str],
    selected_vanilla_bsas: list[str],
    selected_bsa_mod_names: list[str],
    user_selections: UserSelections | None = None,
    apply_legacy_filter: bool = True,
) -> list[WorkItem]:
    """Build the list of voice files to generate, after:
      - conflict resolution by MO2 priority
      - CSV coverage filter (must have Chinese text)
      - user skip overrides (if provided)
      - legacy filter_logic / Whitelist.csv (when apply_legacy_filter=True)

    `apply_legacy_filter=False` opts out of the tone-word / Special.csv /
    filename-pattern filter — the Review UI uses this so users can see and
    override what would otherwise be auto-skipped.
    """
    config = MO2Config.load(Path(mo2_root))
    coverage = get_coverage_index_cached(Path(csv_path))

    # The legacy filter caches Special.csv and Whitelist.csv on first use.
    # Reset both so edits the user just made via the UI buttons take effect
    # immediately on the next scan/process.
    if apply_legacy_filter:
        try:
            from filter_logic import BLOCKED_TEXTS, load_blocklist
            import whitelist_logic
            BLOCKED_TEXTS.clear()
            load_blocklist()
            whitelist_logic._WHITELIST_DATA = None
            whitelist_logic.load_whitelist()
        except Exception as e:
            logger.warning(f"Failed to reload legacy filter caches: {e}")

    all_scans: list[ModContent] = get_scan_all_mods_cached(config)
    selected_set = set(selected_mod_names)
    # Filter to selected mods only
    selected_scans = [s for s in all_scans if s.name in selected_set]

    # Build VoiceSources — loose voice files only at this stage
    sources: list[VoiceSource] = []
    mod_priority = {mod.name: mod.priority for mod in config.load_modlist()}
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
    sources.extend(_collect_bsa_sources(
        config, selected_vanilla_bsas, selected_bsa_mod_names, mod_priority,
    ))

    winners, _conflicts = build_winning_files(sources)

    output_dir_for_overrides = Path(mo2_root) / "mods" / OUTPUT_MOD_NAME
    text_overrides = load_text_overrides(output_dir_for_overrides)

    items: list[WorkItem] = []
    for w in winners:
        stem = w.relative_path.stem
        cn_text = text_overrides.get(stem) or coverage.get_chinese(stem)
        if not cn_text:
            continue  # no translation → skip
        if user_selections and user_selections.is_skipped(stem):
            continue
        plugin, voice_type = _parse_voice_path(w.relative_path)

        if apply_legacy_filter:
            # Whitelist.csv (3-tuple key) and per-file user "force" override
            # both bypass the filter — explicit user intent wins.
            forced = bool(user_selections and user_selections.is_force_generated(stem))
            try:
                from whitelist_logic import is_in_whitelist
                whitelisted = is_in_whitelist(stem, voice_type, plugin)
            except Exception:
                whitelisted = False
            if not (forced or whitelisted):
                try:
                    from filter_logic import should_skip_voice
                    skip, _reason, _cleaned = should_skip_voice(
                        file_name=stem,
                        raw_text=cn_text,
                        voice_type=voice_type,
                        dialogue_2=cn_text,
                    )
                    if skip:
                        continue
                except Exception as e:
                    logger.warning(f"Filter check failed for {stem}: {e}")

        items.append(WorkItem(
            stem=stem,
            relative_path=w.relative_path,
            source_path=w.absolute_path,
            source_mod=w.source_mod,
            voice_type=voice_type,
            plugin=plugin,
            chinese_text=cn_text,
        ))
    return items


# ---------------------------------------------------------------------------
# Step 1: Output layout constants and meta.ini template
# ---------------------------------------------------------------------------

OUTPUT_MOD_NAME = "ChineseVoicePack_Auto"
SOURCE_MAP_FILENAME = "source_map.json"
TEXT_OVERRIDES_FILENAME = "text_overrides.json"


def load_source_map(output_mod_dir: Path) -> dict[str, str]:
    """stem → original source absolute path (used by preview comparison)."""
    import json as _json
    path = Path(output_mod_dir) / SOURCE_MAP_FILENAME
    if not path.exists():
        return {}
    try:
        return _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_source_map(output_mod_dir: Path, mapping: dict[str, str]) -> None:
    import json as _json
    path = Path(output_mod_dir) / SOURCE_MAP_FILENAME
    path.write_text(_json.dumps(mapping, indent=2, ensure_ascii=False), encoding="utf-8")


def load_text_overrides(output_mod_dir: Path) -> dict[str, str]:
    """stem → user-edited Chinese text (overrides CSV at generation time)."""
    import json as _json
    path = Path(output_mod_dir) / TEXT_OVERRIDES_FILENAME
    if not path.exists():
        return {}
    try:
        return _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_text_override(output_mod_dir: Path, stem: str, text: str) -> None:
    import json as _json
    overrides = load_text_overrides(output_mod_dir)
    overrides[stem] = text
    path = Path(output_mod_dir) / TEXT_OVERRIDES_FILENAME
    path.write_text(_json.dumps(overrides, indent=2, ensure_ascii=False), encoding="utf-8")


def remove_text_override(output_mod_dir: Path, stem: str) -> None:
    import json as _json
    overrides = load_text_overrides(output_mod_dir)
    if stem in overrides:
        del overrides[stem]
        path = Path(output_mod_dir) / TEXT_OVERRIDES_FILENAME
        path.write_text(_json.dumps(overrides, indent=2, ensure_ascii=False), encoding="utf-8")

META_INI_TEMPLATE = """[General]
modid=0
version=d{version}
newestVersion=
category="44,"
installationFile=
repository=
gameName=SkyrimSE
notes=Auto-generated Chinese voice pack by ChineseVoiceProject
"""

# ---------------------------------------------------------------------------
# Step 2: Generation + deployment entry point
# ---------------------------------------------------------------------------

import shutil
import tempfile
from datetime import datetime
from typing import Callable

from tts_engine import create_engine, resolve_perf, DEFAULT_ENGINE
from utils import convert_audio_to_wav, run_runalip, GenerationManifest, get_pinyin_text
from yakitori_pack import process_single_file  # WAV+LIP -> FUZ (per-file)


ProgressCallback = Callable[[str, str, str], None]  # (file_name, voice_type, plugin)


def _build_runalip_csv_rows(work_list: list[WorkItem]) -> list[dict]:
    """Build CSV rows for run_runalip(). It requires these columns:
    State, Plugin, File Name, Voice Type, Dialogue 1, Dialogue 2.

    Runalip lip-syncs from phonemes, not from Chinese characters — pass
    toneless pinyin in Dialogue 2 (matches the legacy generate_voice.py
    behaviour). Without pinyin, Runalip silently produces no .lip files.

    File Name MUST include the `.wav` extension. The legacy CSV format
    (Output_CN/runalip_list.csv) uses 'foo_0001_1.wav', not just the stem.
    Without the extension, Runalip fails to locate every entry.
    """
    return [
        {
            "State": "",
            "Plugin": item.plugin,
            "File Name": f"{item.stem}.wav",
            "Voice Type": item.voice_type,
            "Dialogue 1": "",
            "Dialogue 2": get_pinyin_text(item.chinese_text),
        }
        for item in work_list
    ]


#: How often the manifest is flushed during the TTS loop. The loop can run for
#: hours; saving only at the end meant a kill -9 threw away the whole run and
#: the next start re-generated everything.
MANIFEST_SAVE_INTERVAL = 25


def _manifest_params(engine_name: str, perf: dict | None = None) -> dict:
    """What the manifest records alongside each entry.

    Anything here that changes invalidates existing output. Precision is
    included because fp16 audio is not the same audio — a run that flips it on
    must not inherit fp32 results and call them done.
    """
    flags = resolve_perf(perf)
    params = {"engine": engine_name}
    # Only record switches that are on, so existing entries stay comparable
    # against a default-off run instead of all being invalidated at once.
    params.update({k: v for k, v in flags.items() if v})
    return params


def output_fuz_path(output_mod_dir: Path, item: WorkItem) -> Path:
    """Final artifact for a work item — the only thing that survives a run.

    The `_wav` working tree is deleted when a run completes, so "is this file
    already done?" must be answered by the FUZ, never by the WAV.
    """
    return (Path(output_mod_dir) / "sound" / "voice" / item.plugin
            / item.voice_type / f"{item.stem}.fuz")


def working_wav_path(output_mod_dir: Path, item: WorkItem) -> Path:
    return (Path(output_mod_dir) / "_wav" / "sound" / "voice" / item.plugin
            / item.voice_type / f"{item.stem}.wav")


def filter_completed(
    work_list: list[WorkItem],
    output_mod_dir: Path,
    *,
    engine_name: str = DEFAULT_ENGINE,
    perf: dict | None = None,
) -> tuple[list[WorkItem], int]:
    """Split a work list into (still to do, count already done).

    Call this before building SessionState/ProgressTracker so the totals and
    ETA reflect the real remaining work. Without it the Web UI regenerated
    every file on every restart — the work list was rebuilt from scratch and
    nothing ever consulted the manifest.
    """
    manifest = GenerationManifest(manifest_path=Path(output_mod_dir) / "generation_manifest.json")
    params = _manifest_params(engine_name, perf)

    todo: list[WorkItem] = []
    for item in work_list:
        key = GenerationManifest.make_key(item.plugin, item.voice_type, item.stem)
        if manifest.should_generate(key, item.chinese_text,
                                    output_fuz_path(output_mod_dir, item), params=params):
            todo.append(item)

    return todo, len(work_list) - len(todo)


def _lip_and_pack(
    items: list[WorkItem],
    voice_wav_root: Path,
    output_mod_dir: Path,
    on_phase_change: Callable[[str], None] | None = None,
) -> list[WorkItem]:
    """Run Runalip over `items`, pack WAV+LIP to FUZ, return those that landed."""
    if not items:
        return []

    if on_phase_change:
        on_phase_change("lip")

    # Group by (plugin, voice_type) to build per-directory Runalip CSV batches.
    groups: dict[tuple[str, str], list[WorkItem]] = {}
    for it in items:
        groups.setdefault((it.plugin, it.voice_type), []).append(it)

    for (plugin, vt), group in groups.items():
        # Runalip resolves files as <src_voice_root>/<csv.Plugin>/<csv.VoiceType>/<csv.FileName>,
        # so src_voice_root must be the sound/voice root — NOT the plugin sub-folder.
        # Passing the plugin sub-folder leads to a duplicated path like
        # ".../voice/Follower Onean.esp/Follower Onean.esp/..." which Runalip cannot find.
        # Use a sanitized label since plugin names may contain spaces/dots.
        safe_label = f"{plugin}_{vt}".replace(" ", "_").replace(".", "_")
        run_runalip(
            csv_rows=_build_runalip_csv_rows(group),
            src_voice_root=str(voice_wav_root),
            label=safe_label,
        )

    if on_phase_change:
        on_phase_change("pack")

    packed: list[WorkItem] = []
    for it in items:
        wav_path = voice_wav_root / it.plugin / it.voice_type / f"{it.stem}.wav"
        lip_path = wav_path.with_suffix(".lip")
        output_fuz = output_fuz_path(output_mod_dir, it)
        output_fuz.parent.mkdir(parents=True, exist_ok=True)
        process_single_file(wav_path=wav_path, output_path=output_fuz,
                            lip_path=lip_path, mode="fuz")
        if output_fuz.exists():
            packed.append(it)
    return packed


def _recover_orphan_wavs(
    work_list: list[WorkItem],
    voice_wav_root: Path,
    output_mod_dir: Path,
) -> list[WorkItem]:
    """Find WAVs from a previous killed run that never got packed, and pack them.

    A run that dies between TTS and packing leaves finished audio in `_wav`
    with no FUZ beside it. Without this, that GPU time is thrown away and the
    file is synthesised from scratch on the next start.
    """
    orphans = [
        it for it in work_list
        if (voice_wav_root / it.plugin / it.voice_type / f"{it.stem}.wav").exists()
        and not output_fuz_path(output_mod_dir, it).exists()
    ]
    if not orphans:
        return []
    logger.info(f"Recovering {len(orphans)} unpacked WAV(s) from a previous run")
    # A truncated WAV (killed mid-write) will fail to pack; those simply don't
    # come back in `packed` and get regenerated normally.
    return _lip_and_pack(orphans, voice_wav_root, output_mod_dir)


def run_generation(
    work_list: list[WorkItem],
    output_mod_dir: Path,
    on_progress: ProgressCallback | None = None,
    on_phase_change: Callable[[str], None] | None = None,
    should_pause: Callable[[], bool] | None = None,
    *,
    engine_name: str = DEFAULT_ENGINE,
    perf: dict | None = None,
) -> dict:
    """Generate Chinese audio for all items in the work list, pack to FUZ,
    and write into the output mod folder.

    Returns a summary dict with counts:
    {generated, skipped_error, skipped_existing, recovered, paused}.
    """
    output_mod_dir = Path(output_mod_dir)
    output_mod_dir.mkdir(parents=True, exist_ok=True)

    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    # Recorded per entry so a later run with a different engine regenerates
    # rather than seeing "same text, output present" and skipping everything.
    manifest_params = _manifest_params(engine_name, perf)

    # Working dirs: WAV tree mirrors sound/voice/<plugin>/<voice_type>/<stem>.wav
    wav_root = output_mod_dir / "_wav"
    wav_root.mkdir(exist_ok=True)
    voice_wav_root = wav_root / "sound" / "voice"

    source_map: dict[str, str] = load_source_map(output_mod_dir)

    def flush() -> None:
        manifest.save()
        save_source_map(output_mod_dir, source_map)

    def mark_done(item: WorkItem) -> None:
        manifest.record(
            GenerationManifest.make_key(item.plugin, item.voice_type, item.stem),
            item.chinese_text,
            params=manifest_params,
        )
        source_map[item.stem] = str(item.source_path)

    # Phase: recover — salvage audio a previous killed run already paid for.
    if on_phase_change:
        on_phase_change("recover")
    recovered = _recover_orphan_wavs(work_list, voice_wav_root, output_mod_dir)
    for item in recovered:
        mark_done(item)
    if recovered:
        flush()

    # Phase: TTS
    if on_phase_change:
        on_phase_change("generate")
    engine = create_engine(engine_name, perf=perf)
    engine.initialize()

    generated_items: list[WorkItem] = []
    skipped_error = 0
    skipped_existing = 0

    try:
        for item in work_list:
            if should_pause and should_pause():
                logger.info("Pause requested — stopping generation loop")
                break

            # Defensive: callers are expected to have run filter_completed(),
            # but CLI entry points call run_generation() directly, and the
            # recovery pass above may have just completed some of these.
            key = GenerationManifest.make_key(item.plugin, item.voice_type, item.stem)
            if not manifest.should_generate(key, item.chinese_text,
                                            output_fuz_path(output_mod_dir, item),
                                            params=manifest_params):
                skipped_existing += 1
                continue

            with tempfile.TemporaryDirectory() as tmp:
                ref_wav = Path(tmp) / f"{item.stem}_ref.wav"
                if not convert_audio_to_wav(item.source_path, ref_wav):
                    logger.warning(f"Failed to decode reference audio: {item.source_path}")
                    skipped_error += 1
                    continue

                out_wav = voice_wav_root / item.plugin / item.voice_type / f"{item.stem}.wav"
                out_wav.parent.mkdir(parents=True, exist_ok=True)

                ok = engine.generate(
                    reference_audio=str(ref_wav),
                    text=item.chinese_text,
                    output_path=str(out_wav),
                    speed=1.0,
                    ref_text=None,
                )
                if not ok:
                    logger.warning(f"TTS failed for {item.stem}")
                    skipped_error += 1
                    continue

            mark_done(item)
            generated_items.append(item)

            # Flush periodically so a crash costs at most this many files
            # rather than the entire run.
            if len(generated_items) % MANIFEST_SAVE_INTERVAL == 0:
                flush()

            if on_progress:
                on_progress(item.stem, item.voice_type, item.plugin)
    finally:
        # Even on an unhandled engine error, keep what was already produced.
        flush()

    paused = bool(should_pause and should_pause())

    # Phase: LIP + Pack
    _lip_and_pack(generated_items, voice_wav_root, output_mod_dir, on_phase_change)

    # Phase: deploy
    if on_phase_change:
        on_phase_change("deploy")
    meta_ini = output_mod_dir / "meta.ini"
    meta_ini.write_text(
        META_INI_TEMPLATE.format(version=datetime.now().strftime("%Y.%m.%d")),
        encoding="utf-8",
    )

    # Keep the working tree when paused — resume packs it via the recovery
    # pass instead of re-running TTS on audio that already exists.
    if not paused:
        shutil.rmtree(wav_root, ignore_errors=True)

    return {
        "generated": len(generated_items),
        "skipped_error": skipped_error,
        "skipped_existing": skipped_existing,
        "recovered": len(recovered),
        "paused": paused,
    }


# ---------------------------------------------------------------------------
# Single-file regeneration (used by web UI preview to re-run one file with
# user-edited Chinese text)
# ---------------------------------------------------------------------------

_cached_engine_by_name: dict[str, object] = {}


def _get_engine(engine_name: str = DEFAULT_ENGINE):
    """Lazy-load a TTS engine by name and keep it alive in process."""
    eng = _cached_engine_by_name.get(engine_name)
    if eng is None:
        logger.info(f"Loading TTS engine '{engine_name}' for single-file regeneration (first call)…")
        eng = create_engine(engine_name)
        eng.initialize()
        _cached_engine_by_name[engine_name] = eng
    return eng


def regenerate_single_file(
    *,
    stem: str,
    voice_type: str,
    plugin: str,
    source_path: Path,
    new_text: str,
    output_mod_dir: Path,
    engine_name: str = DEFAULT_ENGINE,
) -> Path:
    """Regenerate one voice file with user-edited Chinese text.

    Uses the cached TTS engine, runs Runalip on the single file, repacks
    to FUZ, overwrites the existing output, and persists the override in
    text_overrides.json.

    Returns the absolute path to the rewritten .fuz file.
    Raises RuntimeError on TTS or LIP failure.
    """
    output_mod_dir = Path(output_mod_dir)
    source_path = Path(source_path)
    if not source_path.exists():
        raise FileNotFoundError(f"Source audio missing: {source_path}")

    engine = _get_engine(engine_name)

    # tmp tree mirrors sound/voice/<plugin>/<voice_type>/<stem>.wav. Runalip
    # walks <src_voice_root>/<csv.Plugin>/<csv.VoiceType>/<csv.FileName>, so
    # src_voice_root must be the sound/voice root.
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        voice_root = tmp / "sound" / "voice"
        wav_dir = voice_root / plugin / voice_type
        wav_dir.mkdir(parents=True, exist_ok=True)

        ref_wav = tmp / f"{stem}_ref.wav"
        if not convert_audio_to_wav(source_path, ref_wav):
            raise RuntimeError(f"Failed to decode reference audio: {source_path}")

        out_wav = wav_dir / f"{stem}.wav"
        ok = engine.generate(
            reference_audio=str(ref_wav),
            text=new_text,
            output_path=str(out_wav),
            speed=1.0,
            ref_text=None,
        )
        if not ok or not out_wav.exists():
            raise RuntimeError("TTS generation failed")

        # Runalip — single CSV row. File Name must include `.wav`; Dialogue 2
        # must be pinyin (not Chinese chars) — see CLAUDE.md → Runalip CSV.
        csv_rows = [{
            "State": "",
            "Plugin": plugin,
            "File Name": f"{stem}.wav",
            "Voice Type": voice_type,
            "Dialogue 1": "",
            "Dialogue 2": get_pinyin_text(new_text),
        }]
        run_runalip(
            csv_rows=csv_rows,
            src_voice_root=str(voice_root),
            label=f"regen_{stem}",
        )
        lip_path = out_wav.with_suffix(".lip")
        if not lip_path.exists():
            raise RuntimeError("Runalip did not produce a LIP file")

        # Pack to FUZ → overwrite existing output
        final_fuz = output_mod_dir / "sound" / "voice" / plugin / voice_type / f"{stem}.fuz"
        final_fuz.parent.mkdir(parents=True, exist_ok=True)
        process_single_file(
            wav_path=out_wav,
            output_path=final_fuz,
            lip_path=lip_path,
            mode="fuz",
        )
        if not final_fuz.exists():
            raise RuntimeError("FUZ packing failed")

    # Persist override + bump manifest hash so a future full run skips it
    save_text_override(output_mod_dir, stem, new_text)
    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    manifest.record(
        GenerationManifest.make_key(plugin, voice_type, stem),
        new_text,
        params={"engine": engine_name},
    )
    manifest.save()

    return final_fuz


def delete_generated_voice(
    *,
    stem: str,
    voice_type: str,
    plugin: str,
    output_mod_dir: Path,
    user_selections: UserSelections,
) -> bool:
    """Delete a generated FUZ file, mark stem as skipped in user_selections,
    drop it from the generation manifest, and clear any text override.

    Returns True if the .fuz file existed and was deleted.
    """
    from mo2_integration.user_selections import SelectionReason
    output_mod_dir = Path(output_mod_dir)
    fuz = output_mod_dir / "sound" / "voice" / plugin / voice_type / f"{stem}.fuz"
    deleted = False
    if fuz.exists():
        fuz.unlink()
        deleted = True

    user_selections.mark_skip(stem, voice_type=voice_type, plugin=plugin,
                              reason=SelectionReason.USER)
    user_selections.save()

    # Drop from manifest so next full run re-evaluates this stem cleanly.
    manifest = GenerationManifest(manifest_path=output_mod_dir / "generation_manifest.json")
    if manifest.forget(GenerationManifest.make_key(plugin, voice_type, stem)):
        manifest.save()

    remove_text_override(output_mod_dir, stem)

    # Drop stem from source_map too (no longer relevant)
    smap = load_source_map(output_mod_dir)
    if stem in smap:
        del smap[stem]
        save_source_map(output_mod_dir, smap)

    return deleted
