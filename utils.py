"""
Shared utilities for the ChineseVoiceProject.
Audio conversion, FUZ parsing, pinyin generation, file indexing, path resolution,
generation manifest for incremental builds.
"""
import os
import struct
import subprocess
import logging
import re
import csv
import json
import hashlib
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent

# ============ User State Files ============

class StateFileError(ValueError):
    """A state file exists but cannot be parsed. Saving over it would destroy user edits."""


def read_state(path):
    """Read a JSON object. Missing means empty, damaged means stop.

    Treating a damaged file as empty loses everything in it on the next save, and a
    batch would run with default voices in the meantime.
    """
    path = Path(path)
    for attempt in range(5):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            break
        except FileNotFoundError:
            return {}
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))
        except ValueError as exc:
            raise StateFileError(
                f"{path} 内容已损坏（{exc}）。为避免覆盖其中的设置已停止操作，请修复该文件，或改名备份后重试。"
            ) from exc
    if not isinstance(data, dict):
        raise StateFileError(f"{path} 格式不正确。请修复该文件，或改名备份后重试。")
    return data


def check_path_part(value, label="名称"):
    """Plugin, voice type and stem are single folder or file names, never paths."""
    text = str(value or "")
    if text.strip() in (".", "..") or re.search(r'[<>:"/\\|?*\x00-\x1f]', text):
        raise ValueError(f"{label}含有非法字符：{text!r}")
    return text


# ============ Path Resolution ============

def _find_executable(local_path: Path, system_name: str) -> Path:
    """Find a tool: prefer project-local, fall back to system PATH."""
    if local_path.exists():
        return local_path
    return Path(system_name)


FFMPEG_EXE = _find_executable(PROJECT_ROOT / "ffmpeg" / "bin" / "ffmpeg.exe", "ffmpeg")
FFPROBE_EXE = _find_executable(PROJECT_ROOT / "ffmpeg" / "bin" / "ffprobe.exe", "ffprobe")
RUNALIP_EXE = PROJECT_ROOT / "Tools" / "Runalip" / "Runalip.exe"
INDEXTTS_DIR = PROJECT_ROOT / "index-tts"

# ============ Audio Utilities ============

def extract_fuz_audio(fuz_path, output_xwm_path):
    """Extract audio data (XWM) from a Skyrim FUZ file.

    Returns True on success, False on failure.
    """
    try:
        with open(fuz_path, 'rb') as f:
            header = f.read(4)
            if header != b'FUZE':
                return False
            f.read(4)  # Version
            lip_size_bytes = f.read(4)
            if len(lip_size_bytes) < 4:
                return False
            lip_size = struct.unpack('I', lip_size_bytes)[0]
            f.seek(lip_size, 1)
            audio_data = f.read()
            if not audio_data:
                return False
            with open(output_xwm_path, 'wb') as out_f:
                out_f.write(audio_data)
            return True
    except Exception as e:
        logger.error(f"FUZ extraction failed for {fuz_path}: {e}")
        return False


