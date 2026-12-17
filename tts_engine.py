"""
TTS Engine abstraction layer.
Supports VoxCPM2, IndexTTS2, Fun-CosyVoice3-0.5B, Qwen3-TTS, and Fish Speech S2
via isolated subprocess workers, plus a dependency-free MockEngine used by the
test harness.
"""
from __future__ import annotations

import array
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import hashlib
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
import wave
from abc import ABC, abstractmethod
from pathlib import Path

import model_files

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent

DEFAULT_ENGINE = "voxcpm"

DEFAULT_PERF = {
    "fp16": False,
    "cuda_kernel": False,
    "deepspeed": False,
}


def resolve_hf_snapshot(engine_cache: Path, repo_dir_name: str) -> tuple[Path | None, Path]:
    """Locate a complete HuggingFace snapshot across engine-local and global caches.

    Checks ``engine_cache``, ``$HF_HOME``, and ``~/.cache/huggingface`` in order,
    requiring every file the model needs (`model_files.HUB`) so an interrupted download
    neither counts as installed nor shadows a complete cache elsewhere.

    Returns ``(snapshot_dir_or_None, winning_hf_home)``.
    """
    candidates: list[Path] = [Path(engine_cache)]
    hf_env = os.environ.get("HF_HOME")
    if hf_env:
        candidates.append(Path(hf_env))
    candidates.append(Path.home() / ".cache" / "huggingface")

    for cache_root in candidates:
        for hub in (cache_root / "hub", cache_root):
            snapshots_root = hub / repo_dir_name / "snapshots"
            if not snapshots_root.is_dir():
                continue
            try:
                revs = sorted(
                    (p for p in snapshots_root.iterdir() if p.is_dir()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                continue
            for rev in revs:
                needed = model_files.HUB.get(repo_dir_name)
                try:
                    complete = not model_files.missing(rev, needed) if needed else any(
                        f.is_file() and f.suffix.lower() in (".safetensors", ".bin")
                        for f in rev.iterdir()
                    )
                except OSError:
                    complete = False
                if complete:
                    return rev, cache_root

    return None, Path(engine_cache)


def resolve_perf(perf: dict | None = None) -> dict:
    """Merge user-supplied performance flags over the defaults."""
    merged = dict(DEFAULT_PERF)
    if perf:
        merged.update({k: v for k, v in perf.items() if k in DEFAULT_PERF})
    return merged


class TTSEngine(ABC):
    """Base class for TTS engines."""

    _unsupported_warned: set | None = None
    last_error: str = ""

    def _warn_unsupported(self, feature: str, detail: str = "") -> None:
        if self.__class__._unsupported_warned is None:
            self.__class__._unsupported_warned = set()
        if feature in self.__class__._unsupported_warned:
            return
        self.__class__._unsupported_warned.add(feature)
        logger.warning(
            "%s does not support %s; ignoring it.%s",
            self.__class__.__name__,
            feature,
            f" {detail}" if detail else "",
        )

    @abstractmethod
    def initialize(self) -> None:
        """Load model weights and prepare for inference."""

    @abstractmethod
    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
    ) -> bool:
        """Synthesize speech audio into `output_path`."""

    @abstractmethod
    def is_initialized(self) -> bool:
        pass

    def design_voice(
        self,
        text: str,
        instruct: str,
        output_path: str,
        *,
        seed: int | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        temperature: float | None = None,
    ) -> bool:
        """Synthesize a brand-new voice from a natural-language persona description (`instruct`)
        without requiring any reference audio file."""
        self.last_error = f"{self.__class__.__name__} does not support zero-reference voice design."
        self._warn_unsupported("zero-reference voice design", "Use qwen_design or voxcpm instead.")
        return False

    def shutdown(self) -> None:
        """Optional cleanup hook for subprocess-backed engines."""
        pass


class _SubprocessJSONEngine(TTSEngine):
    """Shared thread-safe JSON-over-stdio worker manager."""

    worker_tag: str = "Worker"
    ready_timeout: int = 600
    generate_timeout: int = 180

    def __init__(self, python_exe: Path, worker_script: Path, cwd: Path,
                 extra_args: list[str] | None = None, env_overrides: dict[str, str] | None = None):
        self._python_exe = Path(python_exe)
        self._worker_script = Path(worker_script)
        self._cwd = Path(cwd)
        self._extra_args = list(extra_args or [])
        self._env_overrides = dict(env_overrides or {})
        self._process: subprocess.Popen | None = None
        self._stderr_thread: threading.Thread | None = None
        self._io_lock = threading.Lock()

    def is_initialized(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _start_worker(self, setup_hint: str) -> None:
        if self.is_initialized():
            return
        if not self._python_exe.exists():
            raise FileNotFoundError(
                f"{self.worker_tag} venv not found: {self._python_exe}\n{setup_hint}"
            )
        if not self._worker_script.exists():
            raise FileNotFoundError(f"Worker script not found: {self._worker_script}")

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(self._env_overrides)

        cmd = [str(self._python_exe), str(self._worker_script), *self._extra_args]
        logger.info("Starting %s (%s)...", self.worker_tag, " ".join(cmd))

        self._process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self._cwd),
            env=env,
        )
        self._stderr_thread = threading.Thread(target=self._forward_stderr, daemon=True)
        self._stderr_thread.start()

        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self._process.stdout.readline)
                try:
                    raw = future.result(timeout=self.ready_timeout)
                except FuturesTimeoutError as exc:
                    # Leaving this block waits for readline, so the process has to go first.
                    self._process.kill()
                    raise RuntimeError(
                        f"{self.worker_tag} did not become ready within {self.ready_timeout}s."
                    ) from exc
            if not raw:
                raise RuntimeError(f"{self.worker_tag} exited before sending ready signal.")
            response = json.loads(raw.decode("utf-8", errors="replace").strip())
            if response.get("status") != "ready":
                raise RuntimeError(f"Unexpected {self.worker_tag} response: {response}")
        except Exception as exc:
            self.shutdown()
            raise RuntimeError(f"Failed to start {self.worker_tag}: {exc}") from exc

        logger.info("%s ready.", self.worker_tag)

    def _send_request(self, request: dict) -> bool:
        if not self.is_initialized():
            raise RuntimeError(f"{self.worker_tag} not running. Call initialize() first.")
        with self._io_lock:
            try:
                assert self._process is not None and self._process.stdin and self._process.stdout
                self._process.stdin.write(
                    json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
                )
                self._process.stdin.flush()

                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(self._process.stdout.readline)
                    try:
                        raw = future.result(timeout=self.generate_timeout)
                    except FuturesTimeoutError:
                        self.last_error = f"{self.worker_tag} timed out after {self.generate_timeout}s"
                        logger.error(
                            "%s timed out after %ds during generation; restarting worker.",
                            self.worker_tag,
                            self.generate_timeout,
                        )
                        self.shutdown()
                        return False

                if not raw:
                    self.last_error = f"{self.worker_tag} exited unexpectedly"
                    logger.error("%s died unexpectedly.", self.worker_tag)
                    return False

                response = json.loads(raw.decode("utf-8", errors="replace").strip())
                if response.get("status") == "ok":
                    self.last_error = ""
                    return True

                self.last_error = str(response.get("message", "unknown error"))
                logger.error(
                    "%s generation failed: %s",
                    self.worker_tag,
                    self.last_error,
                )
                return False
            except Exception as exc:
                self.last_error = str(exc)
                logger.error("Communication with %s failed: %s", self.worker_tag, exc)
                return False

    def shutdown(self) -> None:
        if self._process and self._process.poll() is None:
            try:
                if self._process.stdin:
                    self._process.stdin.write(b'{"cmd": "shutdown"}\n')
                    self._process.stdin.flush()
                self._process.wait(timeout=10)
            except Exception:
                self._process.terminate()
            logger.info("%s stopped.", self.worker_tag)
        self._process = None

    def __del__(self) -> None:
        try:
            self.shutdown()
        except Exception:
            pass

    def _forward_stderr(self) -> None:
        try:
            assert self._process is not None and self._process.stderr
            for line in self._process.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.info("[%s] %s", self.worker_tag, text)
        except Exception:
            pass


