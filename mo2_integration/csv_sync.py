"""Sync UserSelections to the existing Special.csv and Whitelist.csv formats
used by the CLI pipeline, preserving any pre-existing manual entries."""
from __future__ import annotations

import csv
from pathlib import Path

from mo2_integration.user_selections import UserSelections

SPECIAL_HEADERS = ["File Name", "Voice Type", "Plugin", "State", "Dialogue 1 - English"]
WHITELIST_HEADERS = ["File Name", "Voice Type", "Plugin"]


def _read_existing(path: Path, key_col: str) -> tuple[list[str], dict[str, dict]]:
    """Return (fieldnames, row_map keyed by File Name). Empty if file missing."""
    if not path.exists():
        return [], {}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = {row[key_col]: row for row in reader if row.get(key_col)}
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
    existing_fields, existing = _read_existing(special_csv, "File Name")
    fields = existing_fields or list(SPECIAL_HEADERS)

    for stem, entry in list(selections._skipped.items()):
        if stem not in existing:
            existing[stem] = {k: "" for k in fields}
        existing[stem]["File Name"] = stem
        existing[stem]["Voice Type"] = entry.voice_type
        existing[stem]["Plugin"] = entry.plugin
        existing[stem]["State"] = entry.reason.value
    _write(special_csv, fields, list(existing.values()))

    # --- Whitelist.csv (force generate) ---
    existing_fields, existing = _read_existing(whitelist_csv, "File Name")
    fields = existing_fields or list(WHITELIST_HEADERS)

    for stem, entry in list(selections._force.items()):
        if stem not in existing:
            existing[stem] = {k: "" for k in fields}
        existing[stem]["File Name"] = stem
        existing[stem]["Voice Type"] = entry.voice_type
        existing[stem]["Plugin"] = entry.plugin
    _write(whitelist_csv, fields, list(existing.values()))
