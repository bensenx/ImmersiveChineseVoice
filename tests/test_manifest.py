"""GenerationManifest behaviour.

The manifest decides what gets skipped on a re-run. Every bug it has had so far
showed up as either "regenerates everything" or "silently skips work the user
asked for", so both directions are pinned down here.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from utils import GenerationManifest


TEXT = "你最好离我远一点。"
KEY = GenerationManifest.make_key("a.esp", "femaleeventoned", "foo_0001_1")


@pytest.fixture
def artifact(tmp_path):
    """A stand-in for the generated .fuz/.wav that must exist on disk."""
    path = tmp_path / "foo_0001_1.fuz"
    path.write_bytes(b"FUZE")
    return path


@pytest.fixture
def manifest_path(tmp_path):
    return tmp_path / "generation_manifest.json"


def test_make_key_is_canonical_and_case_insensitive():
    assert GenerationManifest.make_key("A.esp", "FemaleEvenToned", "Foo_0001_1") == \
           GenerationManifest.make_key("a.esp", "femaleeventoned", "foo_0001_1")


def test_make_key_strips_extension():
    """Callers pass a stem in some places and a filename in others."""
    assert GenerationManifest.make_key("a.esp", "vt", "foo.wav") == \
           GenerationManifest.make_key("a.esp", "vt", "foo")


def test_unknown_entry_needs_generation(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    assert m.should_generate(KEY, TEXT, artifact) is True


def test_recorded_entry_is_skipped(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT)
    assert m.should_generate(KEY, TEXT, artifact) is False


def test_changed_text_triggers_regeneration(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT)
    assert m.should_generate(KEY, "完全不同的译文。", artifact) is True


def test_missing_artifact_triggers_regeneration(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT)
    artifact.unlink()
    assert m.should_generate(KEY, TEXT, artifact) is True


def test_missing_lip_triggers_regeneration(manifest_path, artifact, tmp_path):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT)
    assert m.should_generate(KEY, TEXT, artifact, lip_path=tmp_path / "nope.lip") is True


def test_survives_save_and_reload(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT, params={"engine": "voxcpm"})
    m.save()

    reloaded = GenerationManifest(manifest_path)
    assert reloaded.should_generate(KEY, TEXT, artifact, params={"engine": "voxcpm"}) is False


# -- generation parameters ------------------------------------------------

def test_engine_change_triggers_regeneration(manifest_path, artifact):
    """Switching engines must not be silently ignored — same text and a file on
    disk would otherwise look like 'already done'."""
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT, params={"engine": "voxcpm"})
    assert m.should_generate(KEY, TEXT, artifact, params={"engine": "indextts2"}) is True


def test_same_engine_still_skipped(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT, params={"engine": "voxcpm"})
    assert m.should_generate(KEY, TEXT, artifact, params={"engine": "voxcpm"}) is False


def test_float_param_jitter_does_not_trigger_regeneration(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT, params={"engine": "indextts2", "emo_alpha": 0.8})
    assert m.should_generate(
        KEY, TEXT, artifact, params={"engine": "indextts2", "emo_alpha": 0.8000000001}
    ) is False


def test_param_order_does_not_matter(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT, params={"engine": "indextts2", "ref_mode": "voice-bank"})
    assert m.should_generate(
        KEY, TEXT, artifact, params={"ref_mode": "voice-bank", "engine": "indextts2"}
    ) is False


def test_entry_without_params_is_not_invalidated(manifest_path, artifact):
    """Entries written before parameter tracking existed must keep counting as
    done, or upgrading the tool would force a full regeneration."""
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT)  # no params
    assert m.should_generate(KEY, TEXT, artifact, params={"engine": "voxcpm"}) is False


def test_caller_without_params_does_not_invalidate(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT, params={"engine": "voxcpm"})
    assert m.should_generate(KEY, TEXT, artifact, params=None) is False


# -- legacy (pre-upgrade) entries -----------------------------------------

def _write_legacy_manifest(path, stem, text):
    """Reproduce what the removed mark_generated() used to write: a bare stem
    key and a full sha1 under 'hash'."""
    path.write_text(json.dumps({"entries": {
        stem: {"hash": hashlib.sha1(text.encode("utf-8")).hexdigest()}
    }}), encoding="utf-8")


def test_legacy_entry_is_honoured(manifest_path, artifact):
    _write_legacy_manifest(manifest_path, "foo_0001_1", TEXT)
    m = GenerationManifest(manifest_path)
    assert m.should_generate(KEY, TEXT, artifact) is False


def test_legacy_entry_with_changed_text_regenerates(manifest_path, artifact):
    _write_legacy_manifest(manifest_path, "foo_0001_1", TEXT)
    m = GenerationManifest(manifest_path)
    assert m.should_generate(KEY, TEXT + "改了", artifact) is True


def test_legacy_entry_still_requires_artifact_on_disk(manifest_path, artifact):
    _write_legacy_manifest(manifest_path, "foo_0001_1", TEXT)
    artifact.unlink()
    m = GenerationManifest(manifest_path)
    assert m.should_generate(KEY, TEXT, artifact) is True


def test_legacy_and_canonical_keys_coexist(manifest_path, artifact):
    _write_legacy_manifest(manifest_path, "foo_0001_1", TEXT)
    m = GenerationManifest(manifest_path)
    other_key = GenerationManifest.make_key("b.esp", "maleeventoned", "bar_0002_1")
    m.record(other_key, "另一句话。")
    m.save()

    reloaded = GenerationManifest(manifest_path)
    assert reloaded.should_generate(KEY, TEXT, artifact) is False
    assert reloaded.should_generate(other_key, "另一句话。", artifact) is False


# -- forget ----------------------------------------------------------------

def test_forget_drops_canonical_entry(manifest_path, artifact):
    m = GenerationManifest(manifest_path)
    m.record(KEY, TEXT)
    assert m.forget(KEY) is True
    assert m.should_generate(KEY, TEXT, artifact) is True


def test_forget_also_drops_legacy_entry(manifest_path, artifact):
    _write_legacy_manifest(manifest_path, "foo_0001_1", TEXT)
    m = GenerationManifest(manifest_path)
    assert m.forget(KEY) is True
    assert m.should_generate(KEY, TEXT, artifact) is True


def test_forget_unknown_key_is_noop(manifest_path):
    m = GenerationManifest(manifest_path)
    assert m.forget(KEY) is False
