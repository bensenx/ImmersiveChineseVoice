"""Config persistence and engine-availability reporting.

Two silent failures live here:
  * POST /api/config used to replace the whole file, so the front-end (which
    posts four fields) wiped installed_engines written by the installer.
  * /api/engines checked only for a venv, so an engine whose weights had never
    finished downloading was offered in the dropdown and then hung for the
    worker's 600s ready timeout.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import model_files
import web_ui


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A Flask test client with config and every model-cache root under tmp_path.

    The home cache must be redirected too: engine detection falls back to
    ~/.cache/huggingface, and on a developer machine that contains real
    weights, which would make "not installed" assertions pass vacuously.
    """
    monkeypatch.setattr(web_ui, "WEB_CONFIG_PATH", tmp_path / "web_config.json")
    monkeypatch.setattr(web_ui, "PROJECT_ROOT", tmp_path / "project")
    (tmp_path / "project").mkdir()

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf_home"))

    web_ui.app.config["TESTING"] = True
    with web_ui.app.test_client() as c:
        yield c


def read_config(tmp_path):
    return json.loads((tmp_path / "web_config.json").read_text(encoding="utf-8"))


# -- config merge ---------------------------------------------------------

def test_partial_post_preserves_other_keys(client, tmp_path):
    (tmp_path / "web_config.json").write_text(json.dumps({
        "installed_engines": ["voxcpm", "indextts2"],
        "tts_engine": "indextts2",
    }), encoding="utf-8")

    # Exactly what web_ui/app.js saveConfig() sends — note: no installed_engines.
    client.post("/api/config", json={
        "mo2_path": "G:/MO2", "csv_path": "G:/x.csv",
        "tts_engine": "indextts2", "language": "zh",
    })

    cfg = read_config(tmp_path)
    assert cfg["installed_engines"] == ["voxcpm", "indextts2"]
    assert cfg["mo2_path"] == "G:/MO2"


def test_unknown_keys_are_rejected(client, tmp_path):
    client.post("/api/config", json={"mo2_path": "G:/MO2", "evil": "x"})
    assert "evil" not in read_config(tmp_path)


def test_post_updates_existing_value(client, tmp_path):
    client.post("/api/config", json={"tts_engine": "voxcpm"})
    client.post("/api/config", json={"tts_engine": "fish"})
    assert read_config(tmp_path)["tts_engine"] == "fish"


# -- engine availability ---------------------------------------------------

def _install_engine(root, name, *, with_model=True):
    """Fake an engine install: venv always, weights optionally."""
    layout = {
        "indextts2": ("index-tts", "checkpoints"),
        "voxcpm": ("voxcpm", "hf_cache/hub/models--openbmb--VoxCPM2/snapshots/rev1"),
        "cosyvoice3": (
            "cosyvoice",
            "hf_cache/hub/models--FunAudioLLM--Fun-CosyVoice3-0.5B-2512/snapshots/rev1",
        ),
        "qwen": ("qwen-tts",
                 "hf_cache/hub/models--Qwen--Qwen3-TTS-12Hz-1.7B-Base/snapshots/rev1"),
        "fish": ("fish-speech", "checkpoints/s2-pro"),
    }
    folder, model_rel = layout[name]
    venv = root / folder / ".venv" / "Scripts" / "python.exe"
    venv.parent.mkdir(parents=True, exist_ok=True)
    venv.write_text("")
    if with_model:
        _write_weights(root / folder / model_rel, {
            "indextts2": model_files.INDEXTTS2, "voxcpm": model_files.VOXCPM,
            "cosyvoice3": model_files.COSYVOICE3, "qwen": model_files.QWEN,
        }.get(name, ("model.pth",)))
        if name == "indextts2":
            for repo, names in model_files.INDEXTTS2_HUB.items():
                _write_weights(root / folder / model_rel / "hf_cache" / repo / "snapshots" / "rev1", names)


def _write_weights(folder, names):
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"x")


def test_nothing_installed_reports_all_unavailable(client):
    assert not any(client.get("/api/engines").get_json().values())


@pytest.mark.parametrize("name", ["indextts2", "voxcpm", "cosyvoice3", "qwen", "fish"])
def test_fully_installed_engine_is_available(client, tmp_path, name):
    _install_engine(tmp_path / "project", name)
    assert client.get("/api/engines").get_json()[name] is True