def fast_audio_duration_seconds(audio_path: Path | str) -> float | None:
    """Read exact playback duration (seconds) of `.wav`, `.xwm`, or `.fuz` in ~20µs
    via pure-Python RIFF (`WAVE` / `XWMA` + `dpds`) header parsing without FFmpeg.
    """
    try:
        p = Path(audio_path)
        file_size = p.stat().st_size
        if file_size < 36:
            return None
        with open(p, "rb") as f:
            magic = f.read(4)
            riff_offset = 0
            if magic == b"FUZE":
                ver_lip = f.read(8)
                if len(ver_lip) < 8:
                    return None
                _ver, lip_size = struct.unpack("<II", ver_lip)
                riff_offset = 12 + lip_size
                if riff_offset + 36 > file_size:
                    return None
                f.seek(riff_offset)
                magic = f.read(4)

            if magic != b"RIFF":
                return None
            riff_hdr = f.read(8)
            if len(riff_hdr) < 8:
                return None
            _riff_size, form_type = struct.unpack("<I4s", riff_hdr)
            if form_type not in (b"WAVE", b"XWMA"):
                return None

            channels = 0
            sample_rate = 0
            avg_bytes_per_sec = 0
            bits_per_sample = 16
            decoded_pcm_bytes = 0
            data_bytes = 0
            pos = riff_offset + 12
            while pos + 8 <= file_size:
                f.seek(pos)
                ch_hdr = f.read(8)
                if len(ch_hdr) < 8:
                    break
                chunk_id, chunk_size = struct.unpack("<4sI", ch_hdr)
                if chunk_id == b"fmt " and chunk_size >= 12:
                    fmt_len = min(chunk_size, 16)
                    fmt_body = f.read(fmt_len)
                    if len(fmt_body) >= 16:
                        _fmt, channels, sample_rate, avg_bytes_per_sec, _align, bits_per_sample = (
                            struct.unpack("<HHIIHH", fmt_body[:16])
                        )
                    elif len(fmt_body) >= 12:
                        _fmt, channels, sample_rate, avg_bytes_per_sec = struct.unpack(
                            "<HHII", fmt_body[:12]
                        )
                elif chunk_id == b"dpds" and form_type == b"XWMA" and chunk_size >= 4:
                    last_pos = pos + 8 + chunk_size - 4
                    if last_pos + 4 <= file_size:
                        f.seek(last_pos)
                        dpds_tail = f.read(4)
                        if len(dpds_tail) == 4:
                            decoded_pcm_bytes = struct.unpack("<I", dpds_tail)[0]
                elif chunk_id == b"data":
                    data_bytes = min(chunk_size, max(0, file_size - (pos + 8)))
                    if avg_bytes_per_sec > 0 and (form_type == b"WAVE" or decoded_pcm_bytes > 0):
                        break
                pos += 8 + chunk_size + (chunk_size & 1)

            if form_type == b"XWMA" and decoded_pcm_bytes > 0 and channels > 0 and sample_rate > 0:
                pcm_bytes_per_sec = channels * sample_rate * max(1, bits_per_sample // 8)
                if pcm_bytes_per_sec > 0:
                    return round(decoded_pcm_bytes / pcm_bytes_per_sec, 3)
            if avg_bytes_per_sec > 0 and data_bytes > 0:
                return round(data_bytes / avg_bytes_per_sec, 3)
    except Exception:
        return None
    return None


def convert_audio_to_wav(source_path, output_wav_path, temp_dir=None, sample_rate=44100):
    """Convert any audio file to mono WAV using FFmpeg.
    Handles .fuz files by extracting audio first.

    Returns True on success, False on failure.
    """
    if temp_dir is None:
        temp_dir = PROJECT_ROOT / "temp_processing"
        temp_dir.mkdir(exist_ok=True)

    if Path(source_path).suffix.lower() in (".fuz", ".xwm", ".wav"):
        try:
            from director_audio import atomic_write, av_decode
            data = av_decode(source_path, sample_rate, cache=Path(source_path).suffix.lower() != ".wav")
            atomic_write(Path(output_wav_path), data)
            return True
        except Exception as exc:
            logger.debug("PyAV failed for %s, trying FFmpeg: %s", source_path, exc)

    temp_xwm = None
    input_path = source_path

    if Path(source_path).suffix.lower() == '.fuz':
        temp_xwm = Path(temp_dir) / f"icv-{os.urandom(12).hex()}.xwm"
        if extract_fuz_audio(source_path, temp_xwm):
            input_path = temp_xwm
        else:
            logger.warning(f"FUZ extraction failed, trying direct conversion: {source_path}")

    cmd = [
        str(FFMPEG_EXE), '-y',
        '-i', str(input_path),
        '-ac', '1', '-ar', str(sample_rate),
        '-c:a', 'pcm_s16le',
        str(output_wav_path),
        '-loglevel', 'error',
    ]

    try:
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.run(cmd, check=True, startupinfo=startupinfo)
        return True
    except subprocess.CalledProcessError:
        logger.error(f"Audio conversion failed: {source_path}")
        return False
    finally:
        if temp_xwm and Path(temp_xwm).exists():
            try:
                os.remove(temp_xwm)
            except OSError:
                pass


def get_audio_duration(file_path):
    """Get audio duration in seconds using FFprobe.

    Returns duration as float, or None on failure.
    """
    try:
        cmd = [
            str(FFPROBE_EXE), '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            str(file_path),
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        return float(result.stdout.strip())
    except Exception as e:
        logger.warning(f"Cannot get audio duration for {file_path}: {e}")
        return None


# ============ Text Utilities ============

def get_pinyin_text(chinese_text):
    """Convert Chinese text to toneless pinyin for Runalip/FaceFX.

    Strips all punctuation from the result.
    """
    from pypinyin import pinyin, Style
    result = pinyin(chinese_text, style=Style.NORMAL, heteronym=False)
    pinyin_list = [item[0] for item in result]
    pinyin_str = " ".join(pinyin_list)
    return re.sub(r'[^\w\s]', '', pinyin_str).strip()


# ============ File Indexing ============

VALID_AUDIO_EXTENSIONS = {'.xwm', '.wav', '.fuz', '.wmv', '.mp3'}


def build_file_index(source_root):
    """Walk source_root and build {stem_lowercase: [Path, ...]} index.

    Supports multiple files with the same stem in different directories.
    """
    logger.info(f"Building file index: {source_root} ...")
    file_index = {}

    for root, _, files in os.walk(source_root):
        for file in files:
            path = Path(root) / file
            if path.suffix.lower() in VALID_AUDIO_EXTENSIONS:
                stem = path.stem.lower()
                if stem not in file_index:
                    file_index[stem] = []
                file_index[stem].append(path)

    logger.info(f"Index complete: {len(file_index)} unique file stems.")
    return file_index


def match_source_file(possible_paths, csv_plugin, csv_voice_type, source_root):
    """Match a source file from candidates using Plugin/VoiceType.

    Three-tier matching: exact (Plugin+VoiceType) → single candidate → VoiceType only.
    Returns matched Path, or None.
    """
    csv_plugin_l = csv_plugin.strip().lower()
    csv_voice_type_l = csv_voice_type.strip().lower()

    # Strategy 1: Exact match (Plugin + VoiceType)
    for path in possible_paths:
        try:
            rel_parts = path.relative_to(source_root).parts
            if len(rel_parts) >= 2:
                if rel_parts[0].lower() == csv_plugin_l and rel_parts[1].lower() == csv_voice_type_l:
                    return path
        except ValueError:
            continue

    # Strategy 2: Single candidate
    if len(possible_paths) == 1:
        return possible_paths[0]

    # Strategy 3: VoiceType only
    for path in possible_paths:
        if path.parent.name.lower() == csv_voice_type_l:
            return path

    return None


# ============ Runalip Helpers ============

def run_runalip(csv_rows, src_voice_root, label="default"):
    """Generate LIP files using Runalip.

    IMPORTANT: Runalip lip-syncs from PHONEMES, not Chinese characters.
    `Dialogue 2` MUST contain ASCII toneless pinyin (call `get_pinyin_text()`
    on Chinese input first). Passing raw Chinese characters causes Runalip
    to silently produce zero `.lip` files — no error, just an empty output.
    See CLAUDE.md → "Runalip CSV Requirements".

    Args:
        csv_rows: List of dicts with keys: State, Plugin, File Name, Voice Type, Dialogue 1, Dialogue 2
        src_voice_root: Path to the voice root directory where WAV files are located
        label: Label for temp directories/files (avoid collisions)

    Returns number of LIP files successfully placed.
    """
    if not csv_rows:
        return 0

    if not RUNALIP_EXE.exists():
        logger.error(f"Runalip not found: {RUNALIP_EXE}")
        return 0

    # Write Runalip CSV
    output_base = Path(src_voice_root).parent.parent  # Go up from sound/voice to Output_CN
    label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)[:40] + "_" + os.urandom(6).hex()
    runalip_csv_path = output_base / f"runalip_{label}.csv"
    csv_headers = ["State", "Plugin", "File Name", "Voice Type", "Dialogue 1", "Dialogue 2"]

    with open(runalip_csv_path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=csv_headers, lineterminator='\r\n')
        writer.writeheader()
        writer.writerows(csv_rows)

    # Temp directory for LIP output
    lip_gen_dir = PROJECT_ROOT / f"Temp_{label}_Lip_Output"
    if lip_gen_dir.exists():
        shutil.rmtree(lip_gen_dir)
    lip_gen_dir.mkdir(exist_ok=True)

    cmd = [
        str(RUNALIP_EXE), "-genlips", "SSE",
        str(runalip_csv_path),
        str(src_voice_root),
        str(lip_gen_dir),
    ]

    move_count = 0
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace', cwd=str(output_base),
        )

        try:
            output, _ = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            logger.error("Runalip timed out after 300s, killed process.")
            return 0
        if proc.returncode:
            logger.warning("Runalip exit %s: %s", proc.returncode, output[-500:])

        # Move generated LIP files back to voice root
        for lip_file in lip_gen_dir.rglob("*.lip"):
            rel_path = lip_file.relative_to(lip_gen_dir)
            target = Path(src_voice_root) / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(lip_file), str(target))
            move_count += 1

        logger.info(f"Runalip complete: {move_count} LIP files placed.")
    except Exception as e:
        logger.error(f"Runalip error: {e}")
    finally:
        if lip_gen_dir.exists():
            shutil.rmtree(lip_gen_dir)
        # Clean up temp CSV
        try:
            os.remove(runalip_csv_path)
        except OSError as e:
            logger.debug(f"Cleanup failed for {runalip_csv_path}: {e}")

    return move_count


