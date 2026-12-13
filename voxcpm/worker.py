"""
VoxCPM2 worker process with VRAM Prompt Caching, Cross-Lingual Chinese Anchor
(`merge_prompt_cache`), Optional ZipEnhancer Denoising, and Controllable Style
Instructions (`(control)text`).

Protocol:
  Startup  -> stdout: {"status": "ready"}
  Request  -> stdin:  {"cmd": "generate", "ref_audio": "...", "text": "...",
                       "output": "...", "ref_text": "...", "control": "...",
                       "cfg_value": 2.0, "inference_timesteps": 10,
                       "denoise": false, "use_cn_anchor": false}
  Response -> stdout: {"status": "ok"} or {"status": "error", "message": "..."}
  Shutdown -> stdin:  {"cmd": "shutdown"}
"""
from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("VoxCPMWorker")

MAX_PROMPT_CACHE = 8
EMPTY_CACHE_INTERVAL = 150
ANCHOR_TEXT_ZH = "你好，请讲吧。"


def _is_cross_lingual(ref_text: str, target_text: str) -> bool:
    def _has_chinese(s: str) -> bool:
        return any("\u4e00" <= c <= "\u9fff" for c in s)
    return _has_chinese(ref_text) != _has_chinese(target_text)


def _format_controlled_text(text: str, control: str | None) -> str:
    clean_text = re.sub(r"\s+", " ", text.replace("\n", " ")).strip()
    ctrl = (control or "").strip().strip("()（）")
    return f"({ctrl}){clean_text}" if ctrl else clean_text


