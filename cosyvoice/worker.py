"""
Fun-CosyVoice3-0.5B (`FunAudioLLM/Fun-CosyVoice3-0.5B-2512`) subprocess worker.

Designed for fast (~3.5GB VRAM) zero-shot cross-lingual (EN -> ZH) voice cloning
on in-the-wild game audio without foreign "dubbed-movie" accent bleed.
"""
from __future__ import annotations

import argparse
from functools import lru_cache
import hashlib
import json
import logging
import os
import sys
import tempfile
import types
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("CosyVoice3Worker")

DEFAULT_MODEL_ID = "FunAudioLLM/Fun-CosyVoice3-0.5B-2512"
MAX_PROMPT_SECONDS = 15.0


def _ensure_whisper_and_tiktoken_compat() -> None:
    """Ensure `import whisper` provides bit-exact `log_mel_spectrogram` and stub out
    unused Matcha-TTS download/CLI imports (`gdown`, `wget`, `tiktoken`) if absent."""
    import importlib.machinery
    import importlib.util

    def _make_stub(mod_name: str) -> types.ModuleType:
        m = types.ModuleType(mod_name)
        m.__spec__ = importlib.machinery.ModuleSpec(mod_name, loader=None)
        sys.modules[mod_name] = m
        return m

    for unused_opt in ("tiktoken", "gdown", "wget", "pyworld"):
        try:
            if importlib.util.find_spec(unused_opt) is None:
                _make_stub(unused_opt)
        except Exception:
            _make_stub(unused_opt)

    try:
        if importlib.util.find_spec("pyarrow") is None:
            pa = _make_stub("pyarrow")
            pa.parquet = _make_stub("pyarrow.parquet")  # type: ignore[attr-defined]
    except Exception:
        pa = _make_stub("pyarrow")
        pa.parquet = _make_stub("pyarrow.parquet")  # type: ignore[attr-defined]

    need_shim = False
    try:
        import whisper as _w
        if not hasattr(_w, "log_mel_spectrogram"):
            need_shim = True
    except Exception:
        need_shim = True

    if not need_shim:
        return

    import librosa
    import numpy as np
    import torch
    import torch.nn.functional as F

    @lru_cache(maxsize=4)
    def _mel_filters(device_str: str, n_mels: int) -> torch.Tensor:
        mel_np = librosa.filters.mel(sr=16000, n_fft=400, n_mels=n_mels)
        return torch.from_numpy(mel_np).to(device_str)

    def log_mel_spectrogram(audio, n_mels: int = 80, padding: int = 0, device=None):
        if not torch.is_tensor(audio):
            audio = torch.from_numpy(np.asarray(audio, dtype=np.float32))
        if device is not None:
            audio = audio.to(device)
        if padding > 0:
            audio = F.pad(audio, (0, padding))
        window = torch.hann_window(400, device=audio.device)
        stft = torch.stft(audio, 400, 160, window=window, return_complex=True)
        magnitudes = stft[..., :-1].abs() ** 2
        filters = _mel_filters(str(audio.device), n_mels)
        mel_spec = filters @ magnitudes
        log_spec = torch.clamp(mel_spec, min=1e-10).log10()
        log_spec = torch.maximum(log_spec, log_spec.max() - 8.0)
        return (log_spec + 4.0) / 4.0

    shim = types.ModuleType("whisper")
    shim.log_mel_spectrogram = log_mel_spectrogram  # type: ignore[attr-defined]
    tok_mod = types.ModuleType("whisper.tokenizer")

    class _DummyWhisperTokenizer:
        pass

    tok_mod.Tokenizer = _DummyWhisperTokenizer  # type: ignore[attr-defined]
    shim.tokenizer = tok_mod  # type: ignore[attr-defined]
    sys.modules["whisper"] = shim
    sys.modules["whisper.tokenizer"] = tok_mod


def _install_soundfile_load_wav() -> None:
    """Replace CosyVoice's `torchaudio.load(..., backend='soundfile')` helper with
    `soundfile` + `librosa.resample` so `libtorchaudio.pyd` / `torchcodec` ABI
    mismatches or <16kHz Skyrim WAVs never crash inference."""
    import librosa
    import numpy as np
    import soundfile as sf
    import torch

    def safe_load_wav(wav, target_sr: int, min_sr: int = 8000):
        data, sr = sf.read(str(wav), dtype="float32", always_2d=True)
        mono = data.mean(axis=1)
        if sr != target_sr:
            mono = librosa.resample(mono, orig_sr=sr, target_sr=target_sr)
        return torch.from_numpy(np.ascontiguousarray(mono, dtype=np.float32)).unsqueeze(0)

    try:
        import cosyvoice.utils.file_utils as fu
        fu.load_wav = safe_load_wav
    except Exception:
        pass
    try:
        import cosyvoice.cli.frontend as fe
        fe.load_wav = safe_load_wav
    except Exception:
        pass


