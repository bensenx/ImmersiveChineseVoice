"""Generate voice files for lines that were never recorded.

The rest of this project re-voices dialogue that already exists: every line has
an original audio file to clone from and a filename the game already expects.
A mod author adding a new NPC has neither. What they do have is a list of
filenames the Creation Kit expects, the text of each line, and a voice they
want it to sound like.

Everything downstream of "make a WAV" is identical to the existing pipeline —
Runalip for the .lip, xWMAEncode + BmlFuzEncode for the .fuz — so this module
is mostly about the two things that differ:

  * the reference voice comes from a voice bank (a game voice type, or the
    author's own recordings) rather than from the line's own audio, because
    there is no such audio;
  * the output is a standalone, drop-in mod folder rather than an edit to an
    existing one.

The result is `<output_dir>/sound/voice/<plugin>/<voice_type>/<stem>.fuz`,
which is exactly where Skyrim looks.

Language is not a constraint here: `utils.get_pinyin_text` passes Latin text
through untouched, and FaceFX lip-syncs from those phonemes directly, so an
English line gets correct lip-sync from the same code path a Chinese one does.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import io
import logging
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

import batch_tuning as tuning
from director_audio import publish_checked
from director_perf import generate_audible
from audio_fx import apply_vocal_fx_preset, normalize_to_target_dbfs
from tts_engine import DEFAULT_ENGINE, create_engine
from utils import (
    GenerationManifest, check_path_part, convert_audio_to_wav, get_pinyin_text, run_runalip,
)
from voice_bank import build_bank_from_files, build_voice_bank
from voice_profiles import get_skyrim_pinyin
from yakitori_pack import process_single_file

logger = logging.getLogger(__name__)

#: Skyrim resolves voice files by exact name. Anything the Creation Kit can
#: produce fits this; anything that does not is a typo or a pasted path.
_SAFE_STEM = re.compile(r"^[A-Za-z0-9_\-.]+$")

AUDIO_SUFFIXES = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".xwm", ".fuz"}


@dataclass
class StudioLine:
    """One line to voice: the filename the plugin expects, and what to say."""
    file_name: str
    text: str

    @property
    def stem(self) -> str:
        return Path(self.file_name.strip()).stem

    def problem(self) -> str | None:
        """Why this line cannot be generated, or None."""
        if not self.text.strip():
            return "台词为空"
        raw = self.file_name.strip()
        if not raw:
            return "文件名为空"
        if "/" in raw or "\\" in raw:
            # Taking the basename would quietly ignore the folders they typed
            # and put the file somewhere else than they asked.
            return f"只填文件名，不要带路径：{raw}"
        stem = self.stem
        if not stem:
            return "文件名为空"
        if not _SAFE_STEM.match(stem):
            return f"文件名含非法字符：{stem}"
        return None


@dataclass
class StudioResult:
    file_name: str
    text: str
    fuz: Path | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.fuz is not None


@dataclass
class StudioJob:
    """Everything one batch needs. Kept as a value so the Web UI, the CLI and
    the tests all describe a job the same way."""
    lines: list[StudioLine]
    plugin: str
    voice_type: str
    reference: Path | None = None
    output_dir: Path = Path(".")
    engine_name: str = DEFAULT_ENGINE
    speed: float = 1.0
    emotion_alpha: float = 1.0
    designed_voice_id: str = ""
    control: str = ""
    fx_preset: str = "none"
    cfg_value: float = 2.1
    inference_timesteps: int = 16
    extras: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def parse_line_table(text: str) -> tuple[list[StudioLine], list[str]]:
    """Read `filename<TAB|,>text` rows pasted in or exported from a tool.

    Returns (lines, errors). Tab first, then comma: Creation Kit dialogue
    exports are tab-separated, and dialogue text is full of commas, so
    splitting on a comma when a tab is present would cut a line in half.
    """
    lines: list[StudioLine] = []
    errors: list[str] = []

    for n, raw in enumerate(text.splitlines(), 1):
        row = raw.strip()
        if not row or row.startswith("#"):
            continue
        if "\t" in row:
            file_name, _, body = row.partition("\t")
        elif "," in row:
            parsed = next(csv.reader(io.StringIO(row)), [])
            if len(parsed) < 2:
                errors.append(f"第 {n} 行：无法拆分文件名与台词")
                continue
            file_name, body = parsed[0], ",".join(parsed[1:])
        else:
            errors.append(f"第 {n} 行：缺少分隔符（文件名 <Tab> 台词）")
            continue

        line = StudioLine(file_name.strip(), body.strip())
        problem = line.problem()
        if problem:
            errors.append(f"第 {n} 行：{problem}")
            continue
        lines.append(line)

    seen: dict[str, int] = {}
    for line in lines:
        key = line.stem.lower()
        seen[key] = seen.get(key, 0) + 1
    for stem, count in seen.items():
        if count > 1:
            # One filename cannot hold two lines; whichever ran last would win
            # silently and the author would hear the wrong take in game.
            errors.append(f"文件名重复 {count} 次：{stem}")

    return lines, errors


def reference_from_voice_type(source_root: Path, plugin: str, voice_type: str,
                              *, cache_dir: Path | None = None) -> Path | None:
    """A bank pooled from a game voice type — the 'sound like a vanilla NPC' case."""
    return build_voice_bank(source_root, plugin, voice_type, cache_dir=cache_dir)


def reference_from_recordings(paths: list[Path], out_path: Path) -> Path | None:
    """A bank pooled from the author's own audio.

    Accepts a folder or a list of files so "point at the folder of takes I just
    recorded" works without asking anyone to pick the best one by hand.
    """
    files: list[Path] = []
    for path in paths:
        path = Path(path)
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob("*")
                                if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES))
        elif path.is_file():
            files.append(path)
    if not files:
        return None
    return build_bank_from_files(files, out_path)


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

def synthesize(job: StudioJob, *, progress=None) -> list[StudioResult]:
    """Generate every line in the job, returning one result per line.

    A failing line does not abort the batch: an author generating forty lines
    should get the thirty-nine that worked plus a list of what to fix, not
    nothing.
    """
    from mo2_pipeline import _get_engine, shutdown_cached_engines

    check_path_part(job.plugin, "插件名")
    check_path_part(job.voice_type, "语音类型")
    results: list[StudioResult] = []
    todo: list[StudioLine] = []
    for line in job.lines:
        problem = line.problem()
        if problem:
            results.append(StudioResult(line.file_name, line.text, error=problem))
        else:
            todo.append(line)

    if not todo:
        return results

    resolved_ref: Path | None = Path(job.reference) if job.reference else None
    effective_control = job.control
    effective_fx = job.fx_preset
    if job.designed_voice_id:
        from voice_design import DesignedVoiceStore
        dv = DesignedVoiceStore.load().get(job.designed_voice_id)
        if dv is None or not Path(dv.wav_path).is_file():
            raise FileNotFoundError(f"Designed voice not found in library: {job.designed_voice_id}")
        resolved_ref = Path(dv.wav_path)
        if not effective_control and dv.recommended_control:
            effective_control = dv.recommended_control
        if (not effective_fx or effective_fx == "none") and dv.recommended_fx != "none":
            effective_fx = dv.recommended_fx

    if resolved_ref is None or not resolved_ref.exists():
        raise FileNotFoundError(f"Reference audio missing: {resolved_ref}")

    if len({line.stem.casefold() for line in todo}) != len(todo):
        raise ValueError("同一批次内不能有重复文件名")
    perf = job.extras.get("perf") or {}
    steps = job.inference_timesteps
    if job.engine_name == "voxcpm" and perf.get("batch_steps") in tuning.STEP_OPTIONS:
        steps = perf["batch_steps"]
    if tuning.may_parallelize(len(todo), perf):
        shutdown_cached_engines()
    plan = tuning.live_plan(job.engine_name, len(todo), perf, steps=steps)
    job.extras["batch_plan"] = plan
    workers = plan["workers"]
    logger.info("Studio batch plan: %s", plan)
    output_dir = Path(job.output_dir)
    final_dir = output_dir / "sound" / "voice" / job.plugin / job.voice_type
    final_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        ref_for_tts = resolved_ref
        if ref_for_tts.suffix.lower() != ".wav":
            decoded_ref = tmp / "_studio_ref.wav"
            if not convert_audio_to_wav(ref_for_tts, decoded_ref, temp_dir=tmp):
                raise RuntimeError(f"无法解码参考音频文件：{ref_for_tts}")
            ref_for_tts = decoded_ref

        # Runalip walks <src_voice_root>/<Plugin>/<VoiceType>/<File Name>, so
        # the root handed to it must be the sound/voice root — see CLAUDE.md.
        voice_root = tmp / "sound" / "voice"
        wav_dir = voice_root / job.plugin / job.voice_type
        wav_dir.mkdir(parents=True, exist_ok=True)

        generated: list[tuple[StudioLine, Path]] = []
        # Each parallel thread owns one independent subprocess and its reference cache.
        local = threading.local()
        engines = []
        single = _get_engine(job.engine_name) if workers == 1 else None

        deferred: list[StudioLine] = []

        def render_line(line):
            if getattr(local, "failed", False):
                deferred.append(line)
                return None
            engine = single
            try:
                if engine is None:
                    if not hasattr(local, "engine"):
                        local.engine = create_engine(job.engine_name, perf=perf)
                        engines.append(local.engine)
                    engine = local.engine
                if not engine.is_initialized():
                    engine.initialize()  # First use, or stopped after a timeout.
            except Exception as exc:
                logger.warning("TTS worker could not start: %s", exc)
                if single is None:
                    local.failed = True
                    deferred.append(line)
                    return None
                return StudioResult(line.file_name, line.text, error=f"TTS 异常：{exc}")
            out_wav = wav_dir / f"{line.stem}.wav"
            base = dict(reference_audio=str(ref_for_tts), text=line.text,
                        output_path=str(out_wav), speed=job.speed)
            settings = {}
            if effective_control:
                settings["control"] = effective_control
            if job.cfg_value is not None:
                settings["cfg_value"] = job.cfg_value
            if steps is not None:
                settings["inference_timesteps"] = steps
            try:
                try:
                    ok = generate_audible(engine, **base, **settings)
                except TypeError:
                    ok = generate_audible(engine, **base)
                if not ok:
                    return StudioResult(line.file_name, line.text, error="TTS 生成失败或近乎静音")
                if effective_fx and effective_fx != "none":
                    apply_vocal_fx_preset(out_wav, effective_fx)
                normalize_to_target_dbfs(out_wav, target_dbfs=-17.5)
                return out_wav
            except Exception as exc:
                logger.warning("TTS raised for %s: %s", line.file_name, exc)
                return StudioResult(line.file_name, line.text, error=f"TTS 异常：{exc}")

        def collect(outputs, lines=todo):
            for n, (line, result) in enumerate(zip(lines, outputs), 1):
                if result is None:
                    continue
                if progress:
                    progress("tts", n, len(todo), line.file_name)
                if isinstance(result, StudioResult):
                    results.append(result)
                else:
                    generated.append((line, result))

        if workers == 1:
            collect(map(render_line, todo))
        else:
            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    collect(pool.map(render_line, todo))
            finally:
                for engine in engines:
                    engine.shutdown()
            if deferred:
                # One model fits even when two did not.
                single = _get_engine(job.engine_name)
                retry = list(deferred)
                collect(map(render_line, retry), retry)

        if generated:
            if progress:
                progress("lip", 0, len(generated), "")
            # One Runalip call for the batch — it costs seconds to start and
            # is the slow part of a small job if run per file.
            run_runalip(
                csv_rows=[{
                    "State": "",
                    "Plugin": job.plugin,
                    "File Name": f"{line.stem}.wav",
                    "Voice Type": job.voice_type,
                    "Dialogue 1": "",
                    # Phonemes, not characters. Chinese must be pinyin or
                    # Runalip silently emits nothing; Latin text passes through.
                    "Dialogue 2": get_skyrim_pinyin(line.text),
                } for line, _wav in generated],
                src_voice_root=str(voice_root),
                label="voice_studio",
            )

        for n, (line, out_wav) in enumerate(generated, 1):
            if progress:
                progress("pack", n, len(generated), line.file_name)
            lip_path = out_wav.with_suffix(".lip")
            if not lip_path.exists():
                results.append(StudioResult(line.file_name, line.text,
                                            error="Runalip 未生成 .lip 口型文件"))
                continue
            final_fuz = final_dir / f"{line.stem}.fuz"
            try:
                publish_checked(out_wav, final_fuz, lip_path, process_single_file)
            except Exception as e:                       # noqa: BLE001
                results.append(StudioResult(line.file_name, line.text,
                                            error=f"FUZ 打包异常：{e}"))
                continue
            if not final_fuz.exists():
                results.append(StudioResult(line.file_name, line.text, error="FUZ 打包失败"))
                continue
            results.append(StudioResult(line.file_name, line.text, fuz=final_fuz))

    _record(job, [r for r in results if r.ok])
    return results


def _record(job: StudioJob, done: list[StudioResult]) -> None:
    """Log what was made into the same manifest the main pipeline uses, so a
    re-run of the studio can skip finished lines and an engine change can
    invalidate them."""
    if not done:
        return
    manifest = GenerationManifest(
        manifest_path=Path(job.output_dir) / "generation_manifest.json")
    ref_label = job.designed_voice_id or (Path(job.reference).name if job.reference else "")
    params = {"engine": job.engine_name, "source": "voice_studio",
              "reference": ref_label}
    if job.control:
        params["control"] = job.control
    if job.engine_name == "voxcpm":
        params["steps"] = job.extras["batch_plan"]["steps"]
    for result in done:
        manifest.record(
            GenerationManifest.make_key(job.plugin, job.voice_type,
                                        Path(result.file_name).stem),
            result.text, params=params,
        )
    manifest.save()


def preview(text: str, reference: Path, out_wav: Path, *,
            engine_name: str = DEFAULT_ENGINE, speed: float = 1.0) -> bool:
    """One line, audio only — for auditioning a voice before running a batch."""
    from mo2_pipeline import _get_engine

    out_wav = Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    ref = Path(reference)
    if ref.suffix.lower() != ".wav":
        decoded = out_wav.with_name(f"_ref_{ref.stem}.wav")
        if not convert_audio_to_wav(ref, decoded):
            return False
        ref = decoded
    engine = _get_engine(engine_name)
    return bool(engine.generate(reference_audio=str(ref), text=text,
                                output_path=str(out_wav), speed=speed)
                and out_wav.exists())
