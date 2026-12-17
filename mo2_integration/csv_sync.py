"""Sync UserSelections to the existing Special.csv and Whitelist.csv formats
used by the CLI pipeline, preserving any pre-existing manual entries."""
from __future__ import annotations

import csv
import io
from pathlib import Path

from mo2_integration.user_selections import SelectionReason, UserSelections
from utils import split_voice_key

SPECIAL_HEADERS = ["File Name", "Voice Type", "Plugin", "State", "Dialogue 1 - English"]
WHITELIST_HEADERS = ["File Name", "Voice Type", "Plugin"]
_SYNC_STATES = {reason.value for reason in SelectionReason}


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
        rows = {}
        for n, row in enumerate(reader):
            extra = row.pop(None, None)
            if extra:
                # An unquoted comma split the last column. Put the text back together.
                row[fieldnames[-1]] = ",".join([row[fieldnames[-1]] or "", *extra])
            rows[_row_tuple_key(row) if row.get("File Name") else f"\0{n}"] = row
    return fieldnames, rows


def _write(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    from director_audio import atomic_write
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    atomic_write(path, buf.getvalue().encode("utf-8-sig"))


def _has_notes(row: dict, own_columns) -> bool:
    return any((v or "").strip() for k, v in row.items() if k not in own_columns)


def sync_selections_to_csv(
    selections: UserSelections,
    special_csv: Path,
    whitelist_csv: Path,
) -> None:
    """Merge selections into the two CSV files. Existing non-matching rows preserved."""
    # --- Special.csv (skips) ---
    existing_fields, existing = _read_existing(special_csv)
    fields = existing_fields or list(SPECIAL_HEADERS)
    fields += [h for h in SPECIAL_HEADERS[:4] if h not in fields]
    tracked = (dict(selections.special_before), set(selections.whitelist_added))
    for key in selections.dropped_skips:
        row = existing.get(key)
        before = selections.special_before.pop(key, None)
        if row and (row.get("State") or "").strip() in _SYNC_STATES:
            if before is not None or _has_notes(row, SPECIAL_HEADERS[:4]):
                row["State"] = before or ""  # the row was there before us, so only take back our mark
            else:
                del existing[key]

    for key, entry in list(selections._skipped.items()):
        p, vt, bare_stem = split_voice_key(key)
        vt_out = entry.voice_type or vt
        pl_out = entry.plugin or p
        map_key = f"{pl_out.lower()}/{vt_out.lower()}/{bare_stem.lower()}" if (pl_out or vt_out) else bare_stem
        state = (existing[map_key].get("State") or "").strip() if map_key in existing else None
        if state not in _SYNC_STATES:
            selections.special_before[key] = state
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
    fields += [h for h in WHITELIST_HEADERS if h not in fields]
    for key in selections.dropped_forces:
        # Rows typed by hand look the same as ours, so remove only those known to be ours.
        if key in selections.whitelist_added and key in existing and not _has_notes(existing[key], WHITELIST_HEADERS):
            del existing[key]
        selections.whitelist_added.discard(key)

    for key, entry in list(selections._force.items()):
        p, vt, bare_stem = split_voice_key(key)
        vt_out = entry.voice_type or vt
        pl_out = entry.plugin or p
        map_key = f"{pl_out.lower()}/{vt_out.lower()}/{bare_stem.lower()}" if (pl_out or vt_out) else bare_stem
        if map_key in existing:
            continue
        selections.whitelist_added.add(key)
        existing[map_key] = {k: "" for k in fields}
        existing[map_key]["File Name"] = bare_stem
        existing[map_key]["Voice Type"] = vt_out
        existing[map_key]["Plugin"] = pl_out
    _write(whitelist_csv, fields, list(existing.values()))
    if tracked != (selections.special_before, selections.whitelist_added):
        selections.save()
