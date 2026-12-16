"""Regressions fixed in 4.5.1: resume stability, isolated failures, safe state files, local-only web."""
from __future__ import annotations

import csv
import json
import sys
import threading
import time
from pathlib import Path

import pytest

import director_audio as da
import director_perf
import mo2_pipeline as mp
import tts_engine
import utils
import voice_studio
import web_ui
from fixtures.sandbox import SandboxVoice, _write_csv, write_sine_wav
from mo2_integration.csv_sync import sync_selections_to_csv
from mo2_integration.session_state import SessionState, SessionStatus
from mo2_integration.user_selections import UserSelections
from tts_engine import read_mock_log
from voice_design import DesignedVoiceStore
from voice_profiles import VoiceProfile, VoiceProfileStore


@pytest.fixture(autouse=True)
def isolated_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(da, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(director_perf, "HISTORY", tmp_path / "cache" / "history.json")
    for cache in (mp._coverage_cache, mp._scan_cache, mp._esp_coverage_cache):
        cache.clear()


@pytest.fixture
def speaker(sandbox, stub_external_tools, mock_log):
    """One speaker whose clips are long and varied enough for a real voice bank."""
    sandbox.voices.clear()
    for i in range(12):
        v = SandboxVoice("ModA", "a.esp", "femaleeventoned", f"quest_topic_{i:08x}_1", f"这是第{i}句测试台词，请注意听。")
        sandbox.voices.append(v)
        write_sine_wav(sandbox.root / "mods" / "ModA" / v.relative_path, seconds=2.5 + i * .2, freq=200 + i * 17)
    _write_csv(sandbox.csv_path, sandbox.voices)
    return sandbox


def work(sb):
    return mp.build_work_list(
        mo2_root=sb.root, csv_path=sb.csv_path, selected_mod_names=["ModA"], selected_vanilla_bsas=[],
        selected_bsa_mod_names=[], apply_legacy_filter=False)


def run(sb, engine="mock", perf=None, **kw):
    items = work(sb)
    todo, skipped = mp.filter_completed(items, sb.output_mod_dir, engine_name=engine, perf=perf)
    return skipped, mp.run_generation(
        todo, sb.output_mod_dir, engine_name=engine, perf=perf, reference_pool=items, **kw)


def counts(sb, **kw):
    skipped, summary = run(sb, **kw)
    return skipped, summary["generated"]


def manifest_path(sb):
    return sb.output_mod_dir / "generation_manifest.json"


# ---------- resume ----------

def test_pause_then_resume_finishes_and_stays_finished(speaker):
    seen = []
    assert counts(speaker, on_progress=lambda *a: seen.append(a), should_pause=lambda: len(seen) >= 6) == (0, 6)
    bank = next((speaker.output_mod_dir / "_voice_bank").rglob("*.wav"))
    before = bank.read_bytes()
    assert counts(speaker) == (6, 6)
    assert counts(speaker) == (12, 0)
    assert bank.read_bytes() == before


def test_editing_some_lines_leaves_the_rest_alone(speaker):
    run(speaker)
    speaker.rewrite_csv({v.stem: v.chinese_text + "改" for v in speaker.voices[:4]})
    mp._coverage_cache.clear()
    assert counts(speaker) == (8, 4)
    assert counts(speaker) == (12, 0)


def test_new_bank_samples_every_line_not_only_the_remaining_ones(speaker, monkeypatch):
    sizes = []
    real = mp.build_bank_from_files
    monkeypatch.setattr(mp, "build_bank_from_files", lambda clips, *a, **k: (sizes.append(len(clips)), real(clips, *a, **k))[1])
    items = work(speaker)
    mp.run_generation(items[:3], speaker.output_mod_dir, engine_name="mock", reference_pool=items)
    assert sizes == [12]


def test_picking_bank_clips_rebuilds_the_bank(speaker):
    run(speaker)
    bank = next((speaker.output_mod_dir / "_voice_bank").rglob("*.wav"))
    before = bank.read_bytes()
    store = VoiceProfileStore.load(speaker.output_mod_dir)
    store.set_profile("a.esp", "femaleeventoned", VoiceProfile(custom_bank_stems=[v.stem for v in speaker.voices[-2:]]))
    store.save()
    assert counts(speaker) == (0, 12)
    assert bank.read_bytes() != before
    assert counts(speaker) == (12, 0)


def test_entries_written_by_450_are_kept(speaker):
    run(speaker)
    data = json.loads(manifest_path(speaker).read_text("utf-8"))
    for entry in data["entries"].values():
        entry["params"]["inputs"].update(model="a" * 64, reference="b" * 64)
    manifest_path(speaker).write_text(json.dumps(data), "utf-8")
    assert counts(speaker) == (12, 0)


def test_model_identity_ignores_dates_and_location(tmp_path, monkeypatch):
    ids = []
    for place in ("one", "two"):
        weights = tmp_path / place / "index-tts" / "checkpoints"
        weights.mkdir(parents=True)
        (weights / "gpt.pth").write_bytes(b"weights")
        (tmp_path / place / "tts_engine.py").write_text(place)
        monkeypatch.setattr(director_perf, "ROOT", tmp_path / place)
        ids.append(director_perf.model_id("indextts2"))
        time.sleep(.02)
    assert ids[0] == ids[1]
    (weights / "gpt.pth").write_bytes(b"other weights")
    assert director_perf.model_id("indextts2") != ids[0]


@pytest.fixture
def voxcpm(monkeypatch):
    monkeypatch.setattr(mp, "create_engine", lambda *a, **k: tts_engine.MockEngine())
    monkeypatch.setattr(mp.speedlog, "model_id", lambda engine: engine)
    monkeypatch.setattr(mp.tuning, "gpu_memory", lambda: None)
    monkeypatch.setattr(mp, "_resolve_single_line_english", lambda *a, **k: None)


def test_batch_steps_do_not_replace_a_manual_take(speaker, voxcpm):
    perf = {"batch_steps": 6}
    run(speaker, engine="voxcpm", perf=perf)
    v = speaker.voices[2]
    mp.regenerate_single_file(
        stem=v.stem, voice_type=v.voice_type, plugin=v.plugin, new_text=v.chinese_text,
        source_path=speaker.root / "mods" / "ModA" / v.relative_path,
        output_mod_dir=speaker.output_mod_dir, engine_name="voxcpm")
    assert counts(speaker, engine="voxcpm", perf=perf) == (12, 0)


def test_recovery_packs_in_bounded_batches(speaker, monkeypatch):
    real = mp.run_runalip
    monkeypatch.setattr(mp, "run_runalip", lambda **k: 0)
    run(speaker)
    sizes = []
    monkeypatch.setattr(mp, "run_runalip", lambda csv_rows, **k: (sizes.append(len(csv_rows)), real(csv_rows, **k))[1])
    _, summary = run(speaker, lip_pack_batch_size=5)
    assert sizes == [5, 5, 2]
    assert summary["recovered"] == 12


# ---------- one failure stays one failure ----------

@pytest.mark.parametrize("fault", ["splice", "emotion", "decode"])
def test_bad_line_is_reported_and_the_rest_finish(speaker, monkeypatch, fault):
    v = speaker.voices[3]
    if fault == "splice":
        mp.save_splice_override(speaker.output_mod_dir, v.plugin, v.voice_type, v.stem, 99)
    elif fault == "emotion":
        da.save_json(speaker.output_mod_dir / "line_emotions.json", {f"a.esp/femaleeventoned/{v.stem}": "anger"})
    else:
        real = mp.convert_audio_to_wav

        def decode(src, *a, **k):
            if v.stem in str(src):
                raise FileNotFoundError("ffmpeg")
            return real(src, *a, **k)
        monkeypatch.setattr(mp, "convert_audio_to_wav", decode)
    _, summary = run(speaker)
    assert summary["generated"] == 11
    assert summary["skipped_error"] == 1
    assert [e["key"] for e in summary["errors"]] == [f"a.esp/femaleeventoned/{v.stem}"]


def two_workers(monkeypatch, engine):
    monkeypatch.setattr(mp, "create_engine", lambda *a, **k: engine())
    monkeypatch.setattr(mp.tuning, "gpu_memory", lambda: dict(
        uuid="test", name="test", total_mib=32000, free_mib=32000, used_mib=0))


def test_batch_survives_a_gpu_worker_that_cannot_start(speaker, voxcpm, monkeypatch):
    starts = []

    class Engine(tts_engine.MockEngine):
        def initialize(self):
            starts.append(self)
            if len(starts) == 2:
                raise RuntimeError("CUDA out of memory")
            super().initialize()

        def generate(self, *a, **k):
            time.sleep(.01)
            return super().generate(*a, **k)

    two_workers(monkeypatch, Engine)
    _, summary = run(speaker, engine="voxcpm", perf={"gpu_workers": 2})
    assert (summary["generated"], summary["skipped_error"]) == (12, 0)


def test_batch_stops_when_no_gpu_worker_starts(speaker, voxcpm, monkeypatch):
    class Engine(tts_engine.MockEngine):
        def initialize(self):
            raise RuntimeError("CUDA out of memory")

    two_workers(monkeypatch, Engine)
    with pytest.raises(RuntimeError, match="out of memory"):
        run(speaker, engine="voxcpm", perf={"gpu_workers": 2})


def test_gpu_worker_restarts_after_a_timeout(speaker, voxcpm, monkeypatch):
    hung = []

    class Engine(tts_engine.MockEngine):
        def generate(self, *a, **k):
            if not hung:
                hung.append(1)
                self._initialized = False  # SubprocessEngine stops its worker on timeout.
                return False
            return super().generate(*a, **k)

    two_workers(monkeypatch, Engine)
    _, summary = run(speaker, engine="voxcpm", perf={"gpu_workers": 2})
    assert (summary["generated"], summary["skipped_error"]) == (11, 1)


def test_studio_restarts_the_worker_after_a_timeout(tmp_path, stub_external_tools, mock_log, monkeypatch):
    class Engine(tts_engine.MockEngine):
        def generate(self, *a, output_path, **k):
            if "bad" in output_path:
                self._initialized = False
                return False
            return super().generate(*a, output_path=output_path, **k)

    engine = Engine()
    monkeypatch.setattr(mp, "_get_engine", lambda name: engine)
    ref = tmp_path / "ref.wav"
    write_sine_wav(ref, 3)
    lines = [voice_studio.StudioLine(n, "你好，旅行者。") for n in ("bad", "ok1", "ok2")]
    results = voice_studio.synthesize(voice_studio.StudioJob(
        lines, "T.esp", "Actor", reference=ref, output_dir=tmp_path / "out", engine_name="mock"))
    assert {r.file_name: r.ok for r in results} == {"bad": False, "ok1": True, "ok2": True}


# ---------- state files ----------

def test_damaged_state_files_stop_instead_of_being_wiped(tmp_path):
    for i in range(5):
        mp.save_text_override(tmp_path, f"s{i}", "t", plugin="p", voice_type="v")
    store = VoiceProfileStore(tmp_path / "voice_profiles.json")
    store.set_profile("p", "v", VoiceProfile())
    store.save()
    sel = UserSelections(tmp_path / "user_selections.json")
    sel.mark_skip("a")
    sel.save()
    utils.GenerationManifest(manifest_path=tmp_path / "manifest.json")
    (tmp_path / "manifest.json").write_text('{"entries": {', "utf-8")
    damaged = {}
    for name in (mp.TEXT_OVERRIDES_FILENAME, "voice_profiles.json", "user_selections.json"):
        path = tmp_path / name
        path.write_bytes(path.read_bytes()[:-5])
        damaged[path] = path.read_bytes()
    for action in (
        lambda: mp.save_text_override(tmp_path, "new", "t", plugin="p", voice_type="v"),
        lambda: VoiceProfileStore.load(tmp_path),
        lambda: UserSelections.load_or_create(tmp_path / "user_selections.json"),
        lambda: utils.GenerationManifest(manifest_path=tmp_path / "manifest.json"),
    ):
        with pytest.raises(utils.StateFileError):
            action()
    assert all(path.read_bytes() == raw for path, raw in damaged.items())


def test_manifest_writers_keep_each_others_entries(tmp_path):
    path = tmp_path / "m.json"
    batch, other = utils.GenerationManifest(path), utils.GenerationManifest(path)
    batch.record("p/v/a", "旧")
    batch.save()
    other.record("p/v/b", "新")
    other.save()
    batch.record("p/v/c", "丙")
    batch.forget("p/v/a")
    batch.save()
    assert set(utils.GenerationManifest(path)._entries) == {"p/v/b", "p/v/c"}

    def write(n):
        m = utils.GenerationManifest(path)
        m.record(f"p/v/t{n}", "并发")
        m.save()
    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(utils.GenerationManifest(path)._entries) == 10
    assert not path.with_suffix(".json.lock").exists()


def test_save_waits_for_a_short_reader(tmp_path):
    path = tmp_path / "x.json"
    da.save_json(path, {"a": 1})
    handle = path.open("rb")
    threading.Timer(.3, handle.close).start()
    da.save_json(path, {"a": 2})
    assert da.read_json(path) == {"a": 2}


def test_csv_sync_keeps_rows_with_unquoted_commas(tmp_path):
    special, white = tmp_path / "Special.csv", tmp_path / "Whitelist.csv"
    special.write_text("File Name,Voice Type,Plugin,Dialogue 1 - English\n"
                       "one,v,p,hello, there\ntwo,v,p,hi\n,,,note\n", "utf-8-sig")
    sel = UserSelections(tmp_path / "s.json")
    sel.mark_skip("three", voice_type="v", plugin="p")
    sync_selections_to_csv(sel, special, white)
    with special.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["File Name"] for r in rows] == ["one", "two", "", "three"]
    assert rows[0]["Dialogue 1 - English"] == "hello, there"
    assert rows[3]["State"] == "user"


