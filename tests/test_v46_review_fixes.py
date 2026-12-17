"""4.6 issues found in review: undoing choices, subtitle priority, stale windows, exports, models."""
from __future__ import annotations

import csv
import struct
import zipfile
from pathlib import Path

import pytest

import director_perf
import download_models
import job_lock
import mo2_pipeline as mp
import model_files
import tts_engine
import voice_bank
import web_ui
from fixtures.sandbox import write_sine_wav
from mo2_integration import esp_parser
from mo2_integration.csv_sync import sync_selections_to_csv
from mo2_integration.session_state import SessionState, SessionStatus
from mo2_integration.user_selections import UserSelections
from test_director_review import preview, sample  # noqa: F401
from test_v451_hotfix import isolated_caches, run, speaker  # noqa: F401
from test_v46_reliability import batch, order, plugin_bytes  # noqa: F401

LINE = dict(voice_type="male", plugin="a.esp")


def put(folder, names, data=b"x"):
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)


# ---------- undoing a choice ----------

@pytest.mark.parametrize("note", ["manual", ""])
def test_undo_keeps_rows_typed_by_hand(tmp_path, note):
    special, white, path = tmp_path / "Special.csv", tmp_path / "White.csv", tmp_path / "sel.json"
    white.write_text(f"File Name,Voice Type,Plugin,Note\nline_1,male,a.esp,{note}\n", "utf-8-sig")
    special.write_text("File Name,Voice Type,Plugin,State\nline_2,male,a.esp,人工\nline_4,male,a.esp,\n", "utf-8-sig")
    before = white.read_text("utf-8-sig").split(), special.read_text("utf-8-sig").split()

    def step(change):
        sel = UserSelections.load_or_create(path)
        change(sel)
        sel.save()
        sync_selections_to_csv(sel, special, white)

    def choose(sel):
        sel.mark_force_generate("line_1", **LINE)
        sel.mark_force_generate("line_3", **LINE)
        for stem in ("line_2", "line_4", "line_5"):
            sel.mark_skip(stem, **LINE)

    def undo(sel):
        for n in range(1, 6):
            sel.clear(f"line_{n}", **LINE)
    step(choose)
    with special.open(encoding="utf-8-sig", newline="") as f:
        assert [r["State"] for r in csv.DictReader(f)] == ["user"] * 3
    assert "line_3" in white.read_text("utf-8-sig")
    step(lambda sel: None)  # an ordinary later sync must not forget what was there
    step(undo)
    assert (white.read_text("utf-8-sig").split(), special.read_text("utf-8-sig").split()) == before


def test_one_speaker_does_not_change_an_old_shared_entry(tmp_path):
    sel = UserSelections(tmp_path / "s.json")
    sel.mark_skip("line_1")
    sel.mark_force_generate("line_1", **LINE)
    assert sel.is_force_generated("line_1", **LINE) and not sel.is_skipped("line_1", **LINE)
    assert sel.is_skipped("line_1", voice_type="female", plugin="a.esp")


# ---------- subtitles ----------

def table(text):
    data = text.encode() + b"\0"
    return struct.pack("<IIIII", 1, len(data) + 4, 7, 0, len(data)) + data


@pytest.mark.parametrize("owner", ["Low", "Mid", "High", "overwrite"])
def test_subtitle_priority_does_not_depend_on_the_plugin_folder(order, owner):  # noqa: F811
    order.add(owner, "Base.esm", plugin_bytes(7, localized=True))
    for mod, text in (("High", "高位字幕"), ("Mid", "中位字幕"), ("Low", "低位字幕")):
        order.add(mod, "Strings/Base_chinese.ilstrings", table(text))
    assert order(["Base.esm"], []) == "高位字幕"
    order.add("overwrite", "Strings/Base_chinese.ilstrings", table("覆写字幕"))
    assert order() == "覆写字幕"


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("owner", ["High", "Low", "outside"])
def test_both_lookups_rank_archives_and_files(tmp_path, monkeypatch, indexed, owner):
    for name in ("High", "Low", "outside"):
        put(tmp_path / name, ["Skyrim - Interface.bsa", "Base.esm"])
        put(tmp_path / name, ["Strings/Base_chinese.ilstrings"], table(name + "散"))
    monkeypatch.setattr(esp_parser, "read_bsa_ilstrings",
                        lambda p: {"base_chinese.ilstrings": {7: p.parent.name + "包", 8: p.parent.name + "包"}})
    roots = [tmp_path / "High", tmp_path / "Low"]
    found, _ = esp_parser._find_strings_for_plugin(
        tmp_path / owner / "Base.esm", roots, root_index=esp_parser._StringsRootIndex(roots) if indexed else None)
    assert found == {7: "High散", 8: "High包"}