class IndexTTS2Engine(_SubprocessJSONEngine):
    """IndexTTS2 voice cloning engine via isolated subprocess worker.

    Runs `index-tts/worker.py` in `index-tts/.venv/`, eliminating thread-unsafe
    `os.chdir()` in the host process and allowing the Web UI root venv to drive
    IndexTTS2 directly. Falls back to in-process import only if invoked inside
    an already-active `index-tts` environment without `.venv/Scripts/python.exe`.
    """

    worker_tag = "IndexTTS2Worker"

    def __init__(
        self,
        indextts_dir: Path | None = None,
        use_fp16: bool = False,
        use_cuda_kernel: bool = False,
        use_deepspeed: bool = False,
        **kwargs,
    ):
        self._indextts_dir = Path(indextts_dir or (PROJECT_ROOT / "index-tts"))
        self._checkpoints = self._indextts_dir / "checkpoints"
        self._use_fp16 = use_fp16
        self._use_cuda_kernel = use_cuda_kernel
        self._use_deepspeed = use_deepspeed
        self._inproc_model = None

        extra_args: list[str] = []
        if use_fp16:
            extra_args.append("--fp16")
        if use_cuda_kernel:
            extra_args.append("--cuda-kernel")
        if use_deepspeed:
            extra_args.append("--deepspeed")

        hf_cache = self._checkpoints / "hf_cache"
        aux_repos = (
            "models--facebook--w2v-bert-2.0",
            "models--amphion--MaskGCT",
            "models--funasr--campplus",
            "models--nvidia--bigvgan_v2_22khz_80band_256x",
        )
        # Prefer local checkpoints/hf_cache if complete; otherwise fall back to ~/.cache/huggingface/hub
        local_complete = all(
            resolve_hf_snapshot(hf_cache, repo)[0] is not None for repo in aux_repos
        )
        home_hf = Path.home() / ".cache" / "huggingface"
        home_complete = (not local_complete) and all(
            resolve_hf_snapshot(home_hf, repo)[0] is not None for repo in aux_repos
        )
        effective_hf_hub_cache = (
            (home_hf / "hub") if home_complete else hf_cache
        )
        overrides = {"HF_HUB_CACHE": str(effective_hf_hub_cache)}
        if local_complete or home_complete:
            overrides["HF_HUB_OFFLINE"] = "1"
            overrides["TRANSFORMERS_OFFLINE"] = "1"

        super().__init__(
            python_exe=self._indextts_dir / ".venv" / "Scripts" / "python.exe",
            worker_script=self._indextts_dir / "worker.py",
            cwd=self._indextts_dir,
            extra_args=extra_args,
            env_overrides=overrides,
        )

    def initialize(self) -> None:
        if self.is_initialized():
            return
        if self._python_exe.exists() and self._worker_script.exists():
            self._checkpoints.mkdir(parents=True, exist_ok=True)
            (self._checkpoints / "hf_cache").mkdir(parents=True, exist_ok=True)
            self._start_worker(
                "Run install_dependencies.bat and select [1] IndexTTS2 to set up."
            )
            return

        # Fallback if running directly from an external Python env with indextts installed
        if not self._indextts_dir.exists():
            raise FileNotFoundError(f"IndexTTS directory not found: {self._indextts_dir}")
        os.environ.setdefault("HF_HUB_CACHE", str(self._checkpoints / "hf_cache"))
        if str(self._indextts_dir) not in sys.path:
            sys.path.insert(0, str(self._indextts_dir))
        original_cwd = os.getcwd()
        os.chdir(self._indextts_dir)
        try:
            from indextts.infer_v2 import IndexTTS2
            self._inproc_model = IndexTTS2(
                cfg_path=str(self._checkpoints / "config.yaml"),
                model_dir=str(self._checkpoints),
                use_fp16=self._use_fp16,
                use_cuda_kernel=self._use_cuda_kernel,
                use_deepspeed=self._use_deepspeed,
            )
        finally:
            os.chdir(original_cwd)

    def is_initialized(self) -> bool:
        return super().is_initialized() or (self._inproc_model is not None)

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
    ) -> bool:
        if super().is_initialized():
            req: dict = {
                "cmd": "generate",
                "ref_audio": os.path.abspath(str(reference_audio)),
                "text": text,
                "output": os.path.abspath(str(output_path)),
                "speed": speed,
                "emotion_alpha": emotion_alpha,
            }
            if emo_vector is not None:
                req["emo_vector"] = list(emo_vector)
            elif control:
                req["emo_text"] = control
            elif emotion_audio:
                req["emotion_audio"] = os.path.abspath(str(emotion_audio))
            return self._send_request(req)

        if not self._inproc_model:
            raise RuntimeError("Model not initialized. Call initialize() first.")
        original_cwd = os.getcwd()
        os.chdir(self._indextts_dir)
        try:
            kwargs: dict = {}
            if emo_vector is not None:
                kwargs["emo_vector"] = list(emo_vector)
                kwargs["emo_alpha"] = emotion_alpha
            elif control:
                kwargs["use_emo_text"] = True
                kwargs["emo_text"] = control
                kwargs["emo_alpha"] = emotion_alpha
            elif emotion_audio:
                kwargs["emo_audio_prompt"] = os.path.abspath(str(emotion_audio))
                kwargs["emo_alpha"] = emotion_alpha
            self._inproc_model.infer(
                spk_audio_prompt=os.path.abspath(str(reference_audio)),
                text=text,
                output_path=os.path.abspath(str(output_path)),
                use_random=False,
                verbose=False,
                speed=speed,
                **kwargs,
            )
            return True
        except Exception as exc:
            logger.error("IndexTTS2 generation failed: %s", exc)
            return False
        finally:
            os.chdir(original_cwd)


