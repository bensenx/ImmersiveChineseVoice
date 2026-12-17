"""Pure-Python Skyrim SE/AE Plugin (`.esp`/`.esm`/`.esl`), `.BSA` String Table,
& Dynamic String Distributor (`DSD`) Dialogue Parser.

Extracts BOTH Chinese translated dialogue AND original English dialogue (`ref_text`)
directly from game & MO2 files without requiring LazyVoiceFinder CSV export or ASR:
  1. Active `.esp`/`.esm`/`.esl` plugins (inline `NAM1` + loose `.ILSTRINGS`)
  2. Pure-Python `.BSA` string table reader (`Data/Skyrim - Interface.bsa` + mod `.bsa`s, ~3ms, zero unpack!)
  3. Dynamic String Distributor (`SKSE/Plugins/DynamicStringDistributor/**/*.json`)
  4. Disabled/original MO2 mod folders, `optional/` ESPs, `.mohidden`/`.bak`/`.old` backups, & `.zip` downloads (English-only fallback)
"""
from __future__ import annotations

from dataclasses import dataclass
import concurrent.futures
import io
import json
import logging
import os
import re
import struct
import zipfile
import zlib
from pathlib import Path

from mo2_integration.csv_coverage import CSVCoverageIndex, _has_cjk

logger = logging.getLogger(__name__)

RECORD_HEADER_STRUCT = struct.Struct("<4sIIIIHH")
COMPRESSED_FLAG = 0x00040000
LOCALIZED_FLAG = 0x00000080
ESL_FLAG = 0x00000200

_VOICE_FORMID_SUFFIX_RE = re.compile(r"_([0-9a-f]{6,8})_(\d+)$", re.IGNORECASE)
_BACKUP_PLUGIN_SUFFIXES = (".mohidden", ".bak", ".old", ".orig")

_NON_EN_CN_ILSTRINGS_LANGS = frozenset({
    "french", "german", "italian", "spanish", "polish", "russian", "czech",
    "japanese", "korean", "portuguese", "brazilian", "turkish",
    "fr", "de", "it", "es", "pl", "ru", "cs", "ja", "jp", "ko", "kr", "pt", "ptbr", "tr",
})
_FOREIGN_NON_EN_RE = re.compile(
    r"[¡¿\u0400-\u04ff\u3040-\u30ff\uac00-\ud7af]"
    r"|\b(?:basta|juegos|muéstrate|señor|estás|quién|qué|cómo|donde|dónde|tiene|sentido"
    r"|vous|êtes|avec|dans|mais|nicht|dich|mein|jetzt|questo|quello)\b",
    re.IGNORECASE,
)


def _split_ilstrings_stem_and_lang(filename: str) -> tuple[str, str] | None:
    """Split `<plugin_stem>_<language>.ilstrings` using the LAST underscore so
    plugin names containing underscores (e.g. `my_mod_english.ilstrings`) parse accurately.
    """
    low = filename.lower()
    if not low.endswith(".ilstrings"):
        return None
    base = low[:-10]
    sep = base.rfind("_")
    if sep <= 0:
        return None
    return base[:sep], base[sep + 1:]


def _is_relevant_ilstrings_filename(filename: str) -> bool:
    """Keep English and Chinese `.ilstrings` tables while rejecting Spanish/French/German/etc.
    (Note: Chinese Skyrim patches often ship Chinese text inside `*_english.ilstrings`.)
    """
    parsed = _split_ilstrings_stem_and_lang(filename)
    if parsed is None:
        return False
    _stem, lang = parsed
    return lang not in _NON_EN_CN_ILSTRINGS_LANGS


def _looks_non_english_foreign(text: str) -> bool:
    """Detect non-English foreign scripts/markers (Spanish, Russian, Japanese, French, German)
    so foreign backup ESPs or `.ilstrings` never poison `english_text` (`ref_text`).
    """
    if not text:
        return False
    return bool(_FOREIGN_NON_EN_RE.search(text))

# Cache parsed BSA string tables by `(resolved_bsa_path, mtime_ns, size)` -> `{filename_lower: dict[int, str]}`
_BSA_STRINGS_CACHE: dict[tuple[str, int, int], dict[str, dict[int, str]]] = {}

# DIAL DATA subtype values representing non-dialogue combat/detection grunts
COMBAT_DIAL_SUBTYPES = {
    26,  # Attack
    27,  # PowerAttack
    28,  # Bash
    29,  # Hit
    30,  # Flee
    31,  # BleedOut
    33,  # Death
    45,  # VoicePowerStartShort
    46,  # VoicePowerStartLong
    47,  # VoicePowerEndShort
    48,  # VoicePowerEndLong
}


@dataclass
class ExtractedInfoLine:
    owner_plugin: str          # Master or plugin owning the INFO FormID
    local_form_id: int         # 24-bit (or 12-bit ESL) local FormID
    response_num: int          # TRDT response number (1, 2, ...)
    topic_edid: str            # Parent DIAL EDID
    info_edid: str             # Optional INFO EDID (custom filename override)
    text: str                  # Resolved subtitle string
    is_combat_subtype: bool = False


