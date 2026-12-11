"""Unit and integration tests for Mandarin Born v6 upgrades:
  1. Voice Design Studio (`voice_design.py`): Skyrim archetypes, multi-take casting,
     seed WAV polishing (`-17.5 dBFS` + breath-safe fades), `DesignedVoiceStore` persistence.
  2. Design-Then-Lock in `mo2_pipeline.py` (`VoiceProfile.reference_mode == "designed"`)
     and `voice_studio.py` (`StudioJob.designed_voice_id`).
  3. Empirical TTS script pitfall diagnostics (`diagnose_tts_script_line`).
  4. Interactive HTML Comparison Showcase Builder (`comparison_page.py`).
  5. Web UI & `icv_ctl.py` new Voice Design, Splice Detection, and Showcase endpoints.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from comparison_page import export_comparison_html
from filter_logic import diagnose_tts_script_line
from fixtures.sandbox import build_sandbox, write_sine_wav
import icv_ctl
from mo2_pipeline import build_work_list, run_generation
from tts_engine import read_mock_log
from voice_design import (
    DesignedVoiceStore,
    cast_voice_candidates,
    get_voice_archetype,
    list_voice_archetypes,
)
from voice_profiles import VoiceProfile, VoiceProfileStore
from voice_studio import StudioJob, parse_line_table, synthesize as studio_synthesize
import web_ui

pytestmark = pytest.mark.usefixtures("stub_external_tools")


def test_skyrim_voice_archetypes_have_balanced_mid_register_anchors():
    archetypes = list_voice_archetypes()
    assert len(archetypes) >= 12
    elf = get_voice_archetype("high_elf_archmage")
    assert elf is not None
    assert "女性" in elf.design_prompt
    for arch in archetypes:
        # Anchor sentences must not start with pitch-inflating exclamation shouts
        assert not arch["anchor_text"].startswith(("嘿！", "哇！", "噢！"))
        assert len(arch["anchor_text"]) >= 18


def test_cast_and_lock_designed_voice_end_to_end_with_mock_engine(tmp_path, mock_log, monkeypatch):
    lib_dir = tmp_path / "designed_library"
    takes_dir = tmp_path / "takes"
    monkeypatch.setattr("voice_design.DEFAULT_DESIGN_LIBRARY_DIR", lib_dir)

    cast_res = cast_voice_candidates(
        design_prompt="二十六岁清冷高精灵女法师，音色优雅微哑",
        anchor_text="星辰与奥术的轨迹早已注定，踏入冬堡前请三思。",
        designer_engine="mock",
        num_takes=3,
        base_seed=100,
        archetype_id="high_elf_archmage",
        takes_dir=takes_dir,
    )
    assert cast_res["ok"] is True
    assert len(cast_res["candidates"]) == 3
    seeds = [c["seed"] for c in cast_res["candidates"]]
    assert len(set(seeds)) == 3
    for cand in cast_res["candidates"]:
        assert Path(cand["wav_path"]).is_file()
        assert cand["acoustics"]["duration"] > 0.5

    # Lock candidate #2 into DesignedVoiceStore
    store = DesignedVoiceStore.load(lib_dir)
    dv = store.register_from_wav(
        src_wav=Path(cast_res["candidates"][1]["wav_path"]),
        name="冬堡首席女法师",
        designer_engine="mock",
        design_prompt=cast_res["design_prompt"],
        anchor_text=cast_res["anchor_text"],
        archetype_id="high_elf_archmage",
        recommended_control="清冷知性女法师语气，音量适中自然不喊叫",
        seed=cast_res["candidates"][1]["seed"],
    )
    assert Path(dv.wav_path).is_file()

    reloaded = DesignedVoiceStore.load(lib_dir)
    assert reloaded.get(dv.voice_id) is not None
    assert reloaded.get(dv.voice_id).name == "冬堡首席女法师"

    # A) Use the locked DesignedVoice in MO2 Pipeline (`reference_mode="designed"`)
    sb = build_sandbox(tmp_path / "mo2_design")
    pstore = VoiceProfileStore.load(sb.output_mod_dir)
    pstore.set_profile("a.esp", "femaleeventoned", VoiceProfile(
        reference_mode="designed",
        designed_voice_id=dv.voice_id,
    ))
    pstore.save()

    work = build_work_list(
        mo2_root=sb.root,
        csv_path=sb.csv_path,
        selected_mod_names=["ModA"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )
    target_items = [w for w in work if w.voice_type == "femaleeventoned"]
    assert len(target_items) >= 1

    before_calls = len(read_mock_log(mock_log))
    summary = run_generation(target_items, sb.output_mod_dir, engine_name="mock")
    assert summary["generated"] == len(target_items)

    new_calls = read_mock_log(mock_log)[before_calls:]
    for call in new_calls:
        assert Path(call["reference_audio"]).resolve() == Path(dv.wav_path).resolve()
        assert call["control"] == "清冷知性女法师语气，音量适中自然不喊叫"
        assert call["use_cn_anchor"] is False

    # B) Use the same locked DesignedVoice in Voice Studio (unvoiced mod workflow)
    lines, errs = parse_line_table("myquest__000100_1\t愿奥术之光照亮你的道路，帕图纳克斯正在山顶等你。")
    assert not errs
    studio_out = tmp_path / "studio_mod"
    job = StudioJob(
        lines=lines,
        plugin="ArcaneQuest.esp",
        voice_type="FemaleUniqueArchmage",
        output_dir=studio_out,
        engine_name="mock",
        designed_voice_id=dv.voice_id,
    )
    res_list = studio_synthesize(job)
    assert len(res_list) == 1 and res_list[0].ok
    assert res_list[0].fuz.is_file()

    # C) Export Interactive Comparison HTML Showcase
    showcase_dir = tmp_path / "showcase_bundle"
    show_res = export_comparison_html(
        mo2_path=sb.root,
        output_dir=showcase_dir,
        title="单元测试对比预览台",
        director_notes={target_items[0].key: "采用千问原创定妆声线重铸"},
    )
    assert show_res["ok"] is True
    html_file = Path(show_res["html_path"])
    assert html_file.is_file()
    html_content = html_file.read_text(encoding="utf-8")
    assert "单元测试对比预览台" in html_content
    assert "冬堡首席女法师" in html_content
    assert "采用千问原创定妆声线重铸" in html_content


def test_diagnose_tts_script_pitfalls_catches_empirical_traps():
    p1 = diagnose_tts_script_line("呜……腿使不上劲了……", "呜……腿使不上劲了……")
    assert any(x["code"] == "leading_choke_trap" for x in p1)

    p2 = diagnose_tts_script_line("噗哈！冷冷冷！", "噗哈！冷冷冷！")
    assert any(x["code"] == "triple_repeat_sandhi" for x in p2)

    p3 = diagnose_tts_script_line("呵呵呵，总是乐于分享。", "呵呵呵，总是乐于分享。")
    assert any(x["code"] == "leading_interjection_splice" for x in p3)

    p4 = diagnose_tts_script_line("哇。你真高。", "哇。你真高。")
    assert any(x["code"] == "flat_exclamation_period" for x in p4)

    p5 = diagnose_tts_script_line("喝！", "喝！")
    assert any(x["code"] == "single_char_shout" for x in p5)


def test_web_ui_and_cli_voice_design_and_showcase_endpoints(tmp_path, monkeypatch):
    lib_dir = tmp_path / "ui_vd_lib"
    takes_dir = tmp_path / "ui_vd_takes"
    monkeypatch.setattr("voice_design.DEFAULT_DESIGN_LIBRARY_DIR", lib_dir)
    monkeypatch.setattr("web_ui.DEFAULT_DESIGN_LIBRARY_DIR", lib_dir)
    monkeypatch.setattr("web_ui.DEFAULT_DESIGN_TAKES_DIR", takes_dir)

    web_ui.app.config["TESTING"] = True
    client = web_ui.app.test_client()

    r_pre = client.get("/api/voice_design/presets")
    assert r_pre.status_code == 200
    assert len(r_pre.get_json()["archetypes"]) >= 12

    r_cast = client.post("/api/voice_design/cast", json={
        "archetype_id": "nord_elder_jarl",
        "designer_engine": "mock",
        "num_takes": 2,
        "base_seed": 77,
    })
    assert r_cast.status_code == 200
    cast_json = r_cast.get_json()
    assert cast_json["ok"] is True
    assert len(cast_json["candidates"]) == 2

    r_save = client.post("/api/voice_design/library", json={
        "wav_path": cast_json["candidates"][0]["wav_path"],
        "name": "白漫老领主",
        "designer_engine": "mock",
        "archetype_id": "nord_elder_jarl",
    })
    assert r_save.status_code == 200
    vid = r_save.get_json()["voice"]["voice_id"]

    r_list = client.get("/api/voice_design/library")
    assert r_list.status_code == 200
    assert any(v["voice_id"] == vid for v in r_list.get_json()["voices"])

    # CLI subcommands check
    assert icv_ctl.main(["design-presets"]) == 0
    assert icv_ctl.main(["list-designed-voices"]) == 0

    # Splice detection endpoint check
    burst_wav = tmp_path / "laugh_then_speech.wav"
    write_sine_wav(burst_wav, seconds=1.2, freq=320.0)
    r_sp = client.post("/api/detect_splice", json={"source_path": str(burst_wav)})
    assert r_sp.status_code == 200
    assert r_sp.get_json()["ok"] is True


def test_esp_coverage_cache_does_not_shadow_disjoint_same_plugin_stems(tmp_path: Path, monkeypatch) -> None:
    """Regression test: selecting Mod A (1 Skyrim.esm stem) must NOT poison the ESP
    coverage cache for Mod B (13 different Skyrim.esm stems), while subset selections
    after a full scan MUST reuse the cached index in O(1).
    """
    import mo2_pipeline
    from mo2_integration.csv_coverage import CSVCoverageIndex
    from mo2_integration.mo2_config import MO2Config

    mo2_root = tmp_path / "mo2"
    prof_dir = mo2_root / "profiles" / "Work"
    mods_dir = mo2_root / "mods"
    data_dir = tmp_path / "SkyrimSE" / "Data"
    prof_dir.mkdir(parents=True)
    mods_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    (data_dir / "Skyrim.esm").write_bytes(b"TES4")
    (prof_dir / "modlist.txt").write_text("+ModA\n+ModB\n", encoding="utf-8")
    (mo2_root / "ModOrganizer.ini").write_text(
        f"[General]\ngamePath={tmp_path / 'SkyrimSE'}\nselected_profile=Work\n",
        encoding="utf-8",
    )

    calls: list[list[Path]] = []

    def fake_build_esp(plugin_paths, voice_rel_paths, **kwargs):
        calls.append(list(voice_rel_paths))
        idx = CSVCoverageIndex()
        for r in voice_rel_paths:
            parts = Path(r).parts
            idx._add(stem=Path(parts[-1]).stem, text=f"中文_{Path(parts[-1]).stem}", plugin=parts[2], voice_type=parts[3])
        return idx, set()

    monkeypatch.setattr(mo2_pipeline, "build_esp_coverage_for_voice_files", fake_build_esp)
    mo2_pipeline._esp_coverage_cache.clear()
    cfg = MO2Config.load(mo2_root)

    rel_a = [Path("sound/voice/Skyrim.esm/MaleCommoner/line_a_0001_1.fuz")]
    rel_b = [Path("sound/voice/Skyrim.esm/FemaleUniqueAzura/line_b_0002_1.fuz")]

    cov_a, _ = mo2_pipeline.resolve_coverage_index(cfg, None, [], voice_rel_paths=rel_a)
    assert cov_a.get_chinese("line_a_0001_1", plugin="Skyrim.esm", voice_type="MaleCommoner") == "中文_line_a_0001_1"
    assert len(calls) == 1

    # Disjoint stem under the same Skyrim.esm owner MUST trigger a fresh parse, not return empty!
    cov_b, _ = mo2_pipeline.resolve_coverage_index(cfg, None, [], voice_rel_paths=rel_b)
    assert cov_b.get_chinese("line_b_0002_1", plugin="Skyrim.esm", voice_type="FemaleUniqueAzura") == "中文_line_b_0002_1"
    assert len(calls) == 2

    # Full scan covering both -> subsequent single-mod lookup MUST hit O(1) subset cache (no 3rd parse)!
    mo2_pipeline.resolve_coverage_index(cfg, None, [], voice_rel_paths=rel_a + rel_b)
    assert len(calls) == 3
    cov_b_cached, _ = mo2_pipeline.resolve_coverage_index(cfg, None, [], voice_rel_paths=rel_b)
    assert cov_b_cached.get_chinese("line_b_0002_1", plugin="Skyrim.esm", voice_type="FemaleUniqueAzura") == "中文_line_b_0002_1"
    assert len(calls) == 3


def test_fuz_lip_qa_detection_and_lossless_lip_repair(tmp_path: Path, monkeypatch) -> None:
    """Verify:
    1) `inspect_output_qa` flags `.fuz` files with `lip_size == 0` as `missing_lip_sync`;
    2) `repair_missing_fuz_lips` losslessly injects `.lip` bytes without changing XWMA payload;
    3) `detect_leading_burst_split` preserves silence valleys followed by soft consonant onsets.
    """
    import array
    import math
    import struct
    import wave
    from audio_fx import detect_leading_burst_split, inspect_fuz_header
    from mo2_pipeline import inspect_output_qa, repair_missing_fuz_lips, save_text_override

    # 1) Soft consonant onset after silence valley (burst 0.05..0.45s -> silence 0.45..0.60s -> ramp 0.60..0.65s -> speech 0.65s+)
    sr = 16000
    samples = array.array("h")
    for idx in range(int(sr * 1.4)):
        t = idx / sr
        if 0.05 <= t < 0.45:
            amp = 4500
        elif 0.45 <= t < 0.60:
            amp = 10
        elif 0.60 <= t < 0.65:
            amp = 480  # RMS ~339: between valley_rms(240) and active_rms(420)!
        elif t >= 0.65:
            amp = 5200
        else:
            amp = 10
        samples.append(int(amp * math.sin(2 * math.pi * 240.0 * t)))
    burst_wav = tmp_path / "soft_onset.wav"
    with wave.open(str(burst_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())

    split_t = detect_leading_burst_split(burst_wav)
    assert split_t is not None
    assert 0.48 <= split_t <= 0.62, f"Expected valley ~0.53s before soft onset, got {split_t}"

    # 2) Build a lip-less .fuz (`lip_size == 0`) and confirm QA flags `missing_lip_sync`
    out_mod = tmp_path / "ChineseVoicePack_Auto"
    fuz_p = out_mod / "sound" / "voice" / "TestMod.esp" / "MaleNord" / "line_001.fuz"
    fuz_p.parent.mkdir(parents=True)
    fake_xwm = b"RIFF\x24\x00\x00\x00XWMAfmt \x10\x00\x00\x00" + (b"\x11" * 2000)
    fuz_p.write_bytes(struct.pack("<4sII", b"FUZE", 1, 0) + fake_xwm)
    save_text_override(out_mod, "line_001", "你好，天际的首领。", plugin="TestMod.esp", voice_type="MaleNord")

    assert inspect_fuz_header(fuz_p)["has_lip"] is False
    qa_before = inspect_output_qa(out_mod)
    assert len(qa_before) == 1
    assert "missing_lip_sync" in qa_before[0]["flags"]
    assert qa_before[0]["suspicion_score"] >= 35.0

    # 3) Stub convert_audio_to_wav & run_runalip, then verify lossless LIP muxing
    def fake_convert(_src, dst, **_kw):
        write_sine_wav(Path(dst), seconds=1.0, freq=220.0)
        return True

    seen_rows: list[dict] = []

    def fake_runalip(csv_rows, src_voice_root, label="default"):
        seen_rows.extend(csv_rows)
        for row in csv_rows:
            lip_dst = Path(src_voice_root) / row["Plugin"] / row["Voice Type"] / Path(row["File Name"]).with_suffix(".lip")
            lip_dst.write_bytes(b"FACEFX_LIP_PAYLOAD_OK")
        return len(csv_rows)

    monkeypatch.setattr("mo2_pipeline.convert_audio_to_wav", fake_convert)
    monkeypatch.setattr("mo2_pipeline.run_runalip", fake_runalip)

    rep = repair_missing_fuz_lips(out_mod)
    assert rep == {"ok": True, "scanned": 1, "missing_before": 1, "repaired": 1, "still_missing": 0}
    assert "shou ling" in seen_rows[0]["Dialogue 2"]  # Skyrim polyphone fix applied!

    hdr_after = inspect_fuz_header(fuz_p)
    assert hdr_after["has_lip"] is True
    assert hdr_after["lip_bytes"] == len(b"FACEFX_LIP_PAYLOAD_OK")
    raw_after = fuz_p.read_bytes()
    assert raw_after[12 + hdr_after["lip_bytes"]:] == fake_xwm  # 100% lossless XWMA preservation!

    qa_after = inspect_output_qa(out_mod)
    assert "missing_lip_sync" not in qa_after[0]["flags"]
    assert qa_after[0]["suspicion_score"] == 0.0


def test_velvet_convolution_reverb_and_wet_spatial_detection(tmp_path: Path) -> None:
    """Verify:
    1) Constant test sine waves and dry speech envelopes report `is_wet=False`;
    2) Speech envelopes with long exponential reverb decay (>=0.55s) report `is_wet=True`;
    3) `apply_vocal_fx_preset('daedric_overlord')` & `restore_reference_spatial_tail`
       extend audio duration via `apad` + parallel `afir` Velvet IR convolution without clipping.
    """
    import array
    import math
    import wave
    from audio_fx import (
        analyze_spatial_acoustics,
        analyze_wav_acoustics,
        apply_vocal_fx_preset,
        detect_voicetype_fx_preset,
        restore_reference_spatial_tail,
    )

    assert detect_voicetype_fx_preset("femalecommander", "ms06potema__00096d11_1") == "ghost_ethereal"

    # 1) Constant sine wave must NOT trigger false-positive wetness
    flat_wav = tmp_path / "flat_sine.wav"
    write_sine_wav(flat_wav, seconds=1.2, freq=220.0)
    assert analyze_spatial_acoustics(flat_wav)["is_wet"] is False

    # 2) Simulated wet speech (0.1..0.9s modulated speech bursts + 0.9..2.1s exponential reverb tail)
    sr = 24000
    wet_samples = array.array("h")
    for idx in range(int(sr * 2.2)):
        t = idx / sr
        if 0.1 <= t < 0.9:
            env = 0.55 + 0.45 * abs(math.sin(2 * math.pi * 3.5 * t))
            amp = 7500.0 * env
        elif 0.9 <= t < 2.05:
            amp = 3200.0 * math.exp(-2.6 * (t - 0.9))
        else:
            amp = 8.0
        wet_samples.append(int(amp * math.sin(2 * math.pi * 210.0 * t)))
    wet_ref = tmp_path / "wet_ref.wav"
    with wave.open(str(wet_ref), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(wet_samples.tobytes())

    sp = analyze_spatial_acoustics(wet_ref)
    assert sp["is_wet"] is True
    assert sp["tail_decay_sec"] >= 0.55

    # 3) Apply parallel Velvet convolution reverb and verify natural tail extension
    dry_gen = tmp_path / "dry_gen.wav"
    write_sine_wav(dry_gen, seconds=1.0, freq=210.0)
    before = analyze_wav_acoustics(dry_gen)
    chosen = restore_reference_spatial_tail(
        dry_gen, wet_ref, voice_type="MaleUniquePeryite", stem="da13_test", intensity=1.0
    )
    assert chosen == "daedric_overlord"
    after = analyze_wav_acoustics(dry_gen)
    assert after is not None and before is not None
    assert after["duration"] >= before["duration"] + 1.1
    assert after["clipping_ratio"] == 0.0

    # Also test ghost_ethereal directly
    ghost_gen = tmp_path / "ghost_gen.wav"
    write_sine_wav(ghost_gen, seconds=0.9, freq=320.0)
    assert apply_vocal_fx_preset(ghost_gen, "ghost_ethereal", intensity=0.9) is True
    assert analyze_wav_acoustics(ghost_gen)["duration"] >= 1.8
