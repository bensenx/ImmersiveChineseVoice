"""
TTS Engine abstraction layer.
Supports IndexTTS2, Qwen3-TTS, Fish Speech S2 and VoxCPM2 via subprocess workers,
plus a dependency-free MockEngine used by the test harness.
"""
import array
import hashlib
import json
import math
import os
import subprocess
import sys
import logging
import threading
import time
import wave
from abc import ABC, abstractmethod
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent

# Single source of truth for the default engine. Previously create_engine()
# defaulted to "indextts2" while mo2_pipeline/web_ui defaulted to "voxcpm",
# so the UI could show one engine while another actually ran.
DEFAULT_ENGINE = "voxcpm"

#: Performance switches, off by default so behaviour is unchanged until a
#: benchmark says otherwise. Only keys an engine understands reach it.
#: Measure with scripts/bench_engine.py and check the quality cost with
#: scripts/eval_audio.py before turning any of these on for users.
DEFAULT_PERF = {
    "fp16": False,        # half precision; the project has always run fp32
    "cuda_kernel": False, # BigVGAN custom kernel — needs ninja + MSVC to build
    "deepspeed": False,
}


def resolve_perf(perf: dict | None = None) -> dict:
    """Merge user-supplied performance flags over the defaults."""
    merged = dict(DEFAULT_PERF)
    if perf:
        merged.update({k: v for k, v in perf.items() if k in DEFAULT_PERF})
    return merged


class TTSEngine(ABC):
    """Base class for TTS engines."""

    @abstractmethod
    def initialize(self) -> None:
        """Load model weights and prepare for inference."""
        pass

    #: Set once per class the first time an unsupported argument is ignored,
    #: so a 10k-file run logs the limitation once rather than 10k times.
    _unsupported_warned: set = None

    def _warn_unsupported(self, feature: str, detail: str = "") -> None:
        if self.__class__._unsupported_warned is None:
            self.__class__._unsupported_warned = set()
        if feature in self.__class__._unsupported_warned:
            return
        self.__class__._unsupported_warned.add(feature)
        logger.warning("%s does not support %s; ignoring it.%s",
                       self.__class__.__name__, feature,
                       f" {detail}" if detail else "")

    @abstractmethod
    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str = None,
        emotion_audio: str = None,
        emotion_alpha: float = 1.0,
    ) -> bool:
        """
        Generate speech audio.

        Args:
            reference_audio: Path to reference audio for voice cloning. This is
                      the *timbre* prompt — either the line's own original
                      audio, or an aggregated speaker reference from
                      voice_bank.build_voice_bank().
            text: Chinese text to synthesize.
            output_path: Where to write the output WAV.
            speed: Speech rate multiplier (1.0 = natural).
            ref_text: Transcript of reference audio for voice cloning quality.
                      Used by Qwen3-TTS, Fish Speech and VoxCPM2; ignored by
                      IndexTTS2.
            emotion_audio: Optional separate *emotion* prompt. IndexTTS2 keeps
                      timbre and emotion apart, so passing the line's own
                      original audio here while reference_audio holds a voice
                      bank preserves each line's delivery on top of a steady
                      voice. Other engines ignore it — they have only one
                      prompt slot, and it is already spoken for.
            emotion_alpha: How strongly emotion_audio applies, 0.0-1.0.

        Returns:
            True on success, False on failure.
        """
        pass

    @abstractmethod
    def is_initialized(self) -> bool:
        pass


