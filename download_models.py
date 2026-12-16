"""
Download TTS engine model weights with dual-source Mainland China acceleration:
  1. ModelScope (魔搭社区 — full-speed direct download in China, no VPN)
  2. HuggingFace / HF-Mirror (https://hf-mirror.com)

Usage:
    uv run python download_models.py --engine voxcpm
    uv run python download_models.py --engine cosyvoice3 --source auto
    uv run python download_models.py --engine indextts2 --skip-if-present
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

try:
    from huggingface_hub import snapshot_download, hf_hub_download
except ImportError:
    print("[INFO] huggingface_hub not found; installing transient copy...")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--quiet", "huggingface_hub"]
    )
    from huggingface_hub import snapshot_download, hf_hub_download  # noqa: E402

import model_files

PROJECT_ROOT = Path(__file__).resolve().parent
QA_REPO = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
QA_FILES = ("config.json", "model.bin", "preprocessor_config.json", "tokenizer.json", "vocabulary.json")


def _default_cache(engine: str) -> Path:
    return {
        "qa": Path(os.getenv("HF_HUB_CACHE") or Path(os.getenv("HF_HOME") or Path.home()/".cache/huggingface")/"hub"),
        "voxcpm": PROJECT_ROOT / "voxcpm" / "hf_cache",
        "qwen": PROJECT_ROOT / "qwen-tts" / "hf_cache",
        "qwen_design": PROJECT_ROOT / "qwen-tts" / "hf_cache",
        "cosyvoice3": PROJECT_ROOT / "cosyvoice" / "checkpoints" / "Fun-CosyVoice3-0.5B",
        "fish": PROJECT_ROOT / "fish-speech" / "checkpoints" / "s2-pro",
        "indextts2": PROJECT_ROOT / "index-tts" / "checkpoints",
    }[engine]


def _hub_cache_ready(cache_dir: Path, org: str, name: str) -> bool:
    # The installer downloads directly into cache_dir; portable packs may include hub/.
    needed = model_files.HUB.get(f"models--{org}--{name}")
    if needed:
        return any(
            not model_files.missing(snapshot, needed)
            for hub in (cache_dir, cache_dir / "hub")
            for snapshot in hub.glob(f"models--{org}--{name}/snapshots/*")
        )
    return any(
        f.is_file() and f.stat().st_size > 0 and f.suffix.lower() in (".safetensors", ".bin")
        for hub in (cache_dir, cache_dir / "hub")
        for f in hub.glob(f"models--{org}--{name}/snapshots/*/*")
    )


def _qa_ready(snapshot: Path) -> bool:
    return all((snapshot / name).is_file() and (snapshot / name).stat().st_size > 0 for name in QA_FILES)


def _download_qa(cache_dir: Path, source: str = "auto") -> None:
    path = snapshot_download(repo_id=QA_REPO, cache_dir=str(cache_dir), allow_patterns=list(QA_FILES))
    if not _qa_ready(Path(path)):
        raise RuntimeError("中文转写模型文件不完整，请重试。")


def _is_present(engine: str, cache_dir: Path) -> bool:
    if engine == "qa":
        return any(_qa_ready(p) for p in cache_dir.glob("models--" + QA_REPO.replace("/", "--") + "/snapshots/*"))
    if engine == "voxcpm":
        return (
            _hub_cache_ready(cache_dir, "openbmb", "VoxCPM2")
            or not model_files.missing(cache_dir, model_files.VOXCPM)
        )
    if engine == "qwen":
        return _hub_cache_ready(cache_dir, "Qwen", "Qwen3-TTS-12Hz-1.7B-Base")
    if engine == "qwen_design":
        return _hub_cache_ready(cache_dir, "Qwen", "Qwen3-TTS-12Hz-1.7B-VoiceDesign")
    if engine == "cosyvoice3":
        return not model_files.missing(cache_dir, model_files.COSYVOICE3)
    if engine == "fish":
        return (cache_dir / "codec.pth").exists()
    if engine == "indextts2":
        hf_sub = cache_dir / "hf_cache" if cache_dir.name != "hf_cache" else cache_dir
        ckpt_root = cache_dir if cache_dir.name != "hf_cache" else cache_dir.parent
        return not model_files.missing(ckpt_root, model_files.INDEXTTS2) and _hub_cache_ready(hf_sub, "facebook", "w2v-bert-2.0")
    return False


def _try_modelscope_download(model_id: str, local_dir: Path) -> bool:
    """Attempt fast domestic download via ModelScope if available or installable."""
    try:
        from modelscope.hub.snapshot_download import snapshot_download as ms_download  # type: ignore
    except ImportError:
        return False
    try:
        print(f"[ModelScope] Downloading {model_id} -> {local_dir} ...")
        local_dir.mkdir(parents=True, exist_ok=True)
        ms_download(model_id=model_id, local_dir=str(local_dir))
        return True
    except Exception as exc:
        print(f"[ModelScope] Fallback to HuggingFace/Mirror ({exc})")
        return False


def _prefer_modelscope(source: str) -> bool:
    if source == "modelscope":
        return True
    if source == "hf":
        return False
    # auto: prefer ModelScope when user opted into China mirror
    ep = os.environ.get("HF_ENDPOINT", "")
    return "hf-mirror" in ep.lower()


def _download_voxcpm(cache_dir: Path, source: str = "auto") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="openbmb/VoxCPM2", cache_dir=str(cache_dir))


def _download_qwen(cache_dir: Path, source: str = "auto") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="Qwen/Qwen3-TTS-12Hz-1.7B-Base", cache_dir=str(cache_dir))


def _download_qwen_design(cache_dir: Path, source: str = "auto") -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", cache_dir=str(cache_dir))


def _download_cosyvoice3(local_dir: Path, source: str = "auto") -> None:
    local_dir.mkdir(parents=True, exist_ok=True)
    if _prefer_modelscope(source) and _try_modelscope_download(
        "FunAudioLLM/Fun-CosyVoice3-0.5B-2512", local_dir
    ):
        return
    snapshot_download(repo_id="FunAudioLLM/Fun-CosyVoice3-0.5B-2512", local_dir=str(local_dir))


def _download_fish(local_dir: Path, source: str = "auto") -> None:
    local_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="fishaudio/s2-pro", local_dir=str(local_dir))


def _download_indextts2(cache_dir: Path, source: str = "auto") -> None:
    ckpt_dir = cache_dir if cache_dir.name != "hf_cache" else cache_dir.parent
    hf_cache = ckpt_dir / "hf_cache"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    hf_cache.mkdir(parents=True, exist_ok=True)

    # 1) Main IndexTTS-2 checkpoints (config.yaml, gpt.pth, s2mel.pth, bpe.model, etc.)
    if model_files.missing(ckpt_dir, model_files.INDEXTTS2):
        if not (_prefer_modelscope(source) and _try_modelscope_download("IndexTeam/IndexTTS-2", ckpt_dir)):
            snapshot_download(repo_id="IndexTeam/IndexTTS-2", local_dir=str(ckpt_dir))

    # 2) Auxiliary semantic/speaker encoders cached under checkpoints/hf_cache
    snapshot_download(repo_id="facebook/w2v-bert-2.0", cache_dir=str(hf_cache))
    hf_hub_download(
        repo_id="amphion/MaskGCT",
        filename="semantic_codec/model.safetensors",
        cache_dir=str(hf_cache),
    )
    hf_hub_download(
        repo_id="funasr/campplus",
        filename="campplus_cn_common.bin",
        cache_dir=str(hf_cache),
    )
    snapshot_download(
        repo_id="nvidia/bigvgan_v2_22khz_80band_256x",
        cache_dir=str(hf_cache),
    )


_DISPATCH = {
    "qa": _download_qa,
    "voxcpm": _download_voxcpm,
    "indextts2": _download_indextts2,
    "cosyvoice3": _download_cosyvoice3,
    "qwen": _download_qwen,
    "qwen_design": _download_qwen_design,
    "fish": _download_fish,
}


def main() -> int:
    p = argparse.ArgumentParser(description="Download TTS or Chinese QA model weights.")
    p.add_argument("--engine", required=True, choices=list(_DISPATCH.keys()))
    p.add_argument("--cache-dir", default=None, help="Override default cache path.")
    p.add_argument(
        "--source",
        default="auto",
        choices=["auto", "hf", "modelscope"],
        help="Preferred weight hub (auto uses ModelScope/HF-Mirror when in China mode).",
    )
    p.add_argument(
        "--skip-if-present",
        action="store_true",
        help="Exit 0 without downloading if the cache already has the model.",
    )
    args = p.parse_args()

    cache_dir = Path(args.cache_dir) if args.cache_dir else _default_cache(args.engine)

    if args.skip_if_present and _is_present(args.engine, cache_dir):
        print(f"[SKIP] {args.engine} model already present at {cache_dir}")
        return 0

    endpoint = os.environ.get("HF_ENDPOINT") or "https://huggingface.co"
    print(f"Downloading {args.engine} models (source={args.source}, hf={endpoint}) ...")
    print(f"  target: {cache_dir}")

    try:
        _DISPATCH[args.engine](cache_dir, source=args.source)
    except Exception as exc:
        print(f"[ERROR] Failed to download {args.engine} models: {exc}")
        print(
            "        If you are in mainland China, set HF_ENDPOINT=https://hf-mirror.com "
            "or place offline ModelPack weights into the engine directory."
        )
        return 1

    print(f"[SUCCESS] {args.engine} models ready at {cache_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