class VoxCPMEngine(_SubprocessJSONEngine):
    """VoxCPM2 voice cloning engine via subprocess worker."""

    worker_tag = "VoxCPMWorker"

    def __init__(self, voxcpm_dir: Path | None = None, **kwargs):
        self._voxcpm_dir = Path(voxcpm_dir or (PROJECT_ROOT / "voxcpm"))
        hf_cache = self._voxcpm_dir / "hf_cache"
        snap_dir, winning_hf_home = resolve_hf_snapshot(hf_cache, "models--openbmb--VoxCPM2")
        overrides = {"HF_HOME": str(winning_hf_home)}
        if snap_dir is not None:
            overrides["VOXCPM_LOCAL_MODEL_DIR"] = str(snap_dir)
            overrides["HF_HUB_OFFLINE"] = "1"
            overrides["TRANSFORMERS_OFFLINE"] = "1"
        super().__init__(
            python_exe=self._voxcpm_dir / ".venv" / "Scripts" / "python.exe",
            worker_script=self._voxcpm_dir / "worker.py",
            cwd=self._voxcpm_dir,
            env_overrides=overrides,
        )

    def initialize(self) -> None:
        (self._voxcpm_dir / "hf_cache").mkdir(parents=True, exist_ok=True)
        self._start_worker("Run install_dependencies.bat and select VoxCPM2 to set up.")

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
        seed: int | None = None,
    ) -> bool:
        if speed != 1.0:
            self._warn_unsupported("explicit speed multiplier", f"(speed={speed:.2f}; use control prompt instead)")
        request: dict = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
            "denoise": bool(denoise),
            "use_cn_anchor": bool(use_cn_anchor),
        }
        if seed is not None:
            request["seed"] = int(seed)
        if emotion_audio and ref_text and cloning_mode == "ultimate":
            request["acting_wav"] = os.path.abspath(str(emotion_audio))
        if ref_text:
            request["ref_text"] = ref_text
        if control:
            request["control"] = control
        if cloning_mode and cloning_mode != "controllable":
            request["cloning_mode"] = cloning_mode
        if cfg_value is not None:
            request["cfg_value"] = float(cfg_value)
        if inference_timesteps is not None:
            request["inference_timesteps"] = int(inference_timesteps)
        return self._send_request(request)

    def design_voice(
        self,
        text: str,
        instruct: str,
        output_path: str,
        *,
        seed: int | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        temperature: float | None = None,
    ) -> bool:
        request: dict = {
            "cmd": "design",
            "text": text,
            "instruct": instruct,
            "output": os.path.abspath(str(output_path)),
        }
        if seed is not None:
            request["seed"] = int(seed)
        if cfg_value is not None:
            request["cfg_value"] = float(cfg_value)
        if inference_timesteps is not None:
            request["inference_timesteps"] = int(inference_timesteps)
        return self._send_request(request)


