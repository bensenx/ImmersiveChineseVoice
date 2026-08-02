"""Recovery from a hard crash mid-generation.

Before this change the manifest was written once, after the loop, and the WAV
working tree was packed only at the end. A process killed at file 9000 lost
every one of those 9000 files and re-synthesised them all on restart.
"""
from __future__ import annotations

import pytest

from mo2_pipeline import build_work_list, filter_completed, run_generation, working_wav_path
from tts_engine import read_mock_log


pytestmark = pytest.mark.usefixtures("stub_external_tools")

CRASH_AT = 4  # engine raises while handling the 4th file


def work_for(sandbox):
    return build_work_list(
        mo2_root=sandbox.root,
        csv_path=sandbox.csv_path,
        selected_mod_names=["ModA", "ModB"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )


def crash_run(sandbox, monkeypatch):
    """Run until the mock engine blows up, mimicking a kill -9."""
    monkeypatch.setenv("CVP_MOCK_CRASH_AT", str(CRASH_AT))
    with pytest.raises(RuntimeError, match="simulated crash"):
        run_generation(
            work_list=work_for(sandbox),
            output_mod_dir=sandbox.output_mod_dir,
            engine_name="mock",
        )
    monkeypatch.delenv("CVP_MOCK_CRASH_AT")


def resume_run(sandbox):
    todo, skipped = filter_completed(work_for(sandbox), sandbox.output_mod_dir,
                                     engine_name="mock")
    summary = run_generation(
        work_list=todo,
        output_mod_dir=sandbox.output_mod_dir,
        engine_name="mock",
    )
    summary["skipped_before_run"] = skipped
    return summary


def test_crash_leaves_unpacked_wavs(sandbox, mock_log, monkeypatch):
    """Precondition for the recovery test: the crash really does strand audio."""
    crash_run(sandbox, monkeypatch)

    work = work_for(sandbox)
    stranded = [it for it in work
                if working_wav_path(sandbox.output_mod_dir, it).exists()]
    assert len(stranded) == CRASH_AT - 1
    assert not any(sandbox.fuz_path(sandbox.voice(it.stem)).exists() for it in stranded)


def test_manifest_survives_the_crash(sandbox, mock_log, monkeypatch):
    """The finally-block flush must persist progress made before the crash."""
    crash_run(sandbox, monkeypatch)
    manifest_file = sandbox.output_mod_dir / "generation_manifest.json"
    assert manifest_file.exists()
    assert manifest_file.stat().st_size > 0


def test_resume_recovers_stranded_wavs_without_re_synthesising(sandbox, mock_log, monkeypatch):
    """The whole point: audio already paid for gets packed, not regenerated."""
    crash_run(sandbox, monkeypatch)
    calls_before = len(read_mock_log(mock_log))

    summary = resume_run(sandbox)

    assert summary["recovered"] == CRASH_AT - 1
    # Only the files that never made it through TTS were synthesised again.
    new_calls = len(read_mock_log(mock_log)) - calls_before
    assert new_calls == 7 - (CRASH_AT - 1)


def test_resume_completes_the_whole_work_list(sandbox, mock_log, monkeypatch):
    crash_run(sandbox, monkeypatch)
    resume_run(sandbox)

    for voice in sandbox.voices:
        assert sandbox.fuz_path(voice).exists(), f"missing {voice.stem}"
    assert not (sandbox.output_mod_dir / "_wav").exists()


def test_third_run_after_recovery_is_a_noop(sandbox, mock_log, monkeypatch):
    crash_run(sandbox, monkeypatch)
    resume_run(sandbox)
    calls = len(read_mock_log(mock_log))
    mtimes = sandbox.fuz_mtimes()

    summary = resume_run(sandbox)

    assert summary["generated"] == 0
    assert summary["skipped_before_run"] == 7
    assert len(read_mock_log(mock_log)) == calls
    assert sandbox.fuz_mtimes() == mtimes


def test_truncated_wav_is_regenerated_not_packed(sandbox, mock_log, monkeypatch):
    """A WAV cut short by the kill can't be packed; it must fall through to TTS
    rather than being recorded as done."""
    crash_run(sandbox, monkeypatch)

    work = work_for(sandbox)
    stranded = next(it for it in work
                    if working_wav_path(sandbox.output_mod_dir, it).exists())
    working_wav_path(sandbox.output_mod_dir, stranded).write_bytes(b"")  # corrupt it
    calls_before = len(read_mock_log(mock_log))

    summary = resume_run(sandbox)

    # One fewer file was salvageable, so one more had to go through TTS again.
    assert summary["recovered"] == CRASH_AT - 2
    synthesised = [c["stem"] for c in read_mock_log(mock_log)[calls_before:]]
    assert stranded.stem in synthesised
    assert sandbox.fuz_path(sandbox.voice(stranded.stem)).exists()
