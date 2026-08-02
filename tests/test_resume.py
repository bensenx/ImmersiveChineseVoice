"""End-to-end resume behaviour through the real run_generation().

The reported bug: "a.esp finished generating, but after a restart it overwrites
a.esp's voices and generates them all over again." The Web UI rebuilt its work
list from scratch on every start and nothing ever consulted the manifest.

Every assertion here reads either the MockEngine call log (what actually got
synthesised) or the .fuz mtimes (what actually got overwritten), so a
regression cannot hide behind a plausible-looking summary dict.
"""
from __future__ import annotations

import pytest

import mo2_pipeline
from mo2_pipeline import build_work_list, filter_completed, run_generation
from tts_engine import read_mock_log


pytestmark = pytest.mark.usefixtures("stub_external_tools")


def work_for(sandbox):
    return build_work_list(
        mo2_root=sandbox.root,
        csv_path=sandbox.csv_path,
        selected_mod_names=["ModA", "ModB"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )


def run(sandbox, engine="mock", work=None):
    """One full pass the way web_ui drives it: filter, then generate."""
    work = work_for(sandbox) if work is None else work
    todo, skipped = filter_completed(work, sandbox.output_mod_dir, engine_name=engine)
    summary = run_generation(
        work_list=todo,
        output_mod_dir=sandbox.output_mod_dir,
        engine_name=engine,
    )
    summary["skipped_before_run"] = skipped
    return summary


def test_first_run_generates_everything(sandbox, mock_log):
    summary = run(sandbox)
    assert summary["generated"] == 7
    assert summary["skipped_before_run"] == 0
    assert len(read_mock_log(mock_log)) == 7
    for voice in sandbox.voices:
        assert sandbox.fuz_path(voice).exists()


def test_second_run_generates_nothing(sandbox, mock_log):
    """The actual reported bug. A completed run must be a no-op on restart."""
    run(sandbox)
    calls_after_first = len(read_mock_log(mock_log))

    summary = run(sandbox)

    assert summary["generated"] == 0
    assert summary["skipped_before_run"] == 7
    # The engine was not asked to synthesise anything at all.
    assert len(read_mock_log(mock_log)) == calls_after_first


def test_second_run_does_not_overwrite_existing_fuz(sandbox, mock_log):
    """'It overwrites a.esp's voices' — assert on mtimes, not on counters."""
    run(sandbox)
    before = sandbox.fuz_mtimes()
    assert len(before) == 7

    run(sandbox)

    assert sandbox.fuz_mtimes() == before


def test_working_wav_tree_removed_after_clean_run(sandbox, mock_log):
    run(sandbox)
    assert not (sandbox.output_mod_dir / "_wav").exists()


def test_edited_translation_regenerates_only_that_file(sandbox, mock_log):
    run(sandbox)
    baseline = len(read_mock_log(mock_log))
    target = sandbox.voices[0].stem

    sandbox.rewrite_csv({target: "这是一句全新的译文。"})
    mo2_pipeline._coverage_cache.clear()  # CSV changed on disk

    summary = run(sandbox)

    assert summary["generated"] == 1
    new_calls = read_mock_log(mock_log)[baseline:]
    assert [c["stem"] for c in new_calls] == [target]


def test_switching_engine_regenerates_everything(sandbox, mock_log):
    """Same text, output present — without parameter tracking this would look
    'already done' and switching engines would silently do nothing."""
    run(sandbox, engine="mock")
    baseline = len(read_mock_log(mock_log))

    todo, skipped = filter_completed(work_for(sandbox), sandbox.output_mod_dir,
                                     engine_name="indextts2")

    assert skipped == 0
    assert len(todo) == 7
    assert len(read_mock_log(mock_log)) == baseline  # filtering alone runs nothing


def test_pause_keeps_wav_tree_for_resume(sandbox, mock_log):
    """Paused runs must not delete the working tree — the audio in it has
    already been paid for."""
    calls = {"n": 0}

    def should_pause():
        # Pause after the third file has been handed to the engine.
        return calls["n"] >= 3

    def on_progress(*_args):
        calls["n"] += 1

    summary = run_generation(
        work_list=work_for(sandbox),
        output_mod_dir=sandbox.output_mod_dir,
        on_progress=on_progress,
        should_pause=should_pause,
        engine_name="mock",
    )

    assert summary["paused"] is True
    assert summary["generated"] == 3
    assert (sandbox.output_mod_dir / "_wav").exists()


def test_resume_after_pause_only_does_the_remainder(sandbox, mock_log):
    calls = {"n": 0}
    run_generation(
        work_list=work_for(sandbox),
        output_mod_dir=sandbox.output_mod_dir,
        on_progress=lambda *_: calls.__setitem__("n", calls["n"] + 1),
        should_pause=lambda: calls["n"] >= 3,
        engine_name="mock",
    )
    done_first = len(read_mock_log(mock_log))
    assert done_first == 3

    summary = run(sandbox)

    assert summary["skipped_before_run"] == 3
    assert summary["generated"] == 4
    assert len(read_mock_log(mock_log)) == 7
    for voice in sandbox.voices:
        assert sandbox.fuz_path(voice).exists()
