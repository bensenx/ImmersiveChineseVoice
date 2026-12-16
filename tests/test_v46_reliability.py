"""4.6: plugin load order, fresh scans, clearing skips, one job at a time, pause and cancel."""
from __future__ import annotations

import csv
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import director_audio as da
import director_review as review
import icv_ctl
import job_lock
import mo2_pipeline as mp
import model_files
import tts_engine
import web_ui
from fixtures.sandbox import write_sine_wav
from mo2_integration.csv_sync import sync_selections_to_csv
from mo2_integration.mo2_config import MO2Config
from mo2_integration.session_state import SessionState, SessionStatus
from mo2_integration.user_selections import SelectionReason, UserSelections

ROOT = Path(__file__).resolve().parent.parent


# ---------- plugin load order ----------

def sub(tag, data):
    return tag + struct.pack("<H", len(data)) + data


def record(tag, data, fid=0, flags=0):
    return struct.pack("<4sIIIIHH", tag, len(data), flags, fid, 0, 0, 44) + data


def group(label, kind, body):
    return struct.pack("<4sI4siII", b"GRUP", 24 + len(body), label, kind, 0, 0) + body


def plugin_bytes(text, masters=(), localized=False):
    """One INFO with FormID 0x800 owned by the first master, or by the plugin itself."""
    header = b"".join(sub(b"MAST", m.encode() + b"\0") + sub(b"DATA", bytes(8)) for m in masters)
    nam1 = struct.pack("<I", text) if localized else text.encode() + b"\0"
    info = record(b"INFO", sub(b"TRDT", bytes(12) + b"\1" + bytes(11)) + sub(b"NAM1", nam1), 0x800)
    topics = record(b"DIAL", sub(b"EDID", b"Topic\0"), 0x801) + group(struct.pack("<I", 0x801), 7, info)
    return record(b"TES4", header, flags=0x80 if localized else 0) + group(b"DIAL", 0, topics)


LINE = Path("Sound/Voice/Base.esm/MaleNord/topic__00000800_1.fuz")


@pytest.fixture
def order(tmp_path):
    """Mods listed from highest to lowest MO2 priority."""
    root = tmp_path / "mo2"
    profile = root / "profiles" / "P"
    profile.mkdir(parents=True)
    (root / "game" / "Data").mkdir(parents=True)
    (root / "ModOrganizer.ini").write_text(
        f"[General]\ngamePath=@ByteArray({root / 'game'})\nselected_profile=@ByteArray(P)\n", "utf-8")
    mods = []

    def add(mod, name, data):
        path = (root / "overwrite" if mod == "overwrite" else root / "mods" / mod) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mod not in (*mods, "overwrite"):
            mods.append(mod)
        (profile / "modlist.txt").write_text("".join(f"+{m}\n" for m in mods), "utf-8")

    def text(loadorder=None, plugins=None):
        mp.refresh_scans()
        for name, lines in (("loadorder.txt", loadorder), ("plugins.txt", plugins)):
            if lines is not None:
                (profile / name).write_text("# MO2\n" + "\n".join(lines) + "\n", "utf-8")
        config = MO2Config.load(root)
        found, _ = mp.resolve_coverage_index(
            config, None, mp.get_scan_all_mods_cached(config), [LINE], include_english_fallback=False)
        return found.get_chinese(LINE.stem, plugin="base.esm", voice_type="malenord")

    add("High", "Patch.esp", plugin_bytes("高位模组补丁", ["Base.esm"]))
    add("Mid", "Late.esp", plugin_bytes("最后加载", ["Base.esm"]))
    add("Low", "Base.esm", plugin_bytes("原始台词"))
    text.add, text.profile, text.root = add, profile, root
    return text


def test_load_order_beats_mod_order(order):
    assert order(["Base.esm", "Patch.esp", "Late.esp"], ["*Patch.esp", "*Late.esp"]) == "最后加载"
    assert order(["Base.esm", "Late.esp", "Patch.esp"]) == "高位模组补丁"