def test_swapping_two_mods_is_noticed(tmp_path):
    a, b, c, d = (tmp_path / n for n in "abcd")
    for root in (b, c):
        put(root, ["Strings/Base_chinese.ilstrings"])
    esp_parser._get_strings_root_index([a, b, c, d])
    index = esp_parser._get_strings_root_index([a, c, b, d])
    assert index.ilstrings_by_stem["base"][0].is_relative_to(c)


# ---------- pause, old windows ----------

def test_pause_between_recovery_packs(speaker, monkeypatch):  # noqa: F811
    real = mp.run_runalip
    monkeypatch.setattr(mp, "run_runalip", lambda **kw: 0)
    run(speaker)
    packs = []

    def trace(csv_rows, **kw):
        packs.append(len(csv_rows))
        return real(csv_rows, **kw)
    monkeypatch.setattr(mp, "run_runalip", trace)
    _, report = run(speaker, lip_pack_batch_size=5, should_pause=lambda: bool(packs))
    assert report["paused"] and packs == [5] and report["recovered"] == 5
    _, report = run(speaker, lip_pack_batch_size=5)
    assert packs == [5, 5, 2] and report["recovered"] == 7 and report["synthesized"] == 0


def test_old_window_cannot_stop_a_running_batch(batch, tmp_path):  # noqa: F811
    other = tmp_path / "other"
    old = other / "mods" / web_ui.OUTPUT_MOD_NAME / "_session_state.json"
    old.parent.mkdir(parents=True)
    SessionState(old, SessionStatus.PAUSED, "generate", ["a"], [], ["ModA"], "now").save()

    def discard():
        web_ui.on_cancel({"mo2_path": str(other)})
        web_ui.on_cancel({"mo2_path": batch.root.upper()})
        assert batch.state.exists()
    batch.generating = discard
    names = batch.start()
    assert names[-1] == "complete" and "job_running" in names
    assert not old.exists()


def test_page_start_does_not_leave_a_running_batch():
    js = (Path(web_ui.__file__).parent / "web_ui" / "app.js").read_text("utf-8")
    assert 'if (!state.processing) showStep("step-config");\n})();' in js.replace("\r\n", "\n")


# ---------- workshop and export ----------

def test_refused_request_leaves_the_reference_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(web_ui, "AUDITION_DIR", tmp_path)
    monkeypatch.setattr(voice_bank, "PROJECT_ROOT", tmp_path)
    ref = tmp_path / "studio_bank_MaleNord.wav"
    ref.write_bytes(b"in use")
    write_sine_wav(tmp_path / "new" / "take1.wav", seconds=3.5, freq=420)
    body = dict(plugin="A.esp", voice_type="MaleNord", lines_text="line01.wav\t你好世界", engine="mock",
                reference_path=str(tmp_path / "new"), output_dir=str(tmp_path / "out"))
    with job_lock.Job("新台词工坊"):
        assert web_ui.app.test_client().post("/api/studio/synthesize", json=body).status_code == 409
    assert ref.read_bytes() == b"in use"
    body["reference_path"] = str(tmp_path / "missing")
    assert web_ui.app.test_client().post("/api/studio/synthesize", json=body).status_code == 400
    assert not job_lock.running()


