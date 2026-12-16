"""Parse Mod Organizer 2 configuration files."""
from __future__ import annotations

import configparser
import os
import re
from dataclasses import dataclass
from pathlib import Path


class MO2ConfigError(Exception):
    """Raised when MO2 configuration cannot be parsed."""


_BYTEARRAY_RE = re.compile(r"^@ByteArray\((.*)\)$")


def _decode_utf8_escapes(s: str) -> str:
    """MO2 encodes non-ASCII characters inside @ByteArray() as literal UTF-8
    byte escape sequences — e.g. '\\xe5\\xad\\xa3' for '季'. Decode them to
    real Unicode. Strings without '\\x' escapes are returned unchanged.
    """
    if "\\x" not in s:
        return s
    try:
        return s.encode("latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return s


def _unwrap_bytearray(value: str) -> str:
    """MO2 stores values as @ByteArray(...) — unwrap and decode escapes."""
    if not value:
        return ""
    match = _BYTEARRAY_RE.match(value)
    inner = match.group(1) if match else value
    return _decode_utf8_escapes(inner)


@dataclass
class ModEntry:
    """A mod in MO2's modlist, with resolved path and priority."""
    name: str
    enabled: bool
    priority: int  # 0 = highest (top of modlist.txt)
    path: Path


@dataclass
class MO2Config:
    """Parsed MO2 configuration with paths resolved."""
    mo2_root: Path
    game_path: Path
    active_profile: str
    mods_dir: Path
    profile_dir: Path

    @classmethod
    def load(cls, mo2_root: Path) -> "MO2Config":
        mo2_root = Path(mo2_root)
        ini_path = mo2_root / "ModOrganizer.ini"
        if not ini_path.exists():
            raise MO2ConfigError(f"ModOrganizer.ini not found at {ini_path}")

        parser = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            parser.read(ini_path, encoding="utf-8")
        except configparser.Error as e:
            raise MO2ConfigError(f"Failed to parse {ini_path}: {e}") from e

        general = parser["General"] if "General" in parser else {}
        game_path_raw = _unwrap_bytearray(general.get("gamePath", ""))
        profile = _unwrap_bytearray(general.get("selected_profile", ""))

        if not game_path_raw:
            raise MO2ConfigError("gamePath missing in ModOrganizer.ini")
        if not profile:
            raise MO2ConfigError("selected_profile missing in ModOrganizer.ini")

        return cls(
            mo2_root=mo2_root,
            game_path=Path(game_path_raw),
            active_profile=profile,
            mods_dir=mo2_root / "mods",
            profile_dir=mo2_root / "profiles" / profile,
        )

    def load_modlist(self) -> list["ModEntry"]:
        """Parse modlist.txt. Returns enabled mods in priority order (top = index 0)."""
        path = self.profile_dir / "modlist.txt"
        if not path.exists():
            raise MO2ConfigError(f"modlist.txt not found at {path}")

        mods: list[ModEntry] = []
        priority = 0
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            # '+' = enabled, '-' = disabled, '*' = backup
            if line[0] not in "+-*":
                continue
            enabled = line[0] == "+"
            name = line[1:]
            # Skip MO2 separators (they're UI groupings, not real mods)
            if name.endswith("_separator"):
                continue
            if enabled:
                mods.append(ModEntry(
                    name=name,
                    enabled=True,
                    priority=priority,
                    path=self.mods_dir / name,
                ))
                priority += 1
        return mods

    def load_plugin_order(self) -> list[str]:
        """Active plugin names in lower case, in game load order (a later plugin wins)."""
        listed = self._profile_lines("loadorder.txt")
        enabled = self._profile_lines("plugins.txt")
        # Skyrim SE marks active plugins with '*'. Base game and Creation Club plugins are
        # always active and appear only in loadorder.txt.
        inactive = {line.lower() for line in enabled if not line.startswith("*")}
        active = [line[1:].lower() for line in enabled if line.startswith("*")]
        order = [name.lower() for name in listed]
        known = set(order)
        order += [name for name in active if name not in known]
        return [name for name in order if name not in inactive]

    def _profile_lines(self, filename: str) -> list[str]:
        path = self.profile_dir / filename
        if not path.is_file():
            return []
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # MO2 writes plugins.txt in the Windows code page.
            text = raw.decode("mbcs" if os.name == "nt" else "gb18030", errors="replace")
        lines = (line.strip() for line in text.splitlines())
        return [line for line in lines if line and not line.startswith("#")]

    def load_vanilla_archives(self) -> list[str]:
        """Parse archives.txt for vanilla BSA filenames."""
        path = self.profile_dir / "archives.txt"
        if not path.exists():
            return []
        return [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