def test_inactive_plugin_only_fills_gaps(order):
    full = ["Base.esm", "Patch.esp", "Late.esp"]
    assert order(full, ["*Patch.esp", "Late.esp"]) == "高位模组补丁"
    (order.root / "mods" / "Low" / "Base.esm").write_bytes(plugin_bytes("English only"))
    assert order(full, ["Patch.esp", "Late.esp"]) == "高位模组补丁"


def test_only_the_winning_copy_of_a_plugin_ranks(order):
    order.add("Lowest", "Late.esp", plugin_bytes("被覆盖的旧副本", ["Base.esm"]))
    assert order(["Base.esm", "Patch.esp", "Late.esp"], ["*Patch.esp", "*Late.esp"]) == "最后加载"
    order.add("overwrite", "Late.esp", plugin_bytes("覆写目录", ["Base.esm"]))
    assert order() == "覆写目录"


def test_without_load_order_files_the_mod_order_is_used(order):
    assert order() == "高位模组补丁"


def test_plugins_txt_in_windows_code_page(order):
    (order.profile / "loadorder.txt").write_text("Base.esm\n汉化.esp\n停用.esp\n", "utf-8")
    raw = "*汉化.esp\n停用.esp\n".encode("gb18030")
    (order.profile / "plugins.txt").write_bytes(raw)
    names = MO2Config.load(order.root).load_plugin_order()
    assert names[0] == "base.esm"
    if raw.decode("mbcs", errors="replace").startswith("*汉化"):
        assert names == ["base.esm", "汉化.esp"]


def test_highest_priority_strings_file_wins(order):
    def table(text):
        data = text.encode() + b"\0"
        return struct.pack("<IIII", 1, len(data) + 4, 7, 0) + struct.pack("<I", len(data)) + data
    order.add("Low", "Base.esm", plugin_bytes(7, localized=True))
    for mod, text in (("High", "高位字幕"), ("Mid", "中位字幕"), ("Low", "低位字幕")):
        order.add(mod, "Strings/Base_chinese.ilstrings", table(text))
    assert order(["Base.esm"], []) == "高位字幕"


# ---------- scanning ----------

def test_scan_sees_files_added_to_an_enabled_mod(sandbox):
    def total():
        return sum(m["voice_count"] for m in
                   web_ui._build_scan_payload(sandbox.root, sandbox.csv_path)["loose_audio_mods"])
    before = total()
    write_sine_wav(sandbox.root / "mods" / "ModA" / "sound/voice/a.esp/femaleeventoned/new__00000fff_1.wav")
    assert total() == before + 1


# ---------- clearing skips ----------

KEYS = [dict(stem="line_1", voice_type=vt, plugin="a.esp") for vt in ("male", "female")]


def test_cleared_skip_survives_reload(tmp_path):
    path = tmp_path / "sel.json"
    sel = UserSelections(path)
    sel.mark_skip(**KEYS[0])
    sel.clear(**KEYS[0])
    sel.save()
    assert not UserSelections.load_or_create(path).is_skipped(**KEYS[0])


def test_clearing_one_speaker_keeps_an_old_shared_skip(tmp_path):
    path = tmp_path / "sel.json"
    sel = UserSelections(path)
    sel.mark_skip("line_1")
    sel.clear(**KEYS[0])
    sel.save()
    sel = UserSelections.load_or_create(path)
    assert not sel.is_skipped(**KEYS[0]) and not sel.is_skipped("a.esp/male/line_1")
    assert sel.is_skipped(**KEYS[1])
    sel.mark_skip(**KEYS[0])
    assert sel.is_skipped(**KEYS[0])