def cosyvoice3_model(cosy_dir: Path) -> tuple[Path | None, Path]:
    """The complete model CosyVoice3 loads (or None), and the HF_HOME to use."""
    snapshot, hf_home = resolve_hf_snapshot(
        Path(cosy_dir) / "hf_cache", "models--FunAudioLLM--Fun-CosyVoice3-0.5B-2512")
    local = Path(cosy_dir) / "checkpoints" / "Fun-CosyVoice3-0.5B"
    if not model_files.missing(local, model_files.COSYVOICE3):
        return local, hf_home
    return snapshot, hf_home


class CosyVoice3Engine(_SubprocessJSONEngine):
    """Fun-CosyVoice3-0.5B (`FunAudioLLM/Fun-CosyVoice3-0.5B-2512`) worker engine."""

    worker_tag = "CosyVoice3Worker"

    def __init__(self, cosy_dir: Path | None = None,
                 model_name: str = "FunAudioLLM/Fun-CosyVoice3-0.5B-2512", **kwargs):
        self._cosy_dir = Path(cosy_dir or (PROJECT_ROOT / "cosyvoice"))
        model_dir, winning_hf_home = cosyvoice3_model(self._cosy_dir)
        effective_model = str(model_dir or model_name)
        overrides = {"HF_HOME": str(winning_hf_home)}
        if model_dir is not None:
            overrides["HF_HUB_OFFLINE"] = "1"
            overrides["TRANSFORMERS_OFFLINE"] = "1"
        super().__init__(
            python_exe=self._cosy_dir / ".venv" / "Scripts" / "python.exe",
            worker_script=self._cosy_dir / "worker.py",
            cwd=self._cosy_dir,
            extra_args=["--model", effective_model],
            env_overrides=overrides,
        )

    def initialize(self) -> None:
        (self._cosy_dir / "hf_cache").mkdir(parents=True, exist_ok=True)
        self._start_worker("Run install_dependencies.bat and select CosyVoice3 to set up.")

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
    ) -> bool:
        req: dict = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
            "speed": float(speed),
        }
        if ref_text:
            req["ref_text"] = ref_text
        if control:
            req["control"] = control
        if cloning_mode and cloning_mode != "controllable":
            req["cloning_mode"] = cloning_mode
        return self._send_request(req)


