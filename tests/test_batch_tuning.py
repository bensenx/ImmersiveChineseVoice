"""Free memory, measured scheduling, voice quality gates and ordered studio delivery."""
from pathlib import Path
from types import SimpleNamespace
import threading

import numpy as np
import pytest

import batch_tuning as tuning
import director_audio as da
import director_perf as perf
import mo2_pipeline as pipe
import voice_studio as studio
from fixtures.sandbox import write_sine_wav
from test_director_audio import work
from tts_engine import MockEngine, VoxCPMEngine
from voice_profiles import VoiceProfile, VoiceProfileStore


@pytest.fixture(autouse=True)
def isolated_history(monkeypatch, tmp_path):
    monkeypatch.setattr(tuning, "CALIBRATION", tmp_path/"calibration.json")
    monkeypatch.setattr(perf, "HISTORY", tmp_path/"throughput.json")
    monkeypatch.setattr(da, "CACHE", tmp_path/"cache")


def gpu(free=32000, uuid="test"):
    return dict(free_mib=free, total_mib=32768, uuid=uuid)


def sample(n, speed, startup=20):
    return dict(engine="voxcpm", workers=n, steps=10, count=36, tts_calls=36,
                mix=None, dry_hits=0, actual_workers=n, peak_extra_mib=8000*n,
                steady_lpm=speed, first_seconds=startup, wall_seconds=startup+35*60/speed)


def test_device_selection_and_fresh_probe(monkeypatch):
    free = iter([30000, 12000, 0])
    def query(cmd, **kwargs):
        assert "--id=2" in cmd
        n = next(free)
        return SimpleNamespace(stdout=f"GPU-abcd, Card, 32768, {n}, {32768-n}\n")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,0")
    monkeypatch.setattr(tuning.subprocess, "run", query)
    assert [tuning.live_plan("voxcpm", 60, {"gpu_workers": 3})["workers"]
            for _ in range(3)] == [3, 1, 1]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    assert tuning.live_plan("voxcpm", 60)["reason"] == "unknown"


@pytest.mark.parametrize("engine", ["voxcpm", "cosyvoice3"])
def test_available_vram_limits(engine):
    for n, threshold in enumerate(tuning.MIN_FREE[engine], 1):
        manual = {"gpu_workers": 3}
        below = tuning.plan(engine, 50, manual, gpu=gpu(threshold-1))
        assert below["workers"] == max(1, n-1)
        assert below["reason"] == ("low" if n == 1 else "limited")
        assert tuning.plan(engine, 50, manual, gpu=gpu(threshold))["workers"] == n
    assert tuning.plan(engine, 2, gpu=gpu())["workers"] == 1
    assert tuning.plan(engine, 50, {"gpu_workers": 3})["workers"] == 1
    assert tuning.plan("mixed", 100, {"gpu_workers": 3}, gpu=gpu())["workers"] == 1


def test_device_history_includes_cold_start_and_filters_bad_runs():
    rows = [sample(1, 10, 10), sample(2, 16, 18), sample(3, 22, 60)]
    for bad in [dict(actual_workers=2), dict(count=1), dict(dry_hits=1),
                dict(peak_extra_mib=0), dict(steady_lpm=0), dict(mix=.75)]:
        rows.append(dict(sample(3, 300), **bad))
    tuning.calibrate(gpu(), rows)
    tuning.calibrate(gpu(), rows)
    assert len(tuning.read_calibration()["test"]["voxcpm/3/10"]) == 1
    def chosen(n, **opts):
        return tuning.plan("voxcpm", n, steps=10, gpu=gpu(**opts))
    assert chosen(12)["workers"] == 1
    assert not tuning.may_parallelize(12) and tuning.may_parallelize(13)
    assert tuning.may_parallelize(2, {"gpu_workers": 2})
    assert not tuning.may_parallelize(100, {"gpu_workers": 1})
    assert chosen(36)["workers"] == 2
    assert chosen(500)["workers"] == 3
    assert chosen(500, free=21000)["workers"] == 2
    assert chosen(500, uuid="other")["reason"] == "default"
    assert tuning.plan("voxcpm", 500, steps=12, gpu=gpu())["reason"] == "default"
    assert chosen(36)["estimated_seconds"] == pytest.approx(rows[1]["wall_seconds"], abs=.1)
    da.save_json(tuning.CALIBRATION, {"test": {"voxcpm/2/10": [None, {"steady_lpm": 0}]}})
    assert chosen(36)["reason"] == "default"