def test_csv_sync_takes_back_only_its_own_rows(tmp_path):
    special, white = tmp_path / "Special.csv", tmp_path / "White.csv"
    special.write_text("State,Plugin,File Name,Voice Type,Dialogue 1 - English\n"
                       ",a.esp,line_1,female,嗯……\nuser,b.esp,mine,male,\n", "utf-8-sig")
    white.write_text("File Name,Voice Type,Plugin\nkeep,male,b.esp\n", "utf-8-sig")

    def rows(path):
        with path.open(encoding="utf-8-sig", newline="") as f:
            return {(r["File Name"], r["Voice Type"]): r for r in csv.DictReader(f)}
    sel = UserSelections(tmp_path / "sel.json")
    for key in KEYS:
        sel.mark_skip(**key)
    sel.mark_force_generate("forced", voice_type="male", plugin="a.esp")
    sync_selections_to_csv(sel, special, white)
    assert len(rows(special)) == 3 and len(rows(white)) == 2

    for key in KEYS:
        sel.clear(**key)
    sel.clear("forced", voice_type="male", plugin="a.esp")
    sync_selections_to_csv(sel, special, white)
    assert set(rows(special)) == {("line_1", "female"), ("mine", "male")}
    assert rows(special)["line_1", "female"]["State"] == ""
    assert set(rows(white)) == {("keep", "male")}


# ---------- one job at a time ----------

def test_second_job_names_the_first():
    with job_lock.Job("批量配音"):
        assert job_lock.running() == "批量配音"
        with pytest.raises(job_lock.JobBusy, match="批量配音"):
            job_lock.Job("试音")
    with job_lock.Job("试音"):
        pass


@pytest.mark.skipif(os.name != "nt", reason="Windows file lock")
def test_other_process_is_seen_and_a_crash_frees_the_lock(tmp_path):
    code = (f"import sys,time,pathlib; sys.path.insert(0,{str(ROOT)!r}); import job_lock\n"
            f"job_lock.PATH=pathlib.Path({str(job_lock.PATH)!r})\n"
            "j=job_lock.Job('命令行任务'); print('ready',flush=True); time.sleep(60)")
    other = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "ready"
        with pytest.raises(job_lock.JobBusy, match="命令行任务"):
            job_lock.Job("批量配音")
    finally:
        # The venv launcher runs Python as a child, so end both.
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(other.pid)], capture_output=True)
        other.wait(10)
    for _ in range(50):
        try:
            job_lock.Job("批量配音").release()
            return
        except job_lock.JobBusy:
            time.sleep(.1)
    pytest.fail("lock was not released")


def test_command_line_reports_busy(capsys, monkeypatch):
    monkeypatch.setitem(icv_ctl._HANDLERS, "generate", lambda a: pytest.fail("ran anyway"))
    with job_lock.Job("批量配音"):
        assert icv_ctl.main(["generate", "--mo2", "x"]) == 1
    assert "批量配音" in capsys.readouterr().out


@pytest.mark.parametrize("url,body", [
    ("/api/audition", dict(mo2_path="x", source_path="y", text="z")),
    ("/api/voice_design/cast", {}),
    ("/api/qa/repair_lips", dict(mo2_path="x")),
])
def test_web_requests_report_busy(url, body):
    with job_lock.Job("批量配音"):
        reply = web_ui.app.test_client().post(url, json=body)
    assert reply.status_code == 409 and "批量配音" in reply.get_json()["message"]
    assert not job_lock.running()


# ---------- pause, cancel, reload ----------

@pytest.fixture
def batch(sandbox, monkeypatch):
    """Drive the real handlers. `building` and `generating` run in the middle of each stage."""
    class Batch:
        events, state = [], sandbox.output_mod_dir / "_session_state.json"
        building = generating = staticmethod(lambda: None)
        root = str(sandbox.root)

        def start(self, **data):
            web_ui.on_start_process({"mo2_path": self.root, "selected_mod_names": ["ModA"], **data})
            thread = web_ui._active_session["thread"]
            if thread:
                thread.join(10)
            return [name for name, _ in self.events]
    b = Batch()
    b.events = []
    items = mp.build_work_list(sandbox.root, sandbox.csv_path, ["ModA"], [], [], apply_legacy_filter=False)
    monkeypatch.setattr(web_ui.socketio, "emit", lambda *a, **k: b.events.append(a))
    monkeypatch.setattr(web_ui, "sync_selections_to_csv", lambda *a, **k: None)
    monkeypatch.setattr(web_ui, "_resolve_engine", lambda *a: "mock")
    monkeypatch.setattr(web_ui, "_load_config", lambda: {})
    monkeypatch.setitem(web_ui.app.config, "TESTING", True)
    monkeypatch.setitem(web_ui._active_session, "thread", None)

    def build(**kw):
        b.building()
        return items

    def generate(**kw):
        b.generating()
        kw["on_phase_change"]("generate")
        return dict(paused=kw["should_pause"](), skipped_error=0, generated=0, verified_keys=[])
    monkeypatch.setattr(web_ui, "build_work_list", build)
    monkeypatch.setattr(web_ui, "run_generation", generate)
    yield b
    web_ui._active_session.update(state=None, thread=None, running=False, cancelled=False, pause_requested=False)


