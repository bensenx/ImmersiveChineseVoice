"""Unit & integration tests for Mandarin Born v7 (AstralSkyrim Wave 2 upgrades):
  1. Pure-Python binary Skyrim BSA (`v104`/`v105`) voice scanner (<1ms, zero subprocess)
     and `_build_scan_payload` BSA voice coverage + 0-voice texture BSA filtering.
  2. Non-English `.ilstrings` (`_spanish`, `_french`, etc.) & foreign-script guard in
     `esp_parser.py` + underscore-preserving `<plugin_stem>_<lang>.ilstrings` splitter.
  3. Cross-extension (`.wav` vs `.fuz`) & mixed-case conflict deduplication + automatic
     higher-priority MO2 load-order winner upgrade in `build_work_list`.
  4. Surgical `--voice-types` & `--mods` (`allowed_keys`) scoping across `qa`, `pack`,
     `repair-lips`, and `export-showcase` (including Bilibili EN->CN A/B Cinema mode).
"""
from __future__ import annotations

import struct
import zipfile
from pathlib import Path

import pytest

from comparison_page import export_comparison_html
from fixtures.sandbox import build_sandbox, write_sine_wav
from mo2_integration.bsa_extractor import fast_list_bsa_voice_files
from mo2_integration.conflict_resolver import VoiceSource, build_winning_files
from mo2_integration.esp_parser import (
    _find_strings_for_plugin,
    _is_relevant_ilstrings_filename,
    _looks_non_english_foreign,
    _split_ilstrings_stem_and_lang,
)
from mo2_pipeline import (
    build_work_list,
    inspect_output_qa,
    pack_output_archive,
    resolve_mod_owned_voice_keys,
)
import web_ui


def _build_synthetic_sse_bsa(bsa_path: Path, folders: dict[str, list[str]]) -> Path:
    """Write a minimal valid Skyrim SE v105 `BSA\\x00` binary archive header & tables."""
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
            # 16-byte file record: hash(8), size(4), offset(4)
            folder_blocks.extend(struct.pack("<QII", 0, 16, 0))

    file_names_blob = b"\x00".join(all_files) + (b"\x00" if all_files else b"")
    total_folder_name_len = sum(len(fn.encode("latin-1")) + 1 for fn, _ in folder_items)

    # v105 folder record is 24 bytes: hash(8), count(4), unk(4), offset(8)
    folder_recs = bytearray()
    for idx, (_fname, flist) in enumerate(folder_items):
        folder_recs.extend(struct.pack("<QIIQ", idx + 1, len(flist), 0, 0))

    hdr = struct.pack(
        "<4s8I",
        b"BSA\x00",
        105,                        # version (SSE)
        36,                         # folder_offset
        0x1 | 0x2,                  # archive_flags: include dir names & file names
        folder_count,
        len(all_files),
        total_folder_name_len,
        len(file_names_blob),
        0,
    )
    bsa_path.write_bytes(hdr + bytes(folder_recs) + bytes(folder_blocks) + file_names_blob)
    return bsa_path


