"""Flask + SocketIO web UI for MO2 Chinese voice generation."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from flask import Flask, send_from_directory, jsonify, request, send_file, abort
from flask_socketio import SocketIO
from mo2_integration.mo2_config import MO2Config, MO2ConfigError
from mo2_integration.mod_scanner import scan_mod_folder
from mo2_pipeline import get_coverage_index_cached, get_scan_all_mods_cached
from tts_engine import DEFAULT_ENGINE, USER_FACING_ENGINES
from utils import convert_audio_to_wav

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
WEB_UI_DIR = PROJECT_ROOT / "web_ui"
WEB_CONFIG_PATH = PROJECT_ROOT / "web_config.json"

AUDIO_CACHE_DIR = PROJECT_ROOT / "Temp" / "audio_preview_cache"
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)

_allowed_preview_roots: list[Path] = []

app = Flask(__name__, static_folder=str(WEB_UI_DIR), static_url_path="")
app.config["SECRET_KEY"] = "change-me-not-exposed-locally"
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="gevent")


def _load_config() -> dict:
    if WEB_CONFIG_PATH.exists():
        try:
            return json.loads(WEB_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


def _save_config(cfg: dict) -> None:
    WEB_CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def _hf_model_present(engine_cache: Path, repo_dir_name: str) -> bool:
    """Is a HuggingFace model present in any cache this engine might use?

    Weights live under ``<cache>/hub/models--<org>--<name>/snapshots/<rev>/``.
    Two locations are checked because both occur in practice: tts_engine.py
    pins HF_HOME per engine, but installs predating that pinning left their
    weights in the default user cache. A model in either place means the engine
    can run, so treating only one as valid would mark working engines broken.
    """
    candidates = [engine_cache]
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        candidates.append(Path(hf_home))
    candidates.append(Path.home() / ".cache" / "huggingface")

    for cache in candidates:
        for hub in (cache / "hub", cache):
            snapshots = hub / repo_dir_name / "snapshots"
            if snapshots.is_dir() and any(snapshots.iterdir()):
                return True
    return False


def _engine_availability() -> dict:
    """Which engines are actually runnable — venv present AND weights on disk.

    Checking only for the venv let the UI offer an engine whose model had never
    finished downloading; picking it then blocked for the worker's full 600s
    ready timeout before failing with no useful message.
    """
    base = PROJECT_ROOT

    def venv(folder: str) -> bool:
        return (base / folder / ".venv" / "Scripts" / "python.exe").exists()

    return {
        # IndexTTS2 and Fish Speech keep weights in their own checkpoints/ dir
        # rather than the HF cache layout.
        "indextts2": venv("index-tts") and (base / "index-tts" / "checkpoints" / "gpt.pth").exists(),
        "fish": venv("fish-speech") and (base / "fish-speech" / "checkpoints" / "s2-pro").exists(),
        "qwen": venv("qwen-tts") and _hf_model_present(
            base / "qwen-tts" / "hf_cache", "models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"),
        "voxcpm": venv("voxcpm") and _hf_model_present(
            base / "voxcpm" / "hf_cache", "models--openbmb--VoxCPM2"),
    }


def _resolve_engine(cfg: dict | None = None) -> str:
    """The engine to actually run with.

    Falls back to any installed engine rather than silently using the built-in
    default, which is how every run ended up on VoxCPM2 regardless of what the
    UI showed.
    """
    cfg = _load_config() if cfg is None else cfg
    available = _engine_availability()
    chosen = cfg.get("tts_engine")
    if chosen and available.get(chosen):
        return chosen

    # Prefer the recommended engine, then anything else installed. The order
    # must match what the UI dropdown advertises, or a first launch would
    # quietly settle on an engine the user was not steered towards.
    order = [DEFAULT_ENGINE] + [e for e in USER_FACING_ENGINES if e != DEFAULT_ENGINE]
    fallback = next((name for name in order if available.get(name)), None)
    if chosen and fallback:
        logger.warning("Configured engine %r is not installed; using %r instead.",
                       chosen, fallback)
    if fallback:
        # Persist so the UI and the backend agree from here on.
        cfg["tts_engine"] = fallback
        _save_config(cfg)
        return fallback

    return chosen or DEFAULT_ENGINE


@app.route("/")
def index():
    return send_from_directory(WEB_UI_DIR, "index.html")


@app.route("/api/config", methods=["GET"])
def api_get_config():
    return jsonify(_load_config())


@app.route("/api/config", methods=["POST"])
def api_save_config():
    """Merge the posted keys into the stored config.

    This must not overwrite: the front-end posts only the four fields it owns,
    while install_dependencies.bat writes installed_engines. A wholesale
    replace silently wiped that list the first time the user clicked Scan.
    """
    incoming = request.get_json(silent=True) or {}
    allowed_keys = {"mo2_path", "csv_path", "tts_engine", "language",
                    "installed_engines", "perf"}
    cfg = _load_config()
    cfg.update({k: v for k, v in incoming.items() if k in allowed_keys})
    _save_config(cfg)
    return jsonify({"ok": True})


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "service": "mo2-web-ui"})


@app.route("/api/engines")
def api_engines():
    """Report which engines can actually run.

    The filesystem is the source of truth. config's installed_engines only
    records what the installer attempted, so an engine listed there whose
    weights are missing is still reported as unavailable.
    """
    return jsonify(_engine_availability())


@socketio.on("connect")
def on_connect():
    logger.info("Client connected")


@socketio.on("disconnect")
def on_disconnect():
    logger.info("Client disconnected")


def _build_scan_payload(mo2_path: Path, csv_path: Path) -> dict:
    """Scan MO2 and CSV; return categorized mod list with coverage."""
    config = MO2Config.load(mo2_path)
    coverage = get_coverage_index_cached(csv_path)

    scans = get_scan_all_mods_cached(config)

    loose_audio_mods = []
    bsa_only_mods = []
    for scan in scans:
        cov = coverage.coverage_for([vf.relative_path for vf in scan.loose_voice_files])
        entry = {
            "name": scan.name,
            "voice_count": scan.total_voice_count,
            "bsa_count": len(scan.bsa_files),
            "size_bytes": scan.total_size_bytes,
            "coverage_covered": cov.covered,
            "coverage_total": cov.total,
            "coverage_percent": round(cov.percent, 1),
        }
        if scan.has_audio:
            loose_audio_mods.append(entry)
        elif scan.has_bsa:
            bsa_only_mods.append(entry)

    # Vanilla BSAs — only show archives that actually exist in the game Data
    # folder (archives.txt may list mod BSAs too, which live inside mod folders).
    vanilla_bsas = []
    data_dir = config.game_path / "Data"
    for bsa_name in config.load_vanilla_archives():
        if "voice" not in bsa_name.lower():
            continue
        if not (data_dir / bsa_name).exists():
            continue
        vanilla_bsas.append({"name": bsa_name})

    return {
        "vanilla_bsas": vanilla_bsas,
        "loose_audio_mods": loose_audio_mods,
        "bsa_only_mods": bsa_only_mods,
    }


@socketio.on("start_scan")
def on_start_scan(data):
    mo2_path = Path(data.get("mo2_path", ""))
    csv_path = Path(data.get("csv_path", ""))
    try:
        payload = _build_scan_payload(mo2_path, csv_path)
        # Allow preview of files under the MO2 mods dir and game Data dir
        config = MO2Config.load(mo2_path)
        register_preview_root(config.mods_dir)
        register_preview_root(config.game_path / "Data")
        register_preview_root(PROJECT_ROOT / "Temp" / "bsa_cache")
    except MO2ConfigError as e:
        socketio.emit("error", {"message": str(e), "recoverable": True})
        return
    except FileNotFoundError as e:
        socketio.emit("error", {"message": str(e), "recoverable": True})
        return
    except Exception as e:
        logger.exception("Scan failed")
        socketio.emit("error", {"message": f"Scan failed: {e}", "recoverable": False})
        return

    socketio.emit("scan_result", payload)


def register_preview_root(path: Path) -> None:
    """Register a directory that preview requests are allowed to read from.
    Must be called during a scan to whitelist MO2 mods + BSA extraction dirs.
    This prevents the preview endpoint from being used to read arbitrary files.
    """
    resolved = Path(path).resolve()
    if resolved not in _allowed_preview_roots:
        _allowed_preview_roots.append(resolved)


def _is_allowed_preview_path(target: Path) -> bool:
    resolved = target.resolve()
    for root in _allowed_preview_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


@app.route("/api/preview")
def api_preview_audio():
    """Stream a decoded WAV preview of a voice file.

    Query params:
      path = absolute path to source audio (.fuz/.xwm/.wav), MUST be under
             a registered preview root.
    """
    src = request.args.get("path", "")
    if not src:
        abort(400, "missing path")
    src_path = Path(src)
    if not src_path.exists():
        abort(404, "source not found")
    if not _is_allowed_preview_path(src_path):
        abort(403, "path not in allowed roots")

    cache_name = f"preview_{abs(hash(str(src_path.resolve())))}.wav"
    cache_path = AUDIO_CACHE_DIR / cache_name
    if not cache_path.exists():
        if not convert_audio_to_wav(src_path, cache_path, temp_dir=AUDIO_CACHE_DIR):
            abort(500, "decode failed")
    return send_file(cache_path, mimetype="audio/wav")


import threading
from mo2_pipeline import build_work_list, run_generation, filter_completed, OUTPUT_MOD_NAME
from mo2_integration.user_selections import UserSelections, SelectionReason
from mo2_integration.session_state import SessionState, SessionStatus
from mo2_integration.progress_tracker import ProgressTracker

# Shared state for the active generation run
_active_session: dict = {
    "state": None,            # SessionState
    "pause_requested": False,
    "thread": None,
}


@socketio.on("build_voice_list")
def on_build_voice_list(data):
    """Return the per-file list for Step 3 after mod selection."""
    try:
        mo2_path = Path(data["mo2_path"])
        csv_path = Path(data["csv_path"])
        selected_mods = data.get("selected_mod_names", [])
        vanilla_bsas = data.get("selected_vanilla_bsas", [])
        bsa_mods = data.get("selected_bsa_mod_names", [])

        output_dir = Path(data["mo2_path"]) / "mods" / OUTPUT_MOD_NAME
        selections_path = output_dir / "user_selections.json"
        user_sel = UserSelections.load_or_create(selections_path)

        work = build_work_list(
            mo2_root=mo2_path,
            csv_path=csv_path,
            selected_mod_names=selected_mods,
            selected_vanilla_bsas=vanilla_bsas,
            selected_bsa_mod_names=bsa_mods,
            user_selections=None,  # include skipped-by-user items too, so UI can show them
            apply_legacy_filter=False,  # surface filter status per-item below; don't drop rows
        )

        # Compute per-item filter status so the Review UI can show what would
        # be auto-skipped at generation time.
        try:
            from filter_logic import should_skip_voice, BLOCKED_TEXTS, load_blocklist
            from whitelist_logic import is_in_whitelist
            import whitelist_logic as _wl
            BLOCKED_TEXTS.clear(); load_blocklist()
            _wl._WHITELIST_DATA = None; _wl.load_whitelist()
        except Exception:
            should_skip_voice = None
            is_in_whitelist = None

        items = []
        for w in work:
            is_skipped = user_sel.is_skipped(w.stem)
            is_forced = user_sel.is_force_generated(w.stem)
            filter_skipped = False
            filter_reason = ""
            whitelisted = False
            if should_skip_voice and is_in_whitelist:
                whitelisted = is_in_whitelist(w.stem, w.voice_type, w.plugin)
                if not whitelisted:
                    skip, reason, _ = should_skip_voice(
                        file_name=w.stem, raw_text=w.chinese_text,
                        voice_type=w.voice_type, dialogue_2=w.chinese_text,
                    )
                    filter_skipped = bool(skip)
                    filter_reason = reason or ""
            items.append({
                "stem": w.stem,
                "voice_type": w.voice_type,
                "plugin": w.plugin,
                "chinese_text": w.chinese_text,
                "source_path": str(w.source_path),
                "source_mod": w.source_mod,
                "skipped": is_skipped,
                "force_generate": is_forced,
                "filter_skipped": filter_skipped,
                "filter_reason": filter_reason,
                "whitelisted": whitelisted,
            })
        socketio.emit("voice_list", {"items": items})
    except Exception as e:
        logger.exception("build_voice_list failed")
        socketio.emit("error", {"message": str(e), "recoverable": True})


@socketio.on("start_process")
def on_start_process(data):
    """Kick off generation in a background thread."""
    if _active_session.get("thread") and _active_session["thread"].is_alive():
        socketio.emit("error", {"message": "Another session is already running.", "recoverable": True})
        return

    try:
        mo2_path = Path(data["mo2_path"])
        csv_path = Path(data["csv_path"])
        selected_mods = data.get("selected_mod_names", [])
        vanilla_bsas = data.get("selected_vanilla_bsas", [])
        bsa_mods = data.get("selected_bsa_mod_names", [])
        per_file_selections = data.get("per_file_selections", {})  # stem -> "skip"|"force"|"default"
    except KeyError as e:
        socketio.emit("error", {"message": f"missing field: {e}", "recoverable": True})
        return

    saved: SessionState | None = None
    if data.get("resume"):
        # Load saved selections from session state instead of UI inputs.
        saved = SessionState.load(mo2_path / "mods" / OUTPUT_MOD_NAME / "_session_state.json")
        if saved:
            selected_mods = saved.selected_mods

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    output_dir.mkdir(parents=True, exist_ok=True)
    selections_path = output_dir / "user_selections.json"
    state_path = output_dir / "_session_state.json"

    user_sel = UserSelections.load_or_create(selections_path)
    # Apply UI overrides
    for stem, verdict in per_file_selections.items():
        if verdict == "skip":
            user_sel.mark_skip(stem, voice_type="", plugin="", reason=SelectionReason.USER)
        elif verdict == "force":
            user_sel.mark_force_generate(stem, voice_type="", plugin="", reason=SelectionReason.USER)
        else:
            user_sel.clear(stem)
    user_sel.save()
    # Sync to CLI-compatible CSVs so pipeline.py workflow stays consistent
    try:
        from mo2_integration.csv_sync import sync_selections_to_csv
        sync_selections_to_csv(
            user_sel,
            special_csv=PROJECT_ROOT / "Output_CN" / "Special.csv",
            whitelist_csv=PROJECT_ROOT / "Input" / "Whitelist.csv",
        )
    except Exception as e:
        logger.warning(f"CSV sync failed (non-fatal): {e}")

    work = build_work_list(
        mo2_root=mo2_path, csv_path=csv_path,
        selected_mod_names=selected_mods,
        selected_vanilla_bsas=vanilla_bsas,
        selected_bsa_mod_names=bsa_mods,
        user_selections=user_sel,
    )

    engine_name = _resolve_engine()
    perf = _load_config().get("perf")

    # Drop everything that is already generated. Without this the work list is
    # rebuilt in full on every start and the whole mod gets re-synthesised.
    todo, skipped_existing = filter_completed(work, output_dir,
                                             engine_name=engine_name, perf=perf)

    # On resume, keep the original session's totals so the user sees
    # "3400 / 5000 done", not "0 / 1600 remaining".
    completed_files = list(saved.completed_files) if saved else []
    all_stems = saved.work_list if saved else [w.stem for w in work]
    started_at = saved.started_at if saved else \
        __import__("datetime").datetime.utcnow().isoformat()

    # Files finished by an earlier session that this one is skipping still
    # count as done for progress purposes.
    already_done = {w.stem for w in work} - {w.stem for w in todo}
    for stem in already_done:
        if stem not in completed_files:
            completed_files.append(stem)

    session = SessionState(
        path=state_path,
        status=SessionStatus.IN_PROGRESS,
        phase="prepare",
        work_list=all_stems,
        completed_files=completed_files,
        selected_mods=selected_mods,
        started_at=started_at,
    )
    session.save()

    _active_session["state"] = session
    _active_session["pause_requested"] = False

    socketio.emit("work_planned", {
        "total": len(all_stems),
        "todo": len(todo),
        "skipped_existing": skipped_existing,
        "engine": engine_name,
    })

    tracker = ProgressTracker(total=len(todo))

    def progress_cb(file_name: str, voice_type: str, plugin: str):
        tracker.advance(file_name, voice_type, plugin)
        session.mark_complete(file_name)
        session.save()
        socketio.emit("progress", {
            "phase": session.phase,
            "overall_completed": len(session.completed_files),
            "overall_total": len(session.work_list),
            **tracker.snapshot(),
        })

    def phase_cb(phase: str):
        session.phase = phase
        session.save()
        socketio.emit("phase_change", {"phase_name": phase})

    def should_pause() -> bool:
        return _active_session.get("pause_requested", False)

    def worker():
        try:
            summary = run_generation(
                work_list=todo,
                output_mod_dir=output_dir,
                on_progress=progress_cb,
                on_phase_change=phase_cb,
                should_pause=should_pause,
                engine_name=engine_name,
                perf=perf,
            )
            if summary["paused"]:
                session.pause()
                socketio.emit("paused", {"completed": len(session.completed_files),
                                         "total": len(session.work_list)})
            else:
                session.status = SessionStatus.COMPLETED
                session.save()
                socketio.emit("complete", {
                    "generated": summary["generated"],
                    "skipped_error": summary["skipped_error"],
                    "skipped_existing": skipped_existing,
                    "recovered": summary.get("recovered", 0),
                    "output_dir": str(output_dir),
                })
                session.delete()
        except Exception as e:
            logger.exception("Generation worker crashed")
            socketio.emit("error", {"message": str(e), "recoverable": False})

    thread = threading.Thread(target=worker, daemon=True)
    _active_session["thread"] = thread
    thread.start()


@socketio.on("pause")
def on_pause():
    _active_session["pause_requested"] = True
    socketio.emit("pause_acknowledged", {})


@socketio.on("cancel")
def on_cancel():
    """Stop work and delete session state."""
    _active_session["pause_requested"] = True  # force worker to exit
    state: SessionState | None = _active_session.get("state")
    if state is not None:
        state.delete()
    socketio.emit("cancelled", {})


@socketio.on("load_output_voices")
def on_load_output_voices(data):
    """List already-generated voice files in the output mod for preview.

    Works whenever {mo2}/mods/ChineseVoicePack_Auto/sound/voice/ exists, even
    after web UI restart — no scan or generation required.
    """
    try:
        mo2_path = Path(data.get("mo2_path", ""))
        csv_path_raw = data.get("csv_path", "")
        output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
        voice_root = output_dir / "sound" / "voice"

        if not voice_root.exists():
            socketio.emit("output_voices", {
                "items": [],
                "output_dir": str(output_dir),
                "message": f"No generated voices found at {voice_root}.",
            })
            return

        coverage = None
        if csv_path_raw:
            csv_path = Path(csv_path_raw)
            if csv_path.exists():
                try:
                    coverage = get_coverage_index_cached(csv_path)
                except Exception as e:
                    logger.warning(f"CSV load failed for preview: {e}")

        from mo2_pipeline import load_source_map, load_text_overrides
        source_map = load_source_map(output_dir)
        text_overrides = load_text_overrides(output_dir)

        # Register every distinct directory referenced in source_map so the
        # /api/preview endpoint can stream original audio.
        for src in source_map.values():
            try:
                register_preview_root(Path(src).parent)
            except Exception:
                pass

        items = []
        for fuz_path in voice_root.rglob("*.fuz"):
            rel = fuz_path.relative_to(voice_root)
            parts = rel.parts
            if len(parts) < 3:
                continue  # malformed: expect plugin/voice_type/file.fuz
            plugin = parts[0]
            voice_type = parts[1]
            stem = fuz_path.stem
            chinese_text = (
                text_overrides.get(stem)
                or (coverage.get_chinese(stem) if coverage else None)
                or ""
            )
            items.append({
                "stem": stem,
                "voice_type": voice_type,
                "plugin": plugin,
                "chinese_text": chinese_text,
                "source_path": str(fuz_path),
                "original_path": source_map.get(stem, ""),
                "has_override": stem in text_overrides,
            })
        items.sort(key=lambda x: (x["plugin"], x["voice_type"], x["stem"]))

        register_preview_root(voice_root)
        socketio.emit("output_voices", {
            "items": items,
            "output_dir": str(output_dir),
        })
    except Exception as e:
        logger.exception("load_output_voices failed")
        socketio.emit("error", {"message": str(e), "recoverable": True})


@socketio.on("regenerate_voice")
def on_regenerate_voice(data):
    """Regenerate one voice file with user-edited Chinese text.

    Emits 'regen_started' immediately, then 'regen_complete' or 'regen_failed'
    when done. Runs in a background thread so the engine load (~30s on first
    call) doesn't block the SocketIO loop.
    """
    from mo2_pipeline import regenerate_single_file
    try:
        mo2_path = Path(data["mo2_path"])
        stem = data["stem"]
        voice_type = data["voice_type"]
        plugin = data["plugin"]
        new_text = (data.get("new_text") or "").strip()
        if not new_text:
            socketio.emit("regen_failed", {"stem": stem, "message": "Text is empty."})
            return
    except KeyError as e:
        socketio.emit("regen_failed", {"stem": data.get("stem", ""), "message": f"missing field: {e}"})
        return

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    from mo2_pipeline import load_source_map
    source_map = load_source_map(output_dir)
    src = source_map.get(stem, "")
    if not src or not Path(src).exists():
        socketio.emit("regen_failed", {
            "stem": stem,
            "message": "Original source audio is missing — cannot regenerate.",
        })
        return

    socketio.emit("regen_started", {"stem": stem})

    fuz_path = output_dir / "sound" / "voice" / plugin / voice_type / f"{stem}.fuz"
    engine_name = _resolve_engine()

    def worker():
        try:
            regenerate_single_file(
                stem=stem,
                voice_type=voice_type,
                plugin=plugin,
                source_path=Path(src),
                new_text=new_text,
                output_mod_dir=output_dir,
                engine_name=engine_name,
            )
            # Invalidate the preview cache for the rewritten FUZ so the next
            # /api/preview decode reflects the new audio.
            cache_name = f"preview_{abs(hash(str(fuz_path.resolve())))}.wav"
            cache_file = AUDIO_CACHE_DIR / cache_name
            if cache_file.exists():
                try:
                    cache_file.unlink()
                except OSError:
                    pass
            socketio.emit("regen_complete", {
                "stem": stem,
                "new_text": new_text,
                "has_override": True,
            })
        except Exception as e:
            logger.exception("regenerate_single_file failed")
            socketio.emit("regen_failed", {"stem": stem, "message": str(e)})

    threading.Thread(target=worker, daemon=True).start()


@socketio.on("delete_voice")
def on_delete_voice(data):
    """Delete a generated voice file and mark its stem as skipped."""
    from mo2_pipeline import delete_generated_voice
    try:
        mo2_path = Path(data["mo2_path"])
        stem = data["stem"]
        voice_type = data["voice_type"]
        plugin = data["plugin"]
    except KeyError as e:
        socketio.emit("delete_failed", {"stem": data.get("stem", ""), "message": f"missing field: {e}"})
        return

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    selections_path = output_dir / "user_selections.json"
    user_sel = UserSelections.load_or_create(selections_path)
    try:
        deleted = delete_generated_voice(
            stem=stem, voice_type=voice_type, plugin=plugin,
            output_mod_dir=output_dir, user_selections=user_sel,
        )
        socketio.emit("delete_complete", {"stem": stem, "deleted": deleted})
    except Exception as e:
        logger.exception("delete_generated_voice failed")
        socketio.emit("delete_failed", {"stem": stem, "message": str(e)})


@socketio.on("open_filter_csv")
def on_open_filter_csv(data):
    """Open Special.csv or Whitelist.csv in the OS default app.

    Restricted to the two known files only — the endpoint cannot be used
    to open arbitrary paths even though it runs on localhost.
    """
    kind = (data or {}).get("kind", "")
    if kind == "special":
        path = PROJECT_ROOT / "Output_CN" / "Special.csv"
        headers = ["State", "Plugin", "File Name", "Voice Type",
                   "Dialogue 1 - English", "Dialogue 2 - English"]
    elif kind == "whitelist":
        path = PROJECT_ROOT / "Input" / "Whitelist.csv"
        headers = ["State", "Plugin", "File Name", "Voice Type",
                   "Dialogue 1 - English", "Dialogue 2 - English"]
    else:
        socketio.emit("filter_csv_opened", {"ok": False, "message": f"unknown kind: {kind}"})
        return

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            # Create an empty CSV with utf-8-sig BOM (Excel-friendly).
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                import csv as _csv
                _csv.DictWriter(f, fieldnames=headers).writeheader()
        import os as _os
        _os.startfile(str(path))  # type: ignore[attr-defined]  # Windows-only
        socketio.emit("filter_csv_opened", {"ok": True, "kind": kind, "path": str(path)})
    except Exception as e:
        logger.exception("open_filter_csv failed")
        socketio.emit("filter_csv_opened", {"ok": False, "kind": kind, "message": str(e)})


@socketio.on("check_resume")
def on_check_resume(data):
    """On page load: check if an unfinished session exists."""
    mo2_path = Path(data.get("mo2_path", ""))
    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    state_path = output_dir / "_session_state.json"
    state = SessionState.load(state_path)
    if state and state.status in (SessionStatus.IN_PROGRESS, SessionStatus.PAUSED):
        socketio.emit("resume_prompt", {
            "completed": len(state.completed_files),
            "total": len(state.work_list),
            "paused_at": state.paused_at,
        })
    else:
        socketio.emit("no_resume", {})


def main(host: str = "127.0.0.1", port: int = 5000):
    logging.basicConfig(level=logging.INFO)
    logger.info(f"Starting web UI at http://{host}:{port}")
    socketio.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