def test_pause_while_the_list_is_being_built_counts(batch):
    batch.building = web_ui.on_pause
    assert batch.start()[-1] == "paused"
    assert SessionState.load(batch.state).status == SessionStatus.PAUSED


@pytest.mark.parametrize("stage", ["building", "generating"])
def test_cancel_leaves_no_progress_file(batch, stage):
    setattr(batch, stage, web_ui.on_cancel)
    assert batch.start()[-1] == "cancelled"
    assert not batch.state.exists()
    assert not job_lock.running()


def test_discarding_old_progress_after_a_restart(batch):
    SessionState(batch.state, SessionStatus.PAUSED, "generate", ["a"], [], ["ModA"], "now").save()
    web_ui.on_cancel({"mo2_path": batch.root})
    assert not batch.state.exists()


def test_second_start_is_refused_and_reload_finds_the_batch(batch):
    def again():
        web_ui.on_start_process({"mo2_path": batch.root})
        web_ui.on_check_resume({"mo2_path": batch.root})
    batch.generating = again
    names = batch.start()
    assert names.count("error") == 1 and "job_running" in names and names[-1] == "complete"


def test_next_job_can_start_when_the_result_arrives(batch, monkeypatch):
    busy = []
    monkeypatch.setattr(web_ui.socketio, "emit", lambda name, *a: busy.append((name, job_lock.running())))
    batch.start()
    assert busy[-1] == ("complete", "")


def test_clear_verdict_reaches_the_saved_file(batch, sandbox):
    path = sandbox.output_mod_dir / "user_selections.json"
    sel = UserSelections.load_or_create(path)
    sel.mark_skip(**KEYS[0], reason=SelectionReason.USER)
    sel.save()
    batch.start(per_file_selections={"a.esp/male/line_1": "clear"})
    assert not UserSelections.load_or_create(path).is_skipped(**KEYS[0])


# ---------- review, downloads, caches ----------

def test_review_finds_one_line_without_listing_the_mod(tmp_path, monkeypatch):
    voice = tmp_path / "sound" / "voice"
    target = voice / "A.esp" / "MaleNord" / "Line_1.fuz"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    assert mp.installed_files(voice, {"a.esp/malenord/line_1"}) == [target]
    assert mp.installed_files(voice, {"a.esp/malenord/gone"}) is None
    assert mp.installed_files(voice, {"../../x"}) is None
    monkeypatch.setattr(Path, "glob", lambda *a: pytest.fail("listed the whole mod"))
    assert list(review._index(tmp_path, {"a.esp/malenord/line_1"})) == ["a.esp/malenord/line_1"]


def test_partial_model_is_not_installed(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    repo = "models--openbmb--VoxCPM2"
    rev = tmp_path / "cache" / repo / "snapshots" / "r"
    rev.mkdir(parents=True)
    for name in model_files.VOXCPM:
        assert tts_engine.resolve_hf_snapshot(tmp_path / "cache", repo)[0] is None
        (rev / name).write_bytes(b"x")
    assert tts_engine.resolve_hf_snapshot(tmp_path / "cache", repo)[0] == rev


def test_cache_drops_the_oldest_files_first(tmp_path):
    for n in range(5):
        path = tmp_path / str(n) / "a.wav"
        path.parent.mkdir()
        path.write_bytes(bytes(100))
        os.utime(path, (n, n))
    assert da.trim_folder(tmp_path, 250) == 300
    assert sorted(p.parent.name for p in tmp_path.rglob("*.wav")) == ["3", "4"]
    assert da.trim_folder(tmp_path, 250) == 0