def test_voice_library_keeps_entries_whose_audio_is_missing(tmp_path):
    src = tmp_path / "src.wav"
    write_sine_wav(src, 2)
    args = dict(designer_engine="mock", design_prompt="", anchor_text="")
    store = DesignedVoiceStore(tmp_path / "lib")
    store.register_from_wav(src_wav=src, name="a", voice_id="a", **args)
    (tmp_path / "lib" / "a.wav").rename(tmp_path / "away.wav")
    DesignedVoiceStore.load(tmp_path / "lib").register_from_wav(src_wav=src, name="b", voice_id="b", **args)
    (tmp_path / "away.wav").rename(tmp_path / "lib" / "a.wav")
    assert set(DesignedVoiceStore.load(tmp_path / "lib").voices) == {"a", "b"}
    with pytest.raises(ValueError):
        store.register_from_wav(src_wav=src, name="x", voice_id="../x", **args)


# ---------- web ----------

@pytest.mark.parametrize("host, origin, status", [
    ("127.0.0.1:5000", None, 200),
    ("localhost:5000", "http://localhost:5000", 200),
    ("192.168.1.5:5000", "http://192.168.1.5:5000", 200),
    ("127.0.0.1:5000", "https://evil.example", 403),
    ("127.0.0.1:5000", "http://127.0.0.1:8080", 403),
    ("127.0.0.1:5000", "null", 403),
    ("evil.example:5000", "http://evil.example:5000", 403),
    ("evil.example", None, 403),
])
def test_only_the_local_page_is_served(host, origin, status):
    headers = {"Host": host, **({"Origin": origin} if origin else {})}
    client = web_ui.app.test_client()
    for url in ("/", "/socket.io/?EIO=4&transport=polling"):
        assert client.get(url, headers=headers).status_code == status, url


