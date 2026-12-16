"""Which files make a downloaded model usable. Standard library only: the installer needs it early."""
from __future__ import annotations

from pathlib import Path

# The large files of each model, plus the settings it cannot start without. A download that
# stopped halfway leaves some of them out.
VOXCPM = ("config.json", "model.safetensors", "audiovae.pth", "tokenizer.json")
QWEN = ("config.json", "model.safetensors", "vocab.json", "merges.txt",
        "speech_tokenizer/config.json", "speech_tokenizer/model.safetensors")
COSYVOICE3 = ("cosyvoice3.yaml", "llm.pt", "flow.pt", "hift.pt", "campplus.onnx",
              "speech_tokenizer_v3.onnx", "CosyVoice-BlankEN/model.safetensors")
INDEXTTS2 = ("config.yaml", "gpt.pth", "s2mel.pth", "bpe.model", "feat1.pt", "feat2.pt",
             "wav2vec2bert_stats.pt", "qwen0.6bemo4-merge/model.safetensors")
HUB = {
    "models--openbmb--VoxCPM2": VOXCPM,
    "models--Qwen--Qwen3-TTS-12Hz-1.7B-Base": QWEN,
    "models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign": QWEN,
    "models--FunAudioLLM--Fun-CosyVoice3-0.5B-2512": COSYVOICE3,
}


def missing(folder: Path, names) -> list[str]:
    """Names that are absent or empty. Broken cache links count as absent."""
    def ok(path):
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False
    return [name for name in names if not ok(Path(folder) / name)]