class QwenTTSEngine(_SubprocessJSONEngine):
    """Qwen3-TTS voice cloning engine via subprocess worker."""

    worker_tag = "QwenWorker"

    def __init__(self, model_name: str = "Qwen/Qwen3-TTS-12Hz-1.7B-Base", **kwargs):
        self._model_name = model_name
        self._qwen_dir = PROJECT_ROOT / "qwen-tts"
        hf_cache = self._qwen_dir / "hf_cache"
        snap_dir, winning_hf_home = resolve_hf_snapshot(
            hf_cache, "models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
        )
        effective_model = str(snap_dir) if snap_dir is not None else model_name
        overrides = {"HF_HOME": str(winning_hf_home)}
        if snap_dir is not None:
            overrides["HF_HUB_OFFLINE"] = "1"
            overrides["TRANSFORMERS_OFFLINE"] = "1"
        super().__init__(
            python_exe=self._qwen_dir / ".venv" / "Scripts" / "python.exe",
            worker_script=self._qwen_dir / "worker.py",
            cwd=self._qwen_dir,
            extra_args=[effective_model],
            env_overrides=overrides,
        )

    def initialize(self) -> None:
        (self._qwen_dir / "hf_cache").mkdir(parents=True, exist_ok=True)
        self._start_worker("Run install_dependencies.bat and select Qwen3-TTS to set up.")

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
    ) -> bool:
        if speed != 1.0:
            self._warn_unsupported("speed control", f"(speed={speed:.2f})")
        if emotion_audio:
            self._warn_unsupported("a separate emotion prompt", "Single prompt slot already used.")
        request: dict = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
            "language": "Chinese",
        }
        if ref_text:
            request["ref_text"] = ref_text
        return self._send_request(request)


