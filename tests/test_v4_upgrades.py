"""Comprehensive test suite for v4 architecture upgrades:
  1. Canonical 3-tuple keys (`plugin/voice_type/stem`) preventing cross-gender/cross-plugin clobbering
  2. Bracket/asterisk stage direction stripping + stage note extraction
  3. Zero-CSV pure-Python Skyrim `.esp` + `.ilstrings` binary parser (`esp_parser.py`)
  4. Voice Bank + `VoiceProfileStore` + incremental batch packing in `mo2_pipeline`
  5. Local DSP (`audio_fx.py`) & Skyrim polyphone pinyin (`voice_profiles.py`)
  6. Unified DBVO mod scanning & synthesis in `mo2_pipeline`
  7. `icv_ctl.py` Agent JSON CLI, offline `socket.io.min.js`, and `build_release.py` verification
"""
from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from audio_fx import (
    analyze_wav_acoustics,
    detect_voicetype_fx_preset,
    match_loudness_to_reference,
    splice_original_prefix,
)
from filter_logic import extract_stage_directions
from fixtures.sandbox import build_sandbox, write_sine_wav
import icv_ctl
from mo2_integration.csv_coverage import build_coverage_index
from mo2_integration.user_selections import SelectionReason, UserSelections
from mo2_pipeline import (
    build_work_list,
    inspect_output_qa,
    load_source_map,
    regenerate_single_file,
    resolve_source_path,
    run_generation,
)
from scripts.build_release import stage_release, verify_staged_tree
from tts_engine import create_engine, read_mock_log
from utils import GenerationManifest, fast_audio_duration_seconds, make_voice_key
from voice_profiles import VoiceProfile, VoiceProfileStore, get_skyrim_pinyin
import web_ui


pytestmark = pytest.mark.usefixtures("stub_external_tools")


# ---------------------------------------------------------------------------
# 1. Canonical 3-tuple key isolation (MaleOrc vs FemaleCommoner shared stem)
# ---------------------------------------------------------------------------

def test_shared_stem_across_voicetypes_never_collides(tmp_path, mock_log):
    """Regression test for P1-1: generic dialogue stems shared by 20 VoiceTypes
    must keep distinct source paths, text overrides, and skip selections."""
    sb = build_sandbox(tmp_path / "mo2")
    shared_stem = "dialoguegeneric__00013ef5_1"

    fem_wav = sb.root / "mods" / "ModA" / "sound" / "voice" / "skyrim.esm" / "femalecommoner" / f"{shared_stem}.wav"
    orc_wav = sb.root / "mods" / "ModA" / "sound" / "voice" / "skyrim.esm" / "maleorc" / f"{shared_stem}.wav"
    write_sine_wav(fem_wav, seconds=1.8, freq=340.0)
    write_sine_wav(orc_wav, seconds=2.2, freq=140.0)

    csv_file = tmp_path / "shared.csv"
    csv_file.write_text(
        "\ufeffFile Name,Plugin,Voice Type,Dialogue 1 - English\n"
        f"{shared_stem}.fuz,skyrim.esm,femalecommoner,你就这点能耐吗？\n"
        f"{shared_stem}.fuz,skyrim.esm,maleorc,受死吧虫子！\n",
        encoding="utf-8",
    )

    cov = build_coverage_index(csv_file)
    assert cov.get_chinese(shared_stem, "skyrim.esm", "femalecommoner") == "你就这点能耐吗？"
    assert cov.get_chinese(shared_stem, "skyrim.esm", "maleorc") == "受死吧虫子！"

    # Skip ONLY maleorc; femalecommoner must still build and generate!
    sel = UserSelections(sb.output_mod_dir / "user_selections.json")
    sel.mark_skip(shared_stem, voice_type="maleorc", plugin="skyrim.esm", reason=SelectionReason.USER)

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=csv_file,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        user_selections=sel,
        apply_legacy_filter=False,
    )
    assert [(w.voice_type, w.chinese_text) for w in work] == [("femalecommoner", "你就这点能耐吗？")]

    # Generate BOTH when unskipped and ensure source_map stores distinct paths
    sel.clear(shared_stem, voice_type="maleorc", plugin="skyrim.esm")
    both_work = build_work_list(
        mo2_root=sb.root,
        csv_path=csv_file,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        user_selections=sel,
        apply_legacy_filter=False,
    )
    assert len(both_work) == 2
    run_generation(both_work, sb.output_mod_dir, engine_name="mock")

    smap = load_source_map(sb.output_mod_dir)
    assert Path(resolve_source_path(smap, "skyrim.esm", "femalecommoner", shared_stem)) == fem_wav
    assert Path(resolve_source_path(smap, "skyrim.esm", "maleorc", shared_stem)) == orc_wav

    # Regenerating femalecommoner must use fem_wav, NOT orc_wav!
    baseline = len(read_mock_log(mock_log))
    regenerate_single_file(
        stem=shared_stem,
        voice_type="femalecommoner",
        plugin="skyrim.esm",
        source_path=Path(resolve_source_path(smap, "skyrim.esm", "femalecommoner", shared_stem)),
        new_text="（冷笑）你就这点本事？",
        output_mod_dir=sb.output_mod_dir,
        engine_name="mock",
    )
    regen_call = read_mock_log(mock_log)[baseline]
    assert regen_call["text"] == "你就这点本事？"  # bracket stripped!


# ---------------------------------------------------------------------------
# 2. Stage direction extraction & bracket cleaning in MO2 pipeline
# ---------------------------------------------------------------------------

