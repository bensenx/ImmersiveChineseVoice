"""Metric maths in scripts/eval_audio.py.

These are the functions that decide whether a change to the TTS pipeline gets
adopted, so they get pinned down. No ASR model and no GPU involved — the heavy
parts (Transcriber, SpeakerEmbedder) are exercised by the real runs.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from eval_audio import (  # noqa: E402
    char_error_rate, cosine, edit_distance, items_from_comparison,
    mean_pairwise_cosine, normalize_text, summarize, syllable_error_rate,
)


# -- text normalisation ----------------------------------------------------

def test_punctuation_is_ignored():
    """ASR never reproduces the source punctuation; scoring it would drown the
    signal we care about."""
    assert normalize_text("你还活着！你拿到手了？") == normalize_text("你还活着,你拿到手了?")


def test_whitespace_and_case_ignored():
    assert normalize_text("Hello 世界") == normalize_text("hello世界")


def test_normalisation_keeps_digits():
    assert normalize_text("给我 50 金币。") == "给我50金币"


# -- CER -------------------------------------------------------------------

def test_perfect_transcription_scores_zero():
    assert char_error_rate("你还活着！你拿到手了？", "你还活着,你拿到手了?") == 0.0


def test_single_wrong_character():
    assert char_error_rate("你好世界", "你好世届") == pytest.approx(0.25)


def test_dropped_characters_are_penalised():
    assert char_error_rate("你好世界", "你好") == pytest.approx(0.5)


def test_hallucinated_extra_speech_is_penalised():
    assert char_error_rate("你好", "你好世界") == pytest.approx(1.0)


def test_empty_reference_is_unscorable():
    """A line with no scorable characters must not report a fake 0.0."""
    assert char_error_rate("！？。", "随便说点什么") is None


def test_empty_hypothesis_scores_one():
    """Silent output — the most important failure to catch."""
    assert char_error_rate("你好世界", "") == pytest.approx(1.0)


def test_edit_distance_basics():
    assert edit_distance("abc", "abc") == 0
    assert edit_distance("abc", "abd") == 1
    assert edit_distance("", "abc") == 3


def test_edit_distance_works_on_token_lists():
    """SER scores pinyin syllables, not characters."""
    assert edit_distance(["bie", "peng"], ["bie", "peng"]) == 0
    assert edit_distance(["bie", "peng"], ["bie", "pong"]) == 1


# -- SER (pronunciation) ---------------------------------------------------

def test_traditional_characters_do_not_count_as_errors():
    """Whisper emits traditional forms unpredictably. This exact case scored
    CER 0.40 on audio that was perfectly correct, which nearly led to fp16
    being blamed for a quality regression it did not cause."""
    assert syllable_error_rate("别碰那条狗！", "別碰那條狗") == 0.0
    assert char_error_rate("别碰那条狗！", "別碰那條狗") > 0.3


def test_homophone_substitution_is_not_a_pronunciation_error():
    """The synthesiser said the right sound; which character the ASR chose to
    write it with is not evidence about the audio."""
    assert syllable_error_rate("他在那里", "他在哪里") == 0.0


def test_wrong_sound_is_a_pronunciation_error():
    ser = syllable_error_rate("别碰那条狗", "别碰那条猫")
    assert ser is not None and ser > 0


def test_dropped_syllables_are_penalised():
    assert syllable_error_rate("你好世界", "你好") == pytest.approx(0.5)


def test_empty_hypothesis_scores_one():
    """Silence — the failure that matters most."""
    assert syllable_error_rate("你好世界", "") == pytest.approx(1.0)


def test_ser_of_unscorable_reference_is_none():
    assert syllable_error_rate("", "随便说点什么") is None


# -- cosine / consistency --------------------------------------------------

def test_cosine_of_identical_vectors_is_one():
    assert cosine([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)


def test_cosine_ignores_magnitude():
    assert cosine([1.0, 0.0], [5.0, 0.0]) == pytest.approx(1.0)


def test_cosine_of_orthogonal_vectors_is_zero():
    assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


def test_cosine_handles_missing_and_zero_vectors():
    assert cosine(None, [1.0]) is None
    assert cosine([0.0, 0.0], [1.0, 1.0]) is None


def test_consistency_needs_at_least_two_clips():
    """One sample says nothing about whether a voice is stable."""
    assert mean_pairwise_cosine([[1.0, 0.0]]) is None
    assert mean_pairwise_cosine([]) is None


def test_identical_clips_are_perfectly_consistent():
    vec = [0.3, 0.7, -0.2]
    assert mean_pairwise_cosine([vec, vec, vec]) == pytest.approx(1.0)


def test_varied_clips_score_lower_than_identical_ones():
    """The comparison the voice-bank decision rests on."""
    stable = mean_pairwise_cosine([[1.0, 0.0], [0.99, 0.01], [1.0, 0.02]])
    drifting = mean_pairwise_cosine([[1.0, 0.0], [0.0, 1.0], [-1.0, 0.5]])
    assert stable > drifting


def test_consistency_skips_missing_embeddings():
    assert mean_pairwise_cosine([[1.0, 0.0], None, [1.0, 0.0]]) == pytest.approx(1.0)


# -- summary ---------------------------------------------------------------

def _item(label, group, cer, emb, sim=None, ratio=None, ser=None):
    return {
        "label": label, "group": group, "_embedding": emb,
        "metrics": {"cer": cer, "ser": cer if ser is None else ser,
                    "timbre_similarity": sim, "duration_ratio": ratio},
    }


def test_summary_groups_by_label():
    summary = summarize([
        _item("a", "g1", 0.1, [1.0, 0.0]),
        _item("a", "g1", 0.3, [1.0, 0.0]),
        _item("b", "g1", 0.0, [1.0, 0.0]),
    ])
    assert summary["a"]["n"] == 2
    assert summary["a"]["cer_mean"] == pytest.approx(0.2)
    assert summary["a"]["ser_mean"] == pytest.approx(0.2)
    assert summary["a"]["ser_max"] == pytest.approx(0.3)
    assert summary["b"]["cer_mean"] == pytest.approx(0.0)


def test_consistency_is_computed_per_voice_type_not_pooled():
    """Pooling across voice types would measure how different the speakers are,
    not how stable each one is."""
    summary = summarize([
        _item("a", "vt1", 0.0, [1.0, 0.0]),
        _item("a", "vt1", 0.0, [1.0, 0.0]),
        _item("a", "vt2", 0.0, [0.0, 1.0]),
        _item("a", "vt2", 0.0, [0.0, 1.0]),
    ])
    # Each voice type is internally identical, so consistency is 1.0 despite
    # the two groups being orthogonal to each other.
    assert summary["a"]["timbre_consistency_mean"] == pytest.approx(1.0)
    assert set(summary["a"]["timbre_consistency_by_group"]) == {"vt1", "vt2"}


def test_summary_counts_failed_items(tmp_path):
    items = [_item("a", "g", 0.1, [1.0, 0.0])]
    items.append({"label": "a", "group": "g", "metrics": {"error": "generated file missing"}})
    summary = summarize(items)
    assert summary["a"]["n"] == 2
    assert summary["a"]["n_failed"] == 1
    assert summary["a"]["cer_mean"] == pytest.approx(0.1)


def test_all_metrics_none_yields_none_not_zero():
    """A skipped metric must read as 'not measured', never as a perfect score."""
    summary = summarize([_item("a", "g", None, None)])
    assert summary["a"]["cer_mean"] is None
    assert summary["a"]["ser_mean"] is None
    assert summary["a"]["ser_max"] is None
    assert summary["a"]["timbre_similarity_mean"] is None


# -- comparison adapter ----------------------------------------------------

def test_items_from_comparison_pairs_samples_with_outputs(tmp_path):
    import json

    refs = tmp_path / "_refs"
    refs.mkdir()
    (refs / "00_ref.wav").write_bytes(b"")
    (tmp_path / "results.json").write_text(json.dumps({
        "samples": [
            {"filename": "a_0001_1", "text": "第一句", "plugin": "skyrim.esm",
             "voice_type": "maleoldkindly"},
            {"filename": "b_0002_1", "text": "第二句", "plugin": "skyrim.esm",
             "voice_type": "maleoldkindly"},
        ],
        "results": {"eng": [
            {"index": 0, "success": True, "output_path": "/out/00.wav"},
            {"index": 1, "success": False, "output_path": "/out/01.wav"},
        ]},
    }), encoding="utf-8")

    items = items_from_comparison(tmp_path)

    # The failed generation is dropped rather than scored as silence.
    assert len(items) == 1
    assert items[0]["text"] == "第一句"
    assert items[0]["group"] == "skyrim.esm/maleoldkindly"
    assert items[0]["reference"].endswith("00_ref.wav")


def test_items_from_comparison_tolerates_missing_reference(tmp_path):
    import json

    (tmp_path / "results.json").write_text(json.dumps({
        "samples": [{"filename": "a", "text": "话", "plugin": "p", "voice_type": "v"}],
        "results": {"eng": [{"index": 0, "success": True, "output_path": "/out/00.wav"}]},
    }), encoding="utf-8")

    items = items_from_comparison(tmp_path)
    assert items[0]["reference"] is None
