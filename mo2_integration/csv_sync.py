"""Sync UserSelections to the existing Special.csv and Whitelist.csv formats
used by the CLI pipeline, preserving any pre-existing manual entries."""
from __future__ import annotations

import csv
from pathlib import Path

from mo2_integration.user_selections import UserSelections
from utils import split_voice_key

SPECIAL_HEADERS = ["File Name", "Voice Type", "Plugin", "State", "Dialogue 1 - English"]
WHITELIST_HEADERS = ["File Name", "Voice Type", "Plugin"]


def _row_tuple_key(row: dict) -> str:
    fn = (row.get("File Name") or "").strip()
    vt = (row.get("Voice Type") or "").strip().lower()
    pl = (row.get("Plugin") or "").strip().lower()
    return f"{pl}/{vt}/{Path(fn).stem.lower()}" if (pl or vt) else fn


def _read_existing(path: Path) -> tuple[list[str], dict[str, dict]]:
    """Return (fieldnames, row_map keyed by canonical 3-tuple or bare stem)."""
    if not path.exists():
        return [], {}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = {_row_tuple_key(row): row for row in reader if row.get("File Name")}
    return fieldnames, rows


def _write(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)


def sync_selections_to_csv(
    selections: UserSelections,
    special_csv: Path,
    whitelist_csv: Path,
) -> None:
    """Merge selections into the two CSV files. Existing non-matching rows preserved."""
    # --- Special.csv (skips) ---
    existing_fields, existing = _read_existing(special_csv)
    fields = existing_fields or list(SPECIAL_HEADERS)

    for key, entry in list(selections._skipped.items()):
        p, vt, bare_stem = split_voice_key(key)
        vt_out = entry.voice_type or vt
        pl_out = entry.plugin or p
        map_key = f"{pl_out.lower()}/{vt_out.lower()}/{bare_stem.lower()}" if (pl_out or vt_out) else bare_stem
        if map_key not in existing:
            existing[map_key] = {k: "" for k in fields}
        existing[map_key]["File Name"] = bare_stem
        existing[map_key]["Voice Type"] = vt_out
        existing[map_key]["Plugin"] = pl_out
        existing[map_key]["State"] = entry.reason.value
    _write(special_csv, fields, list(existing.values()))

    # --- Whitelist.csv (force generate) ---
    existing_fields, existing = _read_existing(whitelist_csv)
    fields = existing_fields or list(WHITELIST_HEADERS)

    for key, entry in list(selections._force.items()):
        p, vt, bare_stem = split_voice_key(key)
        vt_out = entry.voice_type or vt
        pl_out = entry.plugin or p
        map_key = f"{pl_out.lower()}/{vt_out.lower()}/{bare_stem.lower()}" if (pl_out or vt_out) else bare_stem
        if map_key not in existing:
            existing[map_key] = {k: "" for k in fields}
        existing[map_key]["File Name"] = bare_stem
        existing[map_key]["Voice Type"] = vt_out
        existing[map_key]["Plugin"] = pl_out
    _write(whitelist_csv, fields, list(existing.values()))
