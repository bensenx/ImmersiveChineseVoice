"""
VoxCPM2 worker process.

Loads the model once, then processes generate requests via stdin/stdout JSON protocol.
Runs in its own venv (voxcpm/.venv/) with torch + voxcpm installed.

Protocol:
  Startup  → stdout: {"status": "ready"}
  Request  → stdin:  {"cmd": "generate", "ref_audio": "...", "text": "...", "output": "...", "ref_text": "..."}
  Response → stdout: {"status": "ok"} or {"status": "error", "message": "..."}
  Shutdown → stdin:  {"cmd": "shutdown"}
"""
import json
import sys
import os
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=sys.stderr,  # Keep stderr for logging, stdout for protocol
)
logger = logging.getLogger(__name__)


def _is_cross_lingual(ref_text: str, target_text: str) -> bool:
    """Detect if ref_text and target_text are in different languages."""
    def _has_chinese(s):
        return any("\u4e00" <= c <= "\u9fff" for c in s)
    return _has_chinese(ref_text) != _has_chinese(target_text)


def main():
    # Force UTF-8 on stderr so Chinese log text renders correctly when the
    # parent web_ui forwards our stderr to its console (default OS locale on
    # Chinese Windows is CP936 which can't encode CJK).
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    # Save the real stdout for JSON protocol, then permanently redirect
    # sys.stdout to stderr. This prevents tqdm progress bars, HuggingFace
    # output, and any other library print() calls from corrupting our JSON
    # protocol.
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

    def send(msg):
        """Send a JSON message on the protocol channel (real stdout)."""
        real_stdout.write(json.dumps(msg) + "\n")
        real_stdout.flush()

    import torch
    import soundfile as sf
    from voxcpm import VoxCPM

    logger.info("Loading VoxCPM2 model (auto-downloads on first run)...")
    # load_denoiser=False to reduce VRAM usage (~8GB target)
    model = VoxCPM.from_pretrained("openbmb/VoxCPM2", load_denoiser=False)
    sample_rate = model.tts_model.sample_rate

    logger.info(f"VoxCPM2 model loaded. Sample rate: {sample_rate}Hz")

    # Signal ready to parent process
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
            logger.info("Shutdown requested.")
            break

        if cmd == "generate":
            try:
                ref_audio = req["ref_audio"]
                text = req["text"]
                output_path = req["output"]
                ref_text = req.get("ref_text", "")

                # Ultimate cloning concatenates prompt_text + text into one
                # LM sequence. When these are different languages (English
                # ref → Chinese target), the model must code-switch mid-
                # sequence, which causes garbled speech — especially with
                # long English prompts. Use controllable cloning instead
                # for cross-lingual scenarios.
                cross_lingual = ref_text and _is_cross_lingual(ref_text, text)

                if ref_text and not cross_lingual:
                    # Ultimate cloning: same-language ref + transcript
                    logger.info(f"Ultimate cloning: {text[:30]}...")
                    wav = model.generate(
                        text=text,
                        prompt_wav_path=ref_audio,
                        prompt_text=ref_text,
                        reference_wav_path=ref_audio,
                        cfg_value=2.0,
                        inference_timesteps=10,
                    )
                else:
                    # Controllable cloning: reference audio only (voice identity)
                    if cross_lingual:
                        logger.info(f"Cross-lingual → controllable cloning: {text[:30]}...")
                    else:
                        logger.info(f"Controllable cloning: {text[:30]}...")
                    wav = model.generate(
                        text=text,
                        reference_wav_path=ref_audio,
                        cfg_value=2.0,
                        inference_timesteps=10,
                    )

                sf.write(output_path, wav, sample_rate)

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

                send({"status": "ok"})

            except Exception as e:
                logger.error(f"Generation failed: {e}")
                send({"status": "error", "message": str(e)})
        else:
            send({"status": "error", "message": f"Unknown command: {cmd}"})

    logger.info("Worker exiting.")


if __name__ == "__main__":
    main()