class QwenVoiceDesignEngine(_SubprocessJSONEngine):
    """Qwen3-TTS-12Hz-1.7B-VoiceDesign engine for designing character voices from scratch."""

    worker_tag = "QwenVoiceDesignWorker"

    def __init__(self, model_name: str = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", **kwargs):
        self._model_name = model_name
        self._qwen_dir = PROJECT_ROOT / "qwen-tts"
        hf_cache = self._qwen_dir / "hf_cache"
        snap_dir, winning_hf_home = resolve_hf_snapshot(
            hf_cache, "models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign"
        )
        effective_model = str(snap_dir) if snap_dir is not None else model_name
        overrides = {"HF_HOME": str(winning_hf_home)}
        if snap_dir is not None:
            overrides["HF_HUB_OFFLINE"] = "1"
            overrides["TRANSFORMERS_OFFLINE"] = "1"
        super().__init__(
            python_exe=self._qwen_dir / ".venv" / "Scripts" / "python.exe",
            worker_script=self._qwen_dir / "worker.py",
            cwd=self._qwen_dir,
            extra_args=[effective_model],
            env_overrides=overrides,
        )

    def initialize(self) -> None:
        (self._qwen_dir / "hf_cache").mkdir(parents=True, exist_ok=True)
        self._start_worker(
            "Run: uv run python download_models.py --engine qwen_design"
        )

    def design_voice(
        self,
        text: str,
        instruct: str,
        output_path: str,
        *,
        seed: int | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        temperature: float | None = None,
    ) -> bool:
        request: dict = {
            "cmd": "design",
            "text": text,
            "instruct": instruct,
            "output": os.path.abspath(str(output_path)),
            "language": "Chinese",
        }
        if seed is not None:
            request["seed"] = int(seed)
        if temperature is not None:
            request["temperature"] = float(temperature)
        return self._send_request(request)

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
    ) -> bool:
        return self.design_voice(text=text, instruct=control or "", output_path=output_path)


class FishSpeechEngine(_SubprocessJSONEngine):
    """Legacy Fish Speech S2 engine (retained for compatibility/benchmarking)."""

    worker_tag = "FishWorker"

    def __init__(self, fish_dir: Path | None = None, **kwargs):
        self._fish_dir = Path(fish_dir or (PROJECT_ROOT / "fish-speech"))
        super().__init__(
            python_exe=self._fish_dir / ".venv" / "Scripts" / "python.exe",
            worker_script=self._fish_dir / "worker.py",
            cwd=self._fish_dir,
        )

    def initialize(self) -> None:
        self._start_worker("Fish Speech S2 is archived; use VoxCPM2, IndexTTS2, or CosyVoice3.")

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
    ) -> bool:
        if speed != 1.0:
            self._warn_unsupported("speed control", f"(speed={speed:.2f})")
        request: dict = {
            "cmd": "generate",
            "ref_audio": os.path.abspath(str(reference_audio)),
            "text": text,
            "output": os.path.abspath(str(output_path)),
        }
        if ref_text:
            request["ref_text"] = ref_text
        return self._send_request(request)