@pytest.mark.parametrize("plugin", ["C:/outside", "..", "a/b", "a\\b"])
def test_delete_stays_inside_the_output_mod(tmp_path, plugin):
    with pytest.raises(ValueError):
        mp.delete_generated_voice(stem="x", voice_type="v", plugin=plugin, output_mod_dir=tmp_path,
                                  user_selections=UserSelections(tmp_path / "s.json"))


@pytest.fixture
def started(sandbox, monkeypatch):
    """Run `start_process` against stubs and collect what it was asked to do."""
    seen = {"events": []}
    items = work(sandbox)
    monkeypatch.setattr(web_ui.socketio, "emit", lambda name, data=None, **k: seen["events"].append((name, data)))
    monkeypatch.setattr(web_ui, "sync_selections_to_csv", lambda *a, **k: None)
    monkeypatch.setattr(web_ui, "_resolve_engine", lambda *a: "mock")
    monkeypatch.setattr(web_ui, "_load_config", lambda: {})
    monkeypatch.setitem(web_ui.app.config, "TESTING", True)

    def build(**kw):
        seen["build"] = kw
        return items

    def generate(**kw):
        seen["generate"] = kw
        kw["on_verified"](items[0].key)
        return dict(paused=True, skipped_error=0, generated=1)
    monkeypatch.setattr(web_ui, "build_work_list", build)
    monkeypatch.setattr(web_ui, "run_generation", generate)

    def start(**data):
        web_ui.on_start_process({"mo2_path": str(sandbox.root), **data})
        thread = web_ui._active_session.get("thread")
        if thread:
            thread.join(10)
        return seen
    seen["state"] = sandbox.output_mod_dir / "_session_state.json"
    yield start
    web_ui._active_session.update(state=None, thread=None, running=False, cancelled=False, pause_requested=False)


