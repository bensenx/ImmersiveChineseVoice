"""Shared pytest fixtures.

Two things make the pipeline testable without a GPU or a Skyrim install:

* the ``mock`` TTS engine (``tts_engine.MockEngine``), which writes a real WAV
  instantly and logs every call, and
* the external-tool stubs below, which stand in for Runalip and the
  xWMAEncode/BmlFuzEncode chain. Those are Windows executables with a 300s
  timeout and an MSVC dependency; running them per-test would make the suite
  minutes-long and flaky. A handful of ``-m external`` tests exercise the real
  binaries instead.
"""
from __future__ import annotations

import sys
import wave
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fixtures.sandbox import build_sandbox, Sandbox  # noqa: E402


@pytest.fixture
def sandbox(tmp_path) -> Sandbox:
    """A synthetic MO2 instance with 7 translatable voice files."""
    return build_sandbox(tmp_path / "mo2")


@pytest.fixture
def mock_log(tmp_path, monkeypatch) -> Path:
    """Point MockEngine at a per-test call log and return its path.

    Tests assert on this file rather than on stdout: "the second run generated
    nothing" is exactly "no new lines were appended".
    """
    log_path = tmp_path / "mock_calls.jsonl"
    monkeypatch.setenv("CVP_MOCK_LOG", str(log_path))
    return log_path


@pytest.fixture(autouse=True)
def _own_job_lock(tmp_path, monkeypatch):
    """Let the suite run while the workshop is open."""
    import job_lock

    monkeypatch.setattr(job_lock, "PATH", tmp_path / "job.lock")


@pytest.fixture(autouse=True)
def _drop_cached_engines():
    """Forget engines held between calls.

    ``mo2_pipeline`` keeps a loaded engine alive per process, which is right in
    production and wrong here: MockEngine binds its call-log path when it is
    constructed, so the first test to touch it would otherwise pin every later
    test's log to a tmp_path that no longer exists.
    """
    import mo2_pipeline

    mo2_pipeline._cached_engine_by_name.clear()
    yield
    mo2_pipeline._cached_engine_by_name.clear()


@pytest.fixture
def stub_external_tools(monkeypatch):
    """Replace Runalip and the FUZ packer with fast in-process stubs.

    Both stubs mimic the real tools' *contract* — where they read from and
    what files they leave behind — so the pipeline's path handling is still
    under test even though the binaries are not.
    """
    import mo2_pipeline
    import voice_studio

    runalip_calls = []
    pack_calls = []

    def fake_run_runalip(csv_rows, src_voice_root, label="default"):
        """Runalip resolves <src_voice_root>/<Plugin>/<VoiceType>/<File Name>
        and drops a .lip beside each WAV. Record the rows so tests can assert
        on the pinyin/extension contract documented in CLAUDE.md."""
        runalip_calls.append({"rows": csv_rows, "src_voice_root": src_voice_root, "label": label})
        written = 0
        for row in csv_rows:
            wav = Path(src_voice_root) / row["Plugin"] / row["Voice Type"] / row["File Name"]
            if not wav.exists():
                continue
            wav.with_suffix(".lip").write_bytes(b"LIP\x00stub")
            written += 1
        return written

    def fake_process_single_file(wav_path, output_path, lip_path=None, mode="fuz"):
        wav_path = Path(wav_path)
        if not wav_path.exists():
            return False
        # xWMAEncode rejects a WAV that was truncated by a kill mid-write, and
        # so must the stub — otherwise recovery tests would "succeed" by
        # packing garbage instead of falling through to regeneration.
        try:
            with wave.open(str(wav_path)) as wf:
                if wf.getnframes() == 0:
                    return False
        except (wave.Error, EOFError, OSError):
            return False
        pack_calls.append({"wav": str(wav_path), "out": str(output_path), "mode": mode})
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        import struct
        lip = Path(lip_path).read_bytes() if lip_path and Path(lip_path).is_file() else b""
        output_path.write_bytes(struct.pack("<4sII", b"FUZE", 1, len(lip)) + lip + wav_path.read_bytes())
        return True

    # Both modules import the tools by name, so both bindings need replacing.
    for module in (mo2_pipeline, voice_studio):
        monkeypatch.setattr(module, "run_runalip", fake_run_runalip)
        monkeypatch.setattr(module, "process_single_file", fake_process_single_file)

    return {"runalip_calls": runalip_calls, "pack_calls": pack_calls}
