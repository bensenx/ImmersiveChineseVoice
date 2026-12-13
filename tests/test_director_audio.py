from pathlib import Path

import numpy as np
import pytest

import director_audio as audio
import mo2_pipeline as pipe
from tts_engine import read_mock_log
from voice_profiles import VoiceProfileStore


def work(sb):
    return pipe.build_work_list(mo2_root=sb.root, csv_path=sb.csv_path,
                                selected_mod_names=["ModA", "ModB"],
                                selected_vanilla_bsas=[], selected_bsa_mod_names=[],
                                apply_legacy_filter=False)


def test_ending_requires_actual_repetition():
    for source, heard in (("你在这啊，好狗狗", "你在这儿啊好狗狗"),
                          ("这颗星最后会消失", "这颗心里最后会消失"),
                          ("你会看到的，呵哈哈", "你会看到的哈哈哈哈")):
        assert "repeated_ending" not in audio.compare_script(source, heard)["asr_flags"]
    assert "repeated_ending" in audio.compare_script("他们来了", "他们来了来了")["asr_flags"]
    assert "asr_loop" in audio.compare_script("凡人，拿着钉锤", "凡人" + "书"*10)["asr_flags"]
    row = dict(spoken_text="你在这啊好狗狗", asr_text="你在这儿啊好狗狗",
               flags=["long_tail", "repeated_ending"], asr_flags=["repeated_ending"],
               suspicion_score=62)
    audio.refresh_ending(row)
    audio.refresh_ending(row)
    assert row["flags"] == ["long_tail"] and row["suspicion_score"] == 5


def test_qa_script_and_timing():
    result = audio.compare_script("是时候让我之光彩重现天际了。", "是時候讓我之光才重現天境是時", ["天际"])
    assert {"asr_mismatch", "name_check:天际", "repeated_ending"} <= set(result["asr_flags"])
    assert audio.compare_script("我还在", "我还在")["asr_flags"] == []
    assert "possible_omission" in audio.compare_script("我还在这里", "我还")["asr_flags"]
    samples = np.r_[np.zeros(800), np.ones(500)*10000, np.zeros(1400),
                    np.ones(300)*12000, np.zeros(900)]
    stats = audio.timing(samples, 1000)
    assert stats["gaps"] == [[1.3, 2.7]]
    assert {m["reason"] for m in stats["marks"]} == {"late_onset", "long_pause", "long_tail"}


@pytest.mark.parametrize("failure", ["lip", "encoder", "bad_fuz"])
def test_stale_output_is_not_success_and_retry_is_lossless(
        sandbox, mock_log, stub_external_tools, monkeypatch, failure):
    out = sandbox.output_mod_dir
    item = work(sandbox)[0]
    pipe.run_generation([item], out, engine_name="mock")
    installed = pipe.output_fuz_path(out, item)
    original = installed.read_bytes()
    item.chinese_text = "新的台词，需要换个口型。"
    with monkeypatch.context() as m:
        if failure == "lip":
            m.setattr(pipe, "run_runalip", lambda **kw: 0)
        elif failure == "encoder":
            m.setattr(pipe, "process_single_file", lambda **kw: False)
        else:
            def invalid(**kw):
                Path(kw["output_path"]).write_bytes(b"FUZE" + bytes(12))
                return True
            m.setattr(pipe, "process_single_file", invalid)
        result = pipe.run_generation([item], out, engine_name="mock", lip_pack_batch_size=1)
    assert result["generated"] == 0 and result["pack_failed"] == [item.key]
    assert installed.read_bytes() == original
    assert pipe.filter_completed([item], out, engine_name="mock")[1] == 0
    assert pipe.run_generation([item], out, engine_name="mock")["recovered"] == 1
    assert len(read_mock_log(mock_log)) == 2
    assert pipe.filter_completed([item], out, engine_name="mock")[1] == 1


def test_all_qa_before_ranking_and_matched_pronunciation(
        sandbox, stub_external_tools, monkeypatch, mock_log):
    out = sandbox.output_mod_dir
    items = work(sandbox)[:2]
    items[0].chinese_text = "天际"
    profile = VoiceProfileStore.load(out)
    profile.pronunciation_overrides["天际"] = "雪漫"
    profile.save()
    seen = []

    class Recognizer:
        def __init__(self, _):
            pass

        def transcribe(self, path, pre, suffix):
            seen.append((pre, suffix))
            return "雪漫"

        def close(self):
            seen.append("closed")

    monkeypatch.setattr(audio, "LocalASR", Recognizer)
    assert pipe.run_generation(items, out, engine_name="mock")["generated"] == 2
    assert any(r["Dialogue 2"] == "xue man" for r in stub_external_tools["runalip_calls"][0]["rows"])
    assert any(r["text"] == "雪漫" for r in read_mock_log(mock_log))
    pipe.save_splice_override(out, items[0].plugin, items[0].voice_type, items[0].stem, .12)
    rows = pipe.inspect_output_qa(out, transcribe=True, limit=1)
    assert len(rows) == 1 and len(seen) == 3
    assert (.12, 0) in seen and seen[-1] == "closed"
    profile.pronunciation_overrides["天际"] = "白漫"
    profile.save()
    assert pipe.filter_completed(items, out, engine_name="mock")[0] == items[:1]