def test_resume_restores_every_selection(started):
    start = started
    chosen = dict(selected_vanilla_bsas=["Voices.bsa"], selected_bsa_mod_names=["B"],
                  selected_dbvo_mod_names=["D"], selected_fx_mod_names=["F"], csv_path="my.csv")
    seen = start(selected_mod_names=["ModA"], **chosen)
    assert seen["generate"]["reference_pool"]
    assert len(SessionState.load(seen["state"]).completed_files) == 1
    first = seen.pop("build")
    assert start(resume=True, selected_mod_names=[], csv_path="")["build"] == {
        **first, "user_selections": seen["build"]["user_selections"]}


def test_old_session_without_selections_is_kept(started, sandbox):
    path = sandbox.output_mod_dir / "_session_state.json"
    SessionState(path, SessionStatus.PAUSED, "generate", ["bsa.esp/v/lost"], [], ["ModA"], "now").save()
    seen = started(resume=True)
    assert "generate" not in seen
    assert seen["events"][-1][0] == "error"
    assert SessionState.load(path).work_list == ["bsa.esp/v/lost"]


def test_start_problems_reach_the_browser(started, monkeypatch):
    def broken(**kw):
        raise ValueError("missing ini")
    monkeypatch.setattr(web_ui, "build_work_list", broken)
    assert started(selected_mod_names=["ModA"])["events"] == [
        ("error", {"message": "missing ini", "recoverable": False})]


def test_engine_start_timeout_is_enforced(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text("import time; time.sleep(30)")

    class Engine(tts_engine._SubprocessJSONEngine):
        ready_timeout = 2
        generate = None

        def initialize(self):
            self._start_worker("")

    started_at = time.monotonic()
    with pytest.raises(RuntimeError, match="did not become ready"):
        # The venv launcher starts the real interpreter as a child, as in an installed engine.
        Engine(Path(sys.executable), script, tmp_path).initialize()
    assert time.monotonic() - started_at < 15
