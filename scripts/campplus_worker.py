"""Speaker-embedding worker. Runs inside index-tts/.venv (needs torch).

Emits 192-dim CAMPPlus embeddings using the *same* feature pipeline IndexTTS2
uses to condition on timbre (indextts/infer_v2.py:431-437). That matters: the
cosine distance between two of these vectors is the distance the model itself
perceives between two voices, not a stand-in metric borrowed from some other
speaker-verification model.

Protocol (same shape as the TTS workers):
  Startup  -> stdout: {"status": "ready"}
  Request  -> stdin:  {"cmd": "embed", "paths": ["a.wav", ...]}
  Response -> stdout: {"status": "ok", "embeddings": [[...192 floats...], null, ...]}
  Shutdown -> stdin:  {"cmd": "shutdown"}

A null entry means that file could not be read; the caller decides what to do.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(levelname)s - %(message)s",
                    stream=sys.stderr)
logger = logging.getLogger(__name__)

# IndexTTS2 truncates the speaker prompt to 15s before embedding, so anything
# beyond that is discarded by the model too. Match it.
MAX_SECONDS = 15
TARGET_SR = 16000


def main() -> int:
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    # Keep stdout clean for the JSON protocol — torch and HF both print.
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

    def send(msg):
        real_stdout.write(json.dumps(msg) + "\n")
        real_stdout.flush()

    sys.path.insert(0, os.getcwd())
    import torch
    import torchaudio
    import wave
    from huggingface_hub import hf_hub_download
    from indextts.s2mel.modules.campplus.DTDNN import CAMPPlus

    device = "cuda" if torch.cuda.is_available() else "cpu"
    logger.info("Loading CAMPPlus on %s...", device)
    # The bundled IndexTTS2 installer uses its own cache, separate from the user's HF cache.
    cache = Path(__file__).resolve().parents[1] / "index-tts" / "checkpoints" / "hf_cache"
    ckpt = next((p for hub in (cache, cache / "hub")
                 for p in sorted(hub.glob("models--funasr--campplus/snapshots/*/campplus_cn_common.bin"))
                 if p.is_file() and p.stat().st_size > 0), None)
    if ckpt is None:
        ckpt = hf_hub_download("funasr/campplus", filename="campplus_cn_common.bin", local_files_only=True)
    model = CAMPPlus(feat_dim=80, embedding_size=192)
    model.load_state_dict(torch.load(ckpt, map_location="cpu"))
    model = model.to(device).eval()
    logger.info("CAMPPlus ready.")

    @torch.no_grad()
    def embed(path: str):
        try:
            with wave.open(path, "rb") as wav:
                if wav.getsampwidth() != 2:
                    raise wave.Error("Expected PCM16")
                sr = wav.getframerate()
                raw = bytearray(wav.readframes(sr*MAX_SECONDS))
                audio = torch.frombuffer(raw, dtype=torch.int16).reshape(-1, wav.getnchannels()).T.float()/32768
        except wave.Error:
            audio, sr = torchaudio.load(path)
        if audio.shape[0] > 1:  # mixdown to mono
            audio = audio.mean(dim=0, keepdim=True)
        if sr != TARGET_SR:
            audio = torchaudio.transforms.Resample(sr, TARGET_SR)(audio)
        audio = audio[:, : MAX_SECONDS * TARGET_SR]
        if audio.shape[1] < TARGET_SR // 10:  # < 100ms is not a voice
            raise ValueError(f"audio too short: {audio.shape[1]} samples")

        # Exactly the feature path from infer_v2.py: 80-bin kaldi fbank with
        # dither disabled, then per-utterance mean normalisation.
        feat = torchaudio.compliance.kaldi.fbank(
            audio.to(device), num_mel_bins=80, dither=0, sample_frequency=TARGET_SR)
        feat = feat - feat.mean(dim=0, keepdim=True)
        vec = model(feat.unsqueeze(0))  # [1, 192]
        return vec.squeeze(0).cpu().tolist()

    send({"status": "ready"})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            send({"status": "error", "message": f"Invalid JSON: {e}"})
            continue

        cmd = req.get("cmd")
        if cmd == "shutdown":
            break
        if cmd != "embed":
            send({"status": "error", "message": f"Unknown command: {cmd}"})
            continue

        out = []
        for path in req.get("paths", []):
            try:
                out.append(embed(path))
            except Exception as e:
                logger.warning("Embedding failed for %s: %s", path, e)
                out.append(None)
        send({"status": "ok", "embeddings": out})

    return 0


if __name__ == "__main__":
    sys.exit(main())
