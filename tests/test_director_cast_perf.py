"""Regression tests for casting, fresh takes, batching, invalidation and delivery."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import zipfile

import numpy as np
import pytest

import director_audio as da
import director_cast as cast
import director_perf as perf
import director_review as dr
import mo2_pipeline as pipe
from mo2_integration.progress_tracker import ProgressTracker
from tts_engine import MockEngine, VoxCPMEngine, read_mock_log
from voice_profiles import VoiceProfile, VoiceProfileStore
from test_director_audio import work


def tone(path, hz=170):
    path.write_bytes(da.wav_bytes(9000*np.sin(np.arange(16000)*2*np.pi*hz/16000), 16000))
    return path


def test_pitch_and_actor_drift(tmp_path):
    hz = cast.pitch(*da.read_wav(tone(tmp_path/"a.wav")))
    assert hz == pytest.approx(170, abs=5)
    assert cast.pitch(np.zeros(9000), 16000) is None
    rows = [dict(key=f"{mod}/actor/{i}", flags=[], suspicion_score=0)
            for mod in ("a.esp", "b.esp") for i in range(5)]
    vectors = {r["key"]: [1., 0.] for r in rows}
    vectors[rows[0]["key"]] = [0., 1.]
    cast.drift(rows, vectors)
    assert [r["flags"] for r in rows if r["flags"]] == [["speaker_drift"]]
    assert rows[-1]["speaker_similarity"] == 1.
    rows[0]["pitch_hz"] = hz
    cast.flag_pitch(rows[0], VoiceProfile(pitch_min=230))
    assert rows[0]["flags"] == ["speaker_drift", "pitch_drift"]


def test_acting_protocol_and_room(tmp_path, monkeypatch):
    monkeypatch.setattr(cast, "BANK", tmp_path)
    prof = VoiceProfile(texture="低沉", early_echo=False, adaptive_room=True)
    cast.configure(prof, dict(reverb_mix=1, pitch_min=70, pitch_max=220))
    for slot, hz in (("base", 130), ("fear", 175)):
        p = tone(tmp_path/(slot+".wav"), hz)
        h = da.fingerprint(p)
        (tmp_path/(h+".wav")).write_bytes(p.read_bytes())
        prof.acting_refs[slot] = dict(sha=h, text="快走。")
    sig = prof.manifest_signature()
    assert not sig["early_echo"] and sig["identity"][1] == "低沉"
    result = cast.direct(prof, "voxcpm", "fear", None, None, "controllable", "Wrong.", "平静", True)
    timbre, acting, mode, transcript, ctrl, anchor = result
    assert timbre != acting and (mode, transcript, ctrl, anchor) == ("ultimate", "快走。", "", False)
    eng = VoxCPMEngine()
    req = {}
    monkeypatch.setattr(eng, "_send_request", lambda obj: req.update(obj) or True)
    eng.generate(str(timbre), "走吧。", str(tmp_path/"res.wav"), ref_text=transcript,
                 emotion_audio=str(acting), cloning_mode=mode)
    assert req["acting_wav"] == str(acting) and req["ref_text"] == "快走。"
    monkeypatch.setattr(cast, "analyze_spatial_acoustics", lambda p: {"is_wet": True})
    gain, suppress = cast.room_settings(prof, timbre, {}, False)
    assert suppress and gain == pytest.approx(.56)
    acting.write_bytes(b"damaged")
    with pytest.raises(ValueError):
        cast.ref_path(prof.acting_refs["fear"])


def test_cache_only_loads_engine_on_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(da, "CACHE", tmp_path/"cache")
    engine = MockEngine()
    engine.initialize()
    ref = tone(tmp_path/"ref.wav")

    def render(i, group="actor", shared=True, style=None):
        return perf.render(lambda: engine, tmp_path, f"a.esp/{group}/{i}", "m1", {}, shared,
                           reference_audio=str(ref), text="我们该走了。", control=style,
                           output_path=str(tmp_path/f"{i}.wav"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(render, range(3))) == [(True, False), (True, True), (True, True)]
    assert engine.call_count == 1
    assert render(3, shared=False) == (True, False)
    assert render(4, group="other") == (True, False)
    assert render(5, style="生气") == (True, False)
    tone(ref, 210)
    assert render(6) == (True, False)
    for p in perf.dry_root(tmp_path).rglob("*.wav"):
        p.write_bytes(b"broken")
    assert render(7) == (True, False)


def test_dry_reuse_after_post_changes(sandbox, mock_log, stub_external_tools, monkeypatch, tmp_path):
    monkeypatch.setattr(da, "CACHE", tmp_path/"cache")
    items = work(sandbox)[:1]
    out = sandbox.output_mod_dir
    store = VoiceProfileStore.load(out)
    store.default_profile.reference_mode = "per_line"
    store.save()
    assert pipe.run_generation(items, out, engine_name="mock")["performance"]["tts_calls"] == 1
    store.default_profile.loudness_match = False
    store.save()
    with monkeypatch.context() as m:
        m.setattr(pipe, "create_engine", lambda *a, **kw: pytest.fail("unnecessary initialization"))
        res = pipe.run_generation(items, out, engine_name="mock")
    assert res["generated"] == 1 and res["performance"]["dry_hits"] == 1
    assert len(read_mock_log(mock_log)) == 1
    assert pipe.filter_completed(items, out, engine_name="mock")[1] == 1
    items[0].source_path.write_bytes(b"new reference version")
    assert pipe.filter_completed(items, out, engine_name="mock")[1] == 0


def test_director_binding_and_scope(sandbox, mock_log, stub_external_tools, monkeypatch, tmp_path):
    monkeypatch.setattr(dr, "LIBRARY", tmp_path/"reviews")
    monkeypatch.setattr(cast, "BANK", tmp_path/"acting")
    out = sandbox.output_mod_dir
    line = work(sandbox)[0]
    line.chinese_text = "恐怕我该离开这里了。"
    pipe.run_generation([line], out, engine_name="mock")
    row = dr.enrich(out, pipe.inspect_output_qa(out))[0]
    entry = dict(key=row["key"], revision=row["revision"], slot="sad")
    assert not dr.perform(out, dict(action="bind", entries=[entry]), "mock")["errors"]
    entry["settings"] = dict(pitch_min=105, early_echo=False, reuse_duplicates=True)
    assert not dr.perform(out, dict(action="cast", entries=[entry]), "mock")["errors"]
    store = VoiceProfileStore.load(out)
    prof = store.resolve(line.plugin, line.voice_type)
    assert prof.reuse_duplicates and not prof.early_echo and prof.pitch_min == 105
    assert prof.acting_refs["sad"]["text"] == line.chinese_text
    assert not store.default_profile.acting_refs
    assert not dr.perform(out, dict(action="unbind", entries=[entry]), "mock")["errors"]
    assert not VoiceProfileStore.load(out).resolve(line.plugin, line.voice_type).acting_refs


def test_benchmark_calibration(tmp_path, monkeypatch):
    monkeypatch.setattr(perf, "HISTORY", tmp_path/"history.json")
    prof = VoiceProfile()
    assert perf.estimate("voxcpm", 2, count=3) is None
    b = perf.Batch(2)
    b.start -= 4
    for _ in range(2):
        b.add("voxcpm", prof, "天际", False, 3., .2)
    assert b.finish()["tts_p95"] == 3.
    assert perf.estimate("voxcpm", 2, count=3) == pytest.approx(6, abs=.15)
    assert perf.estimate("voxcpm", 2, [("voxcpm", prof, "天际")]) == pytest.approx(2, abs=.1)
    t = ProgressTracker(10, prior_seconds=20)
    assert t.snapshot()["eta_seconds"] == 20
    t.advance("n", "actor", "mod")
    assert t.snapshot()["eta_seconds"] == 18


def test_portable_benchmark(tmp_path, sandbox, mock_log, stub_external_tools):
    from scripts.benchmark_report import build
    import shutil

    pack = sandbox.output_mod_dir
    pipe.run_generation(work(sandbox)[:1], pack, engine_name="mock")
    run = tmp_path/"run"
    shutil.copytree(pack/"sound", run/"snapshot"/"sound")
    shutil.copytree(pack/"sound", run/"w1-s12"/"sound")
    row = pipe.inspect_output_qa(pack)[0]
    row["asr_text"] = "</script>测试"
    da.save_json(run/"results.json", [dict(workers=1, steps=12, count=1, lines_per_minute=7)])
    da.save_json(run/"w1-s12"/"qa-None.json", [row])
    html = build(run, tmp_path/"report")
    source = html.read_text(encoding="utf8")
    assert "__BENCHMARK__" not in source and "</script>测试" not in source
    assert str(pack) not in source
    assert len(list((html.parent/"audio").glob("*.wav"))) == 1


def test_reviewed_tail_and_short_sample(tmp_path):
    path = tone(tmp_path/"trim.wav")
    assert not da.trim_silence(path)
    x, sr = da.read_wav(path)
    path.write_bytes(da.wav_bytes(np.r_[x, np.zeros(sr)], sr))
    assert da.trim_silence(path) == pytest.approx(.65, abs=.01)
    y, rate = da.read_wav(path)
    assert np.array_equal(x, y[:len(x)]) and rate == sr
    assert cast.drift_weight({"gen_duration": .65}) < cast.drift_weight({"gen_duration": 4.})


def test_archive_fails_closed(tmp_path, monkeypatch):
    src = tmp_path/"pack"/"sound"/"voice"/"x.esp"/"vt"
    src.mkdir(parents=True)
    (src/"old.fuz").write_bytes(b"test")
    archive = tmp_path/"edition.zip"
    target = pipe.pack_output_archive(tmp_path/"pack", archive)
    before = target.read_bytes()
    monkeypatch.setattr(pipe, "compress_folder", lambda stage, p: Path(p).write_bytes(b"not a zip"))
    with pytest.raises(zipfile.BadZipFile):
        pipe.pack_output_archive(tmp_path/"pack", archive)
    assert archive.read_bytes() == before
    with pytest.raises(ValueError):
        pipe.pack_output_archive(tmp_path/"pack", archive, allowed_keys=set())