def _disable_windows_ecoqos() -> None:
    """Prevent Windows 11 from throttling backgrounded worker processes onto E-cores (EcoQoS)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        proc = kernel32.GetCurrentProcess()
        kernel32.SetPriorityClass(proc, 0x00000080)  # HIGH_PRIORITY_CLASS

        class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
            _fields_ = [
                ("Version", wintypes.ULONG),
                ("ControlMask", wintypes.ULONG),
                ("StateMask", wintypes.ULONG),
            ]

        state = PROCESS_POWER_THROTTLING_STATE(Version=1, ControlMask=0x1, StateMask=0)
        kernel32.SetProcessInformation(proc, 4, ctypes.byref(state), ctypes.sizeof(state))
    except Exception:
        pass


def main() -> None:
    _disable_windows_ecoqos()
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    os.environ.setdefault("TQDM_DISABLE", "1")

    def send(msg: dict) -> None:
        real_stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        real_stdout.flush()

    try:
        import soundfile as sf
        import torch
        if torch.cuda.is_available():
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True
        from voxcpm import VoxCPM

        model_target = os.environ.get("VOXCPM_LOCAL_MODEL_DIR") or "openbmb/VoxCPM2"
        enable_compile = os.environ.get("VOXCPM_COMPILE") == "1"
        logger.info("Loading VoxCPM2 model from %s (optimize=%s)...", model_target, enable_compile)
        model = VoxCPM.from_pretrained(
            model_target,
            load_denoiser=False,
            optimize=enable_compile,
        )
        sample_rate = model.tts_model.sample_rate
        logger.info("VoxCPM2 model loaded. Sample rate: %dHz", sample_rate)
    except Exception as exc:
        logger.error("Failed to load VoxCPM2: %s", exc)
        send({"status": "error", "message": str(exc)})
        sys.exit(1)

    denoiser_holder: dict[str, object] = {"instance": None, "failed": False}
    prompt_cache_lru: OrderedDict[tuple, dict] = OrderedDict()
    gen_counter = 0

    def get_denoiser():
        if denoiser_holder["failed"]:
            return None
        if denoiser_holder["instance"] is None:
            try:
                from voxcpm.zipenhancer import ZipEnhancer
                zh_id = os.environ.get(
                    "ZIPENHANCER_MODEL_PATH",
                    "iic/speech_zipenhancer_ans_multiloss_16k_base",
                )
                logger.info("Lazy-loading ZipEnhancer denoiser (%s)...", zh_id)
                denoiser_holder["instance"] = ZipEnhancer(zh_id)
            except Exception as exc:
                logger.warning("ZipEnhancer unavailable (%s); continuing without denoise.", exc)
                denoiser_holder["failed"] = True
                return None
        return denoiser_holder["instance"]

    def get_or_build_cache(
        ref_audio: str,
        prompt_text: str | None,
        denoise: bool,
        use_cn_anchor: bool,
        anchor_control: str,
        cfg_value: float,
        timesteps: int,
        acting_wav: str | None = None,
    ) -> dict:
        stat = os.stat(ref_audio)
        cache_key = (
            os.path.abspath(ref_audio),
            int(stat.st_mtime_ns),
            stat.st_size,
            prompt_text or "",
            bool(denoise),
            bool(use_cn_anchor),
            anchor_control if use_cn_anchor else "",
            cfg_value if use_cn_anchor else None, timesteps if use_cn_anchor else None,
            (acting_wav, os.stat(acting_wav).st_mtime_ns) if acting_wav else None,
        )
        if cache_key in prompt_cache_lru:
            prompt_cache_lru.move_to_end(cache_key)
            return prompt_cache_lru[cache_key]

        temp_denoised = None
        actual_ref = ref_audio
        try:
            if denoise:
                enhancer = get_denoiser()
                if enhancer is not None:
                    fd, temp_denoised = tempfile.mkstemp(suffix=".wav")
                    os.close(fd)
                    try:
                        enhancer.enhance(
                            ref_audio,
                            output_path=temp_denoised,
                            normalize_loudness=False,
                        )
                        if os.path.exists(temp_denoised) and os.path.getsize(temp_denoised) > 256:
                            actual_ref = temp_denoised
                    except Exception as exc:
                        logger.warning("ZipEnhancer failed on %s (%s); using raw reference.", ref_audio, exc)

            if prompt_text:
                cache = model.tts_model.build_prompt_cache(
                    prompt_text=prompt_text,
                    prompt_wav_path=acting_wav or actual_ref,
                    reference_wav_path=actual_ref,
                    trim_silence_vad=False,
                )
            else:
                cache = model.tts_model.build_prompt_cache(
                    reference_wav_path=actual_ref,
                    trim_silence_vad=False,
                )
                if use_cn_anchor and hasattr(model.tts_model, "merge_prompt_cache"):
                    logger.info(
                        "Synthesizing cross-lingual Chinese anchor for %s (styled=%s)...",
                        Path(ref_audio).name,
                        bool(anchor_control),
                    )
                    anchor_target = _format_controlled_text(ANCHOR_TEXT_ZH, anchor_control)
                    anchor_max_len = min(800, max(200, len(ANCHOR_TEXT_ZH) * 20 + 100))
                    anchor_stream = model.tts_model._generate_with_prompt_cache(
                        target_text=anchor_target,
                        prompt_cache=cache,
                        max_len=anchor_max_len,
                        inference_timesteps=timesteps,
                        cfg_value=cfg_value,
                        retry_badcase=True,
                        retry_badcase_max_times=2,
                        streaming=False,
                    )
                    try:
                        # Tuple order: (decoded_audio, target_text_token, pred_audio_feat)
                        _wav_t, _text_tok, pred_feat = next(anchor_stream)
                    finally:
                        anchor_stream.close()
                    # Merge plain ANCHOR_TEXT_ZH (never include `(control)` in merged prompt text!)
                    cache = model.tts_model.merge_prompt_cache(
                        cache, ANCHOR_TEXT_ZH, pred_feat.cpu()
                    )
        finally:
            if temp_denoised and os.path.exists(temp_denoised):
                try:
                    os.unlink(temp_denoised)
                except OSError:
                    pass

        prompt_cache_lru[cache_key] = cache
        while len(prompt_cache_lru) > MAX_PROMPT_CACHE:
            prompt_cache_lru.popitem(last=False)
        return cache

    send({"status": "ready"})

    def _apply_seed(seed_val) -> None:
        if seed_val is not None:
            s = int(seed_val)
            torch.manual_seed(s)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(s)

    def _is_near_silent(wav_arr, sr: int, text_str: str) -> bool:
        """Detect rare near-silent / truncated outputs on ultra-short barks (e.g. '喝！', '哈！')."""
        if len(text_str) > 6:
            return False
        if len(wav_arr) < int(sr * 0.16):
            return True
        import numpy as np
        rms = float(np.sqrt(np.mean(wav_arr.astype(np.float32) ** 2)))
        peak = float(np.max(np.abs(wav_arr))) if len(wav_arr) else 0.0
        return rms < 0.0035 or peak < 0.018

    def _synthesize_with_short_bark_guard(
        target_text: str,
        raw_clean_text: str,
        prompt_cache: dict | None,
        timesteps: int,
        cfg_value: float,
        base_min_len: int = 2,
    ):
        wav_np = None
        dynamic_max_len = min(1800, max(160, len(raw_clean_text) * 22 + 100))
        for attempt in range(3):
            eff_min_len = base_min_len if attempt == 0 else max(6, base_min_len + attempt * 2)
            gen_stream = model.tts_model._generate_with_prompt_cache(
                target_text=target_text,
                prompt_cache=prompt_cache,
                min_len=eff_min_len,
                max_len=dynamic_max_len,
                inference_timesteps=timesteps,
                cfg_value=cfg_value,
                retry_badcase=True,
                retry_badcase_max_times=2,
                retry_badcase_ratio_threshold=6.0,
                streaming=False,
            )
            try:
                wav_tensor, _feat, _ctx = next(gen_stream)
            finally:
                gen_stream.close()
            wav_np = wav_tensor.squeeze(0).cpu().numpy()
            if not _is_near_silent(wav_np, sample_rate, raw_clean_text):
                return wav_np
            logger.warning(
                "Short bark %r produced near-silent audio on attempt %d/3; retrying with min_len=%d...",
                raw_clean_text,
                attempt + 1,
                eff_min_len,
            )
        return wav_np

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            send({"status": "error", "message": f"Invalid JSON: {exc}"})
            continue

        cmd = req.get("cmd")
        if cmd == "shutdown":
            logger.info("Shutdown requested.")
            break

        if cmd == "clear_cache":
            prompt_cache_lru.clear()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            send({"status": "ok"})
            continue

        if cmd == "design":
            try:
                raw_text = req["text"]
                instruct = (req.get("instruct") or req.get("control") or "").strip()
                output_path = req["output"]
                cfg_value = float(req.get("cfg_value") or 2.2)
                timesteps = int(req.get("inference_timesteps") or 16)
                _apply_seed(req.get("seed"))

                clean_target = re.sub(r"\s+", " ", raw_text.replace("\n", " ")).strip()
                final_text = _format_controlled_text(clean_target, instruct)
                wav_np = _synthesize_with_short_bark_guard(
                    target_text=final_text,
                    raw_clean_text=clean_target,
                    prompt_cache=None,
                    timesteps=timesteps,
                    cfg_value=cfg_value,
                    base_min_len=4,
                )
                sf.write(output_path, wav_np, sample_rate)
                gen_counter += 1
                if gen_counter % EMPTY_CACHE_INTERVAL == 0 and torch.cuda.is_available():
                    torch.cuda.empty_cache()
                send({"status": "ok"})
            except Exception as exc:
                logger.error("Voice design failed: %s", exc)
                send({"status": "error", "message": str(exc)})
            continue

        if cmd == "generate":
            try:
                ref_audio = req["ref_audio"]
                raw_text = req["text"]
                output_path = req["output"]
                ref_text = (req.get("ref_text") or "").strip()
                control = (req.get("control") or "").strip()
                cloning_mode = (req.get("cloning_mode") or "controllable").strip().lower()
                cfg_value = float(req.get("cfg_value") or 2.0)
                timesteps = int(req.get("inference_timesteps") or 10)
                denoise = bool(req.get("denoise", False))
                use_cn_anchor = bool(req.get("use_cn_anchor", False))
                _apply_seed(req.get("seed"))

                cross_lingual = bool(ref_text and _is_cross_lingual(ref_text, raw_text))
                # - `ultimate` mode uses combined reference + continuation (`prompt_text=ref_text`),
                #   preserving exact line-by-line pitch bounce & micro-prosody even cross-lingually!
                # - `controllable` mode isolates speaker timbre (`reference_wav_path` only) for zero
                #   foreign accent and full `(control)text` or styled `use_cn_anchor` support.
                if cloning_mode == "ultimate" and ref_text:
                    effective_prompt_text = ref_text
                else:
                    effective_prompt_text = (
                        ref_text if (ref_text and not cross_lingual and not control) else None
                    )
                # When `control` is provided, isolated `reference` mode (`(control)text`) already
                # produces 100% native Mandarin without foreign accent, runs 3x faster, and avoids
                # continuation-anchor badcases on ultra-short target phrases!
                effective_anchor = bool(use_cn_anchor and not control and not effective_prompt_text)

                prompt_cache = get_or_build_cache(
                    ref_audio=ref_audio,
                    prompt_text=effective_prompt_text,
                    denoise=denoise,
                    use_cn_anchor=effective_anchor,
                    anchor_control="",
                    acting_wav=req.get("acting_wav"),
                    cfg_value=cfg_value,
                    timesteps=timesteps,
                )

                # CRITICAL INVARIANT: VoxCPM2 only parses `(control)` prefix tags when
                # `prompt_cache["mode"] == "reference"` (no continuation prompt/anchor in cache).
                # Passing `(control)` on continuation caches causes VoxCPM2 to speak the tag aloud!
                clean_target = re.sub(r"\s+", " ", raw_text.replace("\n", " ")).strip()
                final_text = (
                    _format_controlled_text(clean_target, control)
                    if (prompt_cache.get("mode") == "reference" and not effective_anchor and not effective_prompt_text)
                    else clean_target
                )

                wav_np = _synthesize_with_short_bark_guard(
                    target_text=final_text,
                    raw_clean_text=clean_target,
                    prompt_cache=prompt_cache,
                    timesteps=timesteps,
                    cfg_value=cfg_value,
                    base_min_len=2,
                )
                sf.write(output_path, wav_np, sample_rate)

                gen_counter += 1
                if gen_counter % EMPTY_CACHE_INTERVAL == 0 and torch.cuda.is_available():
                    torch.cuda.empty_cache()

                send({"status": "ok"})
            except RuntimeError as exc:
                if "out of memory" in str(exc).lower() and torch.cuda.is_available():
                    prompt_cache_lru.clear()
                    torch.cuda.empty_cache()
                logger.error("Generation failed: %s", exc)
                send({"status": "error", "message": str(exc)})
            except Exception as exc:
                logger.error("Generation failed: %s", exc)
                send({"status": "error", "message": str(exc)})
        else:
            send({"status": "error", "message": f"Unknown command: {cmd}"})

    logger.info("Worker exiting.")


if __name__ == "__main__":
    main()
