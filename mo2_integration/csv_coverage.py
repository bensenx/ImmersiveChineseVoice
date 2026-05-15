"""Cross-reference voice file names with the LazyVoiceFinder CSV to determine
which files have Chinese translation text available."""
from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class CoverageStats:
    total: int
    covered: int

    @property
    def percent(self) -> float:
        return (self.covered / self.total * 100) if self.total else 0.0


class CSVCoverageIndex:
    """Maps voice file stems (case-insensitive) to Chinese dialogue text."""

    def __init__(self):
        self._map: dict[str, str] = {}  # lowercased stem -> chinese text

    def __len__(self) -> int:
        return len(self._map)

    def has_chinese(self, stem: str) -> bool:
        return stem.lower() in self._map

    def get_chinese(self, stem: str) -> str | None:
        return self._map.get(stem.lower())

    def _add(self, stem: str, text: str):
        if stem:
            self._map[stem.lower()] = text

    def coverage_for(self, voice_file_paths: list[Path]) -> CoverageStats:
        """Return (covered, total) counts for a list of voice-file paths.
        Uses the file stem (without extension) as the lookup key."""
        total = 0
        covered = 0
        for vf in voice_file_paths:
            total += 1
            if self.has_chinese(Path(vf).stem):
                covered += 1
        return CoverageStats(total=total, covered=covered)


#: Candidate column names for the Chinese dialogue text, in preference order.
#: LazyVoiceFinder exports use "Dialogue 1 - English" as the primary text column
#: (the "- English" suffix is a LazyVoiceFinder naming convention and does NOT
#: imply the content is English — the existing generate_voice.py reads from this
#: column as the TTS input text). "Dialogue 2" is a fallback for older/synthetic
#: CSVs where translations live in a separate column.
CHINESE_TEXT_COLUMN_CANDIDATES = (
    "dialogue 1 - english",
    "dialogue 2 - english",
    "dialogue 2",
    "dialogue 1",
)


def build_coverage_index(csv_path: Path) -> CSVCoverageIndex:
    """Parse a LazyVoiceFinder CSV export and build the coverage index.

    Expected columns (case-insensitive):
    - File Name (voice file stem)
    - One of CHINESE_TEXT_COLUMN_CANDIDATES (first match wins)

    Rows with empty File Name or empty Chinese text are skipped.
    """
    csv_path = Path(csv_path)
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    index = CSVCoverageIndex()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        # Normalize column names to lowercase for robust lookup
        fieldnames = {name.lower().strip(): name for name in (reader.fieldnames or [])}
        file_col = fieldnames.get("file name")
        cn_col = next((fieldnames[c] for c in CHINESE_TEXT_COLUMN_CANDIDATES if c in fieldnames), None)
        if not file_col or not cn_col:
            raise ValueError(
                f"CSV missing required columns. Found: {list(fieldnames)}. "
                f"Need 'File Name' and one of {list(CHINESE_TEXT_COLUMN_CANDIDATES)}."
            )
        for row in reader:
            raw = (row.get(file_col) or "").strip()
            cn = (row.get(cn_col) or "").strip()
            if raw and cn:
                # LazyVoiceFinder CSVs put filenames with extensions in the
                # "File Name" column (e.g. "foo_00012345_1.fuz"). Downstream
                # consumers look up by the stem (no extension), so strip it here.
                stem = Path(raw).stem
                index._add(stem, cn)
    logger.info(f"CSV coverage index: {len(index)} entries from {csv_path}")
    return index
