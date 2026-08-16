"""Generating voice files for lines that have no original recording.

The pipeline's usual safety net does not exist here: there is no source audio
to fall back on and no CSV that vouched for the filename, so a typo becomes a
silent no-op in game. These pin down the input validation and the contract with
Runalip and the FUZ packer.
"""
from __future__ import annotations

import wave

import pytest

import voice_studio
from voice_studio import (
    StudioJob, StudioLine, parse_line_table, reference_from_recordings, synthesize,
)
from fixtures.sandbox import write_sine_wav


# -- input parsing ---------------------------------------------------------

def test_tab_separated_rows_are_parsed():
    lines, errors = parse_line_table(
        "myquest__000a1b2c_1\tHello there, friend.\n"
        "myquest__000a1b2d_1\tWatch yourself.\n")
    assert not errors
    assert [ln.stem for ln in lines] == ["myquest__000a1b2c_1", "myquest__000a1b2d_1"]
    assert lines[0].text == "Hello there, friend."


def test_commas_in_dialogue_survive_a_tab_separated_row():
    """Splitting on the comma would cut the line in half and voice a fragment."""
    lines, _ = parse_line_table("a__0001_1\tWell, well, well. Look who it is.")
    assert lines[0].text == "Well, well, well. Look who it is."


def test_comma_separated_rows_are_accepted_when_there_is_no_tab():
    lines, errors = parse_line_table('a__0001_1,"你好，旅行者。"')
    assert not errors
    assert lines[0].text == "你好，旅行者。"


def test_extension_is_optional():
    lines, _ = parse_line_table("a__0001_1.fuz\t台词")
    assert lines[0].stem == "a__0001_1"


def test_blank_and_comment_rows_are_ignored():
    lines, errors = parse_line_table("\n# a note\na__0001_1\t台词\n")
    assert len(lines) == 1 and not errors


def test_a_row_without_a_separator_is_reported_not_dropped():
    lines, errors = parse_line_table("just some text with no filename")
    assert not lines and len(errors) == 1


def test_duplicate_filenames_are_reported():
    """Two lines cannot share a filename; the second would overwrite the first
    and the author would hear the wrong take with no error anywhere."""
    _lines, errors = parse_line_table("a__0001_1\t第一句\na__0001_1\t第二句")
    assert any("重复" in e for e in errors)


@pytest.mark.parametrize("name", ["has space_0001_1", "sound/voice/a_0001_1", "中文名_1"])
def test_filenames_the_game_cannot_resolve_are_rejected(name):
    assert StudioLine(name, "台词").problem()


def test_empty_text_is_rejected():
    assert StudioLine("a__0001_1", "   ").problem()


# -- reference building ----------------------------------------------------

def test_reference_can_be_built_from_a_folder_of_recordings(tmp_path):
    takes = tmp_path / "takes"
    for i in range(4):
        write_sine_wav(takes / f"take{i}.wav", seconds=3.0 + i * 0.3, freq=180)

    bank = reference_from_recordings([takes], tmp_path / "custom.wav")

    assert bank is not None and bank.exists()


def test_a_single_long_recording_is_enough(tmp_path):
    """Refusing a lone usable take would refuse the whole request."""
    write_sine_wav(tmp_path / "only.wav", seconds=6.0, freq=180)
    assert reference_from_recordings([tmp_path / "only.wav"],
                                     tmp_path / "custom.wav") is not None


def test_unusable_recordings_do_not_produce_a_reference(tmp_path):
    takes = tmp_path / "takes"
    for i in range(3):
        write_sine_wav(takes / f"take{i}.wav", seconds=0.4, freq=180)
    assert reference_from_recordings([takes], tmp_path / "custom.wav") is None


def test_missing_folder_yields_no_reference(tmp_path):
    assert reference_from_recordings([tmp_path / "nope"], tmp_path / "c.wav") is None


# -- generation ------------------------------------------------------------

@pytest.fixture
def job(tmp_path, mock_log):
    write_sine_wav(tmp_path / "ref.wav", seconds=6.0, freq=180)
    return StudioJob(
        lines=[StudioLine("mynpc__000a1b2c_1", "你好，旅行者。"),
               StudioLine("mynpc__000a1b2d_1", "小心点。")],
        plugin="MyMod.esp",
        voice_type="MaleNordCustom",
        reference=tmp_path / "ref.wav",
        output_dir=tmp_path / "out",
        engine_name="mock",
    )


def test_generated_files_land_where_skyrim_looks(job, stub_external_tools):
    results = synthesize(job)

    assert all(r.ok for r in results)
    expected = (job.output_dir / "sound" / "voice" / "MyMod.esp"
                / "MaleNordCustom" / "mynpc__000a1b2c_1.fuz")
    assert expected.exists()
    assert {r.fuz for r in results} == {expected, expected.with_name("mynpc__000a1b2d_1.fuz")}


