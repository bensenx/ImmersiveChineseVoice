"""
Fish Speech S2 worker process.

Loads the model once, then processes generate requests via stdin/stdout JSON protocol.
Runs in its own venv (fish-speech/.venv/) with torch + fish-speech installed.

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


def main():
    from pathlib import Path

    # Save the real stdout for JSON protocol, then permanently redirect
    # sys.stdout to stderr. This prevents tqdm progress bars, loguru output,
    # and any other library print() calls from corrupting our JSON protocol.
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

    def send(msg):
        """Send a JSON message on the protocol channel (real stdout)."""
        real_stdout.write(json.dumps(msg) + "\n")
        real_stdout.flush()

    import torch
    import soundfile as sf
    from fish_speech.models.text2semantic.inference import (
        init_model,
        load_codec_model,
        encode_audio,
        decode_to_audio,
        generate_long,
    )

    checkpoint_dir = Path(os.environ.get(
        "FISH_CHECKPOINT", "checkpoints/s2-pro"
    ))
    device = "cuda" if torch.cuda.is_available() else "cpu"
    precision = torch.bfloat16

    logger.info(f"Loading Fish Speech S2 model from {checkpoint_dir}...")

    # Load LLM (DualAR transformer)
    # setup_caches is called lazily by generate_long() on first inference
    model, decode_one_token = init_model(checkpoint_dir, device, precision)

    # Load DAC codec for audio encoding/decoding
    codec = load_codec_model(
        checkpoint_dir / "codec.pth", device, precision
    )

    sample_rate = codec.sample_rate  # 44100 Hz

    logger.info("Fish Speech S2 model loaded successfully.")

    # Signal ready to parent process
    send({"status": "ready"})

    # Cache for encoded reference audio: path -> VQ codes tensor
    ref_cache = {}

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

                # Encode reference audio (with caching)
                if ref_audio not in ref_cache:
                    logger.info(f"Encoding reference audio: {ref_audio}")
                    ref_cache[ref_audio] = encode_audio(
                        ref_audio, codec, device
                    )
                prompt_codes = ref_cache[ref_audio]

                # Tag text with speaker ID for Fish Speech format
                tagged_text = f"<|speaker:0|>{text}"
                tagged_ref = f"<|speaker:0|>{ref_text}" if ref_text else None

                # Build generation kwargs
                gen_kwargs = dict(
                    model=model,
                    device=device,
                    decode_one_token=decode_one_token,
                    text=tagged_text,
                    temperature=1.0,
                    top_p=0.9,
                    top_k=30,
                    max_new_tokens=0,
                    chunk_length=300,
                )

                if tagged_ref:
                    gen_kwargs["prompt_text"] = [tagged_ref]
                    gen_kwargs["prompt_tokens"] = [prompt_codes.cpu()]
                else:
                    # Without ref_text, still use audio prompt for voice cloning
                    gen_kwargs["prompt_text"] = ["<|speaker:0|>"]
                    gen_kwargs["prompt_tokens"] = [prompt_codes.cpu()]

                # Generate
                all_codes = []
                for response in generate_long(**gen_kwargs):
                    if response.action == "sample":
                        all_codes.append(response.codes)
                    elif response.action == "next":
                        break

                if not all_codes:
                    send({"status": "error", "message": "No audio generated"})
                    continue

                # Decode VQ codes to audio waveform
                codes = torch.cat(all_codes, dim=1)
                audio = decode_to_audio(codes.to(device), codec)
                sf.write(
                    output_path,
                    audio.cpu().float().numpy(),
                    sample_rate,
                )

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