def test_near_tie_prefers_low_footprint_and_spikes_raise_floor():
    rows = [sample(1, 10), sample(2, 16), sample(3, 16.5)]
    rows[1]["peak_extra_mib"] = 20000
    tuning.calibrate(gpu(), rows)
    p = tuning.plan("voxcpm", 100, steps=10, gpu=gpu())
    assert p["workers"] == 2 and p["required_mib"][1] >= 22512
    assert tuning.plan("voxcpm", 100, steps=10, gpu=gpu(22000))["workers"] == 1


def test_steps_and_seed_reach_vox_only(monkeypatch):
    from icv_ctl import build_parser
    args = build_parser().parse_args(["generate", "--mo2", "here", "--gpu-workers", "2", "--batch-steps", "12"])
    opts = dict(gpu_workers=args.gpu_workers, batch_steps=args.batch_steps)
    actor = VoiceProfile(inference_timesteps=14)
    assert tuning.batch_profile(actor, "voxcpm", opts).inference_timesteps == 12
    assert actor.inference_timesteps == 14
    assert tuning.batch_profile(actor, "cosyvoice3", opts) is actor
    assert tuning.batch_profile(actor, "voxcpm", {}) is actor
    engine = VoxCPMEngine()
    sent = []
    monkeypatch.setattr(engine, "_send_request", sent.append)
    engine.generate("ref.wav", "测试", "out.wav", inference_timesteps=12, seed=0)
    assert sent[0]["seed"] == 0 and sent[0]["inference_timesteps"] == 12
    engine.generate("ref.wav", "测试", "out.wav")
    assert "seed" not in sent[1]


def test_resume_filter_matches_batch_override(sandbox, mock_log, stub_external_tools, monkeypatch):
    out = sandbox.output_mod_dir
    lines = work(sandbox)[:1]
    opts = {"gpu_workers": 2, "batch_steps": 12}
    monkeypatch.setattr(tuning, "gpu_memory", gpu)
    monkeypatch.setattr(pipe, "create_engine", lambda *a, **kw: MockEngine())
    before = VoiceProfileStore.load(out).default_profile.inference_timesteps
    decisions = []
    res = pipe.run_generation(lines, out, engine_name="voxcpm", perf=opts,
                              on_plan=lambda p, jobs: decisions.append(p))
    assert res["generated"] == 1 and decisions == [res["batch_plan"]]
    assert decisions[0]["steps"] == 12 and decisions[0]["workers"] == 1
    assert VoiceProfileStore.load(out).default_profile.inference_timesteps == before
    assert pipe.filter_completed(lines, out, engine_name="voxcpm", perf=dict(opts, gpu_workers=1))[1] == 1
    assert pipe.filter_completed(lines, out, engine_name="voxcpm", perf=dict(opts, batch_steps=10))[1] == 0


def test_retry_quiet_long_take_and_leave_installed_alone(tmp_path):
    seeds = []
    def generate(output_path, seed, **kw):
        seeds.append(seed)
        if seed == 11:
            write_sine_wav(Path(output_path), seconds=1, freq=200)
        else:
            Path(output_path).write_bytes(da.wav_bytes(np.full(32000, 4), 16000))
        return True
    engine = SimpleNamespace(generate=generate)
    out = tmp_path/"speech.wav"
    assert perf.generate_audible(engine, output_path=str(out), text="你好啊，凡人。你追随我的指引。", seed=10)
    assert seeds == [10, 11] and da.audible(out)
    assert not perf.generate_audible(engine, output_path=str(out), text="这一次又是一条十分长的台词。", seed=20)
    assert seeds[-2:] == [20, 21]
    target = tmp_path/"installed.wav"
    target.write_bytes(b"prior")
    with pytest.raises(ValueError):
        da.publish_checked(out, target, None, None)
    assert target.read_bytes() == b"prior"


