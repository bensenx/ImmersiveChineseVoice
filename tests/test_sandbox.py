"""Sanity checks for the test harness itself.

If these fail, every other test in the suite is untrustworthy.
"""
from __future__ import annotations

from pathlib import Path

from mo2_pipeline import build_work_list


def _work(sandbox):
    return build_work_list(
        mo2_root=sandbox.root,
        csv_path=sandbox.csv_path,
        selected_mod_names=["ModA", "ModB"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )


def test_sandbox_yields_expected_work_list(sandbox):
    work = _work(sandbox)
    assert {w.stem for w in work} == sandbox.expected_stems
    assert len(work) == 7


def test_higher_priority_mod_wins_conflict(sandbox):
    """ModB is above ModA in modlist.txt, so its copy must be the reference."""
    work = _work(sandbox)
    conflict = next(w for w in work if w.stem == sandbox.conflict_stem)
    assert conflict.source_mod == sandbox.conflict_winner_mod
    # The reference audio must physically come out of ModB's folder, not just
    # be labelled as such.
    expected = sandbox.root / "mods" / "ModB" / conflict.relative_path
    assert Path(conflict.source_path) == expected


def test_underscore_prefixed_voice_type_preserved(sandbox):
    """Some mods ship voice types starting with '_' — it must survive verbatim
    (see CLAUDE.md, Runalip CSV requirements)."""
    work = _work(sandbox)
    assert any(w.voice_type == "_femaleuniqueonean" for w in work)


def test_mock_engine_writes_playable_wav(tmp_path, mock_log):
    from tts_engine import create_engine, read_mock_log
    import wave

    engine = create_engine("mock")
    engine.initialize()
    out = tmp_path / "out.wav"

    assert engine.generate(reference_audio="ref.wav", text="一二三四五", output_path=str(out))
    with wave.open(str(out)) as wf:
        assert wf.getnchannels() == 1
        assert wf.getnframes() > 0

    entries = read_mock_log(mock_log)
    assert len(entries) == 1
    assert entries[0]["stem"] == "out"
    assert entries[0]["text"] == "一二三四五"


def test_external_tool_stubs_write_expected_artifacts(tmp_path, stub_external_tools):
    import mo2_pipeline
    from fixtures.sandbox import write_sine_wav

    voice_root = tmp_path / "sound" / "voice"
    wav = voice_root / "a.esp" / "femaleeventoned" / "x.wav"
    write_sine_wav(wav)

    mo2_pipeline.run_runalip(
        csv_rows=[{"Plugin": "a.esp", "Voice Type": "femaleeventoned", "File Name": "x.wav"}],
        src_voice_root=str(voice_root),
        label="t",
    )
    assert wav.with_suffix(".lip").exists()

    fuz = tmp_path / "out" / "x.fuz"
    assert mo2_pipeline.process_single_file(
        wav_path=wav, output_path=fuz, lip_path=wav.with_suffix(".lip"), mode="fuz")
    assert fuz.exists()
    assert stub_external_tools["pack_calls"][0]["out"] == str(fuz)