def test_stage_directions_extracted_and_never_spoken(tmp_path, mock_log):
    cleaned, notes, is_pure = extract_stage_directions("（轻笑）*咳嗽* 拿着这块护符，快走！")
    assert cleaned == "拿着这块护符，快走！"
    assert notes == ["轻笑", "咳嗽"]
    assert is_pure is False

    _c2, _n2, pure2 = extract_stage_directions("（呻吟）呃……啊……！")
    assert pure2 is True

    sb = build_sandbox(tmp_path / "s_brackets")
    target_stem = sb.voices[0].stem
    sb.rewrite_csv({target_stem: "（压低声音）*叹气* 小心暗处的刺客。"})

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=sb.csv_path,
        selected_mod_names=["ModA", "ModB"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=True,
    )
    hit = next(w for w in work if w.stem == target_stem)
    assert hit.chinese_text == "小心暗处的刺客。"
    assert hit.stage_notes == ["压低声音", "叹气"]


# ---------------------------------------------------------------------------
# 3. Zero-CSV Direct Skyrim Binary `.esp` + `.ilstrings` Parser
# ---------------------------------------------------------------------------

def _subrecord(tag: bytes, payload: bytes) -> bytes:
    return tag + struct.pack("<H", len(payload)) + payload


def _record(tag: bytes, flags: int, form_id: int, payload: bytes) -> bytes:
    if flags & 0x00040000:
        payload = struct.pack("<I", len(payload)) + zlib.compress(payload)
    return struct.pack("<4sIIIIHH", tag, len(payload), flags, form_id, 0, 0, 44) + payload


def _grup(label: bytes, grup_type: int, body: bytes) -> bytes:
    return struct.pack("<4sI4siII", b"GRUP", 24 + len(body), label, grup_type, 0, 0) + body