class IndexTTS2Engine(TTSEngine):
    """IndexTTS2 voice cloning TTS engine."""

    def __init__(
        self,
        indextts_dir: Path = None,
        use_fp16: bool = False,
        use_cuda_kernel: bool = False,
        use_deepspeed: bool = False,
    ):
        self._indextts_dir = indextts_dir or (PROJECT_ROOT / "index-tts")
        self._checkpoints = self._indextts_dir / "checkpoints"
        self._config = self._checkpoints / "config.yaml"
        self._use_fp16 = use_fp16
        self._use_cuda_kernel = use_cuda_kernel
        self._use_deepspeed = use_deepspeed
        self._model = None

    def initialize(self) -> None:
        if self._model is not None:
            return

        logger.info("Loading IndexTTS2 model (this may take a moment)...")

        if not self._indextts_dir.exists():
            raise FileNotFoundError(f"IndexTTS directory not found: {self._indextts_dir}")

        # Pin HF cache to index-tts/checkpoints/hf_cache so this engine stays
        # isolated from the other engines' caches. infer_v2.py reads
        # HF_HUB_CACHE; setdefault preserves any pre-existing override.
        os.environ.setdefault(
            "HF_HUB_CACHE",
            str(self._checkpoints / "hf_cache"),
        )

        # Add IndexTTS to Python path
        if str(self._indextts_dir) not in sys.path:
            sys.path.insert(0, str(self._indextts_dir))

        # CWD switch required by IndexTTS2 for relative path resolution
        original_cwd = os.getcwd()
        os.chdir(self._indextts_dir)
        try:
            from indextts.infer_v2 import IndexTTS2
            self._model = IndexTTS2(
                cfg_path=str(self._config),
                model_dir=str(self._checkpoints),
                use_fp16=self._use_fp16,
                use_cuda_kernel=self._use_cuda_kernel,
                use_deepspeed=self._use_deepspeed,
            )
        except ImportError as e:
            self._log_import_error(e)
            raise
        finally:
            os.chdir(original_cwd)

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None,
                 emotion_audio=None, emotion_alpha=1.0) -> bool:
        if not self._model:
            raise RuntimeError("Model not initialized. Call initialize() first.")

        original_cwd = os.getcwd()
        os.chdir(self._indextts_dir)
        try:
            # IndexTTS2 conditions on timbre and emotion separately. With no
            # emotion prompt it falls back to using the speaker prompt for
            # both, which is the historical behaviour.
            kwargs = {}
            if emotion_audio:
                kwargs["emo_audio_prompt"] = os.path.abspath(str(emotion_audio))
                kwargs["emo_alpha"] = emotion_alpha

            self._model.infer(
                spk_audio_prompt=os.path.abspath(str(reference_audio)),
                text=text,
                output_path=os.path.abspath(str(output_path)),
                use_random=False,
                verbose=False,
                speed=speed,
                **kwargs,
            )
            return True
        except Exception as e:
            logger.error(f"TTS generation failed: {e}")
            return False
        finally:
            os.chdir(original_cwd)

    def is_initialized(self) -> bool:
        return self._model is not None

    def _log_import_error(self, e):
        error_msg = str(e).lower()
        if '_kaldifst' in error_msg or 'dll load failed' in error_msg:
            logger.error("=" * 60)
            logger.error("DLL load failure detected!")
            logger.error("=" * 60)
            logger.error("")
            logger.error("Most common fix: Install Visual C++ Redistributable")
            logger.error("Download: https://aka.ms/vs/17/release/vc_redist.x64.exe")
            logger.error("Install, restart your PC, then try again.")
            logger.error("")
            logger.error("Other possible causes:")
            logger.error("- Python version mismatch (need 3.10 or 3.11, not 3.12+)")
            logger.error("- Corrupted dependencies (try: pip install -r index-tts/requirements.txt)")
            logger.error("")
            logger.error(f"Full error: {e}")
            logger.error("=" * 60)
        else:
            logger.error(f"Cannot import IndexTTS module: {e}")