def test_parallel_studio_ownership_and_packing(tmp_path, monkeypatch, stub_external_tools):
    ref = tmp_path/"ref.wav"
    write_sine_wav(ref, seconds=2, freq=170)
    ready = threading.Barrier(2, timeout=8)
    closed = []
    calls = []
    class Worker:
        def initialize(self):
            self.tid = threading.get_ident()
            ready.wait()

        def is_initialized(self):
            return hasattr(self, "tid")

        def generate(self, **kw):
            assert threading.get_ident() == self.tid
            calls.append(kw["inference_timesteps"])
            if kw["text"] == "出错":
                raise ValueError("broken line")
            write_sine_wav(Path(kw["output_path"]), seconds=1, freq=200)
            return True

        def shutdown(self):
            closed.append(self.tid)
    monkeypatch.setattr(tuning, "gpu_memory", gpu)
    monkeypatch.setattr(studio, "create_engine", lambda *a, **kw: Worker())
    lines = [studio.StudioLine(f"take_{i}", t) for i, t in enumerate(["你好", "出错", "再见", "小心"])]
    job = studio.StudioJob(lines, "Test.esp", "_Actor", reference=ref, output_dir=tmp_path/"out",
                           engine_name="voxcpm", extras={"perf": {"gpu_workers": 2, "batch_steps": 10}})
    results = studio.synthesize(job)
    assert len(set(closed)) == 2 and calls == [10]*4
    assert job.extras["batch_plan"]["workers"] == 2
    assert sum(r.ok for r in results) == 3
    assert len(stub_external_tools["runalip_calls"]) == 1
    rows = stub_external_tools["runalip_calls"][0]["rows"]
    assert [r["File Name"] for r in rows] == ["take_0.wav", "take_2.wav", "take_3.wav"]
    assert all(r["Dialogue 2"].isascii() and r["Voice Type"] == "_Actor" for r in rows)


def test_report_pairing_uses_english_and_ignores_silence(tmp_path, monkeypatch):
    from scripts import benchmark_report, eval_audio
    def embed(self, paths):
        assert paths == [tmp_path/"english.wav", tmp_path/"dub.wav"]
        return [[1, 0], [1, 0]]
    monkeypatch.setattr(eval_audio.SpeakerEmbedder, "embed", embed)
    groups = [{"name": "dub"}, {"name": "silent"}]
    voices = [[dict(english="english.wav"), dict(name="dub", url="dub.wav", flags=[]),
               dict(name="silent", url="noise.wav", flags=["near_silent_output"])]]
    benchmark_report.add_timbre(tmp_path, groups, voices)
    assert groups[0]["similarity"] == 1 and groups[1]["paired"] == 0


def test_report_projects_only_comparable_options():
    from scripts.benchmark_report import projections
    groups = [sample(1, 10), sample(2, 16), sample(3, 16.2)]
    assert not projections(groups[:-1])
    cosy = [dict(r, engine="cosyvoice3", steps=None) for r in groups]
    plans = projections(groups + cosy)
    assert [p["steps"] for p in plans] == [10, 0]
    for variant in plans:
        assert [p["workers"] for p in variant["rows"][36]] == [1, 2, 2]
        assert [p["workers"] for p in variant["rows"][6]] == [1, 1, 1]


def test_mixed_profiles_and_mixed_engines(monkeypatch):
    monkeypatch.setattr(tuning, "gpu_memory", gpu)
    jobs = [("voxcpm", VoiceProfile(inference_timesteps=n), "别走。") for n in [8, 10, 8]]
    assert pipe.plan_jobs(jobs)["step_options"] == [8, 10]
    jobs.append(("cosyvoice3", VoiceProfile(), "站住。"))
    assert pipe.plan_jobs(jobs, {"gpu_workers": 3})["workers"] == 1


def test_cosy_frontend_uses_cpu_without_affecting_other_ort_sessions():
    from cosyvoice.worker import _configure_frontend_sessions

    def session(path, **kw):
        return kw["providers"]
    runtime = SimpleNamespace(InferenceSession=session, SessionOptions=object)
    frontend = SimpleNamespace(onnxruntime=runtime)
    _configure_frontend_sessions(frontend)
    cuda = ["CUDAExecutionProvider"]
    assert frontend.onnxruntime.InferenceSession("speech.onnx", providers=cuda) == ["CPUExecutionProvider"]
    assert frontend.onnxruntime.SessionOptions is object
    assert runtime.InferenceSession("other.onnx", providers=cuda) == cuda


def test_batch_preview_endpoint(monkeypatch):
    import web_ui
    monkeypatch.setitem(web_ui.app.config, "TESTING", True)
    monkeypatch.setattr(tuning, "gpu_memory", lambda: gpu(12000))
    with web_ui.app.test_client() as client:
        p = client.get("/api/batch-plan?engine=voxcpm&steps=10&workers=3").get_json()
        assert p["workers"] == 1 and p["steps"] == 10 and "uuid" not in p
        assert client.get("/api/batch-plan?engine=cosyvoice3&steps=10").get_json()["steps"] == 0
        assert client.get("/api/batch-plan?workers=99").status_code == 400