def _write_ilstrings(path: Path, entries: dict[int, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = bytearray()
    data_blob = bytearray()
    for sid, text in entries.items():
        encoded = text.encode("utf-8") + b"\x00"
        chunk = struct.pack("<I", len(encoded)) + encoded
        directory.extend(struct.pack("<II", sid, len(data_blob)))
        data_blob.extend(chunk)
    header = struct.pack("<II", len(entries), len(data_blob))
    path.write_bytes(header + bytes(directory) + bytes(data_blob))


def test_direct_esp_and_ilstrings_parsing_without_csv(tmp_path, mock_log):
    sb = build_sandbox(tmp_path / "esp_mo2")
    mod_dir = sb.root / "mods" / "ModA"

    # Build a localized, zlib-compressed QuestMod.esp with 1 dialogue INFO (0x01001234_1)
    tes4 = _record(b"TES4", 0x00000080, 0, _subrecord(b"HEDR", b"\x00" * 12))
    dial = _record(b"DIAL", 0, 0x00001200, _subrecord(b"EDID", b"MyQuestTopic\x00") + _subrecord(b"DATA", b"\x00\x00"))
    trdt = bytearray(24)
    trdt[12] = 1  # response #1
    info_payload = _subrecord(b"TRDT", bytes(trdt)) + _subrecord(b"NAM1", struct.pack("<I", 777))
    info = _record(b"INFO", 0x00040000, 0x02001234, info_payload)  # compressed INFO!
    dial_grup = _grup(b"DIAL", 0, dial + _grup(struct.pack("<I", 0x00001200), 7, info))

    esp_path = mod_dir / "QuestMod.esp"
    esp_path.write_bytes(tes4 + dial_grup)

    _write_ilstrings(mod_dir / "Strings" / "QuestMod_chinese.ilstrings", {777: "愿星辰指引你的旅途，龙裔。"})
    _write_ilstrings(mod_dir / "Strings" / "QuestMod_english.ilstrings", {777: "May the stars guide your path, Dragonborn."})

    voice_wav = mod_dir / "sound" / "voice" / "QuestMod.esp" / "femaleyoungeager" / "myquest__00001234_1.wav"
    write_sine_wav(voice_wav, seconds=2.0, freq=300.0)

    # Scan & build work list with csv_path=None!
    work = build_work_list(
        mo2_root=sb.root,
        csv_path=None,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=True,
    )
    matched = [w for w in work if w.plugin == "QuestMod.esp"]
    assert len(matched) == 1
    assert matched[0].chinese_text == "愿星辰指引你的旅途，龙裔。"
    assert matched[0].english_text == "May the stars guide your path, Dragonborn."


# ---------------------------------------------------------------------------
# 4. VoiceProfile + Voice Bank + Incremental Batch Packing
# ---------------------------------------------------------------------------

def test_voice_profile_and_voice_bank_drive_engine_parameters(tmp_path, mock_log):
    sb = build_sandbox(tmp_path / "vb_mo2")
    # Make ModA's 3 femaleeventoned clips >= 2.5s so Voice Bank accepts them
    for v in sb.voices:
        if v.voice_type == "femaleeventoned":
            p = sb.root / "mods" / v.mod / v.relative_path
            if p.exists():
                write_sine_wav(p, seconds=3.2, freq=260.0)

    store = VoiceProfileStore.load(sb.output_mod_dir)
    store.set_profile("a.esp", "femaleeventoned", VoiceProfile(
        reference_mode="voice_bank",
        control="温和坚定的女声",
        cfg_value=2.4,
        denoise=True,
        loudness_match=True,
    ))
    store.save()

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=sb.csv_path,
        selected_mod_names=["ModA", "ModB"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )
    summary = run_generation(
        work_list=work,
        output_mod_dir=sb.output_mod_dir,
        engine_name="mock",
        lip_pack_batch_size=3,  # exercises incremental mid-loop Runalip + parallel pack!
    )
    assert summary["generated"] == 7

    calls = read_mock_log(mock_log)
    fe_calls = [c for c in calls if "dgintimidate" in c["stem"]]
    assert fe_calls
    assert fe_calls[0]["control"] == "温和坚定的女声"
    assert fe_calls[0]["cfg_value"] == 2.4
    assert fe_calls[0]["denoise"] is True
    assert "_voice_bank" in fe_calls[0]["reference_audio"]


# ---------------------------------------------------------------------------
# 5. Polyphone Pinyin & Local Audio DSP
# ---------------------------------------------------------------------------

def test_skyrim_polyphone_pinyin_and_audio_dsp(tmp_path):
    py = get_skyrim_pinyin("潜行的一行人穿着重甲归还鲜血")
    assert "qian xing" in py
    assert "yi xing ren" in py
    assert "zhong jia" in py
    assert "gui huan" in py
    assert "xian xue" in py

    assert detect_voicetype_fx_preset("MaleUniqueMolagBal") == "daedric_overlord"
    assert detect_voicetype_fx_preset("VoiceDragonPriest") == "ghost_ethereal"
    assert detect_voicetype_fx_preset("CrDwarvenCenturion") == "helmet_muffled"

    ref = tmp_path / "loud_ref.wav"
    gen = tmp_path / "quiet_gen.wav"
    write_sine_wav(ref, seconds=1.2, freq=220.0)
    # Create a quiet WAV (amplitude 1500 vs 11000)
    import array, math, wave
    samples = array.array("h", (int(1500 * math.sin(2 * math.pi * 220 * i / 22050)) for i in range(22050)))
    with wave.open(str(gen), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(22050); wf.writeframes(samples.tobytes())

    before = analyze_wav_acoustics(gen)
    assert match_loudness_to_reference(gen, ref)
    after = analyze_wav_acoustics(gen)
    assert after["active_rms"] > before["active_rms"] * 1.8

    # Prefix laugh/cough splicing increases duration cleanly
    dur_before = after["duration"]
    assert splice_original_prefix(ref, gen, split_sec=0.4)
    after_splice = analyze_wav_acoustics(gen)
    assert after_splice["duration"] > dur_before + 0.3


# ---------------------------------------------------------------------------
# 6. Unified DBVO Mod Scanning & Generation
# ---------------------------------------------------------------------------

def test_dbvo_mod_integrated_in_mo2_pipeline(tmp_path, mock_log):
    sb = build_sandbox(tmp_path / "dbvo_mo2")
    dbvo_mod = sb.root / "mods" / "ModA"
    dbvo_wav = dbvo_mod / "Sound" / "DBVO" / "BellaVoice" / "greeting_01.wav"
    write_sine_wav(dbvo_wav, seconds=1.6, freq=310.0)
    dbvo_json = dbvo_mod / "DragonbornVoiceOver" / "zh_cn" / "bella.json"
    dbvo_json.parent.mkdir(parents=True, exist_ok=True)
    dbvo_json.write_text(json.dumps({"你好，我是龙裔。": "greeting_01"}), encoding="utf-8")

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=sb.csv_path,
        selected_mod_names=[],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        selected_dbvo_mod_names=["ModA"],
    )
    assert len(work) == 1
    assert work[0].kind == "dbvo"
    assert work[0].chinese_text == "你好，我是龙裔。"

    summary = run_generation(work, sb.output_mod_dir, engine_name="mock")
    assert summary["generated"] == 1
    assert (sb.output_mod_dir / "Sound" / "DBVO" / "BellaVoice" / "greeting_01.wav").exists()


# ---------------------------------------------------------------------------
# 7. `icv_ctl.py` Agent CLI, Offline Web UI Vendor Asset & Release Verifier
# ---------------------------------------------------------------------------

def test_icv_ctl_cli_and_offline_webui_and_release_staging(tmp_path, capsys, mock_log):
    sb = build_sandbox(tmp_path / "ctl_mo2")

    # 1) icv_ctl scan
    rc = icv_ctl.main(["scan", "--mo2", str(sb.root), "--csv", str(sb.csv_path)])
    assert rc == 0
    scan_out = json.loads(capsys.readouterr().out)
    assert scan_out["ok"] is True
    assert len(scan_out["loose_audio_mods"]) == 2

    # 2) icv_ctl set-profile + generate + qa
    assert icv_ctl.main([
        "set-profile", "--mo2", str(sb.root), "--default",
        "--control", "测试导戏风格", "--lufs", "true",
    ]) == 0
    _ = capsys.readouterr()

    assert icv_ctl.main([
        "generate", "--mo2", str(sb.root), "--csv", str(sb.csv_path),
        "--mods", "ModA", "ModB", "--engine", "mock",
    ]) == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert gen_out["generated"] == 7

    assert icv_ctl.main(["qa", "--mo2", str(sb.root), "--top", "10"]) == 0
    qa_out = json.loads(capsys.readouterr().out)
    assert qa_out["count"] == 7

    # 3) Offline vendor Socket.IO served locally by Flask without external CDN
    web_ui.app.config["TESTING"] = True
    with web_ui.app.test_client() as c:
        html = c.get("/").get_data(as_text=True)
        assert "cdn.socket.io" not in html
        assert "/vendor/socket.io.min.js" in html
        sio_js = c.get("/vendor/socket.io.min.js")
        assert sio_js.status_code == 200
        assert b"global.io" in sio_js.data

    # 3b) Audition comparison history preserves multiple parameter snapshots & audio files
    aud_tmp = tmp_path / "aud_hist"
    monkeypatch_aud = web_ui.AUDITION_DIR
    web_ui.AUDITION_DIR = aud_tmp
    try:
        src_sample = next((sb.root / "mods" / "ModA").rglob("*.wav"))
        with web_ui.app.test_client() as c:
            r1 = c.post("/api/audition", json={
                "mo2_path": str(sb.root),
                "source_path": str(src_sample),
                "text": "傲慢的凡人！",
                "plugin": "ModA.esp",
                "voice_type": "FemaleEvenToned",
                "profile": {"engine": "mock", "cfg_value": 1.8, "fx_preset": "none"},
            }).get_json()
            r2 = c.post("/api/audition", json={
                "mo2_path": str(sb.root),
                "source_path": str(src_sample),
                "text": "傲慢的凡人！",
                "plugin": "ModA.esp",
                "voice_type": "FemaleEvenToned",
                "profile": {"engine": "mock", "cfg_value": 2.6, "fx_preset": "daedric_overlord"},
            }).get_json()
            assert r1["ok"] and r2["ok"]
            assert r1["generated_wav"] != r2["generated_wav"]
            assert Path(r1["generated_wav"]).is_file() and Path(r2["generated_wav"]).is_file()

            hist = c.get("/api/audition_history?plugin=ModA.esp&voice_type=FemaleEvenToned").get_json()
            assert hist["ok"] and len(hist["takes"]) == 2
            assert hist["takes"][0]["profile"]["cfg_value"] == 2.6
            assert hist["takes"][1]["profile"]["cfg_value"] == 1.8

            del_res = c.delete("/api/audition_history", json={"take_id": hist["takes"][0]["take_id"]}).get_json()
            assert del_res["removed"] == 1
            hist2 = c.get("/api/audition_history?plugin=ModA.esp&voice_type=FemaleEvenToned").get_json()
            assert len(hist2["takes"]) == 1
    finally:
        web_ui.AUDITION_DIR = monkeypatch_aud

    # 4) Release staging integrity check (verifies all worker.py + Skill + vendor JS + CRLF .bat)
    stage_dir = tmp_path / "release_stage"
    stage_release(stage_dir, target="netdisk")
    missing = verify_staged_tree(stage_dir, require_binaries=False)
    assert missing == []
    assert (stage_dir / "启动中文配音工坊.bat").is_file()
    assert (stage_dir / ".agents" / "skills" / "skyrim-voice-director" / "SKILL.md").is_file()

    # 5) Every root .bat must use strict Windows CRLF (\r\n) without BOM so cmd.exe never breaks
    project_root = Path(__file__).resolve().parent.parent
    for bat_name in ("run_web_ui.bat", "install_dependencies.bat", "create_release_package.bat"):
        raw = (project_root / bat_name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{bat_name} must not have UTF-8 BOM"
        assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), f"{bat_name} must use CRLF"

    # 6) Web UI DOM ID & bilingual i18n.json integrity audit
    import re
    html_src = (project_root / "web_ui" / "index.html").read_text(encoding="utf-8")
    js_src = (project_root / "web_ui" / "app.js").read_text(encoding="utf-8")
    i18n_data = json.loads((project_root / "web_ui" / "i18n.json").read_text(encoding="utf-8"))
    zh_keys, en_keys = set(i18n_data["zh"]), set(i18n_data["en"])
    assert zh_keys == en_keys, f"i18n zh/en key mismatch: {zh_keys ^ en_keys}"

    html_ids = set(re.findall(r'id="([^"]+)"', html_src))
    js_ids = set(re.findall(r'getElementById\("([^"]+)"\)', js_src)) - {"toast-host"}
    assert not (js_ids - html_ids), f"Missing DOM IDs in index.html: {js_ids - html_ids}"

    referenced_i18n = set(re.findall(r'data-i18n="([^"]+)"', html_src))
    for spec in re.findall(r'data-i18n-attr="([^"]+)"', html_src):
        for pair in spec.split(";"):
            if ":" in pair:
                referenced_i18n.add(pair.split(":", 1)[1].strip())
    referenced_i18n |= set(re.findall(r'\bt\("([a-z0-9_.]+)"', js_src))
    assert not (referenced_i18n - zh_keys), f"Missing i18n keys: {referenced_i18n - zh_keys}"


# ---------------------------------------------------------------------------
# 8. Preview & QA Direct-ESP Text Fallback + True RIFF/XWMA Duration Ratio
# ---------------------------------------------------------------------------

def _build_realistic_xwma_fuz(path: Path, seconds: float = 3.20, sample_rate: int = 44100) -> None:
    """Build a valid Skyrim `.fuz` (`FUZE` + LIP + `RIFF....XWMA` with `fmt `, `dpds`, `data`)
    whose compressed byte size (~19 KB) is ~15x smaller than an uncompressed `.wav` (~286 KB).
    """
    lip_bytes = b"LIP_DATA_STUB_16"
    pcm_bytes_total = int(round(seconds * sample_rate * 2))
    xwma_bitrate_bytes = 6000  # 48 kbps xWMA (~6 KB/s)
    data_payload = b"\x55" * int(round(seconds * xwma_bitrate_bytes))

    fmt_body = struct.pack("<HHIIHH", 0x0161, 1, sample_rate, xwma_bitrate_bytes, 2230, 16)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    dpds_body = struct.pack("<II", pcm_bytes_total // 2, pcm_bytes_total)
    dpds_chunk = b"dpds" + struct.pack("<I", len(dpds_body)) + dpds_body
    data_chunk = b"data" + struct.pack("<I", len(data_payload)) + data_payload
    if len(data_payload) & 1:
        data_chunk += b"\x00"

    riff_body = b"XWMA" + fmt_chunk + dpds_chunk + data_chunk
    riff_blob = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
    fuz_blob = b"FUZE" + struct.pack("<II", 1, len(lip_bytes)) + lip_bytes + riff_blob

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(fuz_blob)


def test_preview_and_qa_direct_esp_text_and_true_duration_ratio(tmp_path):
    """Regression test:
    1) Compressed `.fuz` (~19 KB) vs uncompressed `.wav` (~286 KB) must compare real playback
       seconds (~3.20s vs 3.25s), NEVER flagging a false `时长比 0.1x` byte-size alarm.
    2) When `csv_path` is empty (Direct-ESP mode) and `generation_manifest.json` predates text
       storage, Preview & QA must recover Chinese lines from the enabled MO2 `.esp`/`.ilstrings`
       and backfill `generation_manifest.json` without invalidating `text_hash`.
    """
    sb = build_sandbox(tmp_path / "paarth_mo2")
    mod_dir = sb.root / "mods" / "ModA"
    plugin_name = "PaarthurnaxQuestExpansion.esp"
    vt_name = "CrUniquePaarthurnax"
    stem = "mqpaarthur__00001234_1"
    cn_line = "傲慢的凡人，倾听吾之吐目！"

    tes4 = _record(b"TES4", 0x00000080, 0, _subrecord(b"HEDR", b"\x00" * 12))
    dial = _record(b"DIAL", 0, 0x00001200, _subrecord(b"EDID", b"MQPaarthurTopic\x00") + _subrecord(b"DATA", b"\x00\x00"))
    trdt = bytearray(24)
    trdt[12] = 1
    info_payload = _subrecord(b"TRDT", bytes(trdt)) + _subrecord(b"NAM1", struct.pack("<I", 888))
    info = _record(b"INFO", 0x00040000, 0x02001234, info_payload)
    (mod_dir / plugin_name).write_bytes(
        tes4 + _grup(b"DIAL", 0, dial + _grup(struct.pack("<I", 0x00001200), 7, info))
    )
    _write_ilstrings(mod_dir / "Strings" / "PaarthurnaxQuestExpansion_chinese.ilstrings", {888: cn_line})

    # Uncompressed PCM WAV (~143 KB) vs compressed 48kbps XWMA FUZ (~19 KB)
    orig_wav = mod_dir / "sound" / "voice" / plugin_name / vt_name / f"{stem}.wav"
    write_sine_wav(orig_wav, seconds=3.25)
    fuz_out = sb.output_mod_dir / "sound" / "voice" / plugin_name / vt_name / f"{stem}.fuz"
    _build_realistic_xwma_fuz(fuz_out, seconds=3.20, sample_rate=44100)

    assert orig_wav.stat().st_size > fuz_out.stat().st_size * 5
    assert fast_audio_duration_seconds(orig_wav) == pytest.approx(3.25, abs=0.02)
    assert fast_audio_duration_seconds(fuz_out) == pytest.approx(3.20, abs=0.02)

    key = make_voice_key(plugin_name, vt_name, stem)
    (sb.output_mod_dir / "source_map.json").write_text(
        json.dumps({key: str(orig_wav)}), encoding="utf-8"
    )
    # Simulate legacy manifest entry that stored `text_hash` without `text`
    orig_hash = GenerationManifest._text_hash(cn_line)
    manifest_file = sb.output_mod_dir / "generation_manifest.json"
    manifest_file.write_text(
        json.dumps({"entries": {key: {"text_hash": orig_hash, "status": "success"}}}),
        encoding="utf-8",
    )

    preview = web_ui._collect_preview_items(sb.root, "")
    assert len(preview["items"]) == 1
    item = preview["items"][0]
    assert item["chinese_text"] == cn_line
    assert item["qa_flags"] == []
    assert item["suspicion_score"] == 0.0
    assert item["orig_duration"] == pytest.approx(3.25, abs=0.02)
    assert item["gen_duration"] == pytest.approx(3.20, abs=0.02)

    # Verify manifest was backfilled with `text` while preserving `text_hash`
    saved_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert saved_manifest["entries"][key]["text"] == cn_line
    assert saved_manifest["entries"][key]["text_hash"] == orig_hash

    qa_items = inspect_output_qa(sb.output_mod_dir, mo2_path=sb.root, csv_path="")
    assert len(qa_items) == 1
    assert qa_items[0]["chinese_text"] == cn_line
    assert qa_items[0]["flags"] == []
    assert qa_items[0]["suspicion_score"] == 0.0


# ---------------------------------------------------------------------------
# 9. Multimodal Director Upgrades: Interjections, Smart Auto Ref, FormID Guard
# ---------------------------------------------------------------------------

def test_multimodal_director_filter_smart_ref_and_english_guard(tmp_path, capsys):
    from audio_fx import detect_leading_burst_split
    from filter_logic import detect_leading_interjection, detect_text_anomalies, normalize_tts_text
    from mo2_integration.csv_coverage import CSVCoverageIndex
    from mo2_pipeline import _select_reference_for_line
    import array, math, wave

    # 1) Engine markup stripping & ellipsis normalization
    assert normalize_tts_text("<Alias=Player>你好。。。世界..!") == "你好……世界……!"
    cleaned, notes, pure = extract_stage_directions("(轻笑)<Alias=Hero> 对..我懂了。")
    assert cleaned == "对……我懂了。"
    assert notes == ["轻笑"]
    assert pure is False

    # 2) Leading interjection & text anomaly detection
    assert detect_leading_interjection("呵呵呵，驳得好，朋友！") == ("呵呵呵，", "驳得好，朋友！")
    assert detect_leading_interjection("唉。听着，我没意见。") == ("唉。", "听着，我没意见。")
    assert detect_leading_interjection("普通中文句子。") is None
    anomalies = detect_text_anomalies("<Alias=X>呵呵呵，hello。。。", "呵呵呵，hello……")
    assert "engine_markup_tag" in anomalies
    assert "untranslated_latin" in anomalies
    assert "malformed_ellipsis" in anomalies
    assert any(a.startswith("leading_interjection:") for a in anomalies)

    # 3) Custom mod plugins must never inherit vanilla Skyrim english_dialogue_lookup collisions
    cov = CSVCoverageIndex()
    assert cov.get_english("018aurikaidanbanter__0002e185_1", plugin="018AuriKaidanBanter.esp", voice_type="018AuriVoice") is None

    # 4) Smart duration-aware `reference_mode="auto"`
    short_wav = tmp_path / "short.wav"
    long_wav = tmp_path / "long.wav"
    bank_wav = tmp_path / "bank.wav"
    write_sine_wav(short_wav, seconds=1.2)
    write_sine_wav(long_wav, seconds=4.5)
    write_sine_wav(bank_wav, seconds=12.0)

    prof_auto = VoiceProfile(engine="voxcpm", reference_mode="auto")
    assert _select_reference_for_line(prof_auto, "voxcpm", short_wav, bank_wav) == (bank_wav, None)
    assert _select_reference_for_line(prof_auto, "voxcpm", long_wav, bank_wav) == (long_wav, None)
    assert _select_reference_for_line(prof_auto, "indextts2", long_wav, bank_wav) == (bank_wav, long_wav)

    # 5) Leading burst silence-valley detector (0.3s laugh + 0.5s silence + 1.0s speech)
    sr = 16000
    sig = array.array("h")
    sig.extend([0] * int(0.15 * sr))
    sig.extend(int(6000 * math.sin(2 * math.pi * 350 * i / sr)) for i in range(int(0.45 * sr)))
    sig.extend([0] * int(0.40 * sr))
    sig.extend(int(6000 * math.sin(2 * math.pi * 240 * i / sr)) for i in range(int(0.80 * sr)))
    burst_wav = tmp_path / "burst.wav"
    with wave.open(str(burst_wav), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr); wf.writeframes(sig.tobytes())
    split_t = detect_leading_burst_split(burst_wav)
    assert split_t is not None and 0.60 <= split_t <= 1.00

    # 6) `icv_ctl.py lines` subcommand
    sb = build_sandbox(tmp_path / "lines_mo2")
    assert icv_ctl.main(["lines", "--mo2", str(sb.root), "--csv", str(sb.csv_path), "--mods", "ModA"]) == 0
    lines_out = json.loads(capsys.readouterr().out)
    assert lines_out["ok"] is True and lines_out["count"] > 0


# ---------------------------------------------------------------------------
# 10. Expressive Prosody Modes, Per-Line Style Overrides & Control-Tag Safety
# ---------------------------------------------------------------------------

def test_expressive_cloning_mode_per_line_style_and_control_tag_safety(tmp_path, capsys, mock_log):
    from mo2_pipeline import _select_reference_for_line, load_style_overrides
    from voxcpm.worker import ANCHOR_TEXT_ZH, _format_controlled_text

    # 1) Default neutral Mandarin anchor is conversational (not solemn temple blessing)
    assert "诸神" not in ANCHOR_TEXT_ZH
    assert _format_controlled_text("你好！", "俏皮少女") == "(俏皮少女)你好！"
    assert _format_controlled_text("你好！", "") == "你好！"

    # 2) `cloning_mode="ultimate"` always keeps 1:1 per-line `ref_wav` (never swaps in bank_wav)
    short_wav = tmp_path / "short_ult.wav"
    bank_wav = tmp_path / "bank_ult.wav"
    write_sine_wav(short_wav, seconds=1.1)
    write_sine_wav(bank_wav, seconds=10.0)
    prof_ult = VoiceProfile(engine="voxcpm", reference_mode="auto", cloning_mode="ultimate")
    assert _select_reference_for_line(prof_ult, "voxcpm", short_wav, bank_wav) == (short_wav, None)
    assert prof_ult.manifest_signature()["cloning_mode"] == "ultimate"

    # 3) Per-line `style_overrides.json` overrides speaker `VoiceProfile.control` on drama lines
    #    and supports explicit `""` neutral override as well as `--clear-style`
    sb = build_sandbox(tmp_path / "style_mo2")
    assert icv_ctl.main([
        "set-profile", "--mo2", str(sb.root),
        "--plugin", "a.esp", "--voice-type", "femaleeventoned",
        "--engine", "mock", "--cloning-mode", "controllable",
        "--control", "俏皮灵动少女语气", "--steps", "16", "--cfg", "2.1",
    ]) == 0
    _ = capsys.readouterr()

    fe_voices = [v for v in sb.voices if v.plugin.lower() == "a.esp" and v.voice_type.lower() == "femaleeventoned"]
    drama_stem = fe_voices[0].stem
    neutral_stem = fe_voices[1].stem

    assert icv_ctl.main([
        "override-text", "--mo2", str(sb.root),
        "--plugin", "a.esp", "--voice-type", "femaleeventoned", "--stem", drama_stem,
        "--text", "你怎么能背叛我？", "--style", "委屈心碎的少女语气",
    ]) == 0
    _ = capsys.readouterr()

    assert icv_ctl.main([
        "override-text", "--mo2", str(sb.root),
        "--plugin", "a.esp", "--voice-type", "femaleeventoned", "--stem", neutral_stem,
        "--text", "给你钥匙。", "--style", "",
    ]) == 0
    _ = capsys.readouterr()

    styles = load_style_overrides(sb.output_mod_dir)
    assert styles[make_voice_key("a.esp", "femaleeventoned", drama_stem)] == "委屈心碎的少女语气"
    assert styles[make_voice_key("a.esp", "femaleeventoned", neutral_stem)] == ""

    baseline = len(read_mock_log(mock_log))
    assert icv_ctl.main([
        "generate", "--mo2", str(sb.root), "--csv", str(sb.csv_path),
        "--mods", "ModA", "--engine", "mock",
    ]) == 0
    _ = capsys.readouterr()

    new_calls = {c["stem"]: c for c in read_mock_log(mock_log)[baseline:]}
    assert new_calls[drama_stem]["control"] == "委屈心碎的少女语气"
    assert new_calls[neutral_stem]["control"] is None  # speaker's playful control suppressed!
    other_fe = [v.stem for v in fe_voices[2:] if v.stem in new_calls]
    if other_fe:
        assert new_calls[other_fe[0]]["control"] == "俏皮灵动少女语气"

    # Clearing per-line style restores inheritance from speaker profile
    assert icv_ctl.main([
        "override-text", "--mo2", str(sb.root),
        "--plugin", "a.esp", "--voice-type", "femaleeventoned", "--stem", drama_stem,
        "--text", "你怎么能背叛我？", "--clear-style",
    ]) == 0
    _ = capsys.readouterr()
    assert make_voice_key("a.esp", "femaleeventoned", drama_stem) not in load_style_overrides(sb.output_mod_dir)


# ---------------------------------------------------------------------------
# 11. Multi-Source Native Game-File English Dialogue Extraction (Zero Whisper!)
# ---------------------------------------------------------------------------

def _build_minimal_bsa_v105_with_ilstrings(bsa_path: Path, filename: str, entries: dict[int, str]) -> None:
    """Construct a valid Skyrim SE `BSA\\x00` v105 archive containing `strings/<filename>`."""
    # Build .ilstrings payload
    directory = bytearray()
    data_blob = bytearray()
    for sid, text in entries.items():
        enc = text.encode("utf-8") + b"\x00"
        chunk = struct.pack("<I", len(enc)) + enc
        directory.extend(struct.pack("<II", sid, len(data_blob)))
        data_blob.extend(chunk)
    il_bytes = struct.pack("<II", len(entries), len(data_blob)) + bytes(directory) + bytes(data_blob)

    folder_name_bytes = b"strings\x00"
    file_name_bytes = filename.encode("latin-1") + b"\x00"
    header_size = 36
    folder_rec_size = 24  # v105
    folder_block_size = 1 + len(folder_name_bytes) + 16  # name_len + "strings\0" + 1 file record
    data_offset = header_size + folder_rec_size + folder_block_size + len(file_name_bytes)

    hdr = struct.pack(
        "<4sIIIIIIII",
        b"BSA\x00",
        105,
        header_size,
        0x03,  # include dir names + file names, uncompressed
        1,     # 1 folder
        1,     # 1 file
        len(folder_name_bytes),
        len(file_name_bytes),
        0,
    )
    f_rec = struct.pack("<QIIQ", 12345, 1, len(file_name_bytes), header_size + folder_rec_size + len(file_name_bytes))
    f_blk = bytes([len(folder_name_bytes)]) + folder_name_bytes + struct.pack("<QII", 67890, len(il_bytes), data_offset)

    bsa_path.parent.mkdir(parents=True, exist_ok=True)
    bsa_path.write_bytes(hdr + f_rec + f_blk + file_name_bytes + il_bytes)


def test_native_game_file_english_extraction_bsa_dsd_disabled_mohidden_and_zip(tmp_path):
    """Verify that original English dialogue (`english_text`) is extracted natively from:
      1) `Skyrim - Interface.bsa` (`strings/*_english.ilstrings`) in pure Python without unpacking
      2) Dynamic String Distributor (`SKSE/Plugins/DynamicStringDistributor/**/*.json`)
      3) Disabled MO2 mods (`-OrigMod`), `<mod>/optional/*.esp`, and `*.esp.mohidden` backups
      4) `<mo2_root>/downloads/*.zip` original mod archives
      5) DBVO dual-locale `en` + `zh` JSON packs
    without ever invoking Whisper!
    """
    import zipfile

    sb = build_sandbox(tmp_path / "native_en_mo2")
    data_dir = sb.root / "game" / "Data"
    mod_a = sb.root / "mods" / "ModA"

    # --- Source A: Localized `Skyrim.esm` reading `skyrim_english.ilstrings` directly from `Skyrim - Interface.bsa`
    #     while Chinese comes from loose `Strings/skyrim_chinese.ilstrings`! ---
    tes4_loc = _record(b"TES4", 0x00000080, 0, _subrecord(b"HEDR", b"\x00" * 12))
    dial_sky = _record(b"DIAL", 0, 0x00002000, _subrecord(b"EDID", b"SkyTopic\x00") + _subrecord(b"DATA", b"\x00\x00"))
    trdt1 = bytearray(24); trdt1[12] = 1
    info_sky = _record(b"INFO", 0, 0x000130DA, _subrecord(b"TRDT", bytes(trdt1)) + _subrecord(b"NAM1", struct.pack("<I", 501)))
    (data_dir / "Skyrim.esm").write_bytes(tes4_loc + _grup(b"DIAL", 0, dial_sky + _grup(struct.pack("<I", 0x2000), 7, info_sky)))

    _build_minimal_bsa_v105_with_ilstrings(
        data_dir / "Skyrim - Interface.bsa",
        "skyrim_english.ilstrings",
        {501: "Hey, you. You're finally awake."},
    )
    _write_ilstrings(mod_a / "Strings" / "skyrim_chinese.ilstrings", {501: "嘿，你。你终于醒了。"})
    sky_wav = mod_a / "sound" / "voice" / "Skyrim.esm" / "malerough" / "mq101__000130da_1.wav"
    write_sine_wav(sky_wav, seconds=2.5)

    # --- Source B: Dynamic String Distributor (`DSD`) translating an untouched English `.esp` ---
    tes4_inl = _record(b"TES4", 0, 0, _subrecord(b"HEDR", b"\x00" * 12))
    dial_dsd = _record(b"DIAL", 0, 0x01003000, _subrecord(b"EDID", b"DSDTopic\x00") + _subrecord(b"DATA", b"\x00\x00"))
    info_dsd = _record(
        b"INFO", 0, 0x01003001,
        _subrecord(b"TRDT", bytes(trdt1)) + _subrecord(b"NAM1", b"Watch the skies, traveler.\x00"),
    )
    (mod_a / "DSDQuest.esp").write_bytes(tes4_inl + _grup(b"DIAL", 0, dial_dsd + _grup(struct.pack("<I", 0x01003000), 7, info_dsd)))
    dsd_json = mod_a / "SKSE" / "Plugins" / "DynamicStringDistributor" / "DSDQuest.esp" / "chs.json"
    dsd_json.parent.mkdir(parents=True, exist_ok=True)
    dsd_json.write_text(json.dumps([{
        "form_id": "01003001|DSDQuest.esp",
        "index": 1,
        "type": "INFO NAM1",
        "original": "Watch the skies, traveler.",
        "string": "留神天空，旅人。",
    }]), encoding="utf-8")
    dsd_wav = mod_a / "sound" / "voice" / "DSDQuest.esp" / "maleeventoned" / "dsdquest__00003001_1.wav"
    write_sine_wav(dsd_wav, seconds=2.0)

    # --- Source C: `.esp.mohidden` backup of original English ESP alongside Chinese `.esp` ---
    dial_hid = _record(b"DIAL", 0, 0x01004000, _subrecord(b"EDID", b"HidTopic\x00") + _subrecord(b"DATA", b"\x00\x00"))
    info_hid_en = _record(b"INFO", 0, 0x01004002, _subrecord(b"TRDT", bytes(trdt1)) + _subrecord(b"NAM1", b"Oh, never mind! A sword pun!\x00"))
    info_hid_cn = _record(b"INFO", 0, 0x01004002, _subrecord(b"TRDT", bytes(trdt1)) + _subrecord(b"NAM1", "哦，没事！一个关于剑的双关！".encode("utf-8") + b"\x00"))
    (mod_a / "BanterMod.esp.mohidden").write_bytes(tes4_inl + _grup(b"DIAL", 0, dial_hid + _grup(struct.pack("<I", 0x01004000), 7, info_hid_en)))
    (mod_a / "BanterMod.esp").write_bytes(tes4_inl + _grup(b"DIAL", 0, dial_hid + _grup(struct.pack("<I", 0x01004000), 7, info_hid_cn)))
    hid_wav = mod_a / "sound" / "voice" / "BanterMod.esp" / "aurivoice" / "banter__00004002_1.wav"
    write_sine_wav(hid_wav, seconds=2.4)

    # --- Source D: `<mo2_root>/downloads/*.zip` containing original English ESP ---
    dial_zip = _record(b"DIAL", 0, 0x01005000, _subrecord(b"EDID", b"ZipTopic\x00") + _subrecord(b"DATA", b"\x00\x00"))
    info_zip_en = _record(b"INFO", 0, 0x01005003, _subrecord(b"TRDT", bytes(trdt1)) + _subrecord(b"NAM1", b"Wow, Kaidan, you're really tall.\x00"))
    info_zip_cn = _record(b"INFO", 0, 0x01005003, _subrecord(b"TRDT", bytes(trdt1)) + _subrecord(b"NAM1", "哇，凯丹，你长得可真高呀！".encode("utf-8") + b"\x00"))
    (mod_a / "ZipOnlyMod.esp").write_bytes(tes4_inl + _grup(b"DIAL", 0, dial_zip + _grup(struct.pack("<I", 0x01005000), 7, info_zip_cn)))
    dl_dir = sb.root / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dl_dir / "ZipOnlyMod_v1.zip", "w") as zf:
        zf.writestr("ZipOnlyMod.esp", tes4_inl + _grup(b"DIAL", 0, dial_zip + _grup(struct.pack("<I", 0x01005000), 7, info_zip_en)))
    zip_wav = mod_a / "sound" / "voice" / "ZipOnlyMod.esp" / "aurivoice" / "zipmod__00005003_1.wav"
    write_sine_wav(zip_wav, seconds=2.1)

    # --- Source E: DBVO dual-locale (`en` + `zh`) JSONs ---
    dbvo_wav = mod_a / "Sound" / "DBVO" / "PackX" / "hello_there.wav"
    write_sine_wav(dbvo_wav, seconds=1.5)
    (mod_a / "DragonbornVoiceOver" / "en").mkdir(parents=True, exist_ok=True)
    (mod_a / "DragonbornVoiceOver" / "zh_cn").mkdir(parents=True, exist_ok=True)
    (mod_a / "DragonbornVoiceOver" / "en" / "pack.json").write_text(json.dumps({"Hello there, friend!": "hello_there"}), encoding="utf-8")
    (mod_a / "DragonbornVoiceOver" / "zh_cn" / "pack.json").write_text(json.dumps({"你好呀，朋友！": "hello_there"}), encoding="utf-8")

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=None,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        selected_dbvo_mod_names=["ModA"],
        apply_legacy_filter=False,
    )
    by_stem = {w.stem: w for w in work}

    assert by_stem["mq101__000130da_1"].chinese_text == "嘿，你。你终于醒了。"
    assert by_stem["mq101__000130da_1"].english_text == "Hey, you. You're finally awake."

    assert by_stem["dsdquest__00003001_1"].chinese_text == "留神天空，旅人。"
    assert by_stem["dsdquest__00003001_1"].english_text == "Watch the skies, traveler."

    assert by_stem["banter__00004002_1"].chinese_text == "哦，没事！一个关于剑的双关！"
    assert by_stem["banter__00004002_1"].english_text == "Oh, never mind! A sword pun!"

    assert by_stem["zipmod__00005003_1"].chinese_text == "哇，凯丹，你长得可真高呀！"
    assert by_stem["zipmod__00005003_1"].english_text == "Wow, Kaidan, you're really tall."

    assert by_stem["hello_there"].chinese_text == "你好呀，朋友！"
    assert by_stem["hello_there"].english_text == "Hello there, friend!"
