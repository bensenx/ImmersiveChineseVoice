"""Wrapper around an external BSA extractor CLI (BSArch preferred).

Supports two operations:
- list_voice_files(bsa): list sound/voice/* entries inside a BSA
- extract_voice_files(bsa): extract sound/voice/* to a cache dir

Caching: extracted contents are cached by (bsa size, mtime) — re-extract only
when the source BSA has changed.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROJECT_TOOLS_DIR = PROJECT_ROOT / "Tools"

# Match mo2_integration.mod_scanner.AUDIO_EXTENSIONS — keep these in sync.
# Without this filter, BSA listings include sibling .lip files which would
# leak into the work list as bogus TTS reference paths.
_AUDIO_EXTENSIONS = frozenset({".fuz", ".wav", ".xwm", ".wem"})


class BSAExtractorError(Exception):
    """Raised when BSA extraction fails."""


def locate_bsa_tool() -> Path:
    """Find the BSA extractor executable.

    Priority:
    1. BSA_EXTRACTOR env var (absolute path override)
    2. Tools/BSArch/BSArch.exe (bundled)
    3. Tools/bsab.exe (fallback)

    Returns the Path if found, otherwise a Path to the expected location
    (caller should check .exists()).
    """
    env_override = os.environ.get("BSA_EXTRACTOR")
    if env_override:
        p = Path(env_override)
        if p.exists():
            return p

    bsarch = PROJECT_TOOLS_DIR / "BSArch" / "BSArch.exe"
    if bsarch.exists():
        return bsarch

    bsab = PROJECT_TOOLS_DIR / "bsab.exe"
    if bsab.exists():
        return bsab

    # Default expected location (for error messages)
    return bsarch


def _bsa_cache_key(bsa_path: Path) -> str:
    """Cache key from BSA size + mtime. Collision resistance is not critical
    because each BSA's cache is in its own directory keyed by name."""
    stat = bsa_path.stat()
    raw = f"{bsa_path.name}:{stat.st_size}:{int(stat.st_mtime)}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _raise_tool_not_found(tool_path: Path) -> None:
    raise BSAExtractorError(
        f"BSA extractor tool not found at {tool_path}. "
        f"Download BSArch.exe into Tools/BSArch/ or set BSA_EXTRACTOR env var."
    )


@dataclass
class BSAExtractor:
    tool_path: Path
    cache_dir: Path = PROJECT_ROOT / "Temp" / "bsa_cache"

    def __post_init__(self):
        self.cache_dir = Path(self.cache_dir)

    def _ensure_tool(self):
        if not self.tool_path.exists():
            _raise_tool_not_found(self.tool_path)

    def list_voice_files(self, bsa_path: Path) -> list[Path]:
        """List voice files inside a BSA without extracting.

        Returns paths relative to the BSA's internal root, POSIX-style,
        filtered to sound/voice/* entries.
        """
        bsa_path = Path(bsa_path)
        if not bsa_path.exists():
            raise BSAExtractorError(f"BSA not found: {bsa_path}")

        # BSArch v0.9c CLI: "BSArch.exe <archive> -list" — NOT "BSArch list <archive>".
        # The wrong form makes BSArch try to open a file literally named "list"
        # in the current directory; see Tools/BSArch/BSArchException.log for evidence.
        cmd = [str(self.tool_path), str(bsa_path), "-list"]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=True, timeout=120,
            )
        except FileNotFoundError:
            _raise_tool_not_found(self.tool_path)
        except subprocess.CalledProcessError as e:
            raise BSAExtractorError(f"list failed for {bsa_path}: {e.stderr or e.stdout}") from e
        except subprocess.TimeoutExpired as e:
            raise BSAExtractorError(f"list timed out for {bsa_path}") from e

        voice_files: list[Path] = []
        for line in result.stdout.splitlines():
            path_str = line.strip().replace("\\", "/")
            # BSArch's listing prefix lines (header, flags, "Files: 118", etc.)
            # never start with "sound/voice/", so this filter rejects them.
            if not path_str.lower().startswith("sound/voice/"):
                continue
            ext = Path(path_str).suffix.lower()
            if ext not in _AUDIO_EXTENSIONS:
                continue  # skip .lip / metadata files; only audio is usable
            voice_files.append(Path(path_str))
        return voice_files

    def extract_voice_files(self, bsa_path: Path) -> Path:
        """Extract a BSA's contents to a cache dir. Returns the cache dir root
        where the extracted files now live (so callers can read files as
        <cache_root>/<relative_path>).

        Note: BSArch v0.9c has no extraction-filter flag — `-f:sound\\voice\\*`
        is silently ignored. The whole archive is extracted; callers are
        expected to walk only `sound/voice/` (see `_collect_bsa_sources`).
        Skip extraction entirely if the BSA has no sound/voice/ entries to
        avoid wasting disk on textures/meshes-only mods.
        """
        bsa_path = Path(bsa_path)
        if not bsa_path.exists():
            raise BSAExtractorError(f"BSA not found: {bsa_path}")

        key = _bsa_cache_key(bsa_path)
        target_dir = self.cache_dir / f"{bsa_path.stem}_{key}"
        marker = target_dir / ".extracted"

        if marker.exists():
            logger.info(f"BSA cache hit: {bsa_path.name}")
            return target_dir

        # Skip BSAs with no voice content — no point extracting textures/meshes.
        voice_entries = self.list_voice_files(bsa_path)
        if not voice_entries:
            logger.info(f"BSA has no sound/voice content, skipping extract: {bsa_path.name}")
            target_dir.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({
                "bsa_name": bsa_path.name,
                "bsa_size": bsa_path.stat().st_size,
                "bsa_mtime": int(bsa_path.stat().st_mtime),
                "no_voice": True,
            }))
            return target_dir

        # Cache miss with voice content — extract entire archive.
        logger.info(f"Extracting BSA: {bsa_path.name} ({len(voice_entries)} voice files)")
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        # BSArch v0.9c: "BSArch.exe unpack <archive> <folder>" — no filter flag.
        # `-mt` enables multi-threading, modestly faster on big archives.
        cmd = [
            str(self.tool_path), "unpack",
            str(bsa_path),
            str(target_dir),
            "-mt",
        ]
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=600)
        except FileNotFoundError:
            _raise_tool_not_found(self.tool_path)
        except subprocess.CalledProcessError as e:
            raise BSAExtractorError(f"unpack failed for {bsa_path}: {e.stderr or e.stdout}") from e
        except subprocess.TimeoutExpired as e:
            raise BSAExtractorError(f"unpack timed out for {bsa_path}") from e

        marker.write_text(json.dumps({
            "bsa_name": bsa_path.name,
            "bsa_size": bsa_path.stat().st_size,
            "bsa_mtime": int(bsa_path.stat().st_mtime),
        }))
        return target_dir