def _configure_frontend_sessions(frontend):
    """Keep speech tokenization on CPU on Windows. PyTorch synthesis stays on CUDA.

    An ORT GPU build can target a different CUDA major than PyTorch. Even with a
    compatible build we measured ~43 s extra first-use latency and ~1 GiB extra
    per worker. Scope this policy to the CosyVoice frontend, not global ORT.
    """
    runtime = frontend.onnxruntime

    def session(*args, **kwargs):
        if kwargs.get("providers") == ["CUDAExecutionProvider"]:
            kwargs["providers"] = ["CPUExecutionProvider"]
        return runtime.InferenceSession(*args, **kwargs)

    frontend.onnxruntime = types.SimpleNamespace(**dict(vars(runtime), InferenceSession=session))
    logger.info("CosyVoice speech tokenizer uses CPU. Synthesis device is selected by PyTorch.")


def main() -> None:
    parser = argparse.ArgumentParser(description="CosyVoice3 JSON worker")
    parser.add_argument("--model", default=DEFAULT_MODEL_ID)
    parser.add_argument("--fp16", action="store_true", default=True)
    args = parser.parse_args()

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

    cosy_dir = Path(__file__).resolve().parent
    repo_dir = cosy_dir / "CosyVoice"
    if repo_dir.exists():
        for extra in (repo_dir, repo_dir / "third_party" / "Matcha-TTS"):
            if extra.exists() and str(extra) not in sys.path:
                sys.path.insert(0, str(extra))

    def send(msg: dict) -> None:
        real_stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        real_stdout.flush()

    try:
        import numpy as np
        import soundfile as sf
        import torch

        _ensure_whisper_and_tiktoken_compat()

        # Also provide a lightweight torchaudio.compliance.kaldi.fbank fallback if
        # libtorchaudio.pyd is broken due to a CPU/CUDA wheel mismatch in user venv.
        try:
            import torchaudio.compliance.kaldi as _kaldi  # noqa: F401
        except Exception as ta_exc:
            logger.warning("torchaudio binary unavailable (%s); activating librosa kaldi-fbank shim.", ta_exc)
            import librosa

            ta_mod = types.ModuleType("torchaudio")
            comp_mod = types.ModuleType("torchaudio.compliance")
            kaldi_mod = types.ModuleType("torchaudio.compliance.kaldi")

            def _fbank(waveform, num_mel_bins=80, sample_frequency=16000, **kwargs):
                wav_np = waveform.squeeze(0).detach().cpu().numpy()
                mel = librosa.feature.melspectrogram(
                    y=wav_np, sr=sample_frequency, n_fft=400, hop_length=160, win_length=400, n_mels=num_mel_bins, power=2.0
                )
                log_mel = np.log(np.maximum(mel, 1e-10)).T
                return torch.from_numpy(log_mel.astype(np.float32))

            kaldi_mod.fbank = _fbank  # type: ignore[attr-defined]
            comp_mod.kaldi = kaldi_mod  # type: ignore[attr-defined]
            ta_mod.compliance = comp_mod  # type: ignore[attr-defined]
            sys.modules["torchaudio"] = ta_mod
            sys.modules["torchaudio.compliance"] = comp_mod
            sys.modules["torchaudio.compliance.kaldi"] = kaldi_mod

        local_ckpt = cosy_dir / "checkpoints" / "Fun-CosyVoice3-0.5B"
        model_target = (
            str(local_ckpt)
            if (local_ckpt / "cosyvoice3.yaml").exists() or (local_ckpt / "cosyvoice2.yaml").exists()
            else args.model
        )

        from cosyvoice.cli.cosyvoice import AutoModel
        import cosyvoice.llm.llm as _cosy_llm

        # Fix critical `transformers >= 5.x` KV-cache attention_mask bug in upstream CosyVoice:
        # `llm.py` passes a (1, 1) attention_mask for decode steps i >= 1, which in transformers 5.x
        # masks out ALL cached prompt/history KV states and causes unintelligible babbling!
        def _fixed_qwen2_forward_one_step(self, xs, masks, cache=None):
            attn_mask = masks[:, -1, :] if cache is None else None
            outs = self.model(
                inputs_embeds=xs,
                attention_mask=attn_mask,
                output_hidden_states=True,
                return_dict=True,
                use_cache=True,
                past_key_values=cache,
            )
            return outs.hidden_states[-1], outs.past_key_values

        _cosy_llm.Qwen2Encoder.forward_one_step = _fixed_qwen2_forward_one_step
        _install_soundfile_load_wav()

        use_fp16 = bool(args.fp16 and torch.cuda.is_available())
        logger.info(
            "Loading CosyVoice3 from %s (cuda=%s, fp16=%s)...",
            model_target, torch.cuda.is_available(), use_fp16,
        )
        if sys.platform == "win32":
            import cosyvoice.cli.frontend as frontend
            _configure_frontend_sessions(frontend)
        cosyvoice = AutoModel(model_dir=model_target, fp16=use_fp16)
        _install_soundfile_load_wav()
        sample_rate = getattr(cosyvoice, "sample_rate", 24000)
    except Exception as exc:
        logger.error("Failed to load CosyVoice3: %s", exc)
        send({"status": "error", "message": str(exc)})
        sys.exit(1)

    trim_dir = Path(tempfile.mkdtemp(prefix="cosy3_prompts_"))
    trimmed_cache: dict[tuple[str, int, int], str] = {}

    def prepare_prompt_wav_path(wav_path: str) -> str:
        abs_p = os.path.abspath(wav_path)
        st = os.stat(abs_p)
        key = (abs_p, int(st.st_mtime_ns), st.st_size)
        if key in trimmed_cache and os.path.exists(trimmed_cache[key]):
            return trimmed_cache[key]

        data, sr = sf.read(abs_p, dtype="float32", always_2d=False)
        if data.ndim > 1:
            data = data.mean(axis=1)
        max_frames = int(MAX_PROMPT_SECONDS * sr)
        if len(data) <= max_frames and sr >= 16000:
            trimmed_cache[key] = abs_p
            return abs_p

        clipped = data[:max_frames]
        if sr < 16000:
            import librosa
            clipped = librosa.resample(clipped, orig_sr=sr, target_sr=24000)
            sr = 24000
        digest = hashlib.md5(abs_p.encode("utf-8")).hexdigest()[:12]
        out_p = str(trim_dir / f"prompt_{digest}.wav")
        sf.write(out_p, clipped, sr, subtype="PCM_16")
        trimmed_cache[key] = out_p
        return out_p

    logger.info("CosyVoice3 worker ready (sample_rate=%dHz).", sample_rate)
    send({"status": "ready"})

    try:
        for raw_line in sys.stdin:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                req = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                send({"status": "error", "message": f"Invalid JSON: {exc}"})
                continue

            cmd = req.get("cmd")
            if cmd == "shutdown":
                break

            if cmd == "generate":
                try:
                    ref_audio = req["ref_audio"]
                    text = req["text"]
                    output_path = req["output"]
                    ref_text = (req.get("ref_text") or "").strip()
                    control = (req.get("control") or "").strip()
                    cloning_mode = (req.get("cloning_mode") or "controllable").strip().lower()
                    speed = float(req.get("speed") or 1.0)

                    prompt_wav_path = prepare_prompt_wav_path(ref_audio)
                    is_v3 = "cosyvoice3" in str(model_target).lower() or (Path(model_target) / "cosyvoice3.yaml").exists()

                    if control and hasattr(cosyvoice, "inference_instruct2"):
                        instruct_prompt = f"You are a helpful assistant. {control}<|endofprompt|>"
                        chunks = [
                            out["tts_speech"]
                            for out in cosyvoice.inference_instruct2(
                                text, instruct_prompt, prompt_wav_path, stream=False, speed=speed
                            )
                        ]
                    elif cloning_mode == "ultimate" and ref_text and hasattr(cosyvoice, "inference_zero_shot"):
                        zs_prompt = f"You are a helpful assistant.<|endofprompt|>{ref_text}" if is_v3 else ref_text
                        chunks = [
                            out["tts_speech"]
                            for out in cosyvoice.inference_zero_shot(
                                text, zs_prompt, prompt_wav_path, stream=False, speed=speed
                            )
                        ]
                    else:
                        cross_text = f"You are a helpful assistant.<|endofprompt|>{text}" if is_v3 else text
                        chunks = [
                            out["tts_speech"]
                            for out in cosyvoice.inference_cross_lingual(
                                cross_text, prompt_wav_path, stream=False, speed=speed
                            )
                        ]

                    if not chunks:
                        send({"status": "error", "message": "CosyVoice3 returned empty audio"})
                        continue

                    full_audio = torch.cat(chunks, dim=-1).squeeze(0).cpu().numpy()
                    sf.write(output_path, full_audio.astype(np.float32), sample_rate)
                    send({"status": "ok"})
                except Exception as exc:
                    logger.error("CosyVoice3 generation failed: %s", exc)
                    send({"status": "error", "message": str(exc)})
            else:
                send({"status": "error", "message": f"Unknown command: {cmd}"})
    finally:
        import shutil
        shutil.rmtree(trim_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