def _write_ilstrings_file(path: Path, entries: dict[int, str]) -> Path:
    """Write a Skyrim length-prefixed `.ilstrings` binary table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data_blob = bytearray()
    dir_blob = bytearray()
    for sid, txt in entries.items():
        raw = txt.encode("utf-8") + b"\x00"
        offset = len(data_blob)
        data_blob.extend(struct.pack("<I", len(raw)))
        data_blob.extend(raw)
        dir_blob.extend(struct.pack("<II", sid, offset))
    hdr = struct.pack("<II", len(entries), len(data_blob))
    path.write_bytes(hdr + bytes(dir_blob) + bytes(data_blob))
    return path


def test_fast_bsa_voice_scanner_and_scan_payload_filtering(tmp_path: Path):
    sb = build_sandbox(tmp_path / "mo2_bsa_scan")

    # 1. Pure texture BSA mod -> must be skipped in `bsa_only_mods`
    tex_mod = sb.root / "mods" / "PureTextures4K"
    _build_synthetic_sse_bsa(
        tex_mod / "PureTextures4K.bsa",
        {"textures\\actors\\character": ["face.dds", "normal.dds"]},
    )

    # 2. Voiced BSA mod -> must appear with exact voice_count & coverage!
    voiced_bsa_mod = sb.root / "mods" / "VoicedQuestBSA"
    _build_synthetic_sse_bsa(
        voiced_bsa_mod / "VoicedQuestBSA.bsa",
        {
            "meshes\\props": ["beacon.nif"],
            "sound\\voice\\a.esp\\femaleeventoned": [
                "dialoguegeneric_dgintimidate_0002a1b3_1.fuz",
                "dialoguegeneric_dgintimidate_0002a1b3_1.lip",  # non-audio .lip must be ignored
                "untranslated_line_00099999_1.xwm",
            ],
        },
    )

    prof_modlist = sb.root / "profiles" / "Default" / "modlist.txt"
    prof_modlist.write_text(
        "+PureTextures4K\n+VoicedQuestBSA\n+ModB\n+ModA\n",
        encoding="utf-8",
    )

    fast_tex = fast_list_bsa_voice_files(tex_mod / "PureTextures4K.bsa")
    assert fast_tex == []

    fast_voiced = fast_list_bsa_voice_files(voiced_bsa_mod / "VoicedQuestBSA.bsa")
    assert fast_voiced is not None
    assert [p.as_posix() for p in fast_voiced] == [
        "sound/voice/a.esp/femaleeventoned/dialoguegeneric_dgintimidate_0002a1b3_1.fuz",
        "sound/voice/a.esp/femaleeventoned/untranslated_line_00099999_1.xwm",
    ]

    payload = web_ui._build_scan_payload(sb.root, sb.csv_path)
    bsa_names = [m["name"] for m in payload["bsa_only_mods"]]
    assert "PureTextures4K" not in bsa_names
    assert payload["bsa_non_voice_skipped"] == 1
    assert "VoicedQuestBSA" in bsa_names
    v_entry = next(m for m in payload["bsa_only_mods"] if m["name"] == "VoicedQuestBSA")
    assert v_entry["voice_count"] == 2
    assert v_entry["coverage_covered"] == 1
    assert v_entry["coverage_total"] == 2
    assert v_entry["coverage_percent"] == 50.0


def test_esp_parser_rejects_spanish_french_ilstrings_and_handles_underscore_stems(tmp_path: Path):
    assert _split_ilstrings_stem_and_lang("ocw_obscure's_college_english.ilstrings") == (
        "ocw_obscure's_college",
        "english",
    )
    assert _is_relevant_ilstrings_filename("dawnguard_english.ilstrings") is True
    assert _is_relevant_ilstrings_filename("dawnguard_chinese.ilstrings") is True
    assert _is_relevant_ilstrings_filename("dawnguard_spanish.ilstrings") is False
    assert _is_relevant_ilstrings_filename("dawnguard_french.ilstrings") is False
    assert _looks_non_english_foreign("¡Muéstrate!") is True
    assert _looks_non_english_foreign("Ya basta de juegos.") is True
    assert _looks_non_english_foreign("A new hand touches the beacon!") is False

    mod_dir = tmp_path / "DawnguardMod"
    sdir = mod_dir / "Strings"
    plugin_p = mod_dir / "My_Quest_Mod.esp"
    plugin_p.parent.mkdir(parents=True, exist_ok=True)
    plugin_p.write_bytes(b"TES4")

    _write_ilstrings_file(sdir / "My_Quest_Mod_chinese.ilstrings", {101: "这些小把戏已经够了。"})
    _write_ilstrings_file(sdir / "My_Quest_Mod_english.ilstrings", {101: "Enough of these games."})
    # Alphabetically after `_english`, previously overwrote `en_table` with Spanish!
    _write_ilstrings_file(sdir / "My_Quest_Mod_spanish.ilstrings", {101: "Ya basta de juegos."})

    cn_tbl, en_tbl = _find_strings_for_plugin(plugin_p, [mod_dir])
    assert cn_tbl[101] == "这些小把戏已经够了。"
    assert en_tbl[101] == "Enough of these games."


def test_cross_extension_conflict_dedup_and_load_order_winner_upgrade(tmp_path: Path):
    # 1. `.wav` loose replacer overriding `.fuz` BSA entry across mixed case
    s_bsa = VoiceSource(
        relative_path=Path("sound/voice/alternate start.esp/maleuniquehadvar/line_01.fuz"),
        source_mod="ASLAL_BSA",
        priority=10,
        absolute_path=tmp_path / "bsa.fuz",
        from_bsa=True,
    )
    s_loose = VoiceSource(
        relative_path=Path("sound/voice/Alternate Start.esp/MaleUniqueHadvar/LINE_01.wav"),
        source_mod="ASLAL_Voice_Pack",
        priority=5,
        absolute_path=tmp_path / "loose.wav",
        from_bsa=False,
    )
    winners, conflicts = build_winning_files([s_bsa, s_loose])
    assert len(winners) == 1
    assert winners[0].source_mod == "ASLAL_Voice_Pack"
    assert len(conflicts) == 1

    # 2. Selecting ONLY lower-priority ModA automatically upgrades `conflict_stem` to higher-priority ModB!
    sb = build_sandbox(tmp_path / "mo2_auto_upgrade")
    work_auto = build_work_list(
        mo2_root=sb.root,
        csv_path=sb.csv_path,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
        prefer_load_order_winners=True,
    )
    conflict_item = next(w for w in work_auto if w.stem == sb.conflict_stem)
    assert conflict_item.source_mod == "ModB"


def test_scoped_voicetype_and_mod_filters_for_shared_skyrim_esm(tmp_path: Path, stub_external_tools):
    sb = build_sandbox(tmp_path / "mo2_shared_esm")

    # Add two separate replacer mods that BOTH target `skyrim.esm`
    meridia_mod = sb.root / "mods" / "MeridiaRevised"
    azura_mod = sb.root / "mods" / "AzuraReplacer"
    m_rel = Path("sound/voice/skyrim.esm/femaleuniquemeridia/da09_beacon_1.wav")
    a_rel = Path("sound/voice/skyrim.esm/femaleuniqueazura/da01_star_1.wav")
    write_sine_wav(meridia_mod / m_rel)
    write_sine_wav(azura_mod / a_rel)

    # Plant generated FUZ outputs for both under `ChineseVoicePack_Auto/sound/voice/skyrim.esm/`
    out_voice = sb.output_mod_dir / "sound" / "voice" / "skyrim.esm"
    m_fuz = out_voice / "femaleuniquemeridia" / "da09_beacon_1.fuz"
    a_fuz = out_voice / "femaleuniqueazura" / "da01_star_1.fuz"
    valid_audio_bytes = (meridia_mod / m_rel).read_bytes()
    for fp in (m_fuz, a_fuz):
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(struct.pack("<4sII", b"FUZE", 1, 8) + b"LIPDATA!" + valid_audio_bytes)

    meridia_keys = resolve_mod_owned_voice_keys(sb.root, mod_names=["MeridiaRevised"])
    assert meridia_keys == {"skyrim.esm/femaleuniquemeridia/da09_beacon_1"}

    qa_meridia = inspect_output_qa(sb.output_mod_dir, allowed_keys=meridia_keys)
    assert [x["stem"] for x in qa_meridia] == ["da09_beacon_1"]

    qa_vt = inspect_output_qa(sb.output_mod_dir, voice_types=["skyrim.esm/femaleuniqueazura"])
    assert [x["stem"] for x in qa_vt] == ["da01_star_1"]

    # Scoped archive pack (only Meridia, excluding Azura even though both live in skyrim.esm!)
    arch = pack_output_archive(
        sb.output_mod_dir,
        archive_path=tmp_path / "Meridia_Only.zip",
        allowed_keys=meridia_keys,
    )
    assert arch.is_file()
    with zipfile.ZipFile(arch, "r") as zf:
        names = [n.lower() for n in zf.namelist()]
    assert any("femaleuniquemeridia/da09_beacon_1.fuz" in n for n in names)
    assert not any("femaleuniqueazura" in n for n in names)

    # Scoped showcase export + verify Bilibili A/B Cinema button is present
    sc_dir = tmp_path / "meridia_showcase"
    sc_res = export_comparison_html(
        mo2_path=sb.root,
        output_dir=sc_dir,
        allowed_keys=meridia_keys,
        title="梅瑞狄亚信标名场面对比台",
    )
    assert sc_res["ok"] is True
    assert sc_res["item_count"] == 1
    assert sc_res["speaker_count"] == 1
    html_txt = Path(sc_res["html_path"]).read_text(encoding="utf-8")
    assert "btn-ab-cinema" in html_txt
    assert "视频录制连播" in html_txt


def test_cjk_inner_space_tightening_and_trailing_suffix_splice(tmp_path: Path):
    from audio_fx import analyze_wav_acoustics, splice_original_suffix
    from filter_logic import extract_stage_directions

    cleaned, notes, pure = extract_stage_directions("你为什么*咳嗽*回来了？")
    assert cleaned == "你为什么回来了？"
    assert notes == ["咳嗽"]
    assert pure is False

    cleaned2, _n2, _p2 = extract_stage_directions("你(喘气)回来这里做什么？")
    assert cleaned2 == "你回来这里做什么？"

    # Trailing laugh splice (`1.0s..2.2s` from a 2.2s original appended onto a 1.5s speech take)
    orig = tmp_path / "molag_orig.wav"
    gen = tmp_path / "molag_gen.wav"
    write_sine_wav(orig, seconds=2.2, freq=140.0)
    write_sine_wav(gen, seconds=1.5, freq=180.0)

    assert splice_original_suffix(orig, gen, tail_start_sec=1.0) is True
    after = analyze_wav_acoustics(gen)
    assert after is not None
    # 1.5s speech + 1.2s tail - 0.045s crossfade ~= 2.655s
    assert 2.55 <= after["duration"] <= 2.75
    assert after["clipping_ratio"] == 0.0

    # Also verify dead-tail tightening when generated WAV carries a 1.8s quiet reverb tail
    import array
    import math
    import wave

    sr = 16000
    rev_samples = array.array("h")
    for idx in range(int(sr * 2.8)):
        t = idx / sr
        amp = 6500.0 if t < 1.0 else 45.0  # 1.0s active speech + 1.8s quiet tail
        rev_samples.append(int(amp * math.sin(2 * math.pi * 180.0 * t)))
    gen_wet = tmp_path / "molag_gen_wet_pad.wav"
    with wave.open(str(gen_wet), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(rev_samples.tobytes())

    assert splice_original_suffix(orig, gen_wet, tail_start_sec=1.0) is True
    after_tight = analyze_wav_acoustics(gen_wet)
    assert after_tight is not None
    # Trimmed to ~1.28s + 1.2s laugh ~= 2.45s (instead of bloated 4.0s!)
    assert 2.25 <= after_tight["duration"] <= 2.65


def test_explicit_control_never_overridden_by_drone_and_short_dry_shout_not_drone(tmp_path: Path):
    import array
    import math
    import wave
    from audio_fx import analyze_spatial_acoustics
    from mo2_pipeline import _allows_auto_drone_ultimate
    from voice_profiles import VoiceProfile

    # 1. Short energetic 0.9s dry shout with high vowel occupancy (>75% active) + consonant dips
    sr = 16000
    samples = array.array("h")
    for idx in range(int(sr * 0.92)):
        t = idx / sr
        # Brief consonant valleys at 0.22..0.28s and 0.58..0.64s, loud vowels elsewhere
        if (0.22 <= t < 0.28) or (0.58 <= t < 0.64) or t < 0.05 or t > 0.87:
            amp = 90.0
        else:
            amp = 6800.0
        samples.append(int(amp * math.sin(2 * math.pi * 220.0 * t)))
    shout_wav = tmp_path / "dry_dragon_shout.wav"
    with wave.open(str(shout_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())

    sp = analyze_spatial_acoustics(shout_wav)
    assert sp["has_ambient_drone"] is False
    assert sp["is_wet"] is False

    # 2. Explicit persona `control` or explicit manual `fx_preset` must NEVER be silently
    # promoted to `ultimate` (which would discard `control` and stall GPU threads on CPU Whisper)
    p_styled = VoiceProfile(cloning_mode="controllable", control="沉稳坚毅的成熟骑士男中音", spatial_match=True)
    assert _allows_auto_drone_ultimate(p_styled, p_styled.control) is False

    p_fx = VoiceProfile(cloning_mode="controllable", fx_preset="ghost_ethereal", spatial_match=True)
    assert _allows_auto_drone_ultimate(p_fx, "") is False

    # Zero-config / un-styled auto-spatial profile still allows auto-drone ultimate recovery
    p_auto = VoiceProfile(cloning_mode="controllable", control="", fx_preset="auto", spatial_match=True)
    assert _allows_auto_drone_ultimate(p_auto, "") is True


