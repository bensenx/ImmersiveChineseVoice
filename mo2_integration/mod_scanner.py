"""Scan individual mod folders to categorize their content (standard voices,
BSAs, plugins, DBVO packs, and `sound/fx` voice lines).

Uses single-pass `os.scandir` (leveraging Windows WIN32_FIND_DATA cached sizes
without extra `stat()` syscalls) and parallel ThreadPoolExecutor across MO2 mods.
"""
from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mo2_integration.mo2_config import MO2Config

AUDIO_EXTENSIONS = frozenset({".fuz", ".wav", ".xwm", ".wem"})
FX_AUDIO_EXTENSIONS = frozenset({".wav", ".xwm", ".fuz", ".mp3"})
PLUGIN_EXTENSIONS = frozenset({".esp", ".esm", ".esl"})


@dataclass(frozen=True)
class VoiceFile:
    """A single voice or audio file inside a mod."""
    relative_path: Path  # relative to mod root, POSIX-style
    absolute_path: Path
    extension: str
    size_bytes: int


@dataclass
class ModContent:
    """Scan result for a single mod folder."""
    name: str
    path: Path
    loose_voice_files: list[VoiceFile] = field(default_factory=list)
    bsa_files: list[Path] = field(default_factory=list)
    plugin_files: list[Path] = field(default_factory=list)
    dbvo_audio_files: list[VoiceFile] = field(default_factory=list)
    dbvo_json_files: list[Path] = field(default_factory=list)
    fx_audio_files: list[VoiceFile] = field(default_factory=list)

    @property
    def has_audio(self) -> bool:
        return bool(self.loose_voice_files)

    @property
    def has_bsa(self) -> bool:
        return bool(self.bsa_files)

    @property
    def has_dbvo(self) -> bool:
        return bool(self.dbvo_audio_files)

    @property
    def has_fx(self) -> bool:
        return bool(self.fx_audio_files)

    @property
    def total_voice_count(self) -> int:
        return len(self.loose_voice_files)

    @property
    def total_size_bytes(self) -> int:
        return sum(f.size_bytes for f in self.loose_voice_files)


def _walk_audio_scandir(
    root_dir: str,
    rel_prefix: str,
    extensions: frozenset[str],
    out: list[VoiceFile],
) -> None:
    """Recursively collect audio files using `os.scandir` with zero extra `stat()` syscalls."""
    stack: list[tuple[str, str]] = [(root_dir, rel_prefix)]
    while stack:
        cur_dir, cur_rel = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            next_rel = f"{cur_rel}/{name}" if cur_rel else name
                            stack.append((entry.path, next_rel))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    dot = name.rfind(".")
                    if dot == -1:
                        continue
                    ext = name[dot:].lower()
                    if ext not in extensions:
                        continue
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                    out.append(VoiceFile(
                        relative_path=Path(rel_posix),
                        absolute_path=Path(entry.path),
                        extension=ext,
                        size_bytes=size,
                    ))
        except OSError:
            continue


def _walk_json_scandir(root_dir: str, out: list[Path]) -> None:
    stack: list[str] = [root_dir]
    while stack:
        cur_dir = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".json"):
                            out.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue


def scan_mod_folder(mod_path: Path) -> ModContent:
    """Walk a mod folder in a single top-level `os.scandir`, finding loose voices,
    BSAs, plugins, DBVO, and FX audio."""
    mod_path = Path(mod_path)
    content = ModContent(name=mod_path.name, path=mod_path)

    if not mod_path.is_dir():
        return content

    sound_dir: tuple[str, str] | None = None
    dbvo_json_dir: str | None = None

    try:
        with os.scandir(str(mod_path)) as it:
            for entry in it:
                name = entry.name
                low = name.lower()
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if low == "sound":
                            sound_dir = (entry.path, name)
                        elif low == "dragonbornvoiceover":
                            dbvo_json_dir = entry.path
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                dot = low.rfind(".")
                if dot == -1:
                    continue
                suf = low[dot:]
                if suf == ".bsa":
                    content.bsa_files.append(Path(entry.path))
                elif suf in PLUGIN_EXTENSIONS:
                    content.plugin_files.append(Path(entry.path))
    except OSError:
        return content

    if sound_dir is not None:
        s_path, s_name = sound_dir
        try:
            with os.scandir(s_path) as sit:
                for sub in sit:
                    try:
                        if not sub.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    sub_low = sub.name.lower()
                    rel_prefix = f"{s_name}/{sub.name}"
                    if sub_low == "voice":
                        _walk_audio_scandir(sub.path, rel_prefix, AUDIO_EXTENSIONS, content.loose_voice_files)
                    elif sub_low == "dbvo":
                        _walk_audio_scandir(sub.path, rel_prefix, AUDIO_EXTENSIONS, content.dbvo_audio_files)
                    elif sub_low == "fx":
                        _walk_audio_scandir(sub.path, rel_prefix, FX_AUDIO_EXTENSIONS, content.fx_audio_files)
        except OSError:
            pass

    if dbvo_json_dir is not None:
        _walk_json_scandir(dbvo_json_dir, content.dbvo_json_files)

    return content


def scan_all_mods(config: "MO2Config") -> list[ModContent]:
    """Scan every enabled mod in the MO2 modlist in parallel, preserving priority order."""
    mods = config.load_modlist()
    if len(mods) <= 8:
        return [scan_mod_folder(mod.path) for mod in mods]
    max_workers = min(16, max(4, (os.cpu_count() or 4) * 2))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(scan_mod_folder, (mod.path for mod in mods)))
