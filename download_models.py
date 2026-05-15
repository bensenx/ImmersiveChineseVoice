"""
Download TTS engine model weights from HuggingFace.

Invoked by install_dependencies.bat after each engine's venv is created.
Honors HF_ENDPOINT (e.g. https://hf-mirror.com) automatically — huggingface_hub
picks it up from the process environment.

Usage:
    uv run python download_models.py --engine voxcpm
    uv run python download_models.py --engine voxcpm --cache-dir voxcpm/hf_cache
    uv run python download_models.py --engine indextts2 --skip-if-present
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

# huggingface_hub is a transitive dep of every TTS engine venv we ship; if the
# caller invoked this from a stripped venv we install it on demand.
try:
    from huggingface_hub import snapshot_download, hf_hub_download
except ImportError:
    print("[INFO] huggingface_hub not found; installing transient copy...")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--quiet", "huggingface_hub"]
    )
    from huggingface_hub import snapshot_download, hf_hub_download  # noqa: E402


PROJECT_ROOT = Path(__file__).resolve().parent


def _default_cache(engine: str) -> Path:
    return {
        "voxcpm": PROJECT_ROOT / "voxcpm" / "hf_cache",
        "qwen": PROJECT_ROOT / "qwen-tts" / "hf_cache",
        "fish": PROJECT_ROOT / "fish-speech" / "checkpoints" / "s2-pro",
        "indextts2": PROJECT_ROOT / "index-tts" / "checkpoints" / "hf_cache",
    }[engine]


def _hub_cache_ready(cache_dir: Path, org: str, name: str) -> bool:
    return (cache_dir / "hub" / f"models--{org}--{name}" / "refs" / "main").exists()


def _is_present(engine: str, cache_dir: Path) -> bool:
    if engine == "voxcpm":
        return _hub_cache_ready(cache_dir, "openbmb", "VoxCPM2")
    if engine == "qwen":
        return _hub_cache_ready(cache_dir, "Qwen", "Qwen3-TTS-12Hz-1.7B-Base")
    if engine == "fish":
        # fish uses local_dir layout, not hub-cache
        return (cache_dir / "codec.pth").exists()
    if engine == "indextts2":
        # Treat the w2v-bert prerequisite as the sentinel
        return _hub_cache_ready(cache_dir, "facebook", "w2v-bert-2.0")
    return False


def _download_voxcpm(cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="openbmb/VoxCPM2", cache_dir=str(cache_dir))


def _download_qwen(cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="Qwen/Qwen3-TTS-12Hz-1.7B-Base", cache_dir=str(cache_dir))


def _download_fish(local_dir: Path) -> None:
    local_dir.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id="fishaudio/s2-pro", local_dir=str(local_dir))


def _download_indextts2(cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    # 1) w2v-bert-2.0 (full snapshot — needed for semantic features)
    snapshot_download(repo_id="facebook/w2v-bert-2.0", cache_dir=str(cache_dir))
    # 2) MaskGCT semantic codec (single file)
    hf_hub_download(
        repo_id="amphion/MaskGCT",
        filename="semantic_codec/model.safetensors",
        cache_dir=str(cache_dir),
    )
    # 3) campplus speaker encoder (single file)
    hf_hub_download(
        repo_id="funasr/campplus",
        filename="campplus_cn_common.bin",
        cache_dir=str(cache_dir),
    )
    print(
        "[NOTE] IndexTTS2 also requires its own main checkpoint files "
        "(config.yaml, gpt, s2mel) from the index-tts repo. Clone "
        "https://github.com/index-tts/index-tts into ./index-tts/ and place "
        "the checkpoints under index-tts/checkpoints/ per that repo's README."
    )


_DISPATCH = {
    "voxcpm": _download_voxcpm,
    "qwen": _download_qwen,
    "fish": _download_fish,
    "indextts2": _download_indextts2,
}


def main() -> int:
    p = argparse.ArgumentParser(description="Download TTS engine model weights.")
    p.add_argument("--engine", required=True, choices=list(_DISPATCH.keys()))
    p.add_argument("--cache-dir", default=None, help="Override default cache path.")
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
    print(f"Downloading {args.engine} models from {endpoint} ...")
    print(f"  cache: {cache_dir}")

    try:
        _DISPATCH[args.engine](cache_dir)
    except Exception as exc:
        print(f"[ERROR] Failed to download {args.engine} models: {exc}")
        print(
            "        If you are in mainland China, set "
            "HF_ENDPOINT=https://hf-mirror.com and retry. "
            "Otherwise check your network/proxy. Models will also be "
            "downloaded automatically on first generation."
        )
        return 1

    print(f"[SUCCESS] {args.engine} models ready at {cache_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