@pytest.mark.parametrize("name", ["indextts2", "voxcpm", "cosyvoice3", "qwen", "fish"])
def test_venv_without_weights_is_unavailable(client, tmp_path, name):
    """The regression that made the UI offer an engine that would then hang."""
    _install_engine(tmp_path / "project", name, with_model=False)
    assert client.get("/api/engines").get_json()[name] is False


def test_weights_in_the_default_home_cache_count(client, tmp_path):
    """Installs predating the per-engine HF_HOME pinning left their weights in
    ~/.cache/huggingface. Ignoring that location marks working engines broken.
    """
    _install_engine(tmp_path / "project", "voxcpm", with_model=False)
    snapshot = (tmp_path / "home" / ".cache" / "huggingface" / "hub"
                / "models--openbmb--VoxCPM2" / "snapshots" / "rev1")
    _write_weights(snapshot, model_files.VOXCPM)

    assert client.get("/api/engines").get_json()["voxcpm"] is True


def test_empty_snapshot_dir_does_not_count(client, tmp_path):
    """An interrupted download leaves the directory tree but no files."""
    _install_engine(tmp_path / "project", "voxcpm", with_model=False)
    (tmp_path / "project" / "voxcpm" / "hf_cache" / "hub"
     / "models--openbmb--VoxCPM2" / "snapshots").mkdir(parents=True)

    assert client.get("/api/engines").get_json()["voxcpm"] is False


# -- engine resolution -----------------------------------------------------

def test_resolve_prefers_configured_engine(client, tmp_path, monkeypatch):
    _install_engine(tmp_path / "project", "indextts2")
    _install_engine(tmp_path / "project", "voxcpm")
    (tmp_path / "web_config.json").write_text(json.dumps({"tts_engine": "indextts2"}),
                                              encoding="utf-8")
    assert web_ui._resolve_engine() == "indextts2"


def test_resolve_falls_back_when_configured_engine_missing(client, tmp_path):
    _install_engine(tmp_path / "project", "voxcpm")
    (tmp_path / "web_config.json").write_text(json.dumps({"tts_engine": "fish"}),
                                              encoding="utf-8")
    assert web_ui._resolve_engine() == "voxcpm"


def test_resolve_persists_the_fallback(client, tmp_path):
    """So the dropdown stops showing an engine that will never be used."""
    _install_engine(tmp_path / "project", "voxcpm")
    (tmp_path / "web_config.json").write_text(json.dumps({"tts_engine": "fish"}),
                                              encoding="utf-8")
    web_ui._resolve_engine()
    assert read_config(tmp_path)["tts_engine"] == "voxcpm"


def test_resolve_picks_an_engine_when_config_is_empty(client, tmp_path):
    """First launch: config has no tts_engine at all — the state that made
    every run silently use the built-in default."""
    _install_engine(tmp_path / "project", "indextts2")
    assert web_ui._resolve_engine() == "indextts2"
    assert read_config(tmp_path)["tts_engine"] == "indextts2"


def test_resolve_prefers_the_recommended_engine(client, tmp_path):
    """With several installed and nothing configured, pick the one the UI
    presents as recommended rather than whichever happens to be listed first."""
    for name in ("indextts2", "qwen", "fish", "voxcpm"):
        _install_engine(tmp_path / "project", name)
    assert web_ui._resolve_engine() == web_ui.DEFAULT_ENGINE


def test_engine_detail_separates_venv_from_weights(client, tmp_path, monkeypatch):
    """Weights on disk but no engine venv must be reported as exactly that.

    A user had the full CosyVoice3 checkpoint folder and still saw a bare
    "not installed": the installer had downloaded weights after the venv
    build failed. The detail view lets the UI name the missing half.
    """
    import web_ui

    monkeypatch.setattr(web_ui, "PROJECT_ROOT", tmp_path)
    ckpt = tmp_path / "cosyvoice" / "checkpoints" / "Fun-CosyVoice3-0.5B"
    _write_weights(ckpt, model_files.COSYVOICE3)

    detail = client.get("/api/engines?detail=1").get_json()
    assert detail["cosyvoice3"] == {"venv": False, "weights": True}
    assert client.get("/api/engines").get_json()["cosyvoice3"] is False

    py = tmp_path / "cosyvoice" / ".venv" / "Scripts" / "python.exe"
    py.parent.mkdir(parents=True)
    py.write_bytes(b"")
    assert client.get("/api/engines?detail=1").get_json()["cosyvoice3"] == {"venv": True, "weights": True}
    assert client.get("/api/engines").get_json()["cosyvoice3"] is True
