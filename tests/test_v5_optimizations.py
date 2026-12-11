"""Unit & integration tests for Mandarin Born v5 speed, quality, and UX upgrades."""
from __future__ import annotations

import array
import json
import math
import struct
import sys
import wave
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))


def _make_sine_wav(path: Path, freq: float = 440.0, duration: float = 1.0, amp: int = 8000, rate: int = 24000) -> Path:
    n = int(rate * duration)
    samples = array.array("h", (int(amp * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(n)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return path


def test_pack_fuz_python_with_and_without_lip(tmp_path):
    from yakitori_pack import pack_fuz_python
    from utils import extract_fuz_audio

    xwm = tmp_path / "sample.xwm"
    lip = tmp_path / "sample.lip"
    xwm_payload = b"RIFF\x24\x00\x00\x00XWMA" + b"\x11\x22\x33\x44" * 8
    lip_payload = b"LIP_TEST_PAYLOAD_1234567890"
    xwm.write_bytes(xwm_payload)
    lip.write_bytes(lip_payload)

    fuz_with_lip = tmp_path / "out_lip.fuz"
    assert pack_fuz_python(fuz_with_lip, xwm, lip) is True
    raw = fuz_with_lip.read_bytes()
    magic, ver, lip_sz = struct.unpack_from("<4sII", raw, 0)
    assert magic == b"FUZE"
    assert ver == 1
    assert lip_sz == len(lip_payload)
    assert raw[12: 12 + lip_sz] == lip_payload
    assert raw[12 + lip_sz:] == xwm_payload

    extracted = tmp_path / "extracted.xwm"
    assert extract_fuz_audio(fuz_with_lip, extracted) is True
    assert extracted.read_bytes() == xwm_payload

    fuz_no_lip = tmp_path / "out_nolip.fuz"
    assert pack_fuz_python(fuz_no_lip, xwm, None) is True
    raw2 = fuz_no_lip.read_bytes()
    magic2, ver2, lip_sz2 = struct.unpack_from("<4sII", raw2, 0)
    assert (magic2, ver2, lip_sz2) == (b"FUZE", 1, 0)
    assert raw2[12:] == xwm_payload


def test_normalize_tts_text_cleans_cjk_apostrophes_and_spacing():
    from filter_logic import normalize_tts_text

    assert normalize_tts_text("或许会服从于我吐'目的瓦扎恩。") == "或许会服从于我吐目的瓦扎恩。"
    assert normalize_tts_text("唔…… 旦姆。 耐心。 过多") == "唔……旦姆。耐心。过多"
    assert normalize_tts_text("<Alias=Player> 你好。。世界") == "你好……世界"


def test_voice_profile_optimal_defaults_and_skyrim_polyphones():
    from voice_profiles import VoiceProfile, get_skyrim_pinyin

    p = VoiceProfile()
    assert p.reference_mode in ("voice_bank", "auto")
    assert p.loudness_match is True
    assert p.inference_timesteps == 8
    assert p.use_cn_anchor is True
    assert p.cfg_value == pytest.approx(2.1)

    py = get_skyrim_pinyin("帕图纳克斯和奥杜因面对都瓦克因的宝藏绝不投降。")
    assert "pa tu na ke si" in py
    assert "ao du yin" in py
    assert "dou wa ke yin" in py
    assert "bao zang" in py
    assert "tou xiang" in py


def test_vectorized_audio_fx_loudness_match(tmp_path):
    from audio_fx import analyze_wav_acoustics, match_loudness_to_reference

    ref = _make_sine_wav(tmp_path / "ref.wav", amp=12000)
    gen = _make_sine_wav(tmp_path / "gen.wav", amp=5000)

    before_ref = analyze_wav_acoustics(ref)
    before_gen = analyze_wav_acoustics(gen)
    assert before_ref is not None and before_gen is not None
    assert abs(before_ref["dbfs"] - before_gen["dbfs"]) > 6.0

    assert match_loudness_to_reference(gen, ref) is True
    after_gen = analyze_wav_acoustics(gen)
    assert after_gen is not None
    assert abs(before_ref["dbfs"] - after_gen["dbfs"]) < 0.35
    assert after_gen["clipping_ratio"] == 0.0


def test_web_ui_new_ux_endpoints(tmp_path):
    import web_ui

    web_ui.app.config["TESTING"] = True
    client = web_ui.app.test_client()

    # /api/detect_mo2
    r_det = client.get("/api/detect_mo2")
    assert r_det.status_code == 200
    assert r_det.get_json()["ok"] is True

    # /api/output_plugins & /api/text_override
    mo2 = tmp_path / "FakeMO2"
    fuz_dir = mo2 / "mods" / "ChineseVoicePack_Auto" / "sound" / "voice" / "MyMod.esp" / "MaleNord"
    fuz_dir.mkdir(parents=True)
    (fuz_dir / "line_0001_1.fuz").write_bytes(b"FUZE" + b"\x00" * 32)

    r_pl = client.get(f"/api/output_plugins?mo2_path={mo2}")
    assert r_pl.status_code == 200
    plugins = r_pl.get_json()["plugins"]
    assert len(plugins) == 1
    assert plugins[0]["name"] == "MyMod.esp"
    assert plugins[0]["count"] == 1

    r_ov = client.post("/api/text_override", json={
        "mo2_path": str(mo2),
        "plugin": "MyMod.esp",
        "voice_type": "MaleNord",
        "stem": "line_0001_1",
        "text": "新的台词文本。",
    })
    assert r_ov.status_code == 200
    assert r_ov.get_json()["ok"] is True
    ov_file = mo2 / "mods" / "ChineseVoicePack_Auto" / "text_overrides.json"
    saved = json.loads(ov_file.read_text(encoding="utf-8"))
    assert saved["mymod.esp/malenord/line_0001_1"] == "新的台词文本。"


def test_benchmark_harness_usability_audit_clean():
    import benchmark_mod_e2e as bm

    ux = bm.audit_usability_and_hygiene()
    assert ux["backend_defaults_optimal"] is True
    assert ux["step2_auto_select_safe"] is True
    assert ux["has_single_mod_quick"] is True
    assert ux["has_mo2_autodetect"] is True
    assert ux["has_plugin_export_filter"] is True
    assert ux["has_lazy_step3_dom"] is True
    assert ux["root_clutter_total"] == 0
