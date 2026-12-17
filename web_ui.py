"""Unified Flask + SocketIO Web UI for Immersive Chinese Voice.

Serves as the single mainline interface for human players (100% offline-capable
browser UI) and shares the exact same `mo2_pipeline` / `voice_profiles` /
`voice_studio` core as the Antigravity Agent CLI (`icv_ctl.py`).
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import csv as _csv
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, has_request_context, jsonify, request, send_file, send_from_directory
from flask_socketio import SocketIO

import director_audio as da
import director_review as review
from job_lock import Job, JobBusy
from audio_fx import detect_leading_burst_split
from filter_logic import BLOCKED_TEXTS, diagnose_tts_script_line, load_blocklist, should_skip_voice
from mo2_integration.bsa_extractor import (
    BSAExtractor,
    BSAExtractorError,
    fast_list_bsa_voice_files,
    locate_bsa_tool,
)
from mo2_integration.csv_sync import sync_selections_to_csv
from mo2_integration.mo2_config import MO2Config, MO2ConfigError
from mo2_integration.progress_tracker import ProgressTracker, format_seconds
import director_perf as speedlog
import batch_tuning as tuning
import model_files
from mo2_integration.session_state import SessionState, SessionStatus
from mo2_integration.user_selections import SelectionReason, UserSelections
from mo2_pipeline import (
    OUTPUT_MOD_NAME,
    audition_voice_profile,
    build_work_list,
    delete_audition_history,
    delete_generated_voice,
    filter_completed,
    get_coverage_index_cached,
    get_scan_all_mods_cached,
    inspect_output_qa,
    load_audition_history,
    load_source_map,
    load_splice_overrides,
    load_style_overrides,
    load_text_overrides,
    pack_output_archive,
    refresh_scans,
    regenerate_single_file,
    resolve_coverage_index,
    resolve_output_voices_coverage,
    resolve_source_path,
    run_generation,
    save_splice_override,
    save_text_override,
    _lookup_3tuple_or_stem,
)
from tts_engine import DEFAULT_ENGINE, USER_FACING_ENGINES, cosyvoice3_model, resolve_hf_snapshot
from utils import (
    check_path_part,
    FFMPEG_EXE,
    GenerationManifest,
    RUNALIP_EXE,
    convert_audio_to_wav,
    fast_audio_duration_seconds,
    make_voice_key,
    split_voice_key,
)
from voice_design import (
    DEFAULT_ANCHOR_TEXT_ZH,
    DEFAULT_DESIGN_LIBRARY_DIR,
    DEFAULT_DESIGN_TAKES_DIR,
    DesignedVoiceStore,
    cast_voice_candidates,
    get_voice_archetype,
    list_voice_archetypes,
    resolve_preferred_designer_engine,
)
from voice_profiles import VoiceProfile, VoiceProfileStore
from voice_studio import (
    StudioJob,
    parse_line_table,
    reference_from_recordings,
    synthesize as studio_synthesize,
)
import whitelist_logic as _wl
from whitelist_logic import is_in_whitelist
from yakitori_pack import BML_FUZ_ENCODE, XWMA_ENCODE

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
WEB_UI_DIR = PROJECT_ROOT / "web_ui"
WEB_CONFIG_PATH = PROJECT_ROOT / "web_config.json"

AUDIO_CACHE_DIR = PROJECT_ROOT / "Temp" / "audio_preview_cache"
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
AUDITION_DIR = PROJECT_ROOT / "Temp" / "audition"
AUDITION_DIR.mkdir(parents=True, exist_ok=True)

_allowed_preview_roots: list[Path] = []

app = Flask(__name__, static_folder=str(WEB_UI_DIR), static_url_path="")
app.config["SECRET_KEY"] = "change-me-not-exposed-locally"
socketio = SocketIO(
    app,
    async_mode="gevent",
    ping_timeout=120,
    ping_interval=25,
)


class LocalOnly:
    """Reject requests other websites make to this app through the user's browser.

    An Origin that differs from the Host is a foreign page. A Host that is a domain name
    is DNS rebinding, because players open the page by address or as localhost.
    """

    def __init__(self, wsgi):
        self.wsgi = wsgi

    @staticmethod
    def allowed(host, origin):
        name = urlsplit("//" + host).hostname or ""
        if name not in ("localhost", socket.gethostname().lower()):
            try:
                ipaddress.ip_address(name)
            except ValueError:
                return False
        return origin is None or urlsplit(origin).netloc.lower() == host.lower()

    def __call__(self, environ, start_response):
        try:
            ok = self.allowed(environ.get("HTTP_HOST", ""), environ.get("HTTP_ORIGIN"))
        except ValueError:
            ok = False
        if ok:
            return self.wsgi(environ, start_response)
        start_response("403 Forbidden", [("Content-Type", "text/plain; charset=utf-8")])
        return ["请通过 http://127.0.0.1 打开配音工坊。".encode()]


# Outside the Socket.IO middleware, so it covers HTTP, polling and WebSocket alike.
app.wsgi_app = LocalOnly(app.wsgi_app)


def _load_config() -> dict:
    if WEB_CONFIG_PATH.exists():
        try:
            return json.loads(WEB_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


def _save_config(cfg: dict) -> None:
    da.save_json(WEB_CONFIG_PATH, cfg)


def _hf_model_present(engine_cache: Path, repo_dir_name: str) -> bool:
    snap_dir, _winning_home = resolve_hf_snapshot(engine_cache, repo_dir_name)
    return snap_dir is not None


def _run_in_native_thread(fn, *args, **kwargs):
    """Execute blocking subprocess / GPU I/O on a real OS thread when running under
    gevent WSGI so HTTP/SocketIO requests stay responsive during model warm-up."""
    if app.config.get("TESTING"):
        return fn(*args, **kwargs)
    try:
        import gevent
        hub = gevent.get_hub()
    except ImportError:
        return fn(*args, **kwargs)
    return hub.threadpool.apply(fn, args, kwargs)


def _engine_availability() -> dict:
    """Report which local TTS engines have both their venv AND weights ready."""
    return {name: s["venv"] and s["weights"] for name, s in _engine_status().items()}


def _engine_status() -> dict:
    """Per-engine ``{"venv": bool, "weights": bool}``.

    Kept separate so the UI can say *which* half is missing: the installer can
    download weights fine while the engine venv failed to build, and a bare
    "not installed" next to a full checkpoints folder is undiagnosable.
    """
    base = PROJECT_ROOT

    def venv(folder: str) -> bool:
        return (base / folder / ".venv" / "Scripts" / "python.exe").exists()

    def status(folder: str, weights: bool) -> dict:
        return {"venv": venv(folder), "weights": bool(weights)}

    return {
        "indextts2": status("index-tts", model_files.indextts2_ready(base / "index-tts" / "checkpoints")),
        "voxcpm": status("voxcpm", _hf_model_present(
            base / "voxcpm" / "hf_cache", "models--openbmb--VoxCPM2"
        )),
        "cosyvoice3": status("cosyvoice", cosyvoice3_model(base / "cosyvoice")[0]),
        "qwen": status("qwen-tts", _hf_model_present(
            base / "qwen-tts" / "hf_cache", "models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
        )),
        "qwen_design": status("qwen-tts", _hf_model_present(
            base / "qwen-tts" / "hf_cache", "models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign"
        )),
        "fish": status("fish-speech", (base / "fish-speech" / "checkpoints" / "s2-pro").exists()),
    }


def _resolve_engine(cfg: dict | None = None) -> str:
    cfg = _load_config() if cfg is None else cfg
    available = _engine_availability()
    chosen = cfg.get("tts_engine")
    if chosen and available.get(chosen):
        return chosen

    order = [DEFAULT_ENGINE] + [e for e in USER_FACING_ENGINES if e != DEFAULT_ENGINE] + ["fish"]
    fallback = next((name for name in order if available.get(name)), None)
    if chosen and fallback:
        logger.warning("Configured engine %r is not installed; using %r instead.", chosen, fallback)
    if fallback:
        cfg["tts_engine"] = fallback
        _save_config(cfg)
        return fallback

    return chosen or DEFAULT_ENGINE


def run_system_doctor() -> dict:
    """Inspect GPU VRAM, external audio binaries, and installed engines."""
    gpu_info = {"available": False, "name": "", "vram_total_mb": 0, "driver": ""}
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            first_line = res.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 3:
                gpu_info = {
                    "available": True,
                    "name": parts[0],
                    "vram_total_mb": int(float(parts[1])),
                    "driver": parts[2],
                }
    except Exception:
        pass

    from mo2_integration.bsa_extractor import locate_bsa_tool
    bsarch = locate_bsa_tool()
    tools = {
        "ffmpeg": Path(FFMPEG_EXE).exists() or shutil.which("ffmpeg") is not None,
        "runalip": (PROJECT_ROOT / "Tools" / "Runalip" / "Runalip.exe").exists(),
        "bsarch": bsarch.exists(),
        "xwma_encode": XWMA_ENCODE.exists(),
        "fuz_encode": BML_FUZ_ENCODE.exists(),
    }

    vram = gpu_info["vram_total_mb"]
    if vram >= 7800:
        recommended_engine = "voxcpm"
    elif vram >= 5500:
        recommended_engine = "indextts2"
    elif vram >= 3200:
        recommended_engine = "cosyvoice3"
    else:
        recommended_engine = "cosyvoice3"

    return {
        "gpu": gpu_info,
        "tools": tools,
        "engines": _engine_availability(),
        "recommended_engine": recommended_engine,
    }


def register_preview_root(path: Path) -> None:
    resolved = Path(path).resolve()
    if resolved not in _allowed_preview_roots:
        _allowed_preview_roots.append(resolved)


register_preview_root(AUDITION_DIR)
DEFAULT_DESIGN_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_DESIGN_TAKES_DIR.mkdir(parents=True, exist_ok=True)
register_preview_root(DEFAULT_DESIGN_LIBRARY_DIR)
register_preview_root(DEFAULT_DESIGN_TAKES_DIR)


def _is_allowed_preview_path(target: Path) -> bool:
    resolved = target.resolve()
    for root in _allowed_preview_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


# ---------------------------------------------------------------------------
# HTTP REST Endpoints
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(WEB_UI_DIR, "index.html")


@app.route("/api/config", methods=["GET"])
def api_get_config():
    return jsonify(_load_config())


@app.route("/api/config", methods=["POST"])
def api_save_config():
    incoming = request.get_json(silent=True) or {}
    allowed_keys = {
        "mo2_path", "csv_path", "tts_engine", "language",
        "installed_engines", "perf",
    }
    cfg = _load_config()
    cfg.update({k: v for k, v in incoming.items() if k in allowed_keys})
    _save_config(cfg)
    return jsonify({"ok": True})


@app.route("/api/batch-plan")
def api_batch_plan():
    engine = request.args.get("engine", DEFAULT_ENGINE)
    perf = dict(gpu_workers=request.args.get("workers", 0, type=int),
                batch_steps=request.args.get("steps", 0, type=int))
    n = max(1, request.args.get("count", 36, type=int))
    if (engine not in ("voxcpm", "cosyvoice3", "qwen", "indextts2")
            or perf["gpu_workers"] not in range(4) or perf["batch_steps"] not in (0, *tuning.STEP_OPTIONS)):
        return jsonify(error="Invalid batch options"), 400
    return jsonify(_run_in_native_thread(tuning.live_plan, engine, n, perf))


@app.route("/api/estimate")
def estimate_time():
    cfg = _load_config()
    n = max(0, request.args.get("count", 0, type=int))
    engine = cfg.get("tts_engine") or DEFAULT_ENGINE
    plan = _run_in_native_thread(tuning.live_plan, engine, n, cfg.get("perf"))
    seconds = (plan["estimated_seconds"] or speedlog.estimate(engine, plan["workers"], count=n)) if n else None
    return jsonify(seconds=seconds, batch_plan=plan)


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "service": "mo2-web-ui"})


@app.route("/api/engines")
def api_engines():
    if request.args.get("detail"):
        return jsonify(_engine_status())
    return jsonify(_engine_availability())


@app.route("/api/doctor")
def api_doctor():
    return jsonify(run_system_doctor())


def _detect_mo2_instances() -> list[dict]:
    """Quickly scan common Windows locations for MO2 instances containing `ModOrganizer.ini`."""
    found: list[dict] = []
    seen: set[str] = set()

    def _check_dir(cand: Path) -> None:
        try:
            ini = cand / "ModOrganizer.ini"
            if not ini.is_file():
                return
            key = str(cand.resolve()).lower()
            if key in seen:
                return
            seen.add(key)
            mods_cnt = 0
            mods_dir = cand / "mods"
            if mods_dir.is_dir():
                try:
                    with os.scandir(str(mods_dir)) as it:
                        mods_cnt = sum(1 for e in it if e.is_dir(follow_symlinks=False))
                except OSError:
                    pass
            found.append({"path": str(cand), "name": cand.name, "mod_count": mods_cnt})
        except OSError:
            pass

    # 1. Previously configured path first
    cfg_mo2 = (_load_config().get("mo2_path") or "").strip()
    if cfg_mo2:
        _check_dir(Path(cfg_mo2))

    # 2. LocalAppData\ModOrganizer\*
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        mo_root = Path(local_app) / "ModOrganizer"
        if mo_root.is_dir():
            try:
                for sub in mo_root.iterdir():
                    if sub.is_dir():
                        _check_dir(sub)
            except OSError:
                pass

    # 3. Shallow 2-level probe across common Skyrim drive roots (bounded to ~30ms)
    hints = ("mo2", "skyrim", "modorganizer", "astral", "fox", "nolvus", "wabbajack")
    for drive in ("C", "D", "E", "F", "G", "H"):
        root = Path(f"{drive}:\\")
        if not root.is_dir():
            continue
        try:
            with os.scandir(str(root)) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    low = entry.name.lower()
                    if not any(h in low for h in hints):
                        continue
                    p = Path(entry.path)
                    _check_dir(p)
                    try:
                        with os.scandir(entry.path) as sub_it:
                            for sub in sub_it:
                                if sub.is_dir(follow_symlinks=False):
                                    sp = Path(sub.path)
                                    _check_dir(sp)
                                    # 3rd level only for `<Pack>\SKYRIM SE\MO2`
                                    if any(h in sub.name.lower() for h in ("skyrim", "mo2")):
                                        _check_dir(sp / "MO2")
                    except OSError:
                        pass
        except OSError:
            continue

    return found


@app.route("/api/detect_mo2")
def api_detect_mo2():
    instances = _run_in_native_thread(_detect_mo2_instances)
    return jsonify({"ok": True, "instances": instances})


@app.route("/api/output_plugins")
def api_output_plugins():
    """List plugin folders already generated in `ChineseVoicePack_Auto/sound/voice/`."""
    mo2_path = (request.args.get("mo2_path") or "").strip()
    if not mo2_path:
        return jsonify({"ok": True, "plugins": []})
    voice_root = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME / "sound" / "voice"
    if not voice_root.is_dir():
        return jsonify({"ok": True, "plugins": []})
    plugins = []
    try:
        for pdir in sorted(voice_root.iterdir(), key=lambda p: p.name.lower()):
            if not pdir.is_dir():
                continue
            count = sum(1 for _ in pdir.rglob("*.fuz"))
            if count > 0:
                plugins.append({"name": pdir.name, "count": count})
    except OSError:
        pass
    return jsonify({"ok": True, "plugins": plugins})


@app.route("/api/text_override", methods=["POST"])
def api_text_override():
    """Save a pre-generation or post-generation Chinese text override for a single line."""
    body = request.get_json(silent=True) or {}
    mo2_path = (body.get("mo2_path") or "").strip()
    plugin = (body.get("plugin") or "").strip()
    voice_type = (body.get("voice_type") or "").strip()
    stem = (body.get("stem") or "").strip()
    text = (body.get("text") or "").strip()
    if not mo2_path or not stem or not text:
        return jsonify({"ok": False, "message": "Missing mo2_path, stem, or text"}), 400
    output_dir = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME
    save_text_override(output_dir, stem, text, plugin=plugin, voice_type=voice_type)
    return jsonify({"ok": True, "key": make_voice_key(plugin, voice_type, stem), "text": text})


@app.route("/api/preview")
def api_preview_audio():
    src = request.args.get("path", "")
    if not src:
        abort(400, "missing path")
    src_path = Path(src)
    if not src_path.exists():
        abort(404, "source not found")
    if not _is_allowed_preview_path(src_path):
        abort(403, "path not in allowed roots")

    if src_path.suffix.lower() == ".wav":
        return send_file(src_path, mimetype="audio/wav")

    stat = src_path.stat()
    cache_name = f"preview_{abs(hash((str(src_path.resolve()), stat.st_mtime_ns, stat.st_size)))}.wav"
    cache_path = AUDIO_CACHE_DIR / cache_name
    if not cache_path.exists():
        if not convert_audio_to_wav(src_path, cache_path, temp_dir=AUDIO_CACHE_DIR):
            abort(500, "decode failed")
    return send_file(cache_path, mimetype="audio/wav")


@app.route("/api/profiles", methods=["GET"])
def api_get_profiles():
    mo2_path = request.args.get("mo2_path", "").strip()
    if not mo2_path:
        abort(400, "missing mo2_path")
    store = VoiceProfileStore.load(Path(mo2_path) / "mods" / OUTPUT_MOD_NAME)
    return jsonify({
        "default": store.default_profile.to_dict(),
        "profiles": {k: v.to_dict() for k, v in store.profiles.items()},
        "pronunciation_overrides": store.pronunciation_overrides,
    })


@app.route("/api/profiles", methods=["POST"])
def api_save_profile():
    body = request.get_json(silent=True) or {}
    mo2_path = (body.get("mo2_path") or "").strip()
    if not mo2_path:
        abort(400, "missing mo2_path")
    plugin = (body.get("plugin") or "").strip()
    voice_type = (body.get("voice_type") or "").strip()
    prof_dict = body.get("profile") or {}

    output_dir = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME
    store = VoiceProfileStore.load(output_dir)
    prof = VoiceProfile.from_dict(prof_dict)
    if body.get("is_default") or (not plugin and not voice_type):
        store.default_profile = prof
    else:
        store.set_profile(plugin, voice_type, prof)
    if "pronunciation_overrides" in body and isinstance(body["pronunciation_overrides"], dict):
        store.pronunciation_overrides = {
            str(k): str(v) for k, v in body["pronunciation_overrides"].items() if k
        }
    store.save()
    return jsonify({"ok": True, "profile": prof.to_dict()})


@app.route("/api/audition", methods=["POST"])
def api_audition():
    body = request.get_json(silent=True) or {}
    mo2_path = (body.get("mo2_path") or "").strip()
    source_path = (body.get("source_path") or "").strip()
    text = (body.get("text") or "").strip()
    plugin = (body.get("plugin") or "").strip()
    voice_type = (body.get("voice_type") or "").strip()
    candidate_paths = [Path(p) for p in (body.get("candidate_sources") or []) if p]

    if not mo2_path or not source_path or not text:
        return jsonify({"ok": False, "message": "Missing mo2_path, source_path, or text"}), 400

    src_p = Path(source_path)
    register_preview_root(src_p.parent)
    output_dir = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME
    prof = VoiceProfile.from_dict(body.get("profile") or {})
    engine_name = _resolve_engine()

    try:
        job = Job("试音")
    except JobBusy as exc:
        return jsonify(ok=False, message=str(exc)), 409
    try:
        result = _run_in_native_thread(
            audition_voice_profile,
            source_path=src_p,
            text=text,
            plugin=plugin,
            voice_type=voice_type,
            output_mod_dir=output_dir,
            profile=prof,
            engine_name=engine_name,
            candidate_sources=candidate_paths or None,
            audition_dir=AUDITION_DIR,
            tag=f"{voice_type}_{int(datetime.now().timestamp() * 1000) % 10000000}",
        )
        register_preview_root(AUDITION_DIR)
        return jsonify(result)
    except Exception as exc:
        logger.exception("Audition failed")
        return jsonify({"ok": False, "message": str(exc)}), 500
    finally:
        job.release()


@app.route("/api/audition_history", methods=["GET"])
def api_get_audition_history():
    plugin = (request.args.get("plugin") or "").strip()
    voice_type = (request.args.get("voice_type") or "").strip()
    takes = load_audition_history(AUDITION_DIR, plugin=plugin, voice_type=voice_type)
    register_preview_root(AUDITION_DIR)
    for t_rec in takes:
        orig_p = t_rec.get("original_wav")
        if orig_p:
            try:
                register_preview_root(Path(orig_p).parent)
            except Exception:
                pass
    return jsonify({"ok": True, "takes": takes})


@app.route("/api/audition_history", methods=["DELETE"])
def api_delete_audition_history():
    body = request.get_json(silent=True) or {}
    plugin = (body.get("plugin") or "").strip()
    voice_type = (body.get("voice_type") or "").strip()
    take_id = (body.get("take_id") or "").strip()
    removed = delete_audition_history(
        AUDITION_DIR,
        plugin=plugin,
        voice_type=voice_type,
        take_id=take_id,
    )
    return jsonify({"ok": True, "removed": removed})


_director_progress = {}


@app.route("/api/director/progress")
def director_progress():
    return jsonify(_director_progress)


@app.route("/api/director", methods=["POST"])
def director_action():
    body = request.get_json(silent=True) or {}
    path = (body.get("mo2_path") or "").strip()
    if not path:
        abort(400)
    output = Path(path) / "mods" / OUTPUT_MOD_NAME
    if not (output/"sound"/"voice").is_dir():
        return jsonify(ok=False, message="尚未生成语音"), 400
    if body.get("action") == "review":
        # Only writes the verdict, so lines can be approved while a batch runs.
        try:
            return jsonify(ok=True, **_run_in_native_thread(review.perform, output, body, DEFAULT_ENGINE))
        except Exception as exc:
            logger.exception("Review failed")
            return jsonify(ok=False, message=str(exc)), 400
    try:
        job = Job("导演复核")
    except JobBusy as exc:
        return jsonify(ok=False, message=str(exc)), 409
    _director_progress.update(done=0, total=0)

    def progress(done, total):
        _director_progress.update(done=done, total=total)

    try:
        engine = _resolve_engine() if body.get("action") == "candidate" else DEFAULT_ENGINE
        result = _run_in_native_thread(review.perform, output, body, engine, progress)
        return jsonify(ok=True, **result)
    except Exception as exc:
        logger.exception("Director failed")
        return jsonify(ok=False, message=str(exc)), 400
    finally:
        job.release()


@app.route("/api/qa", methods=["GET"])
def api_qa():
    mo2_path = (request.args.get("mo2_path") or "").strip()
    csv_path = (request.args.get("csv_path") or "").strip()
    decode_stats = request.args.get("decode") == "1"
    if not mo2_path:
        abort(400, "missing mo2_path")
    output_dir = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME
    asr, voiceprint = (request.args.get(k) == "1" for k in ("asr", "voiceprint"))
    try:
        with Job("语音质检") if asr or voiceprint else nullcontext():
            items = _run_in_native_thread(
                inspect_output_qa,
                output_dir,
                mo2_path=mo2_path,
                csv_path=csv_path or None,
                decode_audio_stats=decode_stats,
                transcribe=asr,
                check_speakers=voiceprint,
                limit=0,
            )
    except JobBusy as exc:
        return jsonify(ok=False, message=str(exc)), 409
    offset = max(0, request.args.get("offset", 0, type=int))
    size = min(1000, max(1, request.args.get("limit", 300, type=int)))
    return jsonify({"ok": True, "total": len(items), "items": items[offset:offset+size]})


@app.route("/api/pack_archive", methods=["POST"])
def api_pack_archive():
    body = request.get_json(silent=True) or {}
    mo2_path = (body.get("mo2_path") or "").strip()
    archive_name = Path((body.get("archive_name") or "").strip()).name
    plugins = body.get("plugins") or None
    if not mo2_path:
        return jsonify({"ok": False, "message": "Missing mo2_path"}), 400
    output_dir = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME
    target = (PROJECT_ROOT / "Output_CN" / archive_name) if archive_name else None
    try:
        keys = accept = None
        changed = []
        if body.get("approved_only"):
            rows = _run_in_native_thread(_collect_preview_items, Path(mo2_path), "")
            keys = {r["key"]: r for r in rows["items"] if r["review"] == "approved"
                    and r["has_lip"] and "decode_failed" not in r["flags"]}
            if not keys:
                return jsonify(ok=False, message="没有可发布的已通过条目"), 400

            def accept(key, copied):
                # A running batch may have replaced the file since it was approved.
                same = review.is_revision(keys[key], copied)
                if not same:
                    changed.append(key)
                return same
        try:
            built = _run_in_native_thread(pack_output_archive, output_dir, archive_path=target, plugins=plugins,
                                          allowed_keys=set(keys) if keys else None, accept=accept)
        except ValueError:
            if not changed:
                raise
            return jsonify(ok=False, message="已通过的语音在导出时被重新生成，请复核后再导出"), 409
        return jsonify({"ok": True, "archive_path": str(built), "skipped_changed": changed})
    except Exception as exc:
        logger.exception("Archive packing failed")
        return jsonify({"ok": False, "message": str(exc)}), 500


@app.route("/api/studio/synthesize", methods=["POST"])
def api_studio_synthesize():
    body = request.get_json(silent=True) or {}
    lines_raw = body.get("lines_text") or ""
    plugin = (body.get("plugin") or "").strip()
    voice_type = (body.get("voice_type") or "").strip()
    ref_path_raw = (body.get("reference_path") or "").strip()
    designed_voice_id = (body.get("designed_voice_id") or "").strip()
    control = (body.get("control") or "").strip()
    fx_preset = (body.get("fx_preset") or "none").strip()
    output_dir_raw = (body.get("output_dir") or "").strip()
    engine_name = (body.get("engine") or "").strip() or _resolve_engine()
    speed = float(body.get("speed") or 1.0)

    if not plugin or not voice_type or (not ref_path_raw and not designed_voice_id) or not output_dir_raw:
        return jsonify({"ok": False, "message": "请填写完整的插件名、语音类型、参考声线（本地音频或专属声线库）和输出目录"}), 400

    lines, parse_errors = parse_line_table(lines_raw)
    if parse_errors:
        return jsonify({"ok": False, "message": "\n".join(parse_errors)}), 400
    if not lines:
        return jsonify({"ok": False, "message": "未解析到有效台词行"}), 400

    out_dir = Path(output_dir_raw)
    try:
        lock = Job("新台词工坊")
    except JobBusy as exc:
        return jsonify(ok=False, message=str(exc)), 409
    try:
        ref_p: Path | None = None
        if not designed_voice_id:
            cand_p = Path(ref_path_raw)
            if cand_p.is_dir():
                # Written under the lock: another job may be reading the same file.
                check_path_part(voice_type, "语音类型")
                pooled = AUDITION_DIR / f"studio_bank_{voice_type}.wav"
                ref_p = reference_from_recordings([cand_p], pooled)
                if not ref_p:
                    return jsonify({"ok": False, "message": f"目录中未找到可用参考音频: {cand_p}"}), 400
            elif not cand_p.is_file():
                return jsonify({"ok": False, "message": f"参考音频文件不存在: {cand_p}"}), 400
            else:
                ref_p = cand_p
        job = StudioJob(
            extras={"perf": _load_config().get("perf") or {}},
            lines=lines,
            plugin=plugin,
            voice_type=voice_type,
            reference=ref_p,
            output_dir=out_dir,
            engine_name=engine_name,
            speed=speed,
            designed_voice_id=designed_voice_id,
            control=control,
            fx_preset=fx_preset,
        )
        results = _run_in_native_thread(studio_synthesize, job)
        register_preview_root(out_dir)
        return jsonify({
            "ok": True,
            "succeeded": sum(1 for r in results if r.ok),
            "batch_plan": job.extras.get("batch_plan"),
            "total": len(results),
            "output_dir": str(out_dir),
            "results": [
                {"file_name": r.file_name, "text": r.text, "ok": r.ok, "fuz": str(r.fuz or ""), "error": r.error}
                for r in results
            ],
        })
    except Exception as exc:
        logger.exception("Voice Studio synthesis failed")
        return jsonify({"ok": False, "message": str(exc)}), 500
    finally:
        lock.release()


@app.route("/api/voice_design/presets", methods=["GET"])
def api_voice_design_presets():
    avail = _engine_availability()
    return jsonify({
        "ok": True,
        "archetypes": list_voice_archetypes(),
        "default_anchor_text": DEFAULT_ANCHOR_TEXT_ZH,
        "preferred_designer": resolve_preferred_designer_engine(),
        "designers": {
            "qwen_design": bool(avail.get("qwen_design")),
            "voxcpm": bool(avail.get("voxcpm")),
        },
    })


@app.route("/api/voice_design/library", methods=["GET"])
def api_voice_design_library_list():
    store = DesignedVoiceStore.load()
    register_preview_root(store.library_dir)
    return jsonify({
        "ok": True,
        "voices": [v.to_dict() for v in store.list_voices()],
    })


@app.route("/api/voice_design/library", methods=["POST"])
def api_voice_design_library_save():
    body = request.get_json(silent=True) or {}
    src_wav = (body.get("wav_path") or "").strip()
    name = (body.get("name") or "").strip()
    if not src_wav or not Path(src_wav).is_file():
        return jsonify({"ok": False, "message": "未找到候选试听音频文件"}), 400
    if not name:
        return jsonify({"ok": False, "message": "请为该角色声线填写一个名称"}), 400

    archetype_id = (body.get("archetype_id") or "").strip()
    arch = get_voice_archetype(archetype_id) if archetype_id else None
    store = DesignedVoiceStore.load()
    dv = store.register_from_wav(
        src_wav=Path(src_wav),
        name=name,
        designer_engine=(body.get("designer_engine") or "qwen_design").strip(),
        design_prompt=(body.get("design_prompt") or (arch.design_prompt if arch else "")).strip(),
        anchor_text=(body.get("anchor_text") or (arch.anchor_text if arch else "")).strip(),
        archetype_id=archetype_id,
        recommended_control=(body.get("recommended_control") or (arch.recommended_control if arch else "")).strip(),
        recommended_fx=(body.get("recommended_fx") or (arch.recommended_fx if arch else "none")).strip(),
        seed=int(body.get("seed") or 42),
    )
    register_preview_root(store.library_dir)
    return jsonify({"ok": True, "voice": dv.to_dict()})


@app.route("/api/voice_design/library", methods=["DELETE"])
def api_voice_design_library_delete():
    body = request.get_json(silent=True) or {}
    vid = (body.get("voice_id") or "").strip()
    store = DesignedVoiceStore.load()
    removed = store.delete(vid)
    return jsonify({"ok": removed, "voice_id": vid}), (200 if removed else 404)


@app.route("/api/voice_design/cast", methods=["POST"])
def api_voice_design_cast():
    body = request.get_json(silent=True) or {}
    prompt = (body.get("design_prompt") or "").strip()
    anchor_text = (body.get("anchor_text") or "").strip()
    archetype_id = (body.get("archetype_id") or "").strip()
    designer = (body.get("designer_engine") or "").strip() or None
    takes = int(body.get("num_takes") or 3)
    seed = int(body.get("base_seed") or 42)

    try:
        job = Job("声线设计")
    except JobBusy as exc:
        return jsonify(ok=False, message=str(exc)), 409
    try:
        res = _run_in_native_thread(
            cast_voice_candidates,
            design_prompt=prompt,
            anchor_text=anchor_text,
            designer_engine=designer,
            num_takes=takes,
            base_seed=seed,
            archetype_id=archetype_id,
            takes_dir=DEFAULT_DESIGN_TAKES_DIR,
        )
        register_preview_root(DEFAULT_DESIGN_TAKES_DIR)
        return jsonify(res)
    except Exception as exc:
        logger.exception("Voice design casting failed")
        return jsonify({"ok": False, "message": str(exc)}), 500
    finally:
        job.release()


@app.route("/api/detect_splice", methods=["POST"])
def api_detect_splice():
    """Detect the leading laugh/sigh/breath valley split point in an original voice clip."""
    body = request.get_json(silent=True) or {}
    src = (body.get("source_path") or "").strip()
    if not src or not Path(src).is_file():
        return jsonify({"ok": False, "message": "未找到原始语音文件"}), 404
    src_path = Path(src)
    cache_wav = AUDIO_CACHE_DIR / f"splice_{abs(hash(str(src_path.resolve())))}.wav"
    if not cache_wav.is_file():
        if not convert_audio_to_wav(src_path, cache_wav, temp_dir=AUDIO_CACHE_DIR):
            return jsonify({"ok": False, "message": "原声解码失败"}), 500
    split_sec = detect_leading_burst_split(cache_wav)
    return jsonify({"ok": True, "suggested_splice_sec": split_sec})


@app.route("/api/export_showcase", methods=["POST"])
def api_export_showcase():
    """Export an interactive HTML bilingual & A/B comparison page bundle."""
    from comparison_page import export_comparison_html

    body = request.get_json(silent=True) or {}
    mo2_path = (body.get("mo2_path") or "").strip()
    if not mo2_path:
        return jsonify({"ok": False, "message": "Missing mo2_path"}), 400
    plugins = body.get("plugins") or None
    title = (body.get("title") or "").strip()
    out_dir_raw = (body.get("output_dir") or "").strip()
    try:
        res = _run_in_native_thread(
            export_comparison_html,
            mo2_path=Path(mo2_path),
            output_dir=Path(out_dir_raw) if out_dir_raw else None,
            plugins=plugins,
            title=title,
        )
        return jsonify(res)
    except Exception as exc:
        logger.exception("Showcase export failed")
        return jsonify({"ok": False, "message": str(exc)}), 500


@app.route("/api/qa/repair_lips", methods=["POST"])
def api_qa_repair_lips():
    """Losslessly inject missing FaceFX `.lip` mouth sync into existing `.fuz` files."""
    from mo2_pipeline import repair_missing_fuz_lips

    body = request.get_json(silent=True) or {}
    mo2_path = (body.get("mo2_path") or "").strip()
    if not mo2_path:
        return jsonify({"ok": False, "message": "Missing mo2_path"}), 400
    csv_raw = (body.get("csv_path") or "").strip() or None
    out_dir = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME
    try:
        job = Job("口型修复")
    except JobBusy as exc:
        return jsonify(ok=False, message=str(exc)), 409
    try:
        res = _run_in_native_thread(
            repair_missing_fuz_lips,
            out_dir,
            mo2_path=Path(mo2_path),
            csv_path=csv_raw,
        )
        return jsonify(res)
    except Exception as exc:
        logger.exception("repair_missing_fuz_lips failed")
        return jsonify({"ok": False, "message": str(exc)}), 500
    finally:
        job.release()


# ---------------------------------------------------------------------------
# Socket.IO Interactive Wizard Events
# ---------------------------------------------------------------------------

_active_session: dict = {
    "state": None,
    "pause_requested": False,
    "cancelled": False,
    "running": False,
    "plan": None,
    "thread": None,
    "mo2_path": "",
}


def _reply(event: str, payload: dict) -> None:
    """Answer only the window that asked. Others may be following a batch."""
    socketio.emit(event, payload, to=getattr(request, "sid", None) if has_request_context() else None)


@socketio.on("connect")
def on_connect():
    logger.info("Client connected")


@socketio.on("disconnect")
def on_disconnect():
    logger.info("Client disconnected")


def _count_existing_voiced_relpaths(mo2_path: Path) -> set[str]:
    """Fast `os.scandir` scan of already-generated `.fuz` files in `ChineseVoicePack_Auto`."""
    voice_root = Path(mo2_path) / "mods" / OUTPUT_MOD_NAME / "sound" / "voice"
    if not voice_root.is_dir():
        return set()
    existing: set[str] = set()
    stack: list[tuple[str, str]] = [(str(voice_root), "sound/voice")]
    while stack:
        cur_dir, cur_rel = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, f"{cur_rel}/{entry.name.lower()}"))
                        elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".fuz"):
                            stem_l = entry.name[:-4].lower()
                            existing.add(f"{cur_rel}/{stem_l}")
                    except OSError:
                        continue
        except OSError:
            continue
    return existing


def _build_scan_payload(mo2_path: Path, csv_path_raw: str | Path | None) -> dict:
    """Scan MO2 mods (loose voices, BSAs, DBVO, FX) and compute Chinese coverage
    from LazyVoiceFinder CSV and/or direct ESP/ILSTRINGS parsing!
    """
    config = MO2Config.load(mo2_path)
    # Scanning means looking again. Later steps reuse this result.
    refresh_scans()
    scans = get_scan_all_mods_cached(config)

    # Pre-probe ALL mods containing `.bsa` files (including hybrid mods that ship both
    # loose `sound/voice/` files AND voiced `.bsa` archives in the same folder) via the
    # pure-Python binary BSA header table (<100ms for 180+ BSAs), falling back to BSArch
    # only for unrecognized archive headers. 0-voice texture/mesh BSAs are filtered out.
    bsa_rels_by_mod: dict[str, list[Path]] = {}
    bsa_unrecognized_mods: set[str] = set()
    bsa_non_voice_skipped = 0
    bsa_extractor: BSAExtractor | None = None
    bsa_tool_checked = False
    for scan in scans:
        if scan.has_bsa:
            mod_bsa_rels: list[Path] = []
            any_unrecognized = False
            for bsa_p in scan.bsa_files:
                fast_rels = fast_list_bsa_voice_files(bsa_p)
                if fast_rels is None:
                    if not bsa_tool_checked:
                        bsa_tool_checked = True
                        tool = locate_bsa_tool()
                        if tool.exists():
                            bsa_extractor = BSAExtractor(tool_path=tool)
                    if bsa_extractor is not None:
                        try:
                            fast_rels = bsa_extractor.list_voice_files(bsa_p)
                        except BSAExtractorError as exc:
                            logger.debug("BSArch list fallback failed for %s: %s", bsa_p.name, exc)
                            fast_rels = None
                if fast_rels is None:
                    any_unrecognized = True
                elif fast_rels:
                    mod_bsa_rels.extend(fast_rels)
            if mod_bsa_rels:
                bsa_rels_by_mod[scan.name] = mod_bsa_rels
            if any_unrecognized:
                bsa_unrecognized_mods.add(scan.name)
            elif not mod_bsa_rels and not scan.has_audio:
                bsa_non_voice_skipped += 1

    all_voice_rels = [vf.relative_path for s in scans for vf in s.loose_voice_files]
    for rel_list in bsa_rels_by_mod.values():
        all_voice_rels.extend(rel_list)

    # Step 1/2 scan only needs Chinese coverage counts; defer English backup/zip parsing until synthesis
    coverage, _combat = resolve_coverage_index(
        config, csv_path_raw, scans, all_voice_rels, include_english_fallback=False
    )
    existing_voiced = _count_existing_voiced_relpaths(mo2_path)

    loose_audio_mods = []
    bsa_only_mods = []
    dbvo_mods = []
    fx_mods = []

    for scan in scans:
        if scan.has_audio:
            loose_rels = [vf.relative_path for vf in scan.loose_voice_files]
            bsa_rels = bsa_rels_by_mod.get(scan.name, [])
            # Merge BSA voices first, then loose voices so loose files win on overlap and
            # hybrid mods (loose + BSA voices) report their true combined voice count & coverage.
            merged_map: dict[str, Path] = {}
            for rp in bsa_rels:
                merged_map[rp.with_suffix("").as_posix().lower()] = rp
            for rp in loose_rels:
                merged_map[rp.with_suffix("").as_posix().lower()] = rp
            rel_paths = list(merged_map.values())
            cov = coverage.coverage_for(rel_paths)
            voiced_cnt = (
                sum(1 for k in merged_map if k in existing_voiced)
                if (existing_voiced and merged_map)
                else 0
            )
            loose_keys = {rp.with_suffix("").as_posix().lower() for rp in loose_rels}
            bsa_extra_cnt = sum(1 for k in merged_map if k not in loose_keys)
            loose_audio_mods.append({
                "name": scan.name,
                "voice_count": len(rel_paths),
                "loose_voice_count": len(loose_keys),
                "bsa_voice_count": bsa_extra_cnt,
                "bsa_count": len(scan.bsa_files),
                "size_bytes": scan.total_size_bytes,
                "coverage_covered": cov.covered,
                "coverage_total": cov.total,
                "coverage_percent": round(cov.percent, 1),
                "voiced_count": voiced_cnt,
            })
        elif scan.has_bsa and (scan.name in bsa_rels_by_mod or scan.name in bsa_unrecognized_mods):
            bsa_rels = bsa_rels_by_mod.get(scan.name, [])
            # Deduplicate across multi-BSA mods by extensionless relative path
            dedup_rels_map = {rp.with_suffix("").as_posix().lower(): rp for rp in bsa_rels}
            dedup_rels = list(dedup_rels_map.values())
            cov = coverage.coverage_for(dedup_rels)
            voiced_cnt = (
                sum(1 for k in dedup_rels_map if k in existing_voiced)
                if (existing_voiced and dedup_rels_map)
                else 0
            )
            bsa_size = sum((bp.stat().st_size for bp in scan.bsa_files if bp.exists()), 0)
            bsa_only_mods.append({
                "name": scan.name,
                "voice_count": len(dedup_rels),
                "bsa_count": len(scan.bsa_files),
                "size_bytes": bsa_size,
                "coverage_covered": cov.covered,
                "coverage_total": cov.total,
                "coverage_percent": round(cov.percent, 1),
                "voiced_count": voiced_cnt,
            })

        if scan.has_dbvo:
            dbvo_mods.append({
                "name": scan.name,
                "voice_count": len(scan.dbvo_audio_files),
                "json_count": len(scan.dbvo_json_files),
            })
        if scan.has_fx:
            fx_mods.append({
                "name": scan.name,
                "voice_count": len(scan.fx_audio_files),
            })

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
        "bsa_non_voice_skipped": bsa_non_voice_skipped,
        "dbvo_mods": dbvo_mods,
        "fx_mods": fx_mods,
        "esp_mode": not bool(csv_path_raw and str(csv_path_raw).strip()),
    }


@socketio.on("start_scan")
def on_start_scan(data):
    mo2_path = Path(data.get("mo2_path", ""))
    csv_raw = (data.get("csv_path") or "").strip()
    try:
        payload = _run_in_native_thread(_build_scan_payload, mo2_path, csv_raw or None)
        config = MO2Config.load(mo2_path)
        register_preview_root(config.mods_dir)
        register_preview_root(config.game_path / "Data")
        register_preview_root(PROJECT_ROOT / "Temp" / "bsa_cache")
    except MO2ConfigError as exc:
        socketio.emit("error", {"message": str(exc), "recoverable": True})
        return
    except FileNotFoundError as exc:
        socketio.emit("error", {"message": str(exc), "recoverable": True})
        return
    except Exception as exc:
        logger.exception("Scan failed")
        socketio.emit("error", {"message": f"Scan failed: {exc}", "recoverable": False})
        return

    socketio.emit("scan_result", payload)


@socketio.on("build_voice_list")
def on_build_voice_list(data):
    """Return the per-file list for Step 3 after mod selection."""
    try:
        mo2_path = Path(data["mo2_path"])
        csv_raw = (data.get("csv_path") or "").strip() or None
        selected_mods = data.get("selected_mod_names", [])
        vanilla_bsas = data.get("selected_vanilla_bsas", [])
        bsa_mods = data.get("selected_bsa_mod_names", [])
        dbvo_mods = data.get("selected_dbvo_mod_names", [])
        fx_mods = data.get("selected_fx_mod_names", [])

        output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
        selections_path = output_dir / "user_selections.json"
        user_sel = UserSelections.load_or_create(selections_path)

        work = _run_in_native_thread(
            build_work_list,
            mo2_root=mo2_path,
            csv_path=csv_raw,
            selected_mod_names=selected_mods,
            selected_vanilla_bsas=vanilla_bsas,
            selected_bsa_mod_names=bsa_mods,
            selected_dbvo_mod_names=dbvo_mods,
            selected_fx_mod_names=fx_mods,
            user_selections=None,
            apply_legacy_filter=False,
        )

        try:
            BLOCKED_TEXTS.clear()
            load_blocklist()
            _wl._WHITELIST_DATA = None
            _wl.load_whitelist()
            has_filter = True
        except Exception:
            has_filter = False

        items = []
        for w in work:
            is_skipped = user_sel.is_skipped(w.stem, voice_type=w.voice_type, plugin=w.plugin)
            is_forced = user_sel.is_force_generated(w.stem, voice_type=w.voice_type, plugin=w.plugin)
            filter_skipped = False
            filter_reason = ""
            whitelisted = False
            if has_filter and w.kind == "voice":
                whitelisted = is_in_whitelist(w.stem, w.voice_type, w.plugin)
                if not whitelisted:
                    skip, reason, _ = should_skip_voice(
                        file_name=w.stem,
                        raw_text=w.raw_chinese_text or w.chinese_text,
                        voice_type=w.voice_type,
                        dialogue_2=w.chinese_text,
                    )
                    filter_skipped = bool(skip)
                    filter_reason = reason or ""
            items.append({
                "key": w.key,
                "stem": w.stem,
                "voice_type": w.voice_type,
                "plugin": w.plugin,
                "kind": w.kind,
                "chinese_text": w.chinese_text,
                "raw_chinese_text": w.raw_chinese_text,
                "english_text": w.english_text,
                "stage_notes": w.stage_notes,
                "script_pitfalls": diagnose_tts_script_line(w.raw_chinese_text or "", w.chinese_text or "", w.stem),
                "source_path": str(w.source_path),
                "source_mod": w.source_mod,
                "skipped": is_skipped,
                "force_generate": is_forced,
                "filter_skipped": filter_skipped,
                "filter_reason": filter_reason,
                "whitelisted": whitelisted,
            })
        socketio.emit("voice_list", {"items": items})
    except Exception as exc:
        logger.exception("build_voice_list failed")
        socketio.emit("error", {"message": str(exc), "recoverable": True})


@socketio.on("start_process")
def on_start_process(data):
    """Kick off generation in a background thread."""
    try:
        job = Job("批量配音")
    except JobBusy as exc:
        _reply("error", {"message": str(exc), "recoverable": True})
        return
    # Reset here, not after the list is built, so a pause pressed meanwhile still counts.
    _active_session.update(state=None, pause_requested=False, cancelled=False, running=True, plan=None,
                           mo2_path=str(data.get("mo2_path") or ""))

    def finish(event):
        # Release first. The page may start the next job as soon as it hears the result.
        _active_session["running"] = False
        job.release()
        if event:
            socketio.emit(*event)

    try:
        worker = _prepare_process(data)
        if worker and _active_session["cancelled"]:
            _active_session["state"].delete()
            worker = None
            event = ("cancelled", {})
        else:
            event = None
    except Exception as exc:
        logger.exception("Could not start generation")
        worker, event = None, ("error", {"message": str(exc), "recoverable": False})
    if worker is None:
        finish(event)
        return

    def run():
        event = None
        try:
            event = worker()
        finally:
            finish(event)

    _active_session["thread"] = threading.Thread(target=run, daemon=True)
    _active_session["thread"].start()


def _prepare_process(data):
    """Build the job. Returns the function that runs it, or None after reporting a problem."""
    try:
        mo2_path = Path(data["mo2_path"])
        csv_raw = (data.get("csv_path") or "").strip() or None
        selected_mods = data.get("selected_mod_names", [])
        vanilla_bsas = data.get("selected_vanilla_bsas", [])
        bsa_mods = data.get("selected_bsa_mod_names", [])
        dbvo_mods = data.get("selected_dbvo_mod_names", [])
        fx_mods = data.get("selected_fx_mod_names", [])
        per_file_selections = data.get("per_file_selections", {})
    except KeyError as exc:
        socketio.emit("error", {"message": f"missing field: {exc}", "recoverable": True})
        return

    saved: SessionState | None = None
    if data.get("resume"):
        refresh_scans()
        saved = SessionState.load(mo2_path / "mods" / OUTPUT_MOD_NAME / "_session_state.json")
        if saved:
            selected_mods = saved.selected_mods
            chosen = saved.selection
            if chosen:
                csv_raw = chosen.get("csv_path")
                vanilla_bsas, bsa_mods, dbvo_mods, fx_mods = (
                    chosen.get(k, []) for k in ("vanilla_bsas", "bsa_mods", "dbvo_mods", "fx_mods"))

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    output_dir.mkdir(parents=True, exist_ok=True)
    selections_path = output_dir / "user_selections.json"
    state_path = output_dir / "_session_state.json"

    user_sel = UserSelections.load_or_create(selections_path)
    # Clear first: an old entry that covered several speakers is then replaced line by line.
    for raw_key, verdict in sorted(per_file_selections.items(), key=lambda kv: kv[1] in ("skip", "force")):
        p, vt, bare_stem = split_voice_key(raw_key) if "/" in raw_key else ("", "", raw_key)
        if verdict == "skip":
            user_sel.mark_skip(bare_stem, voice_type=vt, plugin=p, reason=SelectionReason.USER)
        elif verdict == "force":
            user_sel.mark_force_generate(bare_stem, voice_type=vt, plugin=p, reason=SelectionReason.USER)
        else:
            user_sel.clear(bare_stem, voice_type=vt, plugin=p)
    user_sel.save()

    try:
        sync_selections_to_csv(
            user_sel,
            special_csv=PROJECT_ROOT / "Output_CN" / "Special.csv",
            whitelist_csv=PROJECT_ROOT / "Input" / "Whitelist.csv",
        )
    except Exception as exc:
        logger.warning("CSV sync failed (non-fatal): %s", exc)

    work = _run_in_native_thread(
        build_work_list,
        mo2_root=mo2_path,
        csv_path=csv_raw,
        selected_mod_names=selected_mods,
        selected_vanilla_bsas=vanilla_bsas,
        selected_bsa_mod_names=bsa_mods,
        selected_dbvo_mod_names=dbvo_mods,
        selected_fx_mod_names=fx_mods,
        user_selections=user_sel,
    )

    if saved and not saved.selection and set(saved.work_list) - {w.key for w in work}:
        # Before 4.5.1 only loose mods were stored. Finishing now would silently drop the rest.
        socketio.emit("error", {"message": "这份旧进度没有记录 BSA、原版、DBVO 或音效 Mod 的勾选。"
                                           "请重新勾选后开始生成，已完成的台词会自动跳过。", "recoverable": False})
        return

    engine_name = _resolve_engine()
    perf = _load_config().get("perf")

    todo, skipped_existing = filter_completed(
        work, output_dir, engine_name=engine_name, perf=perf
    )

    completed_files = list(saved.completed_files) if saved else []
    all_keys = saved.work_list if saved else [w.key for w in work]
    started_at = saved.started_at if saved else datetime.now(timezone.utc).isoformat()

    already_done = {w.key for w in work} - {w.key for w in todo}
    completed_files.extend(sorted(already_done.difference(completed_files)))

    session = SessionState(
        path=state_path,
        status=SessionStatus.IN_PROGRESS,
        phase="prepare",
        work_list=all_keys,
        completed_files=completed_files,
        selected_mods=selected_mods,
        started_at=started_at,
        selection=dict(csv_path=csv_raw, vanilla_bsas=vanilla_bsas, bsa_mods=bsa_mods,
                       dbvo_mods=dbvo_mods, fx_mods=fx_mods),
    )
    session.save()
    last_saved = time.monotonic()

    _active_session["state"] = session

    tracker = ProgressTracker(total=len(todo))

    def plan_cb(plan, jobs):
        nonlocal tracker
        workers = plan["workers"]
        prediction = speedlog.estimate(engine_name, workers, jobs) if jobs else None
        tracker = ProgressTracker(total=len(jobs), prior_seconds=prediction)
        _active_session["plan"] = {
            "eta_display": format_seconds(prediction) if prediction else None,
            "gpu_workers": workers,
            "batch_plan": plan,
            "total": len(all_keys),
            "todo": len(jobs),
            "verified": len(session.completed_files),
            "skipped_existing": skipped_existing,
            "engine": plan["engine"] if jobs else engine_name,
        }
        socketio.emit("work_planned", _active_session["plan"])

    def progress_cb(file_name: str, voice_type: str, plugin: str):
        tracker.advance(file_name, voice_type, plugin)
        # Completion is recorded only after the installed output passes validation.
        socketio.emit("progress", {
            "phase": session.phase,
            "overall_completed": len(session.completed_files),
            "overall_total": len(session.work_list),
            **tracker.snapshot(),
        })

    def verified_cb(key):
        nonlocal last_saved
        session.mark_complete(key)
        # The manifest is the real record. Rewriting the whole session per line costs tens of GB.
        if time.monotonic() - last_saved > 3:
            session.save()
            last_saved = time.monotonic()
        count = len(session.completed_files)
        if count % 10 == 0 or count == len(all_keys):
            socketio.emit("verified", {"done": count, "total": len(all_keys)})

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
                on_verified=verified_cb,
                on_plan=plan_cb,
                on_phase_change=phase_cb,
                should_pause=should_pause,
                engine_name=engine_name,
                perf=perf,
                reference_pool=work,
            )
            if _active_session["cancelled"]:
                session.delete()
                return "cancelled", {}
            if summary["paused"] or summary["skipped_error"]:
                if summary["skipped_error"]:
                    first = next(iter(summary.get("errors") or []), None)
                    detail = f"。首条：{first['key']}（{first['message']}）" if first else ""
                    socketio.emit("error", {"message": f"{summary['skipped_error']} 条失败，保留原文件和可恢复进度{detail}", "recoverable": True})
                session.pause()
                return "paused", {
                    "completed": len(session.completed_files),
                    "total": len(session.work_list),
                }
            else:
                session.delete()
                return "complete", {
                    "generated": summary["generated"],
                    "verified_keys": summary["verified_keys"],
                    "performance": summary.get("performance"),
                    "skipped_error": summary["skipped_error"],
                    "skipped_existing": skipped_existing,
                    "recovered": summary.get("recovered", 0),
                    "output_dir": str(output_dir),
                }
        except Exception as exc:
            logger.exception("Generation worker crashed")
            if _active_session["cancelled"]:
                session.delete()
            return "error", {"message": str(exc), "recoverable": False}

    return worker


@socketio.on("pause")
def on_pause():
    _active_session["pause_requested"] = True
    socketio.emit("pause_acknowledged", {})


@socketio.on("cancel")
def on_cancel(data=None):
    """Stop the running batch or, given `mo2_path`, throw away the saved progress found there."""
    mo2_path = ((data or {}).get("mo2_path") or "").strip()
    if _active_session["running"] and not mo2_path:
        # The job removes its own progress file once it has stopped, or its last save would bring it back.
        _active_session.update(cancelled=True, pause_requested=True)
        socketio.emit("pause_acknowledged", {})
        return
    if mo2_path:
        if _active_session["running"] and os.path.normcase(os.path.abspath(mo2_path)) == os.path.normcase(
                os.path.abspath(_active_session.get("mo2_path") or "")):
            # An old window asks about progress that a batch has picked up since.
            _reply("job_running", {"plan": _live_plan()})
            return
        (Path(mo2_path) / "mods" / OUTPUT_MOD_NAME / "_session_state.json").unlink(missing_ok=True)
    _reply("cancelled", {})


def _live_plan() -> dict | None:
    plan, session = _active_session["plan"], _active_session["state"]
    return {**plan, "verified": len(session.completed_files)} if plan and session else plan


def _collect_preview_items(mo2_path: Path, csv_path_raw: str) -> dict:
    """Gather already-generated `.fuz` entries with Direct-ESP/manifest text & true audio durations."""
    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    voice_root = output_dir / "sound" / "voice"

    if not voice_root.exists():
        return {
            "items": [],
            "output_dir": str(output_dir),
            "message": f"No generated voices found at {voice_root}.",
        }

    items = inspect_output_qa(output_dir, mo2_path=mo2_path, csv_path=csv_path_raw or None, limit=0)
    register_preview_root(voice_root)
    for item in items:
        if item["original_path"]:
            register_preview_root(Path(item["original_path"]).parent)
    register_preview_root(review.library(output_dir))
    return {"items": review.enrich(output_dir, items), "output_dir": str(output_dir)}


@socketio.on("load_output_voices")
def on_load_output_voices(data):
    """List already-generated voice files with QA suspicion scores & 3-tuple keys."""
    try:
        mo2_path = Path(data.get("mo2_path", ""))
        csv_path_raw = (data.get("csv_path") or "").strip()
        payload = _run_in_native_thread(_collect_preview_items, mo2_path, csv_path_raw)
        socketio.emit("output_voices", payload)
    except Exception as exc:
        logger.exception("load_output_voices failed")
        socketio.emit("error", {"message": str(exc), "recoverable": True})


@socketio.on("regenerate_voice")
def on_regenerate_voice(data):
    try:
        mo2_path = Path(data["mo2_path"])
        stem = data["stem"]
        voice_type = data["voice_type"]
        plugin = data["plugin"]
        new_text = (data.get("new_text") or "").strip()
        raw_style = data.get("style_override", ...)
        style_arg = (
            ...
            if raw_style is Ellipsis
            else (None if raw_style is None else str(raw_style).strip())
        )
        tail_arg = data.get("splice_tail_from_sec")
        raw_splice = data.get("splice_prefix_sec")
        splice_arg = float(raw_splice) if (raw_splice is not None and str(raw_splice).strip() != "") else None
        key = make_voice_key(plugin, voice_type, stem)
        if not new_text:
            socketio.emit("regen_failed", {"key": key, "stem": stem, "message": "Text is empty."})
            return
    except KeyError as exc:
        socketio.emit("regen_failed", {"key": "", "stem": data.get("stem", ""), "message": f"missing field: {exc}"})
        return

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    source_map = load_source_map(output_dir)
    src = resolve_source_path(source_map, plugin, voice_type, stem)
    if not src or not Path(src).exists():
        socketio.emit("regen_failed", {
            "key": key,
            "stem": stem,
            "message": "Original source audio is missing — cannot regenerate.",
        })
        return

    engine_name = _resolve_engine()
    try:
        job = Job("单句重制")
    except JobBusy as exc:
        socketio.emit("regen_failed", {"key": key, "stem": stem, "message": str(exc)})
        return
    socketio.emit("regen_started", {"key": key, "stem": stem})

    def worker():
        try:
            final_fuz = regenerate_single_file(
                stem=stem,
                voice_type=voice_type,
                plugin=plugin,
                source_path=Path(src),
                new_text=new_text,
                output_mod_dir=output_dir,
                engine_name=engine_name,
                splice_prefix_sec=splice_arg,
                splice_tail_from_sec=float(tail_arg) if tail_arg is not None else None,
                style_override=style_arg,
            )
            gen_dur = fast_audio_duration_seconds(final_fuz)
            orig_dur = fast_audio_duration_seconds(src)
            socketio.emit("regen_complete", {
                "key": key,
                "stem": stem,
                "new_text": new_text,
                "style_override": None if style_arg is Ellipsis else style_arg,
                "splice_prefix_sec": splice_arg,
                "splice_tail_from_sec": tail_arg,
                "has_override": True,
                "gen_duration": gen_dur,
                "orig_duration": orig_dur,
            })
        except Exception as exc:
            logger.exception("regenerate_single_file failed")
            socketio.emit("regen_failed", {"key": key, "stem": stem, "message": str(exc)})
        finally:
            job.release()

    threading.Thread(target=worker, daemon=True).start()


@socketio.on("delete_voice")
def on_delete_voice(data):
    try:
        mo2_path = Path(data["mo2_path"])
        stem = data["stem"]
        voice_type = data["voice_type"]
        plugin = data["plugin"]
        key = make_voice_key(plugin, voice_type, stem)
    except KeyError as exc:
        socketio.emit("delete_failed", {"key": "", "stem": data.get("stem", ""), "message": f"missing field: {exc}"})
        return

    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    selections_path = output_dir / "user_selections.json"
    try:
        with Job("删除语音"):
            deleted = delete_generated_voice(
                stem=stem, voice_type=voice_type, plugin=plugin, output_mod_dir=output_dir,
                user_selections=UserSelections.load_or_create(selections_path),
            )
        socketio.emit("delete_complete", {"key": key, "stem": stem, "deleted": deleted})
    except Exception as exc:
        logger.exception("delete_generated_voice failed")
        socketio.emit("delete_failed", {"key": key, "stem": stem, "message": str(exc)})


@socketio.on("open_filter_csv")
def on_open_filter_csv(data):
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
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                _csv.DictWriter(f, fieldnames=headers).writeheader()
        os.startfile(str(path))  # type: ignore[attr-defined]
        socketio.emit("filter_csv_opened", {"ok": True, "kind": kind, "path": str(path)})
    except Exception as exc:
        logger.exception("open_filter_csv failed")
        socketio.emit("filter_csv_opened", {"ok": False, "kind": kind, "message": str(exc)})


@socketio.on("check_resume")
def on_check_resume(data):
    if _active_session["running"]:
        # The page was reloaded or opened again while a batch runs.
        _reply("job_running", {"plan": _live_plan()})
        return
    mo2_path = Path(data.get("mo2_path", ""))
    output_dir = mo2_path / "mods" / OUTPUT_MOD_NAME
    state_path = output_dir / "_session_state.json"
    state = SessionState.load(state_path)
    if state and state.status in (SessionStatus.IN_PROGRESS, SessionStatus.PAUSED):
        _reply("resume_prompt", {
            "completed": len(state.completed_files),
            "total": len(state.work_list),
            "paused_at": state.paused_at,
        })
    else:
        _reply("no_resume", {})


def trim_caches() -> None:
    """Decoded audio is rebuilt when needed, so keep only the newest part of it."""
    for folder, limit_gb in ((da.CACHE / "pcm", 1), (da.CACHE / "dry", 10), (AUDIO_CACHE_DIR, .5),
                             (PROJECT_ROOT / "temp_processing" / "voice_bank", .5)):
        try:
            da.trim_folder(folder, int(limit_gb * 2**30))
        except OSError:
            logger.warning("Could not trim %s", folder, exc_info=True)


def _find_available_port(host: str, preferred_port: int, max_tries: int = 20) -> int:
    for offset in range(max_tries):
        candidate = preferred_port + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return preferred_port


def main(host: str = "127.0.0.1", port: int = 5000):
    parser = argparse.ArgumentParser(description="Immersive Chinese Voice Web UI")
    parser.add_argument("--host", default=host)
    parser.add_argument("--port", type=int, default=port)
    parser.add_argument("--auto-port", action="store_true", help="Auto-select next free port if busy")
    parser.add_argument("--open-browser", action="store_true", help="Open browser once server starts")
    args, _unknown = parser.parse_known_args()

    actual_port = _find_available_port(args.host, args.port) if args.auto_port else args.port
    url = f"http://{args.host}:{actual_port}"

    logging.basicConfig(level=logging.INFO)
    logger.info("Starting Web UI at %s", url)
    print(f"\n  Immersive Chinese Voice Web UI -> {url}\n", flush=True)

    if args.open_browser:
        import webbrowser

        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    threading.Thread(target=trim_caches, daemon=True).start()
    socketio.run(app, host=args.host, port=actual_port)


if __name__ == "__main__":
    main()
