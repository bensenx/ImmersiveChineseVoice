"""Regression tests for partial voice detection fixes:
  1. Hybrid mods containing BOTH loose `sound/voice/` files AND voiced `.bsa` archives
     in the same MO2 mod folder (scan count, coverage, work-list merge, loose-beats-BSA,
     and `resolve_mod_owned_voice_keys`).
  2. BSA folder paths with leading/trailing slashes (`\\sound\\voice\\...\\`) and
     multi-BSA fallback to `BSArch -list` when one archive fails fast binary probing.
  3. Dynamic String Distributor (`DSD`) 0-based, decided per dialogue (`0, 1, 2 -> _1, _2, _3`) and 1-based
     (`1, 2 -> _1, _2`) `INFO NAM1` response indexing plus `0xFE` ESL-flagged `.esp` IDs.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

from fixtures.sandbox import build_sandbox, write_sine_wav
from mo2_integration.bsa_extractor import BSAExtractor, fast_list_bsa_voice_files
from mo2_integration.esp_parser import build_esp_coverage_for_voice_files
import mo2_pipeline
from mo2_pipeline import build_work_list, resolve_mod_owned_voice_keys
import web_ui


def _build_synthetic_sse_bsa(
    bsa_path: Path,
    folders: dict[str, list[str]],
    *,
    archive_flags: int = 0x1 | 0x2,
) -> Path:
    """Write a minimal Skyrim SE v105 `BSA\\x00` archive header & folder/file tables."""
    bsa_path.parent.mkdir(parents=True, exist_ok=True)
    folder_items = list(folders.items())
    folder_count = len(folder_items)
    all_files: list[bytes] = []
    folder_blocks = bytearray()
    for fname, flist in folder_items:
        fbytes = fname.encode("latin-1") + b"\x00"
        folder_blocks.append(len(fbytes))
        folder_blocks.extend(fbytes)
        for fn in flist:
            all_files.append(fn.encode("latin-1"))
            folder_blocks.extend(struct.pack("<QII", 0, 16, 0))

    file_names_blob = b"\x00".join(all_files) + (b"\x00" if all_files else b"")
    total_folder_name_len = sum(len(fn.encode("latin-1")) + 1 for fn, _ in folder_items)

    folder_recs = bytearray()
    for idx, (_fname, flist) in enumerate(folder_items):
        folder_recs.extend(struct.pack("<QIIQ", idx + 1, len(flist), 0, 0))

    hdr = struct.pack(
        "<4s8I",
        b"BSA\x00",
        105,
        36,
        archive_flags,
        folder_count,
        len(all_files),
        total_folder_name_len,
        len(file_names_blob),
        0,
    )
    bsa_path.write_bytes(hdr + bytes(folder_recs) + bytes(folder_blocks) + file_names_blob)
    return bsa_path


def test_hybrid_mod_loose_and_bsa_voices_are_merged_in_scan_and_work_list(tmp_path: Path, monkeypatch):
    sb = build_sandbox(tmp_path / "mo2_hybrid")
    hybrid_dir = sb.root / "mods" / "HybridQuestMod"

    # Loose files: 1 overlapping stem + 1 loose-only stem
    rel_overlap = Path("sound/voice/hybrid.esp/femaleeventoned/quest__00001001_1.wav")
    rel_loose = Path("sound/voice/hybrid.esp/femaleeventoned/quest__00001002_1.wav")
    write_sine_wav(hybrid_dir / rel_overlap, seconds=1.5, freq=300.0)
    write_sine_wav(hybrid_dir / rel_loose, seconds=1.5, freq=320.0)

    # Voiced BSA in the SAME mod folder: 1 overlapping stem (.fuz) + 2 BSA-only stems (.fuz)
    voiced_bsa = _build_synthetic_sse_bsa(
        hybrid_dir / "HybridQuestMod.bsa",
        {
            "sound\\voice\\hybrid.esp\\femaleeventoned": [
                "quest__00001001_1.fuz",  # overlapped by loose .wav (loose must win!)
                "quest__00001003_1.fuz",
                "quest__00001004_1.fuz",
            ],
        },
    )
    # Texture-only BSA in the same mod folder (0 voices)
    _build_synthetic_sse_bsa(
        hybrid_dir / "HybridQuestMod - Textures.bsa",
        {"textures\\armor": ["cuirass.dds"]},
    )

    prof_modlist = sb.root / "profiles" / "Default" / "modlist.txt"
    prof_modlist.write_text("+HybridQuestMod\n+ModB\n+ModA\n", encoding="utf-8")

    csv_file = tmp_path / "hybrid.csv"
    csv_file.write_text(
        "\ufeffFile Name,Plugin,Voice Type,Dialogue 1 - English\n"
        "quest__00001001_1.fuz,hybrid.esp,femaleeventoned,松散覆盖版本台词。\n"
        "quest__00001002_1.fuz,hybrid.esp,femaleeventoned,仅松散存在台词。\n"
        "quest__00001003_1.fuz,hybrid.esp,femaleeventoned,仅压缩包存在台词一。\n"
        "quest__00001004_1.fuz,hybrid.esp,femaleeventoned,仅压缩包存在台词二。\n",
        encoding="utf-8",
    )

    # 1) `_build_scan_payload` must report ALL 4 deduplicated voices under `loose_audio_mods`
    payload = web_ui._build_scan_payload(sb.root, csv_file)
    loose_entry = next(m for m in payload["loose_audio_mods"] if m["name"] == "HybridQuestMod")
    assert loose_entry["voice_count"] == 4
    assert loose_entry["loose_voice_count"] == 2
    assert loose_entry["bsa_voice_count"] == 2
    assert loose_entry["coverage_covered"] == 4
    assert loose_entry["coverage_total"] == 4
    assert loose_entry["coverage_percent"] == 100.0
    assert all(m["name"] != "HybridQuestMod" for m in payload["bsa_only_mods"])

    # 2) `resolve_mod_owned_voice_keys` with `mod_names` only must include both loose + BSA keys
    owned = resolve_mod_owned_voice_keys(sb.root, mod_names=["HybridQuestMod"])
    assert owned == {
        "hybrid.esp/femaleeventoned/quest__00001001_1",
        "hybrid.esp/femaleeventoned/quest__00001002_1",
        "hybrid.esp/femaleeventoned/quest__00001003_1",
        "hybrid.esp/femaleeventoned/quest__00001004_1",
    }

    # 3) `build_work_list` selecting ONLY `selected_mod_names=["HybridQuestMod"]` must merge
    #    both loose + BSA voices, with the loose file winning on `quest__00001001_1`!
    fake_extract_root = tmp_path / "bsa_extracted"
    for fn in ("quest__00001001_1.fuz", "quest__00001003_1.fuz", "quest__00001004_1.fuz"):
        p = fake_extract_root / "sound" / "voice" / "hybrid.esp" / "femaleeventoned" / fn
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"FUZE_DUMMY")

    def _fake_extract(self, bsa_path: Path) -> Path:
        if Path(bsa_path).resolve() == voiced_bsa.resolve():
            return fake_extract_root
        empty = tmp_path / "bsa_empty"
        empty.mkdir(parents=True, exist_ok=True)
        return empty

    monkeypatch.setattr(BSAExtractor, "extract_voice_files", _fake_extract)

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=csv_file,
        selected_mod_names=["HybridQuestMod"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )
    by_stem = {w.stem: w for w in work}
    assert set(by_stem) == {
        "quest__00001001_1",
        "quest__00001002_1",
        "quest__00001003_1",
        "quest__00001004_1",
    }
    # Loose file must win over BSA entry for the overlapping stem
    assert by_stem["quest__00001001_1"].source_path == hybrid_dir / rel_overlap
    assert by_stem["quest__00001002_1"].source_path == hybrid_dir / rel_loose
    # BSA-only stems must resolve into the extracted BSA cache
    assert by_stem["quest__00001003_1"].source_path == (
        fake_extract_root / "sound/voice/hybrid.esp/femaleeventoned/quest__00001003_1.fuz"
    )
    assert by_stem["quest__00001004_1"].source_path == (
        fake_extract_root / "sound/voice/hybrid.esp/femaleeventoned/quest__00001004_1.fuz"
    )


def test_bsa_leading_slash_and_multi_bsa_fallback_during_scan(tmp_path: Path, monkeypatch):
    sb = build_sandbox(tmp_path / "mo2_bsa_quirks")
    mod_dir = sb.root / "mods" / "QuirkyBSAMod"

    # 1) BSA with leading & trailing backslashes in folder name
    bsa_slash = _build_synthetic_sse_bsa(
        mod_dir / "QuirkyBSAMod.bsa",
        {"\\sound\\voice\\a.esp\\femaleeventoned\\": ["dialoguegeneric_dgintimidate_0002a1b3_1.fuz"]},
    )
    fast = fast_list_bsa_voice_files(bsa_slash)
    assert fast == [Path("sound/voice/a.esp/femaleeventoned/dialoguegeneric_dgintimidate_0002a1b3_1.fuz")]

    # 2) Second BSA in the same mod with archive_flags=0 (fast scanner returns None -> BSArch fallback)
    bsa_odd = _build_synthetic_sse_bsa(
        mod_dir / "QuirkyBSAMod - Voices2.bsa",
        {"sound\\voice\\a.esp\\femaleeventoned": ["extra_00099999_1.fuz"]},
        archive_flags=0,
    )
    assert fast_list_bsa_voice_files(bsa_odd) is None

    fake_tool = tmp_path / "BSArch.exe"
    fake_tool.write_bytes(b"stub")
    monkeypatch.setattr(web_ui, "locate_bsa_tool", lambda: fake_tool)
    monkeypatch.setattr(
        BSAExtractor,
        "list_voice_files",
        lambda self, p: [Path("sound/voice/a.esp/femaleeventoned/extra_00099999_1.fuz")]
        if Path(p).resolve() == bsa_odd.resolve()
        else [],
    )

    prof_modlist = sb.root / "profiles" / "Default" / "modlist.txt"
    prof_modlist.write_text("+QuirkyBSAMod\n+ModB\n+ModA\n", encoding="utf-8")

    payload = web_ui._build_scan_payload(sb.root, sb.csv_path)
    entry = next(m for m in payload["bsa_only_mods"] if m["name"] == "QuirkyBSAMod")
    assert entry["voice_count"] == 2
    assert entry["coverage_covered"] == 1
    assert entry["coverage_total"] == 2


def test_dsd_zero_based_and_one_based_multi_response_and_fe_esl_formid(tmp_path: Path):
    root = tmp_path / "dsd_mod"
    dsd_dir = root / "SKSE" / "Plugins" / "DynamicStringDistributor" / "Amorous.esp"
    dsd_dir.mkdir(parents=True, exist_ok=True)

    # 0-based DSD file (standard xTranslator/DSD output: index 0, 1, 2 -> _1, _2, _3)
    # including a `0xFE` light/ESL-flagged `.esp` form_id!
    (dsd_dir / "zero_based.json").write_text(
        json.dumps([
            {
                "form_id": "00012345|Amorous.esp",
                "index": 0,
                "type": "INFO NAM1",
                "original": "First line.",
                "string": "第一句台词。",
            },
            {
                "form_id": "00012345|Amorous.esp",
                "index": 1,
                "type": "INFO NAM1",
                "original": "Second line.",
                "string": "第二句台词。",
            },
            {
                "form_id": "00012345|Amorous.esp",
                "index": 2,
                "type": "INFO NAM1",
                "original": "Third line.",
                "string": "第三句台词。",
            },
            {
                "form_id": "0xFE01280A|LightPatch.esp",
                "index": 0,
                "type": "INFO NAM1",
                "original": "ESL line.",
                "string": "轻插件第一句。",
            },
        ], ensure_ascii=False),
        encoding="utf-8",
    )

    # Separate 1-based DSD file (no index 0 in file -> 1, 2 stay _1, _2)
    dsd_dir2 = root / "SKSE" / "Plugins" / "DynamicStringDistributor" / "OneBased.esp"
    dsd_dir2.mkdir(parents=True, exist_ok=True)
    (dsd_dir2 / "one_based.json").write_text(
        json.dumps([
            {
                "form_id": "00005555|OneBased.esp",
                "index": 1,
                "type": "INFO NAM1",
                "string": "一基第一句。",
            },
            {
                "form_id": "00005555|OneBased.esp",
                "index": 2,
                "type": "INFO NAM1",
                "string": "一基第二句。",
            },
        ], ensure_ascii=False),
        encoding="utf-8",
    )

    voice_rels = [
        Path("sound/voice/Amorous.esp/femaleyoungeager/aa__00012345_1.fuz"),
        Path("sound/voice/Amorous.esp/femaleyoungeager/aa__00012345_2.fuz"),
        Path("sound/voice/Amorous.esp/femaleyoungeager/aa__00012345_3.fuz"),
        Path("sound/voice/LightPatch.esp/femaleyoungeager/lp__0000080a_1.fuz"),
        Path("sound/voice/OneBased.esp/malecommoner/ob__00005555_1.fuz"),
        Path("sound/voice/OneBased.esp/malecommoner/ob__00005555_2.fuz"),
    ]

    cov, _ = build_esp_coverage_for_voice_files(
        [],
        voice_rels,
        strings_search_roots=[root],
    )
    assert cov.get_chinese("aa__00012345_1", "Amorous.esp", "femaleyoungeager") == "第一句台词。"
    assert cov.get_chinese("aa__00012345_2", "Amorous.esp", "femaleyoungeager") == "第二句台词。"
    assert cov.get_chinese("aa__00012345_3", "Amorous.esp", "femaleyoungeager") == "第三句台词。"
    assert cov.get_english("aa__00012345_2", "Amorous.esp", "femaleyoungeager") == "Second line."
    assert cov.get_chinese("lp__0000080a_1", "LightPatch.esp", "femaleyoungeager") == "轻插件第一句。"
    assert cov.get_chinese("ob__00005555_1", "OneBased.esp", "malecommoner") == "一基第一句。"
    assert cov.get_chinese("ob__00005555_2", "OneBased.esp", "malecommoner") == "一基第二句。"


def test_dsd_stray_zero_does_not_shift_other_dialogue(tmp_path: Path):
    """One file mixing 1-based lines, a lone index 0 and a 0-based dialogue."""
    folder = tmp_path / "SKSE" / "Plugins" / "DynamicStringDistributor" / "Mix.esp"
    folder.mkdir(parents=True)
    rows = [("1111", 1, "甲一"), ("1111", 2, "甲二"), ("2222", 0, "乙一"),
            ("3333", 0, "丙一"), ("3333", 2, "丙三"), ("4444", 2, "丁二")]
    (folder / "mix.json").write_text(json.dumps([
        {"form_id": f"0000{fid}|Mix.esp", "index": n, "type": "INFO NAM1", "string": text}
        for fid, n, text in rows], ensure_ascii=False), encoding="utf-8")
    lines = {f"{fid}_{n}": Path(f"sound/voice/Mix.esp/malecommoner/a__0000{fid}_{n}.fuz")
             for fid in ("1111", "2222", "3333", "4444") for n in (1, 2, 3)}
    cov, _ = build_esp_coverage_for_voice_files([], list(lines.values()), strings_search_roots=[tmp_path])
    found = {k: cov.get_chinese(p.stem, "Mix.esp", "malecommoner") for k, p in lines.items()}
    assert {k: v for k, v in found.items() if v} == {
        "1111_1": "甲一", "1111_2": "甲二", "2222_1": "乙一", "3333_1": "丙一", "3333_3": "丙三", "4444_2": "丁二"}
