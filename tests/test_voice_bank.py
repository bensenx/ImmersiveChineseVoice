"""Voice bank selection rules.

The bank is what every line of a voice type will be cloned from, so a bad clip
getting in degrades thousands of files at once. These pin down the rejection
rules and the fallback that keeps sparse voice types working.
"""
from __future__ import annotations

import json

import pytest

import voice_bank
from voice_bank import (
    MAX_CLIP_SECONDS, MIN_CLIP_SECONDS, _formid, _score, _speech_bonus, _spread,
    build_voice_bank, list_source_clips, select_bank_clips,
)
from fixtures.sandbox import write_sine_wav


def _stats(duration=4.0, rms=2000, peak=12000):
    return {"duration": duration, "rms": rms, "peak": peak, "rate": 24000}


# -- clip scoring ----------------------------------------------------------

def test_clips_outside_the_duration_window_are_rejected():
    assert _score(_stats(duration=MIN_CLIP_SECONDS - 0.1), 3.5) is None
    assert _score(_stats(duration=MAX_CLIP_SECONDS + 0.1), 3.5) is None
    assert _score(_stats(duration=4.0), 3.5) is not None


def test_clipped_audio_is_rejected():
    """Distortion in the reference gets baked into every generated line."""
    assert _score(_stats(peak=32760), 3.5) is None


def test_near_silence_is_rejected():
    assert _score(_stats(rms=50), 3.5) is None


def test_clips_nearer_the_ideal_length_score_higher():
    assert _score(_stats(duration=3.5), 3.5) > _score(_stats(duration=7.0), 3.5)


def test_louder_clips_score_higher_at_equal_length():
    assert _score(_stats(rms=3000), 3.5) > _score(_stats(rms=800), 3.5)


# -- speech vs noise -------------------------------------------------------

def test_noise_filenames_are_demoted():
    """Level and duration cannot tell a groan from a sentence; the filename can."""
    assert _speech_bonus("dialoguege_commandedgroan_000d2c13_1") < 0
    assert _speech_bonus("dialoguege_paindeath_0001_1") < 0


def test_known_dialogue_is_promoted(monkeypatch):
    monkeypatch.setattr(voice_bank, "_ENGLISH_LOOKUP",
                        {"foo_0001_1": "I've been at Arnleif and Sons all my life."})
    assert _speech_bonus("foo_0001_1") > 0


def test_very_short_lines_are_demoted(monkeypatch):
    monkeypatch.setattr(voice_bank, "_ENGLISH_LOOKUP", {"foo_0001_1": "Hmm?"})
    assert _speech_bonus("foo_0001_1") < 0


def test_unknown_transcript_is_neutral(monkeypatch):
    """Lookup coverage is partial; a miss must not disqualify a clip."""
    monkeypatch.setattr(voice_bank, "_ENGLISH_LOOKUP", {})
    assert _speech_bonus("foo_0001_1") == 0.0


# -- helpers ---------------------------------------------------------------

def test_spread_samples_across_the_whole_list():
    """Consecutive voice files come from one quest scene and share a delivery."""
    picked = _spread(list(range(100)), 4)
    assert len(picked) == 4
    assert picked[0] < picked[1] < picked[2] < picked[3]
    assert picked[-1] > 50


def test_spread_returns_everything_when_under_the_limit():
    assert _spread([1, 2, 3], 10) == [1, 2, 3]


def test_formid_extracted_from_skyrim_filenames():
    from pathlib import Path
    assert _formid(Path("mg07_mg07tolfdirforcegreet_000130da_1.fuz")) == "000130da"
    assert _formid(Path("dialoguegeneric__00027e4f_2.fuz")) == "00027e4f"


def test_formid_falls_back_to_the_stem():
    from pathlib import Path
    assert _formid(Path("weird_name.fuz")) == "weird_name"


# -- bank construction -----------------------------------------------------

@pytest.fixture
def voice_dir(tmp_path):
    """A voice type with 8 usable clips of varying length."""
    folder = tmp_path / "test.esp" / "malebandit"
    for i in range(8):
        write_sine_wav(folder / f"quest{i:02d}__0000{i:04x}_1.wav",
                       seconds=3.0 + i * 0.2, freq=220)
    return tmp_path


def test_list_source_clips_finds_audio(voice_dir):
    assert len(list_source_clips(voice_dir, "test.esp", "malebandit")) == 8


