"""Cross-reference voice file names with LazyVoiceFinder CSV (or ESP-extracted
tables) to determine Chinese translation text and optional English transcripts."""
from __future__ import annotations

import csv
import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENGLISH_LOOKUP_PATH = PROJECT_ROOT / "Input" / "english_dialogue_lookup.json"
_GLOBAL_ENGLISH_LOOKUP: dict[str, str] | None = None


_VANILLA_PLUGINS = frozenset({
    "skyrim.esm",
    "update.esm",
    "dawnguard.esm",
    "hearthfires.esm",
    "dragonborn.esm",
})


def _get_global_english_lookup() -> dict[str, str]:
    global _GLOBAL_ENGLISH_LOOKUP
    if _GLOBAL_ENGLISH_LOOKUP is None:
        if ENGLISH_LOOKUP_PATH.exists():
            try:
                _GLOBAL_ENGLISH_LOOKUP = json.loads(
                    ENGLISH_LOOKUP_PATH.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                _GLOBAL_ENGLISH_LOOKUP = {}
        else:
            _GLOBAL_ENGLISH_LOOKUP = {}
    return _GLOBAL_ENGLISH_LOOKUP


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


@dataclass
class CoverageStats:
    total: int
    covered: int

    @property
    def percent(self) -> float:
        return (self.covered / self.total * 100) if self.total else 0.0


class CSVCoverageIndex:
    """Maps voice files to Chinese dialogue text (and optional English ref_text).

    Supports three-tier lookup to eliminate cross-plugin/cross-voicetype stem
    collisions while remaining 100% backwards-compatible with bare-stem callers:
      1. ``(plugin, voice_type, stem)``
      2. ``(plugin, stem)``
      3. ``stem``
    """

    def __init__(self):
        self._map: dict[str, str] = {}
        self._by_pvt: dict[tuple[str, str, str], str] = {}
        self._by_ps: dict[tuple[str, str], str] = {}
        self._en_by_pvt: dict[tuple[str, str, str], str] = {}
        self._en_by_stem: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._by_pvt) or len(self._map) or len(self._en_by_pvt) or len(self._en_by_stem)

    def has_chinese(self, stem: str, plugin: str = "", voice_type: str = "") -> bool:
        return self.get_chinese(stem, plugin=plugin, voice_type=voice_type) is not None

    def get_chinese(self, stem: str, plugin: str = "", voice_type: str = "") -> str | None:
        s = Path(stem).stem.lower()
        p = (plugin or "").strip().lower()
        vt = (voice_type or "").strip().lower()
        if p and vt:
            exact = self._by_pvt.get((p, vt, s))
            if exact is not None:
                return exact
        if p:
            by_p = self._by_ps.get((p, s))
            if by_p is not None:
                return by_p
        return self._map.get(s)

    def get_english(self, stem: str, plugin: str = "", voice_type: str = "") -> str | None:
        s = Path(stem).stem.lower()
        p = (plugin or "").strip().lower()
        vt = (voice_type or "").strip().lower()
        if p and vt:
            exact = self._en_by_pvt.get((p, vt, s))
            if exact:
                return exact
        if s in self._en_by_stem:
            return self._en_by_stem[s]
        # `english_dialogue_lookup.json` was built from vanilla Skyrim FormIDs — never
        # apply it to custom mod plugins whose local FormIDs can collide with Skyrim.esm!
        if not p or p in _VANILLA_PLUGINS:
            return _get_global_english_lookup().get(s)
        return None

    def _add(
        self,
        stem: str,
        text: str,
        plugin: str = "",
        voice_type: str = "",
        english_text: str = "",
    ):
        if not stem or not text:
            return
        s = Path(stem).stem.lower()
        p = (plugin or "").strip().lower()
        vt = (voice_type or "").strip().lower()
        self._map[s] = text
        if p:
            self._by_ps[(p, s)] = text
        if p and vt:
            self._by_pvt[(p, vt, s)] = text
        if english_text:
            self._en_by_stem[s] = english_text
            if p and vt:
                self._en_by_pvt[(p, vt, s)] = english_text

    def add_english_only(self, stem: str, english_text: str, plugin: str = "", voice_type: str = "") -> None:
        """Register an original English transcript even before or independently of Chinese text."""
        if not stem or not english_text:
            return
        s = Path(stem).stem.lower()
        p = (plugin or "").strip().lower()
        vt = (voice_type or "").strip().lower()
        if p and vt:
            self._en_by_pvt.setdefault((p, vt, s), english_text)
        else:
            self._en_by_stem.setdefault(s, english_text)

    def merge_from(self, other: "CSVCoverageIndex", *, overwrite: bool = False) -> None:
        """Merge entries from another index (e.g., ESP-extracted strings)."""
        for (p, vt, s), text in other._by_pvt.items():
            if overwrite or (p, vt, s) not in self._by_pvt:
                self._by_pvt[(p, vt, s)] = text
                self._by_ps[(p, s)] = text
                self._map.setdefault(s, text)
        for s, text in other._map.items():
            if overwrite or s not in self._map:
                self._map[s] = text
        for k, en in other._en_by_pvt.items():
            if overwrite or k not in self._en_by_pvt:
                self._en_by_pvt[k] = en
        for s, en in other._en_by_stem.items():
            if overwrite or s not in self._en_by_stem:
                self._en_by_stem[s] = en

    def coverage_for(self, voice_file_paths: list[Path]) -> CoverageStats:
        """Return (covered, total) counts for a list of voice-file paths."""
        total = 0
        covered = 0
        for vf in voice_file_paths:
            total += 1
            vf_path = Path(vf)
            parts = vf_path.parts
            plugin, vt = "", ""
            if len(parts) >= 5 and parts[0].lower() == "sound" and parts[1].lower() == "voice":
                plugin, vt = parts[2], parts[3]
            if self.has_chinese(vf_path.stem, plugin=plugin, voice_type=vt):
                covered += 1
        return CoverageStats(total=total, covered=covered)