# ============ Progress Tracking ============

class ProgressTracker:
    """Simple progress tracker with ETA and throughput."""

    def __init__(self, total, task_name="Processing", report_every=50):
        self.total = total
        self.task_name = task_name
        self.report_every = report_every
        self.completed = 0
        self.start_time = time.time()

    def advance(self):
        self.completed += 1
        if self.completed % self.report_every == 0 or self.completed == self.total:
            elapsed = time.time() - self.start_time
            rate = self.completed / elapsed if elapsed > 0 else 0
            remaining = (self.total - self.completed) / rate if rate > 0 else 0
            logger.info(
                f"[{self.task_name}] {self.completed}/{self.total} "
                f"({self.completed / self.total * 100:.1f}%) "
                f"| {rate:.1f} items/s | ETA: {remaining / 60:.0f}min"
            )


# ============ Canonical Voice Keys ============

def make_voice_key(plugin: str, voice_type: str, stem: str) -> str:
    """Build the canonical lowercase 3-tuple key ``plugin/voice_type/stem``."""
    clean_stem = Path(str(stem).strip()).stem.lower()
    p = (plugin or "").strip().lower()
    vt = (voice_type or "").strip().lower()
    if not p and not vt:
        return clean_stem
    return f"{p}/{vt}/{clean_stem}"


