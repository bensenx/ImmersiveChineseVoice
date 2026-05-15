"""Scan individual mod folders to categorize their content."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mo2_integration.mo2_config import MO2Config

AUDIO_EXTENSIONS = frozenset({".fuz", ".wav", ".xwm", ".wem"})


@dataclass(frozen=True)
class VoiceFile:
    """A single voice file inside a mod."""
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

    @property
    def has_audio(self) -> bool:
        return bool(self.loose_voice_files)

    @property
    def has_bsa(self) -> bool:
        return bool(self.bsa_files)

    @property
    def total_voice_count(self) -> int:
        return len(self.loose_voice_files)

    @property
    def total_size_bytes(self) -> int:
        return sum(f.size_bytes for f in self.loose_voice_files)


def scan_mod_folder(mod_path: Path) -> ModContent:
    """Walk a mod folder, finding voice files under sound/voice/ and BSA archives."""
    mod_path = Path(mod_path)
    content = ModContent(name=mod_path.name, path=mod_path)

    if not mod_path.exists():
        return content

    # Find loose voice files under sound/voice/**
    voice_root = mod_path / "sound" / "voice"
    if voice_root.exists():
        for file_path in voice_root.rglob("*"):
            if not file_path.is_file():
                continue
            ext = file_path.suffix.lower()
            if ext not in AUDIO_EXTENSIONS:
                continue
            rel = file_path.relative_to(mod_path)
            content.loose_voice_files.append(VoiceFile(
                relative_path=Path(rel.as_posix()),
                absolute_path=file_path,
                extension=ext,
                size_bytes=file_path.stat().st_size,
            ))

    # Find top-level BSA files
    for bsa in mod_path.glob("*.bsa"):
        if bsa.is_file():
            content.bsa_files.append(bsa)

    return content


def scan_all_mods(config: "MO2Config") -> list[ModContent]:
    """Scan every enabled mod in the MO2 modlist, preserving priority order."""
    mods = config.load_modlist()
    return [scan_mod_folder(mod.path) for mod in mods]