CHINESE_TEXT_COLUMN_CANDIDATES = (
    "dialogue 1 - english",
    "dialogue 2 - english",
    "dialogue 2",
    "dialogue 1",
    "chinese_text",
    "translatedtext",
)


def build_coverage_index(csv_path: Path) -> CSVCoverageIndex:
    """Parse a LazyVoiceFinder CSV export and build the coverage index."""
    csv_path = Path(csv_path)
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    index = CSVCoverageIndex()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = {name.lower().strip(): name for name in (reader.fieldnames or [])}
        file_col = fieldnames.get("file name") or fieldnames.get("filename")
        plugin_col = fieldnames.get("plugin")
        vt_col = fieldnames.get("voice type") or fieldnames.get("voicetype")
        state_col = fieldnames.get("state")

        matched_text_cols = [fieldnames[c] for c in CHINESE_TEXT_COLUMN_CANDIDATES if c in fieldnames]
        if not file_col or not matched_text_cols:
            raise ValueError(
                f"CSV missing required columns. Found: {list(fieldnames)}. "
                f"Need 'File Name' and one of {list(CHINESE_TEXT_COLUMN_CANDIDATES)}."
            )

        primary_col = matched_text_cols[0]
        secondary_col = matched_text_cols[1] if len(matched_text_cols) > 1 else None
        explicit_en_col = fieldnames.get("originaltext") or fieldnames.get("english_text")

        for row in reader:
            if state_col:
                state_val = (row.get(state_col) or "").lower()
                if "bad file" in state_val or "no voice" in state_val:
                    continue
            raw = (row.get(file_col) or "").strip()
            if not raw:
                continue
            t1 = (row.get(primary_col) or "").strip()
            t2 = (row.get(secondary_col) or "").strip() if secondary_col else ""
            en_explicit = (row.get(explicit_en_col) or "").strip() if explicit_en_col else ""

            # Support bilingual CSVs where Dialogue 1 is English and Dialogue 2 is Chinese
            cn = t1
            en = en_explicit
            if t2 and _has_cjk(t2) and not _has_cjk(t1):
                cn = t2
                en = en or t1
            elif t1 and _has_cjk(t1) and t2 and not _has_cjk(t2):
                cn = t1
                en = en or t2

            if cn and _has_cjk(cn):
                stem = Path(raw).stem
                plugin = (row.get(plugin_col) or "").strip() if plugin_col else ""
                vt = (row.get(vt_col) or "").strip() if vt_col else ""
                index._add(stem, cn, plugin=plugin, voice_type=vt, english_text=en)
            elif (en or t1) and not _has_cjk(en or t1):
                # Pure-English LazyVoiceFinder export (e.g. `Input/LazyVoiceFinder_english.csv`)
                stem = Path(raw).stem
                plugin = (row.get(plugin_col) or "").strip() if plugin_col else ""
                vt = (row.get(vt_col) or "").strip() if vt_col else ""
                index.add_english_only(stem, en or t1, plugin=plugin, voice_type=vt)

    logger.info(f"CSV coverage index: {len(index)} entries from {csv_path}")
    return index