def test_runalip_gets_pinyin_and_a_wav_extension(job, stub_external_tools):
    """Both are silent-failure modes: Chinese characters or a bare stem make
    Runalip write nothing at all, with no error (CLAUDE.md → Runalip CSV)."""
    synthesize(job)

    rows = stub_external_tools["runalip_calls"][0]["rows"]
    assert [r["File Name"] for r in rows] == ["mynpc__000a1b2c_1.wav",
                                              "mynpc__000a1b2d_1.wav"]
    assert rows[0]["Dialogue 2"] == "ni hao  lv xing zhe"
    assert all(c.isascii() for c in rows[0]["Dialogue 2"])


def test_runalip_is_given_the_voice_root_not_a_plugin_folder(job, stub_external_tools):
    """A plugin sub-folder produces .../voice/MyMod.esp/MyMod.esp/... and every
    entry fails to resolve."""
    synthesize(job)

    root = stub_external_tools["runalip_calls"][0]["src_voice_root"]
    assert root.replace("\\", "/").endswith("sound/voice")


def test_latin_text_reaches_runalip_unchanged(tmp_path, mock_log, stub_external_tools):
    """FaceFX lip-syncs from phonemes, and English is already phonetic here —
    so an English-speaking mod author gets working lip-sync from the same path."""
    write_sine_wav(tmp_path / "ref.wav", seconds=6.0, freq=180)
    synthesize(StudioJob(
        lines=[StudioLine("a__0001_1", "Hello there, traveler.")],
        plugin="MyMod.esp", voice_type="MaleNordCustom",
        reference=tmp_path / "ref.wav", output_dir=tmp_path / "out",
        engine_name="mock"))

    assert (stub_external_tools["runalip_calls"][0]["rows"][0]["Dialogue 2"]
            == "Hello there traveler")


def test_one_runalip_call_covers_the_batch(job, stub_external_tools):
    synthesize(job)
    assert len(stub_external_tools["runalip_calls"]) == 1


def test_a_bad_line_does_not_cost_the_author_the_good_ones(job, stub_external_tools):
    job.lines.insert(0, StudioLine("bad name!", "这句文件名有问题"))

    results = synthesize(job)

    assert sum(r.ok for r in results) == 2
    assert [r.error for r in results if not r.ok] and not results[0].ok


def test_a_missing_lip_is_reported_rather_than_packed(job, monkeypatch,
                                                      stub_external_tools):
    """Packing without lip data yields a FUZ whose NPC stares blankly — worse
    than a visible failure, because nothing looks wrong until it is in game."""
    monkeypatch.setattr(voice_studio, "run_runalip", lambda **kw: 0)

    results = synthesize(job)

    assert not any(r.ok for r in results)
    assert all("lip" in (r.error or "").lower() or "口型" in (r.error or "")
               for r in results)


def test_engine_is_called_once_per_line(job, stub_external_tools, mock_log):
    from tts_engine import read_mock_log

    synthesize(job)

    calls = read_mock_log(mock_log)
    assert len(calls) == 2
    assert {c["text"] for c in calls} == {"你好，旅行者。", "小心点。"}
    assert all(c["reference_audio"].endswith("ref.wav") for c in calls)


def test_results_are_recorded_in_the_manifest(job, stub_external_tools):
    from utils import GenerationManifest

    synthesize(job)

    manifest = GenerationManifest(manifest_path=job.output_dir / "generation_manifest.json")
    key = GenerationManifest.make_key("MyMod.esp", "MaleNordCustom", "mynpc__000a1b2c_1")
    assert not manifest.should_generate(
        key, "你好，旅行者。",
        job.output_dir / "sound" / "voice" / "MyMod.esp" / "MaleNordCustom"
        / "mynpc__000a1b2c_1.fuz",
        params={"engine": "mock", "source": "voice_studio", "reference": "ref.wav"})


def test_a_missing_reference_fails_loudly(job):
    job.reference = job.reference.with_name("gone.wav")
    with pytest.raises(FileNotFoundError):
        synthesize(job)


def test_preview_writes_audio(tmp_path, mock_log):
    write_sine_wav(tmp_path / "ref.wav", seconds=6.0, freq=180)

    ok = voice_studio.preview("试听一下", tmp_path / "ref.wav",
                              tmp_path / "preview.wav", engine_name="mock")

    assert ok
    with wave.open(str(tmp_path / "preview.wav")) as wf:
        assert wf.getnframes() > 0