def split_voice_key(key: str) -> tuple[str, str, str]:
    """Split ``plugin/voice_type/stem`` (or bare ``stem``) into a 3-tuple."""
    parts = str(key or "").strip().split("/")
    if len(parts) >= 3:
        return parts[0], parts[1], Path(parts[-1]).stem
    return "", "", Path(parts[-1]).stem if parts else ""


# ============ Generation Manifest ============

class GenerationManifest:
    """Tracks which files have been generated, enabling incremental re-runs.

    Stores a hash of the Chinese text plus the parameters used to produce each
    file. On re-run, only regenerates entries whose text changed, whose
    generation parameters changed (engine, reference mode, ...), or whose
    output is missing.

    Manifest file: Output_CN/generation_manifest.json
    Saves take an exclusive lockfile and merge, so concurrent writers keep each other's entries.

    Key format is ``plugin/voice_type/stem`` (lowercased) — build one with
    :meth:`make_key`. An older Web-UI-only code path wrote bare stems with a
    different hash algorithm; those entries are still honoured on read (see
    :meth:`_legacy_lookup`) so upgrading does not force a full regeneration.
    """

    def __init__(self, manifest_path=None):
        self._path = Path(manifest_path) if manifest_path else (PROJECT_ROOT / "Output_CN" / "generation_manifest.json")
        self._lock_path = self._path.with_suffix('.json.lock')
        self._entries = {}
        self._legacy_by_stem = {}
        self._dirty = False
        self._changed = set()
        self._removed = set()
        self._disk_stamp = None
        self._load()

    @staticmethod
    def make_key(plugin, voice_type, stem):
        """Build the canonical manifest key for a voice file.

        Both the CLI path (generate_voice.py) and the Web UI path
        (mo2_pipeline.py) must use this, otherwise they write entries the other
        cannot find and each one re-generates the other's work.
        """
        return f"{plugin}/{voice_type}/{Path(stem).stem}".lower()

    _save_lock = threading.Lock()

    @contextmanager
    def _exclusive(self):
        """One writer at a time across threads and processes. Break locks left by a killed run."""
        with self._save_lock:
            deadline = time.monotonic() + 20
            fd = None
            while fd is None:
                try:
                    fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except (FileExistsError, PermissionError):
                    try:
                        stale = time.time() - self._lock_path.stat().st_mtime > 15
                    except OSError:
                        stale = False
                    if stale or time.monotonic() > deadline:
                        logger.warning("Removing stale manifest lock: %s", self._lock_path)
                        try:
                            self._lock_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if time.monotonic() > deadline + 5:
                        raise
                    time.sleep(0.05)
            try:
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                yield
            finally:
                try:
                    self._lock_path.unlink(missing_ok=True)
                except OSError as e:
                    logger.debug(f"Could not release manifest lock: {e}")

    def _stamp(self):
        try:
            st = self._path.stat()
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def _load(self):
        self._disk_stamp = self._stamp()
        self._entries = read_state(self._path).get("entries", {})
        if self._entries:
            logger.info(f"Manifest loaded: {len(self._entries)} entries")
        self._reindex_legacy()

    def _reindex_legacy(self):
        """Index pre-upgrade entries, which were keyed by bare stem.

        Canonical keys always contain '/', bare stems never do, so the two
        formats can coexist in one file without ambiguity.
        """
        self._legacy_by_stem = {
            k.lower(): v for k, v in self._entries.items() if "/" not in k
        }

    def save(self):
        """Merge this instance's changes into the file, keeping entries written by others."""
        if not self._dirty:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._exclusive():
            stamp = self._stamp()
            if stamp is not None and stamp != self._disk_stamp:
                entries = read_state(self._path).get("entries", {})
                for key in self._removed:
                    entries.pop(key, None)
                entries.update({k: self._entries[k] for k in self._changed if k in self._entries})
                self._entries = entries
                self._reindex_legacy()
            from director_audio import save_json
            save_json(self._path, {"entries": self._entries})
            self._disk_stamp = self._stamp()
            self._changed.clear()
            self._removed.clear()
            self._dirty = False

    def _touch(self, key, removed=False):
        (self._removed if removed else self._changed).add(key)
        (self._changed if removed else self._removed).discard(key)
        self._dirty = True

    @staticmethod
    def _text_hash(text):
        return hashlib.md5(text.encode('utf-8')).hexdigest()[:8]

    @staticmethod
    def _legacy_text_hash(text):
        """Hash used by the removed mark_generated() — read-only compatibility."""
        return hashlib.sha1(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_params(params):
        """Canonicalize a generation-parameter dict for comparison.

        Floats are rounded so that 0.8 and 0.8000000001 don't look like a
        parameter change and trigger a pointless full regeneration.
        """
        if not params:
            return None
        return {
            str(k): (round(v, 3) if isinstance(v, float) else v)
            for k, v in sorted(params.items())
        }

    @staticmethod
    def _same_params(recorded, wanted):
        """Compare settings while honouring entries written by earlier versions."""
        recorded, wanted = dict(recorded), dict(wanted)
        if recorded.pop("manual", False):
            # A line the user regenerated and kept. Batch-wide speed settings must not replace it.
            from tts_engine import DEFAULT_PERF
            for name in ("steps", *DEFAULT_PERF):
                recorded.pop(name, None)
                wanted.pop(name, None)
        if "inputs" not in recorded:
            # Old entries have no source/model fingerprint. Upgrade on the next real edit.
            wanted.pop("inputs", None)
        elif "inputs" in wanted:
            old, new = dict(recorded["inputs"]), dict(wanted["inputs"])
            if re.fullmatch(r"[0-9a-f]{64}", str(old.get("model"))):
                # 4.5.0 hashed source code and file dates here, so any app update looked like a new model.
                old["model"] = new.get("model")
            if new.get("reference") == "bank":
                # 4.5.0 stored the audio hash of the automatic bank, which changed between runs.
                old["reference"] = "bank"
            recorded["inputs"], wanted["inputs"] = old, new
        return recorded == wanted

    def _legacy_lookup(self, key, chinese_text):
        """Find a pre-upgrade entry for `key`, if its text still matches.

        Old entries carry no parameter info, so they are trusted as-is rather
        than being invalidated — otherwise every existing user would face a
        full regeneration on upgrade, which is the exact problem this whole
        change set exists to fix.
        """
        stem = key.rsplit("/", 1)[-1]
        entry = self._legacy_by_stem.get(stem)
        if not entry:
            return None
        if entry.get("hash") != self._legacy_text_hash(chinese_text):
            return None
        return entry

    def should_generate(self, key, chinese_text, output_path, lip_path=None, params=None):
        """Check if a file needs (re)generation.

        Returns True if generation is needed:
        - No manifest entry (in either the current or the legacy format)
        - Text hash changed (translation was updated)
        - Generation parameters changed (engine, reference mode, ...)
        - Output file missing on disk
        - LIP file missing on disk (if lip_path provided)

        `output_path` is whatever artifact proves the work survived: the WAV
        for the CLI pipeline, the FUZ for the Web UI pipeline (which deletes
        its WAV working tree when it finishes).
        """
        entry = self._entries.get(key)

        if entry is not None:
            if entry.get("status", "success") != "success":
                return True
            if entry.get("text_hash") != self._text_hash(chinese_text):
                return True
            # Both sides must be known for a parameter mismatch to count.
            # A caller that passes no params is saying "don't care", and an
            # entry with no params predates parameter tracking — neither is
            # grounds for regenerating work that is already on disk.
            recorded = entry.get("params")
            wanted = self._normalize_params(params)
            if recorded is not None and wanted is not None and not self._same_params(recorded, wanted):
                return True
        else:
            if self._legacy_lookup(key, chinese_text) is None:
                return True

        if not Path(output_path).exists():
            return True

        if lip_path and not Path(lip_path).exists():
            return True

        return False

    def entry(self, key):
        return dict(self._entries.get(key, {}))

    def record(self, key, chinese_text, status="success", params=None):
        """Record a generation result."""
        self._entries[key] = {
            "text_hash": self._text_hash(chinese_text),
            "text": chinese_text,
            "status": status,
            "params": self._normalize_params(params),
            "timestamp": time.time(),
        }
        self._touch(key)

    def get_text(self, key: str) -> str | None:
        """Return stored Chinese dialogue text for `key` if recorded in manifest."""
        entry = self._entries.get(key) or self._entries.get(key.lower())
        if entry and entry.get("text"):
            return str(entry["text"])
        return None

    def backfill_text(self, key: str, chinese_text: str) -> bool:
        """Attach recovered `chinese_text` to an existing manifest entry without altering hashes."""
        if not chinese_text:
            return False
        key = key if key in self._entries else key.lower()
        entry = self._entries.get(key)
        if entry is not None and not entry.get("text"):
            entry["text"] = chinese_text
            self._touch(key)
            return True
        return False

    def record_failure(self, key, chinese_text, params=None):
        self.record(key, chinese_text, status="failed", params=params)

    def forget(self, key):
        """Drop an entry so the next run re-evaluates it from scratch."""
        removed = self._entries.pop(key, None) is not None
        stem = key.rsplit("/", 1)[-1]
        if self._entries.pop(stem, None) is not None:
            removed = True
        if removed:
            self._reindex_legacy()
            self._touch(key, removed=True)
            self._touch(stem, removed=True)
        return removed

    def stats(self):
        """Return (total, success, failed) counts."""
        total = len(self._entries)
        success = sum(1 for e in self._entries.values() if e.get("status") == "success")
        failed = total - success
        return total, success, failed