def canonical_plugin_filename(path_or_name: Path | str) -> str:
    """Strip MO2 backup suffixes (`.mohidden`, `.bak`, `.old`, `.orig`) to recover true `.esp`/`.esm`/`.esl` name."""
    name = Path(path_or_name).name
    low = name.lower()
    for suf in _BACKUP_PLUGIN_SUFFIXES:
        if low.endswith(suf):
            name = name[: -len(suf)]
            break
    return name


def _decode_bytes(raw: bytes) -> str:
    raw = raw.rstrip(b"\x00")
    if not raw:
        return ""
    for enc in ("utf-8", "gb18030", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def load_string_table_bytes(blob: bytes, *, length_prefixed: bool = True) -> dict[int, str]:
    """Parse an in-memory `.STRINGS`, `.DLSTRINGS`, or `.ILSTRINGS` binary buffer."""
    if len(blob) < 8:
        return {}
    count, _data_size = struct.unpack_from("<II", blob, 0)
    dir_end = 8 + count * 8
    if dir_end > len(blob):
        return {}

    data_base = dir_end
    result: dict[int, str] = {}
    for i in range(count):
        str_id, rel_offset = struct.unpack_from("<II", blob, 8 + i * 8)
        pos = data_base + rel_offset
        if pos >= len(blob):
            continue
        if length_prefixed:
            if pos + 4 > len(blob):
                continue
            slen = struct.unpack_from("<I", blob, pos)[0]
            sbytes = blob[pos + 4: pos + 4 + slen]
        else:
            nul = blob.find(b"\x00", pos)
            sbytes = blob[pos:] if nul == -1 else blob[pos:nul]
        text = _decode_bytes(sbytes).strip()
        if text:
            result[str_id] = text
    return result


def load_string_table(path: Path) -> dict[int, str]:
    """Parse a Skyrim `.STRINGS`, `.DLSTRINGS`, or `.ILSTRINGS` file on disk."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        blob = path.read_bytes()
    except OSError:
        return {}
    return load_string_table_bytes(
        blob,
        length_prefixed=path.suffix.lower() in (".dlstrings", ".ilstrings"),
    )


def _decompress_lz4_block(src: bytes) -> bytes:
    """Dependency-free pure-Python LZ4 raw block decompressor."""
    out = bytearray()
    pos = 0
    n = len(src)
    while pos < n:
        token = src[pos]
        pos += 1
        lit_len = token >> 4
        if lit_len == 15:
            while pos < n:
                b = src[pos]
                pos += 1
                lit_len += b
                if b != 255:
                    break
        if lit_len:
            out.extend(src[pos: pos + lit_len])
            pos += lit_len
        if pos >= n:
            break
        if pos + 2 > n:
            break
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(out):
            break
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while pos < n:
                b = src[pos]
                pos += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        if offset >= match_len:
            out.extend(out[start: start + match_len])
        else:
            for i in range(match_len):
                out.append(out[start + i])
    return bytes(out)


def _decompress_lz4_frame(data: bytes) -> bytes:
    """Decompress a standard LZ4 frame (`0x184D2204`) using `lz4.frame` if present, else pure Python."""
    try:
        import lz4.frame  # type: ignore[import-not-found]
        return lz4.frame.decompress(data)
    except Exception:
        pass

    if len(data) < 7:
        return b""
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != 0x184D2204:
        return _decompress_lz4_block(data)

    flg = data[4]
    content_size_flag = bool(flg & 0x08)
    block_checksum_flag = bool(flg & 0x10)
    dict_id_flag = bool(flg & 0x01)
    pos = 6  # FLG + BD
    if content_size_flag:
        pos += 8
    if dict_id_flag:
        pos += 4
    pos += 1  # header checksum byte

    out = bytearray()
    while pos + 4 <= len(data):
        bsz = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if bsz == 0:
            break
        uncompressed = bool(bsz & 0x80000000)
        real_bsz = bsz & 0x7FFFFFFF
        block = data[pos: pos + real_bsz]
        pos += real_bsz
        if block_checksum_flag:
            pos += 4
        if uncompressed:
            out.extend(block)
        else:
            out.extend(_decompress_lz4_block(block))
    return bytes(out)


def read_bsa_ilstrings(bsa_path: Path) -> dict[str, dict[int, str]]:
    """Read all `strings/*.ilstrings` tables directly from a Skyrim `.bsa` (`v103`–`v105`)
    in ~3ms without unpacking archives to disk. Cached by `(path, mtime_ns, size)`.
    """
    bsa_path = Path(bsa_path)
    if not bsa_path.is_file():
        return {}
    try:
        st = bsa_path.stat()
    except OSError:
        return {}

    cache_key = (str(bsa_path.resolve()), int(st.st_mtime_ns), st.st_size)
    cached = _BSA_STRINGS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    tables: dict[str, dict[int, str]] = {}
    try:
        with bsa_path.open("rb") as f:
            hdr = f.read(36)
            if len(hdr) < 36 or hdr[:4] != b"BSA\x00":
                _BSA_STRINGS_CACHE[cache_key] = tables
                return tables
            _magic, ver, _foff, aflags, folder_count, _file_count, _tot_fn, tot_filen, _fflags = (
                struct.unpack("<4sIIIIIIII", hdr)
            )
            if ver not in (103, 104, 105) or not (aflags & 0x1) or not (aflags & 0x2):
                _BSA_STRINGS_CACHE[cache_key] = tables
                return tables

            rec_sz = 24 if ver == 105 else 16
            folder_fmt = "<QIIQ" if ver == 105 else "<QII"
            folder_recs = [struct.unpack(folder_fmt, f.read(rec_sz)) for _ in range(folder_count)]

            folder_entries: list[tuple[str, list[tuple[int, int, int]]]] = []
            has_strings_folder = False
            for frec in folder_recs:
                cnt = frec[1]
                nlen = f.read(1)[0]
                fname = f.read(nlen).rstrip(b"\x00").decode("latin-1", errors="replace").replace("/", "\\").strip("\\")
                if fname.lower() == "strings":
                    has_strings_folder = True
                frecs = [struct.unpack("<QII", f.read(16)) for _ in range(cnt)]
                folder_entries.append((fname, frecs))

            if not has_strings_folder:
                _BSA_STRINGS_CACHE[cache_key] = tables
                return tables

            raw_names = f.read(tot_filen).split(b"\x00")
            embed_names = bool(aflags & 0x100)
            default_comp = bool(aflags & 0x4)

            name_idx = 0
            for folder_name, frecs in folder_entries:
                is_strings = folder_name.lower() == "strings"
                for _fhash, fsize_flags, foffset in frecs:
                    fname = (
                        raw_names[name_idx].decode("latin-1", errors="replace")
                        if name_idx < len(raw_names)
                        else ""
                    )
                    name_idx += 1
                    if not is_strings or not _is_relevant_ilstrings_filename(fname):
                        continue

                    is_comp = default_comp ^ bool(fsize_flags & 0x40000000)
                    byte_len = fsize_flags & 0x3FFFFFFF
                    if byte_len <= 8:
                        continue
                    f.seek(foffset)
                    chunk = f.read(byte_len)
                    if embed_names and chunk:
                        bname_len = chunk[0]
                        chunk = chunk[1 + bname_len:]
                    if is_comp and len(chunk) > 4:
                        payload = chunk[4:]
                        chunk = (
                            _decompress_lz4_frame(payload)
                            if ver == 105
                            else zlib.decompress(payload)
                        )
                    parsed = load_string_table_bytes(chunk, length_prefixed=True)
                    if parsed:
                        tables[fname.lower()] = parsed
    except Exception as exc:
        logger.debug("BSA ILSTRINGS read skipped for %s: %s", bsa_path.name, exc)

    _BSA_STRINGS_CACHE[cache_key] = tables
    return tables


# Cache pre-indexed `Strings/` & `.bsa` roots by the ordered root list to avoid
# re-walking 1,850+ MO2 mod directories on Step 2 -> Step 3 -> Step 4 transitions.
_STRINGS_ROOT_INDEX_CACHE: dict[tuple, "_StringsRootIndex"] = {}


def _get_strings_root_index(search_roots: list[Path]) -> "_StringsRootIndex":
    if not search_roots:
        return _StringsRootIndex([])
    sig = tuple(map(str, search_roots))
    cached = _STRINGS_ROOT_INDEX_CACHE.get(sig)
    if cached is not None:
        return cached
    if len(_STRINGS_ROOT_INDEX_CACHE) > 4:
        _STRINGS_ROOT_INDEX_CACHE.clear()
    idx = _StringsRootIndex(search_roots)
    _STRINGS_ROOT_INDEX_CACHE[sig] = idx
    return idx


def clear_strings_cache() -> None:
    _STRINGS_ROOT_INDEX_CACHE.clear()


class _StringsRootIndex:
    """Pre-indexed BSA and loose `Strings/*.ilstrings` lookup across all MO2 search roots.

    Replaces O(plugins * roots) `stat()` loops (~9,000 syscalls per plugin on a
    1,850-mod load order) with a single parallel O(roots) `os.scandir` pass (~0.15s).
    """

    def __init__(self, search_roots: list[Path]):
        self.bsa_by_name: dict[str, list[Path]] = {}
        self.ilstrings_by_stem: dict[str, list[Path]] = {}
        self.dsd_dirs: list[Path] = []
        if not search_roots:
            return

        def _scan_root(rdir: Path) -> tuple[list[tuple[str, Path]], list[tuple[str, Path]], Path | None]:
            bsas: list[tuple[str, Path]] = []
            ilstrs: list[tuple[str, Path]] = []
            dsd: Path | None = None
            if not rdir.is_dir():
                return bsas, ilstrs, dsd
            strings_sub: str | None = None
            skse_sub: str | None = None
            try:
                with os.scandir(str(rdir)) as it:
                    for entry in it:
                        low = entry.name.lower()
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if low == "strings":
                                    strings_sub = entry.path
                                elif low == "skse":
                                    skse_sub = entry.path
                            elif entry.is_file(follow_symlinks=False) and low.endswith(".bsa"):
                                bsas.append((low, Path(entry.path)))
                        except OSError:
                            continue
            except OSError:
                return bsas, ilstrs, dsd

            if strings_sub:
                try:
                    with os.scandir(strings_sub) as sit:
                        for f in sit:
                            if not f.is_file(follow_symlinks=False):
                                continue
                            parsed = _split_ilstrings_stem_and_lang(f.name)
                            if parsed is not None and parsed[1] not in _NON_EN_CN_ILSTRINGS_LANGS:
                                ilstrs.append((parsed[0], Path(f.path)))
                except OSError:
                    pass

            if skse_sub:
                cand = Path(skse_sub) / "Plugins" / "DynamicStringDistributor"
                if cand.is_dir():
                    dsd = cand

            return bsas, ilstrs, dsd

        unique_roots: list[Path] = []
        seen: set[Path] = set()
        for r in search_roots:
            p = Path(r)
            if p not in seen:
                seen.add(p)
                unique_roots.append(p)

        if len(unique_roots) <= 12:
            scanned = [_scan_root(r) for r in unique_roots]
        else:
            max_w = min(16, max(4, (os.cpu_count() or 4) * 2))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                scanned = list(pool.map(_scan_root, unique_roots))

        for bsas, ilstrs, dsd in scanned:
            for bname, bpath in bsas:
                self.bsa_by_name.setdefault(bname, []).append(bpath)
            for stem, fpath in ilstrs:
                self.ilstrings_by_stem.setdefault(stem, []).append(fpath)
            if dsd is not None:
                self.dsd_dirs.append(dsd)


def _find_strings_for_plugin(
    plugin_path: Path,
    search_roots: list[Path],
    *,
    root_index: _StringsRootIndex | None = None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Return `(chinese_ilstrings, english_ilstrings)` from both `.bsa` archives and loose `Strings/` dirs."""
    canon_name = canonical_plugin_filename(plugin_path)
    stem_low = Path(canon_name).stem.lower()
    cn_table: dict[int, str] = {}
    en_table: dict[int, str] = {}

    def ingest_table(table: dict[int, str], *, overwrite: bool) -> None:
        if not table:
            return
        sample = [s for s in list(table.values())[:40] if s and s.strip()]
        if any(_has_cjk(s) for s in sample):
            target = cn_table
        else:
            # Guard against mislabelled Spanish/French/Russian tables named `*_english.ilstrings`
            foreign_hits = sum(1 for s in sample if _looks_non_english_foreign(s))
            if sample and foreign_hits >= max(2, len(sample) // 4):
                return
            target = en_table
        if overwrite:
            target.update(table)
        else:
            for k, v in table.items():
                target.setdefault(k, v)

    bsa_names = (
        "skyrim - interface.bsa",
        f"{stem_low}.bsa",
        f"{stem_low} - interface.bsa",
    )

    if root_index is not None:
        # Fast O(1) indexed lookup
        seen_bsas: set[Path] = set()
        candidate_bsas = [p for name in bsa_names for p in root_index.bsa_by_name.get(name, ())]
        # The plugin's own folder ranks by its place in the roots. Outside them it is a last resort.
        candidate_bsas += [plugin_path.parent / name for name in bsa_names]
        for bsa_p in candidate_bsas:
            if bsa_p in seen_bsas or not bsa_p.is_file():
                continue
            seen_bsas.add(bsa_p)
            for fname_l, tbl in read_bsa_ilstrings(bsa_p).items():
                if fname_l.startswith(f"{stem_low}_"):
                    ingest_table(tbl, overwrite=False)

        # Roots are indexed from high to low priority, and the last table read wins.
        files = list(reversed(root_index.ilstrings_by_stem.get(stem_low, ())))
        indexed = set(files)
        local_sdir = plugin_path.parent / "Strings"
        if local_sdir.is_dir():
            try:
                for f in local_sdir.iterdir():
                    low = f.name.lower()
                    if f.is_file() and low.startswith(f"{stem_low}_") and _is_relevant_ilstrings_filename(low):
                        if f not in indexed:
                            files.insert(0, f)
            except OSError:
                pass
        for f in files:
            ingest_table(load_string_table(f), overwrite=True)
        return cn_table, en_table

    # Fallback unindexed lookup for direct single-plugin callers
    all_roots = list(dict.fromkeys([*map(Path, search_roots), plugin_path.parent]))
    seen_bsas = set()
    for rdir in all_roots:
        if not rdir.is_dir():
            continue
        candidate_bsas = [
            rdir / "Skyrim - Interface.bsa",
            rdir / f"{Path(canon_name).stem}.bsa",
            rdir / f"{Path(canon_name).stem} - Interface.bsa",
        ]
        for bsa_p in candidate_bsas:
            if not bsa_p.is_file() or bsa_p in seen_bsas:
                continue
            seen_bsas.add(bsa_p)
            bsa_tables = read_bsa_ilstrings(bsa_p)
            for fname_l, tbl in bsa_tables.items():
                if fname_l.startswith(f"{stem_low}_"):
                    ingest_table(tbl, overwrite=False)

    for sdir in (root / "Strings" for root in reversed(all_roots)):
        if not sdir.is_dir():
            continue
        try:
            entries = list(sdir.iterdir())
        except OSError:
            continue
        for f in entries:
            if not f.is_file():
                continue
            low = f.name.lower()
            if not low.startswith(f"{stem_low}_") or not _is_relevant_ilstrings_filename(low):
                continue
            ingest_table(load_string_table(f), overwrite=True)

    return cn_table, en_table


def _iter_subrecords(payload: bytes):
    pos = 0
    total = len(payload)
    pending_xxxx: int | None = None
    while pos + 6 <= total:
        sub_type = payload[pos: pos + 4]
        sub_size = struct.unpack_from("<H", payload, pos + 4)[0]
        pos += 6
        if sub_type == b"XXXX" and sub_size == 4 and pos + 4 <= total:
            pending_xxxx = struct.unpack_from("<I", payload, pos)[0]
            pos += 4
            continue
        if pending_xxxx is not None:
            sub_size = pending_xxxx
            pending_xxxx = None
        sub_data = payload[pos: pos + sub_size]
        pos += sub_size
        yield sub_type, sub_data


def parse_plugin_bytes(
    data: bytes,
    plugin_filename: str,
    *,
    cn_strings: dict[int, str] | None = None,
    en_strings: dict[int, str] | None = None,
    relevant_owners: set[str] | None = None,
) -> tuple[list[ExtractedInfoLine], list[ExtractedInfoLine]]:
    """Parse `DIAL` + `INFO` records from raw `.esp`/`.esm`/`.esl` bytes."""
    if len(data) < 24 or data[:4] != b"TES4":
        return [], []
    _rec_type, tes4_size, tes4_flags, _fid, _ts, _vc, _ver = RECORD_HEADER_STRUCT.unpack_from(data, 0)
    if 24 + tes4_size > len(data):
        return [], []

    canon_name = canonical_plugin_filename(plugin_filename)
    tes4_payload = data[24: 24 + tes4_size]
    masters: list[str] = []
    for stype, sdata in _iter_subrecords(tes4_payload):
        if stype == b"MAST":
            mname = _decode_bytes(sdata).strip()
            if mname:
                masters.append(mname)

    if relevant_owners is not None:
        own_l = canon_name.lower()
        if own_l not in relevant_owners and not any(m.lower() in relevant_owners for m in masters):
            return [], []

    is_localized = bool(tes4_flags & LOCALIZED_FLAG)
    is_esl = bool(tes4_flags & ESL_FLAG) or canon_name.lower().endswith(".esl")
    cn_str = cn_strings or {}
    en_str = en_strings or {}

    cn_lines: list[ExtractedInfoLine] = []
    en_lines: list[ExtractedInfoLine] = []

    def resolve_owner(form_id: int) -> tuple[str, int]:
        idx = (form_id >> 24) & 0xFF
        if idx < len(masters):
            return masters[idx], form_id & 0x00FFFFFF
        local_mask = 0x00000FFF if is_esl else 0x00FFFFFF
        return canon_name, form_id & local_mask

    def walk_block(start: int, end: int, current_topic_edid: str = "", combat_topic: bool = False) -> None:
        pos = start
        last_dial_edid = current_topic_edid
        last_dial_combat = combat_topic

        while pos + 24 <= end:
            tag = data[pos: pos + 4]
            if tag == b"GRUP":
                grup_size, label, grup_type = struct.unpack_from("<I4si", data, pos + 4)
                if grup_size < 24 or pos + grup_size > end:
                    break
                if grup_type == 0:
                    if label == b"DIAL":
                        walk_block(pos + 24, pos + grup_size)
                elif grup_type == 7:
                    walk_block(pos + 24, pos + grup_size, last_dial_edid, last_dial_combat)
                pos += grup_size
                continue

            _rt, rsize, rflags, rfid, _rts, _rvc, _rver = RECORD_HEADER_STRUCT.unpack_from(data, pos)
            rec_end = pos + 24 + rsize
            if rec_end > end:
                break

            if tag in (b"DIAL", b"INFO"):
                payload = data[pos + 24: rec_end]
                if rflags & COMPRESSED_FLAG and len(payload) > 4:
                    try:
                        payload = zlib.decompress(payload[4:])
                    except zlib.error:
                        payload = b""

                if tag == b"DIAL":
                    last_dial_edid = ""
                    last_dial_combat = False
                    for stype, sdata in _iter_subrecords(payload):
                        if stype == b"EDID":
                            last_dial_edid = _decode_bytes(sdata)
                        elif stype == b"DATA" and len(sdata) >= 2:
                            subtype = struct.unpack_from("<B", sdata, 1)[0]
                            last_dial_combat = subtype in COMBAT_DIAL_SUBTYPES

                elif tag == b"INFO":
                    owner_plugin, local_fid = resolve_owner(rfid)
                    info_edid = ""
                    cur_resp_num = 1
                    for stype, sdata in _iter_subrecords(payload):
                        if stype == b"EDID":
                            info_edid = _decode_bytes(sdata)
                        elif stype == b"TRDT" and len(sdata) >= 13:
                            cur_resp_num = sdata[12] or 1
                        elif stype == b"NAM1" and sdata:
                            if is_localized and len(sdata) == 4:
                                str_id = struct.unpack_from("<I", sdata, 0)[0]
                                cn_txt = cn_str.get(str_id, "")
                                en_txt = en_str.get(str_id, "")
                            else:
                                raw_txt = _decode_bytes(sdata).strip()
                                if _has_cjk(raw_txt):
                                    cn_txt, en_txt = raw_txt, ""
                                elif _looks_non_english_foreign(raw_txt):
                                    cn_txt, en_txt = "", ""
                                else:
                                    cn_txt, en_txt = "", raw_txt

                            if cn_txt:
                                cn_lines.append(ExtractedInfoLine(
                                    owner_plugin=owner_plugin,
                                    local_form_id=local_fid,
                                    response_num=cur_resp_num,
                                    topic_edid=current_topic_edid,
                                    info_edid=info_edid,
                                    text=cn_txt,
                                    is_combat_subtype=combat_topic,
                                ))
                            if en_txt:
                                en_lines.append(ExtractedInfoLine(
                                    owner_plugin=owner_plugin,
                                    local_form_id=local_fid,
                                    response_num=cur_resp_num,
                                    topic_edid=current_topic_edid,
                                    info_edid=info_edid,
                                    text=en_txt,
                                    is_combat_subtype=combat_topic,
                                ))

            pos = rec_end

    walk_block(24 + tes4_size, len(data))
    return cn_lines, en_lines


def parse_plugin_dialogue(
    plugin_path: Path,
    *,
    strings_search_roots: list[Path] | None = None,
    relevant_owners: set[str] | None = None,
    root_index: _StringsRootIndex | None = None,
) -> tuple[list[ExtractedInfoLine], list[ExtractedInfoLine]]:
    """Parse `DIAL` + `INFO` records from a Skyrim `.esp`/`.esm`/`.esl` (including `.mohidden`/`.bak`)."""
    plugin_path = Path(plugin_path)
    if not plugin_path.is_file():
        return [], []

    canon_name = canonical_plugin_filename(plugin_path)
    try:
        with plugin_path.open("rb") as f:
            hdr = f.read(24)
            if len(hdr) < 24 or hdr[:4] != b"TES4":
                return [], []
            _rec_type, tes4_size, tes4_flags, _fid, _ts, _vc, _ver = RECORD_HEADER_STRUCT.unpack_from(hdr, 0)
            tes4_payload = f.read(tes4_size)
            if relevant_owners is not None:
                masters: list[str] = []
                for stype, sdata in _iter_subrecords(tes4_payload):
                    if stype == b"MAST":
                        mname = _decode_bytes(sdata).strip()
                        if mname:
                            masters.append(mname)
                if canon_name.lower() not in relevant_owners and not any(
                    m.lower() in relevant_owners for m in masters
                ):
                    return [], []
            # Stream top-level GRUP headers and read ONLY `GRUP DIAL` blocks from disk.
            # On Skyrim.esm (244 MB) this avoids reading ~230 MB of CELL/WRLD/LAND bytes!
            dial_chunks: list[bytes] = []
            while True:
                ghdr = f.read(24)
                if len(ghdr) < 24:
                    break
                gtag = ghdr[:4]
                if gtag == b"GRUP":
                    grup_size, label, grup_type = struct.unpack_from("<I4si", ghdr, 4)
                    if grup_size < 24:
                        break
                    body_len = grup_size - 24
                    if grup_type == 0 and label == b"DIAL":
                        dial_chunks.append(ghdr)
                        dial_chunks.append(f.read(body_len))
                    else:
                        f.seek(body_len, 1)
                else:
                    _rt, rsize = struct.unpack_from("<4sI", ghdr, 0)
                    f.seek(rsize, 1)
        if not dial_chunks:
            return [], []
        data = hdr + tes4_payload + b"".join(dial_chunks)
    except OSError as exc:
        logger.warning("Cannot read plugin %s: %s", plugin_path, exc)
        return [], []

    cn_strings, en_strings = ({}, {})
    if tes4_flags & LOCALIZED_FLAG:
        cn_strings, en_strings = _find_strings_for_plugin(
            plugin_path, strings_search_roots or [], root_index=root_index
        )

    return parse_plugin_bytes(
        data,
        canon_name,
        cn_strings=cn_strings,
        en_strings=en_strings,
        relevant_owners=relevant_owners,
    )


_DSD_FORMID_RE = re.compile(r"^(?:0x)?([0-9a-fA-F]+)\s*[|~]\s*(.+)$")


def load_dsd_dialogue_lines(
    search_roots_low_to_high: list[Path],
    relevant_owners: set[str],
) -> tuple[list[ExtractedInfoLine], list[ExtractedInfoLine]]:
    """Parse Dynamic String Distributor (`SKSE/Plugins/DynamicStringDistributor/**/*.json`)
    files for `INFO NAM1` dialogue entries belonging to `relevant_owners`.
    """
    cn_lines: list[ExtractedInfoLine] = []
    en_lines: list[ExtractedInfoLine] = []

    for root in search_roots_low_to_high:
        dsd_root = Path(root) / "SKSE" / "Plugins" / "DynamicStringDistributor"
        if not dsd_root.is_dir():
            continue
        try:
            subdirs = list(dsd_root.iterdir())
        except OSError:
            continue
        for sub in subdirs:
            # DSD files live either under `<dsd_root>/<plugin.esp>/*.json` or directly under `<dsd_root>/*.json`
            json_files: list[Path] = []
            if sub.is_dir():
                if sub.name.lower().endswith((".esp", ".esm", ".esl")) and sub.name.lower() not in relevant_owners:
                    continue
                json_files.extend(sorted(sub.rglob("*.json")))
            elif sub.is_file() and sub.suffix.lower() == ".json":
                json_files.append(sub)

            for jf in json_files:
                try:
                    entries = json.loads(jf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(entries, list):
                    continue
                parsed_entries: list[tuple[dict, int, str, int | None]] = []
                zero_based: set[tuple[str, int]] = set()
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    rec_type = str(entry.get("type") or "").upper()
                    if "INFO" not in rec_type or "NAM1" not in rec_type:
                        continue
                    fid_raw = str(entry.get("form_id") or "").strip()
                    m = _DSD_FORMID_RE.match(fid_raw)
                    if not m:
                        continue
                    fid_int = int(m.group(1), 16)
                    owner = m.group(2).strip()
                    if owner.lower() not in relevant_owners:
                        continue
                    raw_idx_val = entry.get("index")
                    raw_idx: int | None
                    if raw_idx_val is None or raw_idx_val == "":
                        raw_idx = None
                    else:
                        try:
                            raw_idx = int(raw_idx_val)
                        except (TypeError, ValueError):
                            raw_idx = None
                    is_fe_light = ((fid_int >> 24) & 0xFF) == 0xFE
                    local_mask = 0x00000FFF if (is_fe_light or owner.lower().endswith(".esl")) else 0x00FFFFFF
                    local_fid = fid_int & local_mask
                    parsed_entries.append((entry, local_fid, owner, raw_idx))
                    if raw_idx == 0:
                        zero_based.add((owner.lower(), local_fid))

                # DSD's index is the game's response number, which starts at 1. Some files count from
                # 0 instead. Decide per dialogue: one stray 0 must not shift the rest of the file.
                for entry, local_fid, owner, raw_idx in parsed_entries:
                    if raw_idx is None:
                        resp_num = 1
                    elif (owner.lower(), local_fid) in zero_based:
                        resp_num = raw_idx + 1 if raw_idx >= 0 else 1
                    else:
                        resp_num = raw_idx if raw_idx > 0 else 1
                    edid = str(entry.get("editor_id") or "").strip()
                    if edid.lower() == "null":
                        edid = ""

                    str_val = str(entry.get("string") or "").strip()
                    orig_val = str(entry.get("original") or "").strip()

                    if str_val and _has_cjk(str_val):
                        cn_lines.append(ExtractedInfoLine(
                            owner_plugin=owner,
                            local_form_id=local_fid,
                            response_num=resp_num,
                            topic_edid="",
                            info_edid=edid,
                            text=str_val,
                        ))
                    elif str_val and not _has_cjk(str_val) and not _looks_non_english_foreign(str_val):
                        en_lines.append(ExtractedInfoLine(
                            owner_plugin=owner,
                            local_form_id=local_fid,
                            response_num=resp_num,
                            topic_edid="",
                            info_edid=edid,
                            text=str_val,
                        ))

                    if orig_val and not _has_cjk(orig_val) and not _looks_non_english_foreign(orig_val):
                        en_lines.append(ExtractedInfoLine(
                            owner_plugin=owner,
                            local_form_id=local_fid,
                            response_num=resp_num,
                            topic_edid="",
                            info_edid=edid,
                            text=orig_val,
                        ))

    return cn_lines, en_lines


def scan_download_zip_english_lines(
    downloads_dir: Path | None,
    missing_english_owners: set[str],
) -> list[ExtractedInfoLine]:
    """Zero-extract fallback: if `<mo2_root>/downloads/*.zip` contains an original
    English `.esp`/`.esm`/`.esl` whose active `.esp` was overwritten in-place with
    Chinese, stream just the small `.esp` out of the zip in memory!
    """
    if not downloads_dir or not downloads_dir.is_dir() or not missing_english_owners:
        return []
    recovered: list[ExtractedInfoLine] = []
    remaining = set(missing_english_owners)
    try:
        zips = sorted(downloads_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []

    for zp in zips[:120]:
        if not remaining:
            break
        try:
            with zipfile.ZipFile(zp, "r") as zf:
                for member in zf.infolist():
                    if member.is_dir() or member.file_size > 64 * 1024 * 1024:
                        continue
                    bname = Path(member.filename).name
                    if bname.lower() in remaining:
                        raw = zf.read(member)
                        _cn, en_l = parse_plugin_bytes(raw, bname, relevant_owners={bname.lower()})
                        if en_l:
                            recovered.extend(en_l)
                            remaining.discard(bname.lower())
        except Exception:
            continue
    return recovered


def build_esp_coverage_for_voice_files(
    plugin_paths_low_to_high: list[Path],
    voice_relative_paths: list[Path],
    *,
    strings_search_roots: list[Path] | None = None,
    english_only_plugin_paths: list[Path] | None = None,
    downloads_dir: Path | None = None,
    include_english_fallback: bool = True,
) -> tuple[CSVCoverageIndex, set[str]]:
    """Build a `CSVCoverageIndex` directly from `.esp`/`.esm`/`.esl` files, `.bsa`
    string tables, Dynamic String Distributor JSONs, and backup/disabled English ESPs!
    """
    cn_by_fid: dict[tuple[str, int, int], ExtractedInfoLine] = {}
    en_by_fid: dict[tuple[str, int, int], ExtractedInfoLine] = {}
    cn_by_edid: dict[tuple[str, str], ExtractedInfoLine] = {}
    en_by_edid: dict[tuple[str, str], ExtractedInfoLine] = {}

    def record_en(item: ExtractedInfoLine, *, overwrite: bool) -> None:
        key = (item.owner_plugin.lower(), item.local_form_id, item.response_num)
        if overwrite or key not in en_by_fid:
            en_by_fid[key] = item
        if item.info_edid:
            ek1 = (item.owner_plugin.lower(), f"{item.info_edid.lower()}_{item.response_num}")
            ek2 = (item.owner_plugin.lower(), item.info_edid.lower())
            if overwrite or ek1 not in en_by_edid:
                en_by_edid[ek1] = item
            if overwrite or ek2 not in en_by_edid:
                en_by_edid[ek2] = item

    def record_cn(item: ExtractedInfoLine) -> None:
        key = (item.owner_plugin.lower(), item.local_form_id, item.response_num)
        cn_by_fid[key] = item
        if item.info_edid:
            cn_by_edid[(item.owner_plugin.lower(), f"{item.info_edid.lower()}_{item.response_num}")] = item
            cn_by_edid[(item.owner_plugin.lower(), item.info_edid.lower())] = item

    needed_owners: set[str] = set()
    for rel in voice_relative_paths:
        parts = Path(rel).parts
        if len(parts) >= 5 and parts[0].lower() == "sound" and parts[1].lower() == "voice":
            needed_owners.add(parts[2].lower())
    if not needed_owners:
        return CSVCoverageIndex(), set()

    # Pre-index BSA & loose `Strings/` dirs ONCE across all MO2 search roots (~0.15s, cached)
    root_index = _get_strings_root_index(strings_search_roots or [])

    # 1. Active load-order plugins parsed in parallel, then merged low-to-high so priority order is exact
    def _parse_one(ppath: Path) -> tuple[list[ExtractedInfoLine], list[ExtractedInfoLine]]:
        return parse_plugin_dialogue(
            ppath,
            strings_search_roots=strings_search_roots,
            relevant_owners=needed_owners,
            root_index=root_index,
        )

    if len(plugin_paths_low_to_high) <= 8:
        parsed_active = [_parse_one(p) for p in plugin_paths_low_to_high]
    else:
        max_w = min(16, max(4, (os.cpu_count() or 4) * 2))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
            parsed_active = list(pool.map(_parse_one, plugin_paths_low_to_high))

    for cn_list, en_list in parsed_active:
        for item in cn_list:
            record_cn(item)
        for item in en_list:
            record_en(item, overwrite=True)

    # 2. Dynamic String Distributor (`SKSE/Plugins/DynamicStringDistributor/**/*.json`)
    if root_index.dsd_dirs:
        # `root_index.dsd_dirs` mirrors high-to-low `strings_search_roots`; reverse so high priority wins
        dsd_roots = [d.parent.parent.parent for d in reversed(root_index.dsd_dirs)]
        dsd_cn, dsd_en = load_dsd_dialogue_lines(dsd_roots, needed_owners)
        for item in dsd_cn:
            record_cn(item)
        for item in dsd_en:
            record_en(item, overwrite=False)

    # 3. Disabled MO2 mods, `optional/` ESPs, and `.mohidden`/`.bak`/`.old` original English plugins
    if include_english_fallback and english_only_plugin_paths:
        if len(english_only_plugin_paths) <= 8:
            parsed_en = [_parse_one(p) for p in english_only_plugin_paths]
        else:
            max_w = min(12, max(4, os.cpu_count() or 4))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                parsed_en = list(pool.map(_parse_one, english_only_plugin_paths))
        for _cn_ignored, en_list in parsed_en:
            for item in en_list:
                record_en(item, overwrite=False)

    # 4. Zero-extract `<mo2_root>/downloads/*.zip` fallback for plugins still missing English lines
    if include_english_fallback:
        owners_with_en = {k[0] for k in en_by_fid}
        missing_en_owners = needed_owners - owners_with_en
        if missing_en_owners and downloads_dir:
            for item in scan_download_zip_english_lines(downloads_dir, missing_en_owners):
                record_en(item, overwrite=False)

    index = CSVCoverageIndex()
    combat_stems: set[str] = set()

    for rel in voice_relative_paths:
        parts = Path(rel).parts
        if len(parts) < 5 or parts[0].lower() != "sound" or parts[1].lower() != "voice":
            continue
        plugin = parts[2]
        vt = parts[3]
        stem = Path(parts[-1]).stem
        plugin_l = plugin.lower()
        stem_l = stem.lower()

        cn_hit = cn_by_edid.get((plugin_l, stem_l))
        en_hit = en_by_edid.get((plugin_l, stem_l))

        if cn_hit is None or en_hit is None:
            m = _VOICE_FORMID_SUFFIX_RE.search(stem_l)
            if m:
                raw_fid = int(m.group(1), 16)
                resp_num = int(m.group(2))
                for mask in (0x00FFFFFF, 0x00000FFF):
                    fkey = (plugin_l, raw_fid & mask, resp_num)
                    if cn_hit is None and fkey in cn_by_fid:
                        cn_hit = cn_by_fid[fkey]
                    if en_hit is None and fkey in en_by_fid:
                        en_hit = en_by_fid[fkey]

        if (cn_hit and cn_hit.is_combat_subtype) or (en_hit and en_hit.is_combat_subtype):
            combat_stems.add(f"{plugin_l}/{vt.lower()}/{stem_l}")

        if cn_hit:
            index._add(
                stem=stem,
                text=cn_hit.text,
                plugin=plugin,
                voice_type=vt,
                english_text=en_hit.text if en_hit else "",
            )

    en_matched = sum(1 for v in index._en_by_pvt.values() if v)
    logger.info(
        "ESP direct parser matched %d Chinese voice lines (%d with native English text, %d combat-tagged).",
        len(index), en_matched, len(combat_stems),
    )
    return index, combat_stems