def test_list_source_clips_on_missing_folder(voice_dir):
    assert list_source_clips(voice_dir, "test.esp", "nosuchtype") == []


def test_excluded_stems_never_enter_the_bank(voice_dir, tmp_path):
    """An experiment must not build a reference containing the lines it scores,
    and the pipeline must not leak a line's own audio into its speaker prompt."""
    excluded = {"quest00__00000000_1", "quest01__00000001_1"}
    chosen = select_bank_clips(voice_dir, "test.esp", "malebandit",
                               exclude=excluded, temp_dir=tmp_path / "tmp")
    assert chosen
    assert not {src.stem for src, _d, _s in chosen} & excluded


def test_bank_stays_within_the_prompt_budget(voice_dir, tmp_path):
    """IndexTTS2 truncates the speaker prompt at 15s; longer costs time and is
    thrown away."""
    chosen = select_bank_clips(voice_dir, "test.esp", "malebandit",
                               temp_dir=tmp_path / "tmp")
    assert sum(s["duration"] for _src, _d, s in chosen) <= voice_bank.TARGET_SECONDS + 1


def test_one_clip_per_formid(voice_dir, tmp_path):
    """A multi-part line must not dominate the reference."""
    chosen = select_bank_clips(voice_dir, "test.esp", "malebandit",
                               temp_dir=tmp_path / "tmp")
    formids = [_formid(src) for src, _d, _s in chosen]
    assert len(formids) == len(set(formids))


def test_build_voice_bank_writes_audio_and_metadata(voice_dir, tmp_path):
    cache = tmp_path / "cache"
    bank = build_voice_bank(voice_dir, "test.esp", "malebandit", cache_dir=cache)
    assert bank is not None and bank.exists()

    meta = json.loads(bank.with_suffix(".json").read_text(encoding="utf-8"))
    assert meta["voice_type"] == "malebandit"
    assert meta["n_clips"] >= voice_bank.MIN_CLIPS
    assert 0 < meta["audio_seconds"] <= voice_bank.TARGET_SECONDS + 1


def test_sparse_voice_type_falls_back(tmp_path):
    """A unique NPC with two lines cannot be described better by pooling, so
    callers must get None and keep using per-line references."""
    folder = tmp_path / "test.esp" / "femaleuniquerare"
    write_sine_wav(folder / "a__00000001_1.wav", seconds=3.0)
    write_sine_wav(folder / "b__00000002_1.wav", seconds=3.0)

    assert build_voice_bank(tmp_path, "test.esp", "femaleuniquerare",
                            cache_dir=tmp_path / "cache") is None


def test_unusable_clips_do_not_count_towards_the_minimum(tmp_path):
    """Four clips that are all too short is still not a usable bank."""
    folder = tmp_path / "test.esp" / "femaleuniquerare"
    for i in range(4):
        write_sine_wav(folder / f"a__0000000{i}_1.wav", seconds=0.6)

    assert build_voice_bank(tmp_path, "test.esp", "femaleuniquerare",
                            cache_dir=tmp_path / "cache") is None


def test_bank_is_reused_when_inputs_are_unchanged(voice_dir, tmp_path):
    cache = tmp_path / "cache"
    first = build_voice_bank(voice_dir, "test.esp", "malebandit", cache_dir=cache)
    mtime = first.stat().st_mtime

    second = build_voice_bank(voice_dir, "test.esp", "malebandit", cache_dir=cache)

    assert second == first
    assert second.stat().st_mtime == mtime


def test_changing_the_exclusion_set_rebuilds_the_bank(voice_dir, tmp_path):
    """Otherwise an experiment would silently score against a stale reference
    that still contains its test lines."""
    cache = tmp_path / "cache"
    build_voice_bank(voice_dir, "test.esp", "malebandit", cache_dir=cache)
    meta_path = (cache / "test.esp" / "malebandit.json")
    before = json.loads(meta_path.read_text(encoding="utf-8"))

    build_voice_bank(voice_dir, "test.esp", "malebandit", cache_dir=cache,
                     exclude={c.rsplit(".", 1)[0] for c in before["clips"][:2]})
    after = json.loads(meta_path.read_text(encoding="utf-8"))

    assert after["key"] != before["key"]
    assert set(after["clips"]) != set(before["clips"])
