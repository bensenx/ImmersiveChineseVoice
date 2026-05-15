"""
TTS Engine abstraction layer.
Supports IndexTTS2, Qwen3-TTS, and Fish Speech S2 via subprocess workers.
"""
import json
import os
import subprocess
import sys
import logging
import threading
from abc import ABC, abstractmethod
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent


class TTSEngine(ABC):
    """Base class for TTS engines."""

    @abstractmethod
    def initialize(self) -> None:
        """Load model weights and prepare for inference."""
        pass

    @abstractmethod
    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str = None,
    ) -> bool:
        """
        Generate speech audio.

        Args:
            reference_audio: Path to reference audio for voice cloning.
            text: Chinese text to synthesize.
            output_path: Where to write the output WAV.
            speed: Speech rate multiplier (1.0 = natural).
            ref_text: Transcript of reference audio for voice cloning quality.
                      Used by Qwen3-TTS; ignored by IndexTTS2.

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

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None) -> bool:
        if not self._model:
            raise RuntimeError("Model not initialized. Call initialize() first.")

        original_cwd = os.getcwd()
        os.chdir(self._indextts_dir)
        try:
            self._model.infer(
                spk_audio_prompt=os.path.abspath(str(reference_audio)),
                text=text,
                output_path=os.path.abspath(str(output_path)),
                use_random=False,
                verbose=False,
                speed=speed,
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

    _speed_warned = False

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

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None) -> bool:
        if not self.is_initialized():
            raise RuntimeError("Worker not running. Call initialize() first.")

        if speed != 1.0 and not QwenTTSEngine._speed_warned:
            logger.warning("Qwen TTS does not support speed control. Ignoring speed=%.2f.", speed)
            QwenTTSEngine._speed_warned = True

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

    _speed_warned = False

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

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None) -> bool:
        if not self.is_initialized():
            raise RuntimeError("Worker not running. Call initialize() first.")

        if speed != 1.0 and not FishSpeechEngine._speed_warned:
            logger.warning("Fish Speech S2 does not support speed control. Ignoring speed=%.2f.", speed)
            FishSpeechEngine._speed_warned = True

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

    _speed_warned = False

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

    def generate(self, reference_audio, text, output_path, speed=1.0, ref_text=None) -> bool:
        if not self.is_initialized():
            raise RuntimeError("Worker not running. Call initialize() first.")

        if speed != 1.0 and not VoxCPMEngine._speed_warned:
            logger.warning("VoxCPM2 does not support speed control. Ignoring speed=%.2f.", speed)
            VoxCPMEngine._speed_warned = True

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


def create_engine(engine_name: str = "indextts2", **kwargs) -> TTSEngine:
    """Factory function to create a TTS engine by name."""
    engines = {
        "indextts2": IndexTTS2Engine,
        "qwen": QwenTTSEngine,
        "fish": FishSpeechEngine,
        "voxcpm": VoxCPMEngine,
    }

    engine_cls = engines.get(engine_name.lower())
    if not engine_cls:
        raise ValueError(f"Unknown engine: {engine_name}. Available: {list(engines.keys())}")

    return engine_cls(**kwargs)