def test_export_leaves_out_files_replaced_after_approval(tmp_path, monkeypatch, sample):  # noqa: F811
    monkeypatch.setattr(web_ui, "PROJECT_ROOT", tmp_path)
    monkeypatch.setitem(web_ui.app.config, "TESTING", True)
    root, client, rows = str(sample.parent.parent), web_ui.app.test_client(), preview(sample)
    client.post("/api/director", json=dict(mo2_path=root, action="review", entries=[
        dict(key=r["key"], revision=r["revision"], review="approved") for r in rows]))
    collect, replaced = web_ui._collect_preview_items, []

    def then_replace(*args):
        result = collect(*args)
        for row in replaced:
            path = Path(row["fuz_path"])
            path.write_bytes(path.read_bytes() + b"new take")
        return result
    monkeypatch.setattr(web_ui, "_collect_preview_items", then_replace)

    def export():
        return client.post("/api/pack_archive", json=dict(mo2_path=root, approved_only=True, archive_name="s.zip"))
    reply = export().json
    assert reply["ok"] and reply["skipped_changed"] == []
    replaced.append(rows[0])
    reply = export().json
    assert reply["skipped_changed"] == [rows[0]["key"]]
    with zipfile.ZipFile(reply["archive_path"]) as z:
        names = [n for n in z.namelist() if n.endswith(".fuz")]
    assert len(names) == len(rows) - 1 and not any(Path(rows[0]["fuz_path"]).name in n for n in names)
    replaced[:] = rows[1:]
    assert export().status_code == 409


# ---------- models ----------

def test_indextts2_needs_its_helper_models(tmp_path, monkeypatch):
    monkeypatch.setattr(web_ui, "PROJECT_ROOT", tmp_path)
    ckpt = tmp_path / "index-tts" / "checkpoints"
    put(ckpt, model_files.INDEXTTS2)

    def ready():
        both = {download_models._is_present("indextts2", ckpt), web_ui._engine_status()["indextts2"]["weights"]}
        assert len(both) == 1
        return both.pop()
    for repo, names in model_files.INDEXTTS2_HUB.items():
        assert not ready()
        put(ckpt / "hf_cache" / repo / "snapshots" / "r", names)
    assert ready()


@pytest.fixture
def cosy(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(director_perf, "ROOT", tmp_path)
    monkeypatch.setattr(web_ui, "PROJECT_ROOT", tmp_path)
    return tmp_path / "cosyvoice"


def test_complete_cosyvoice_cache_beats_a_partial_folder(cosy):
    local = cosy / "checkpoints" / "Fun-CosyVoice3-0.5B"
    snapshot = cosy / "hf_cache" / "models--FunAudioLLM--Fun-CosyVoice3-0.5B-2512" / "snapshots" / "r"
    put(local, ["cosyvoice3.yaml"])
    assert not web_ui._engine_status()["cosyvoice3"]["weights"]
    put(snapshot, model_files.COSYVOICE3)
    assert tts_engine.CosyVoice3Engine(cosy)._extra_args[1] == str(snapshot)
    put(local, model_files.COSYVOICE3)
    assert tts_engine.CosyVoice3Engine(cosy)._extra_args[1] == str(local)


def test_cosyvoice_identity_follows_local_weights_but_upgrades_redo_nothing(cosy, monkeypatch):
    before_46 = "cosyvoice3:r1:" + director_perf.da.digest([])[:16]
    local = cosy / "checkpoints" / "Fun-CosyVoice3-0.5B"
    put(local, model_files.COSYVOICE3)
    monkeypatch.setattr(director_perf, "COSYVOICE3_RELEASE", [(n, 1) for n in ("flow.pt", "hift.pt", "llm.pt")])
    assert director_perf.model_id("cosyvoice3") == before_46
    put(local, ["llm.pt"], b"other weights")
    assert director_perf.model_id("cosyvoice3") != before_46


def test_flat_voxcpm_folder_is_not_reported_as_installed(cosy, tmp_path):
    put(tmp_path / "voxcpm" / "hf_cache", model_files.VOXCPM)
    assert not download_models._is_present("voxcpm", tmp_path / "voxcpm" / "hf_cache")
    assert not web_ui._engine_status()["voxcpm"]["weights"]