class QwenTTSEngine(TTSEngine):
    """Qwen3-TTS voice cloning engine via subprocess worker.

    Runs qwen-tts/worker.py in a separate venv (qwen-tts/.venv/) to avoid
    dependency conflicts. The worker loads the model once and stays alive,
    communicating via stdin/stdout JSON protocol.
    """

    def __init__(self, model_name: str = "Qwen/Qwen3-TTS-12Hz-1.7B-Base", **kwargs):
        self._model_name = model_name
        self._qwen_dir = PROJECT_ROOT / "qwen-tts"
        self._python_exe = self._qwen_dir / ".venv" / "Scripts" / "python.exe"
        self._worker_script = self._qwen_dir / "worker.py"
        self._process = None
        self._stderr_thread = None

    def initialize(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return

        if not self._python_exe.exists():
            raise FileNotFoundError(
                f"Qwen TTS venv not found: {self._python_exe}\n"
                f"Run qwen-tts/setup_env.bat to create the environment."
            )

        if not self._worker_script.exists():
            raise FileNotFoundError(f"Worker script not found: {self._worker_script}")

        logger.info(f"Starting Qwen TTS worker (model: {self._model_name})...")

        # Pin HF cache to qwen-tts/hf_cache so this engine stays isolated from
        # the other engines' caches (previously HF_HOME was set globally by
        # run_web_ui.bat; now we scope it per-subprocess).
        qwen_hf_cache = self._qwen_dir / "hf_cache"
        qwen_hf_cache.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HF_HOME"] = str(qwen_hf_cache)

        self._process = subprocess.Popen(
            [str(self._python_exe), str(self._worker_script), self._model_name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self._qwen_dir),
            env=env,
        )

        # Forward worker stderr to our logger in a background thread
        self._stderr_thread = threading.Thread(
            target=self._forward_stderr, daemon=True
        )
        self._stderr_thread.start()

        # Wait for ready signal with timeout (model download/loading can take minutes)
        logger.info("Waiting for Qwen TTS model to load (this may take several minutes on first run)...")
        ready_timeout = 600  # 10 minutes for first-time model download
        try:
            from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self._process.stdout.readline)
                try:
                    raw = future.result(timeout=ready_timeout)
                except FuturesTimeoutError:
                    raise RuntimeError(
                        f"Qwen TTS worker did not become ready within {ready_timeout}s. "
                        f"Check qwen-tts/.venv/ setup and network connectivity."
                    )
            if not raw:
                raise RuntimeError("Worker process exited before sending ready signal.")
            response = json.loads(raw.decode("utf-8").strip())
            if response.get("status") != "ready":
                raise RuntimeError(f"Unexpected worker response: {response}")
        except Exception as e:
            self.shutdown()
            raise RuntimeError(f"Failed to start Qwen TTS worker: {e}") from e

        logger.info("Qwen TTS worker ready.")

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None,
                 emotion_audio=None, emotion_alpha=1.0) -> bool:
        if not self.is_initialized():
            raise RuntimeError("Worker not running. Call initialize() first.")

        if speed != 1.0:
            self._warn_unsupported("speed control", f"(speed={speed:.2f})")
        if emotion_audio:
            self._warn_unsupported(
                "a separate emotion prompt",
                "It has one prompt slot, already used for timbre.")

        request = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
            "language": "Chinese",
        }
        if ref_text:
            request["ref_text"] = ref_text

        try:
            self._process.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
            self._process.stdin.flush()

            raw = self._process.stdout.readline()
            if not raw:
                logger.error("Worker process died unexpectedly.")
                return False

            response = json.loads(raw.decode("utf-8").strip())
            if response.get("status") == "ok":
                return True

            logger.error("Qwen TTS generation failed: %s", response.get("message", "unknown"))
            return False

        except Exception as e:
            logger.error("Communication with Qwen TTS worker failed: %s", e)
            return False

    def is_initialized(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def shutdown(self):
        """Cleanly shut down the worker subprocess."""
        if self._process and self._process.poll() is None:
            try:
                self._process.stdin.write(json.dumps({"cmd": "shutdown"}).encode("utf-8") + b"\n")
                self._process.stdin.flush()
                self._process.wait(timeout=10)
            except Exception:
                self._process.terminate()
            logger.info("Qwen TTS worker stopped.")
        self._process = None

    def __del__(self):
        self.shutdown()

    def _forward_stderr(self):
        """Read worker stderr and forward to our logger."""
        try:
            for line in self._process.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.info("[QwenWorker] %s", text)
        except Exception:
            pass


class FishSpeechEngine(TTSEngine):
    """Fish Speech S2 voice cloning engine via subprocess worker.

    Runs fish-speech/worker.py in a separate venv (fish-speech/.venv/) to avoid
    dependency conflicts. The worker loads the model once and stays alive,
    communicating via stdin/stdout JSON protocol.
    """

    def __init__(self, fish_dir: Path = None, **kwargs):
        self._fish_dir = fish_dir or (PROJECT_ROOT / "fish-speech")
        self._python_exe = self._fish_dir / ".venv" / "Scripts" / "python.exe"
        self._worker_script = self._fish_dir / "worker.py"
        self._process = None
        self._stderr_thread = None

    def initialize(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return

        if not self._python_exe.exists():
            raise FileNotFoundError(
                f"Fish Speech venv not found: {self._python_exe}\n"
                f"Run install_dependencies.bat and select Fish Speech S2 to set up."
            )

        if not self._worker_script.exists():
            raise FileNotFoundError(f"Worker script not found: {self._worker_script}")

        logger.info("Starting Fish Speech S2 worker...")

        # Fish Speech uses checkpoints/s2-pro/ as a local_dir (not the HF cache
        # layout), so we don't set HF_HOME. Pass env explicitly for symmetry
        # with the other engines and so we can extend later.
        env = os.environ.copy()

        self._process = subprocess.Popen(
            [str(self._python_exe), str(self._worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self._fish_dir),
            env=env,
        )

        # Forward worker stderr to our logger in a background thread
        self._stderr_thread = threading.Thread(
            target=self._forward_stderr, daemon=True
        )
        self._stderr_thread.start()

        # Wait for ready signal (model loading can take minutes)
        logger.info("Waiting for Fish Speech S2 model to load (this may take several minutes on first run)...")
        ready_timeout = 600  # 10 minutes for first-time model download
        try:
            from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self._process.stdout.readline)
                try:
                    raw = future.result(timeout=ready_timeout)
                except FuturesTimeoutError:
                    raise RuntimeError(
                        f"Fish Speech S2 worker did not become ready within {ready_timeout}s. "
                        f"Check fish-speech/.venv/ setup and model download."
                    )
            if not raw:
                raise RuntimeError("Worker process exited before sending ready signal.")
            response = json.loads(raw.decode("utf-8").strip())
            if response.get("status") != "ready":
                raise RuntimeError(f"Unexpected worker response: {response}")
        except Exception as e:
            self.shutdown()
            raise RuntimeError(f"Failed to start Fish Speech S2 worker: {e}") from e

        logger.info("Fish Speech S2 worker ready.")

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None,
                 emotion_audio=None, emotion_alpha=1.0) -> bool:
        if not self.is_initialized():
            raise RuntimeError("Worker not running. Call initialize() first.")

        if speed != 1.0:
            self._warn_unsupported("speed control", f"(speed={speed:.2f})")
        if emotion_audio:
            self._warn_unsupported(
                "a separate emotion prompt",
                "It has one prompt slot, already used for timbre.")

        request = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
        }
        if ref_text:
            request["ref_text"] = ref_text

        try:
            self._process.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
            self._process.stdin.flush()

            raw = self._process.stdout.readline()
            if not raw:
                logger.error("Worker process died unexpectedly.")
                return False

            response = json.loads(raw.decode("utf-8").strip())
            if response.get("status") == "ok":
                return True

            logger.error("Fish Speech S2 generation failed: %s", response.get("message", "unknown"))
            return False

        except Exception as e:
            logger.error("Communication with Fish Speech S2 worker failed: %s", e)
            return False

    def is_initialized(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def shutdown(self):
        """Cleanly shut down the worker subprocess."""
        if self._process and self._process.poll() is None:
            try:
                self._process.stdin.write(json.dumps({"cmd": "shutdown"}).encode("utf-8") + b"\n")
                self._process.stdin.flush()
                self._process.wait(timeout=10)
            except Exception:
                self._process.terminate()
            logger.info("Fish Speech S2 worker stopped.")
        self._process = None

    def __del__(self):
        self.shutdown()

    def _forward_stderr(self):
        """Read worker stderr and forward to our logger."""
        try:
            for line in self._process.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.info("[FishWorker] %s", text)
        except Exception:
            pass


class VoxCPMEngine(TTSEngine):
    """VoxCPM2 voice cloning engine via subprocess worker.

    Runs voxcpm/worker.py in a separate venv (voxcpm/.venv/) to avoid
    dependency conflicts. The worker loads the model once and stays alive,
    communicating via stdin/stdout JSON protocol.
    """

    def __init__(self, voxcpm_dir: Path = None, **kwargs):
        self._voxcpm_dir = voxcpm_dir or (PROJECT_ROOT / "voxcpm")
        self._python_exe = self._voxcpm_dir / ".venv" / "Scripts" / "python.exe"
        self._worker_script = self._voxcpm_dir / "worker.py"
        self._process = None
        self._stderr_thread = None

    def initialize(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return

        if not self._python_exe.exists():
            raise FileNotFoundError(
                f"VoxCPM venv not found: {self._python_exe}\n"
                f"Run voxcpm/setup_env.bat to create the environment."
            )

        if not self._worker_script.exists():
            raise FileNotFoundError(f"Worker script not found: {self._worker_script}")

        logger.info("Starting VoxCPM2 worker...")

        # Pin HF cache to voxcpm/hf_cache so this engine stays isolated from
        # the other engines' caches (previously HF_HOME was set globally by
        # run_web_ui.bat; now we scope it per-subprocess).
        voxcpm_hf_cache = self._voxcpm_dir / "hf_cache"
        voxcpm_hf_cache.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HF_HOME"] = str(voxcpm_hf_cache)

        self._process = subprocess.Popen(
            [str(self._python_exe), str(self._worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self._voxcpm_dir),
            env=env,
        )

        # Forward worker stderr to our logger in a background thread
        self._stderr_thread = threading.Thread(
            target=self._forward_stderr, daemon=True
        )
        self._stderr_thread.start()

        # Wait for ready signal (model download/loading can take minutes)
        logger.info("Waiting for VoxCPM2 model to load (this may take several minutes on first run)...")
        ready_timeout = 600  # 10 minutes for first-time model download
        try:
            from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self._process.stdout.readline)
                try:
                    raw = future.result(timeout=ready_timeout)
                except FuturesTimeoutError:
                    raise RuntimeError(
                        f"VoxCPM2 worker did not become ready within {ready_timeout}s. "
                        f"Check voxcpm/.venv/ setup and network connectivity."
                    )
            if not raw:
                raise RuntimeError("Worker process exited before sending ready signal.")
            response = json.loads(raw.decode("utf-8").strip())
            if response.get("status") != "ready":
                raise RuntimeError(f"Unexpected worker response: {response}")
        except Exception as e:
            self.shutdown()
            raise RuntimeError(f"Failed to start VoxCPM2 worker: {e}") from e

        logger.info("VoxCPM2 worker ready.")

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None,
                 emotion_audio=None, emotion_alpha=1.0) -> bool:
        if not self.is_initialized():
            raise RuntimeError("Worker not running. Call initialize() first.")

        if speed != 1.0:
            self._warn_unsupported("speed control", f"(speed={speed:.2f})")
        if emotion_audio:
            self._warn_unsupported(
                "a separate emotion prompt",
                "It has one prompt slot, already used for timbre.")

        request = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
        }
        if ref_text:
            request["ref_text"] = ref_text

        try:
            self._process.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
            self._process.stdin.flush()

            raw = self._process.stdout.readline()
            if not raw:
                logger.error("Worker process died unexpectedly.")
                return False

            response = json.loads(raw.decode("utf-8").strip())
            if response.get("status") == "ok":
                return True

            logger.error("VoxCPM2 generation failed: %s", response.get("message", "unknown"))
            return False

        except Exception as e:
            logger.error("Communication with VoxCPM2 worker failed: %s", e)
            return False

    def is_initialized(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def shutdown(self):
        """Cleanly shut down the worker subprocess."""
        if self._process and self._process.poll() is None:
            try:
                self._process.stdin.write(json.dumps({"cmd": "shutdown"}).encode("utf-8") + b"\n")
                self._process.stdin.flush()
                self._process.wait(timeout=10)
            except Exception:
                self._process.terminate()
            logger.info("VoxCPM2 worker stopped.")
        self._process = None

    def __del__(self):
        self.shutdown()

    def _forward_stderr(self):
        """Read worker stderr and forward to our logger."""
        try:
            for line in self._process.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.info("[VoxCPMWorker] %s", text)
        except Exception:
            pass


class MockEngine(TTSEngine):
    """Dependency-free fake engine for tests and `tools/smoke.py`.

    Writes a valid mono 16-bit WAV instantly instead of running a model, so the
    whole pipeline (generate -> LIP -> pack -> deploy) can be exercised in
    milliseconds without a GPU.

    Every generate() call is appended to a JSONL log. That log is the primary
    assertion surface for the resume tests: after a completed run, a second run
    must append *zero* new lines. Because it is written per-call it also
    survives the simulated crashes used by the crash-recovery tests.

    Environment overrides (so subprocess-based runs can be steered too):
      CVP_MOCK_LOG        path to the JSONL call log
      CVP_MOCK_CRASH_AT   raise RuntimeError on the Nth call (1-based)
      CVP_MOCK_FAIL_RATE  fraction of calls that return False, chosen
                          deterministically from the output filename so runs
                          are reproducible
    """

    CHAR_SECONDS = 0.24  # matches generate_voice.calculate_dynamic_speed
    SAMPLE_RATE = 22050

    def __init__(self, log_path=None, crash_at=None, fail_rate=None, **kwargs):
        env_log = os.environ.get("CVP_MOCK_LOG")
        self._log_path = Path(log_path) if log_path else (Path(env_log) if env_log else None)

        if crash_at is None:
            crash_at = os.environ.get("CVP_MOCK_CRASH_AT")
        self._crash_at = int(crash_at) if crash_at else None

        if fail_rate is None:
            fail_rate = os.environ.get("CVP_MOCK_FAIL_RATE")
        self._fail_rate = float(fail_rate) if fail_rate else 0.0

        self._initialized = False
        self.call_count = 0

    def initialize(self) -> None:
        self._initialized = True

    def is_initialized(self) -> bool:
        return self._initialized

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None,
                 emotion_audio=None, emotion_alpha=1.0, **kwargs) -> bool:
        if not self._initialized:
            raise RuntimeError("Model not initialized. Call initialize() first.")

        self.call_count += 1
        self._append_log({
            "call": self.call_count,
            "stem": Path(output_path).stem,
            "text": text,
            "reference_audio": str(reference_audio),
            "ref_text": ref_text,
            "speed": speed,
            # Recorded so tests can assert which reference mode was used
            # without inspecting audio.
            "emotion_audio": str(emotion_audio) if emotion_audio else None,
            "emotion_alpha": emotion_alpha,
            "extra": {k: str(v) for k, v in kwargs.items()},
            "timestamp": time.time(),
        })

        if self._crash_at is not None and self.call_count >= self._crash_at:
            raise RuntimeError(
                f"MockEngine simulated crash on call {self.call_count} (CVP_MOCK_CRASH_AT)"
            )

        if self._fail_rate > 0 and self._bucket(output_path) < self._fail_rate:
            logger.warning("MockEngine simulated failure for %s", output_path)
            return False

        self._write_wav(output_path, text, reference_audio, speed)
        return True

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def _bucket(key) -> float:
        """Stable [0, 1) value derived from a string — reproducible across runs."""
        digest = hashlib.md5(str(key).encode("utf-8")).hexdigest()[:8]
        return int(digest, 16) / 0xFFFFFFFF

    def _append_log(self, entry: dict) -> None:
        if not self._log_path:
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning("MockEngine could not write call log: %s", e)

    def _write_wav(self, output_path, text, reference_audio, speed) -> None:
        duration = max(0.5, len(text) * self.CHAR_SECONDS / max(speed, 0.01))
        n_frames = int(duration * self.SAMPLE_RATE)
        # Pitch derived from the reference so different speakers are audibly
        # distinct when a human does spot-check a smoke run.
        freq = 180 + self._bucket(reference_audio) * 220

        samples = array.array("h")
        step = 2 * math.pi * freq / self.SAMPLE_RATE
        for i in range(n_frames):
            samples.append(int(12000 * math.sin(step * i)))

        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(output_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.SAMPLE_RATE)
            wf.writeframes(samples.tobytes())