class MockEngine(TTSEngine):
    """Dependency-free fake engine for tests and `scripts/smoke.py`."""

    CHAR_SECONDS = 0.24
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

    def generate(
        self,
        reference_audio: str,
        text: str,
        output_path: str,
        speed: float = 1.0,
        ref_text: str | None = None,
        emotion_audio: str | None = None,
        emotion_alpha: float = 1.0,
        *,
        control: str | None = None,
        cloning_mode: str = "controllable",
        emo_vector: list[float] | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        denoise: bool = False,
        use_cn_anchor: bool = False,
        **kwargs,
    ) -> bool:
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
            "emotion_audio": str(emotion_audio) if emotion_audio else None,
            "emotion_alpha": emotion_alpha,
            "control": control,
            "cloning_mode": cloning_mode,
            "emo_vector": emo_vector,
            "cfg_value": cfg_value,
            "inference_timesteps": inference_timesteps,
            "denoise": denoise,
            "use_cn_anchor": use_cn_anchor,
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

    def design_voice(
        self,
        text: str,
        instruct: str,
        output_path: str,
        *,
        seed: int | None = None,
        cfg_value: float | None = None,
        inference_timesteps: int | None = None,
        temperature: float | None = None,
    ) -> bool:
        if not self._initialized:
            raise RuntimeError("Model not initialized. Call initialize() first.")
        self.call_count += 1
        seed_key = f"design:{instruct}:{seed if seed is not None else 0}"
        self._append_log({
            "call": self.call_count,
            "mode": "design",
            "stem": Path(output_path).stem,
            "text": text,
            "instruct": instruct,
            "seed": seed,
            "cfg_value": cfg_value,
            "inference_timesteps": inference_timesteps,
            "temperature": temperature,
            "timestamp": time.time(),
        })
        self._write_wav(output_path, text, seed_key, 1.0)
        return True

    @staticmethod
    def _bucket(key) -> float:
        digest = hashlib.md5(str(key).encode("utf-8")).hexdigest()[:8]
        return int(digest, 16) / 0xFFFFFFFF

    def _append_log(self, entry: dict) -> None:
        if not self._log_path:
            return
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("MockEngine could not write call log: %s", exc)

    def _write_wav(self, output_path, text, reference_audio, speed) -> None:
        duration = max(0.5, len(text) * self.CHAR_SECONDS / max(speed, 0.01))
        n_frames = int(duration * self.SAMPLE_RATE)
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


# Primary user-facing engines in Web UI (VoxCPM2 + IndexTTS2 + CosyVoice3 + Qwen3-TTS).
USER_FACING_ENGINES = ("voxcpm", "indextts2", "cosyvoice3", "qwen")
VOICE_DESIGN_ENGINES = ("qwen_design", "voxcpm")


def create_engine(engine_name: str = DEFAULT_ENGINE, perf: dict | None = None,
                  **kwargs) -> TTSEngine:
    """Factory function to create a TTS engine by name."""
    engines = {
        "voxcpm": VoxCPMEngine,
        "voxcpm_design": VoxCPMEngine,
        "indextts2": IndexTTS2Engine,
        "cosyvoice3": CosyVoice3Engine,
        "cosyvoice": CosyVoice3Engine,
        "qwen": QwenTTSEngine,
        "qwen_design": QwenVoiceDesignEngine,
        "fish": FishSpeechEngine,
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
                logger.info(
                    "Engine %r ignores performance flags: %s",
                    engine_name,
                    ", ".join(enabled),
                )

    return engine_cls(**kwargs)
