from pathlib import Path

import pytest
import director_review as dr
import mo2_pipeline as pipe
import web_ui
from test_director_audio import work


@pytest.fixture()
def sample(tmp_path, sandbox, mock_log, stub_external_tools, monkeypatch):
    monkeypatch.setattr(dr, "LIBRARY", tmp_path / "library")
    out = sandbox.output_mod_dir
    assert pipe.run_generation(work(sandbox)[:2], out, engine_name="mock")["generated"] == 2
    return out


def preview(out):
    return web_ui._collect_preview_items(out.parent.parent, "")["items"]


def test_versioned_batch_and_restore(sample):
    rows = preview(sample)
    keys = [r["key"] for r in rows]
    entries = [dict(key=r["key"], revision=r["revision"], review="rework",
                    draft=dict(text="我很抱歉。", prefix=.1, tail=0, style="")) for r in rows]
    before = {r["key"]: Path(r["fuz_path"]).read_bytes() for r in rows}
    result = dr.perform(sample, dict(action="candidate", entries=entries, count=2), "mock")
    assert not result["errors"] and result["completed"] == keys
    for r in preview(sample):
        assert len(r["takes"]) == 2 and r["review"] == "rework"
        assert Path(r["fuz_path"]).read_bytes() == before[r["key"]]
    key = keys[0]
    msg = dict(action="switch", entries=[dict(entries[0], take=preview(sample)[0]["takes"][0]["id"])])
    assert not dr.perform(sample, msg, "mock")["errors"]
    installed = next(r for r in preview(sample) if r["key"] == key)
    assert installed["style_override"] == "" and installed["splice_prefix_sec"] == .1
    assert installed["chinese_text"] == "我很抱歉。"
    assert installed["review"] == "pending"
    assert dr.perform(sample, msg, "mock")["errors"]  # stale browser tab
    previous = next(t for t in installed["takes"] if t["kind"] == "history")
    msg["entries"][0].update(take=previous["id"], revision=installed["revision"])
    assert not dr.perform(sample, msg, "mock")["errors"]
    restored = next(r for r in preview(sample) if r["key"] == key)
    assert restored["style_override"] is None and not restored["splice_prefix_sec"]
    assert restored["chinese_text"] == rows[0]["chinese_text"]
    assert Path(restored["fuz_path"]).read_bytes() == before[key]


def test_http_review_and_qa(sample, monkeypatch):
    monkeypatch.setattr(web_ui, "_resolve_engine", lambda: "mock")
    monkeypatch.setitem(web_ui.app.config, "TESTING", True)
    client = web_ui.app.test_client()
    root = str(sample.parent.parent)
    row = preview(sample)[0]
    body = dict(mo2_path=root, action="review",
                entries=[dict(key=row["key"], revision=row["revision"], review="approved")])
    assert client.post("/api/director", json=body).json["completed"] == [row["key"]]
    assert preview(sample)[0]["review"] == "approved"
    body.update(action="analyse")
    assert client.post("/api/director", json=body).json["analysed"] == 1
    assert "timing" in next(r for r in preview(sample) if r["key"] == row["key"])
    response = client.get("/api/qa", query_string=dict(mo2_path=root, limit=1, offset=1)).json
    assert response["total"] == 2 and len(response["items"]) == 1
    Path(row["fuz_path"]).write_bytes(b"changed")
    assert next(r for r in preview(sample) if r["key"] == row["key"])["review"] == "pending"