def read_mock_log(log_path) -> list:
    """Read a MockEngine JSONL call log. Missing file -> empty list."""
    path = Path(log_path)
    if not path.exists():
        return []
    entries = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


# Engines offered to end users. MockEngine is deliberately excluded — it is
# registered in create_engine() but never advertised in the Web UI dropdown.
USER_FACING_ENGINES = ("indextts2", "qwen", "fish", "voxcpm")


def create_engine(engine_name: str = DEFAULT_ENGINE, perf: dict | None = None,
                  **kwargs) -> TTSEngine:
    """Factory function to create a TTS engine by name.

    `perf` carries the switches from DEFAULT_PERF. Engines that cannot use a
    given switch ignore it, so callers can pass one dict regardless of engine.
    """
    engines = {
        "indextts2": IndexTTS2Engine,
        "qwen": QwenTTSEngine,
        "fish": FishSpeechEngine,
        "voxcpm": VoxCPMEngine,
        "mock": MockEngine,
    }

    engine_cls = engines.get(engine_name.lower())
    if not engine_cls:
        raise ValueError(f"Unknown engine: {engine_name}. Available: {list(engines.keys())}")

    if perf:
        flags = resolve_perf(perf)
        if engine_cls is IndexTTS2Engine:
            kwargs.setdefault("use_fp16", flags["fp16"])
            kwargs.setdefault("use_cuda_kernel", flags["cuda_kernel"])
            kwargs.setdefault("use_deepspeed", flags["deepspeed"])
        else:
            enabled = [k for k, v in flags.items() if v]
            if enabled:
                logger.info("Engine %r ignores performance flags: %s",
                            engine_name, ", ".join(enabled))

    return engine_cls(**kwargs)
