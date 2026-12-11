"""
Qwen3-TTS worker process (supports both Base Voice Cloning and VoiceDesign models).

Loads the model once, then processes requests via stdin/stdout JSON protocol.
Runs in its own venv (qwen-tts/.venv/) with torch + qwen-tts installed.

Protocol:
  Startup  -> stdout: {"status": "ready", "model_type": "base" | "voice_design"}
  Clone    -> stdin:  {"cmd": "generate", "ref_audio": "...", "text": "...", "output": "...",
                       "ref_text": "...", "language": "Chinese", "seed": 42}
  Design   -> stdin:  {"cmd": "design", "text": "...", "instruct": "...", "output": "...",
                       "language": "Chinese", "seed": 42, "temperature": 0.85, "top_p": 0.9}
  Response -> stdout: {"status": "ok"} or {"status": "error", "message": "..."}
  Shutdown -> stdin:  {"cmd": "shutdown"}
"""
from __future__ import annotations

import json
import logging
import os
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("QwenWorker")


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


def main(model_name: str) -> None:
    _disable_windows_ecoqos()

    # Redirect stdout to stderr BEFORE importing qwen_tts/torch to prevent
    # flash-attn warnings, tqdm progress bars, and HuggingFace output from
    # corrupting our JSON protocol on stdout.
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
        from qwen_tts import Qwen3TTSModel

        logger.info("Loading Qwen3-TTS model: %s", model_name)
        try:
            model = Qwen3TTSModel.from_pretrained(
                model_name,
                device_map="cuda:0",
                dtype=torch.bfloat16,
                attn_implementation="sdpa",
            )
        except Exception:
            model = Qwen3TTSModel.from_pretrained(
                model_name,
                device_map="cuda:0",
                dtype=torch.bfloat16,
            )
        model_type = getattr(model.model, "tts_model_type", "base")
        logger.info("Qwen3-TTS model loaded (tts_model_type=%s).", model_type)
    except Exception as exc:
        logger.error("Failed to load Qwen3-TTS: %s", exc)
        send({"status": "error", "message": str(exc)})
        sys.exit(1)

    send({"status": "ready", "model_type": model_type})

    def _apply_seed(seed_val) -> None:
        if seed_val is not None:
            s = int(seed_val)
            torch.manual_seed(s)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(s)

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

        if cmd == "generate":
            try:
                _apply_seed(req.get("seed"))
                if model_type == "voice_design":
                    instruct = (req.get("instruct") or req.get("control") or "").strip()
                    wavs, sr = model.generate_voice_design(
                        text=req["text"],
                        instruct=instruct,
                        language=req.get("language", "Chinese"),
                    )
                else:
                    clone_kwargs = {
                        "text": req["text"],
                        "language": req.get("language", "Chinese"),
                        "ref_audio": req["ref_audio"],
                    }
                    ref_text = req.get("ref_text")
                    if ref_text:
                        clone_kwargs["ref_text"] = ref_text
                    else:
                        clone_kwargs["x_vector_only_mode"] = True
                    wavs, sr = model.generate_voice_clone(**clone_kwargs)
                sf.write(req["output"], wavs[0], sr)
                send({"status": "ok"})
            except Exception as exc:
                logger.error("Generation failed: %s", exc)
                send({"status": "error", "message": str(exc)})

        elif cmd == "design":
            try:
                if model_type != "voice_design":
                    raise RuntimeError(
                        f"Loaded Qwen model ({model_type}) does not support VoiceDesign; "
                        "use Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign."
                    )
                _apply_seed(req.get("seed"))
                gen_kwargs: dict = {
                    "text": req["text"],
                    "instruct": (req.get("instruct") or "").strip(),
                    "language": req.get("language", "Chinese"),
                }
                if req.get("temperature") is not None:
                    gen_kwargs["temperature"] = float(req["temperature"])
                if req.get("top_p") is not None:
                    gen_kwargs["top_p"] = float(req["top_p"])
                wavs, sr = model.generate_voice_design(**gen_kwargs)
                sf.write(req["output"], wavs[0], sr)
                send({"status": "ok"})
            except Exception as exc:
                logger.error("Voice design failed: %s", exc)
                send({"status": "error", "message": str(exc)})
        else:
            send({"status": "error", "message": f"Unknown command: {cmd}"})

    logger.info("Worker exiting.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <model_name>", file=sys.stderr)
        print(f"  e.g.: {sys.argv[0]} Qwen/Qwen3-TTS-12Hz-1.7B-Base", file=sys.stderr)
        print(f"        {sys.argv[0]} Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", file=sys.stderr)
        sys.exit(1)

    main(sys.argv[1])
