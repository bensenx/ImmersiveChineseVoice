"""Objective quality metrics for generated Chinese speech.

Exists so that "did this change make the audio better?" can be answered by
running a command instead of by listening to a hundred clips. Three metrics,
all computed from assets the project already ships:

  CER          faster-whisper transcribes the generated audio; the character
               error rate against the target text catches the failure that
               matters most — wrong characters, dropped words, hallucinated
               speech. Uses the model already in the HF cache.

  timbre       CAMPPlus embeddings via scripts/campplus_worker.py.
               - similarity : cos(generated, reference) — how well the clone
                              matched the speaker it was given.
               - consistency: mean pairwise cos similarity *within* a voice
                              type — how stable the voice stays across lines.
                              This is the number that decides whether an
                              aggregated speaker reference is worth adopting;
                              if it doesn't rise, the idea is dead.

  duration     generated / reference length, for lip-sync fit.

Usage:
  uv run scripts/eval_audio.py --from-comparison Output_CN/_comparison
  uv run scripts/eval_audio.py --items items.json -o report.json

items.json is a list of:
  {"generated": "...wav", "text": "中文", "reference": "...wav",
   "group": "a.esp/femaleeventoned", "label": "indextts2"}
`reference` and `group` are optional; without them the timbre metrics are
simply omitted rather than the run failing.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from utils import get_audio_duration  # noqa: E402

logger = logging.getLogger("eval_audio")

DEFAULT_ASR_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"


# ---------------------------------------------------------------------------
# CER
# ---------------------------------------------------------------------------

#: Keep CJK, latin letters and digits; drop punctuation and whitespace. ASR
#: output never matches the source's punctuation, and scoring it would swamp
#: the signal we actually care about.
_KEEP = re.compile(r"[一-鿿㐀-䶿a-zA-Z0-9]")


def normalize_text(text: str) -> str:
    return "".join(_KEEP.findall(text or "")).lower()


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance, two-row DP."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def char_error_rate(reference: str, hypothesis: str) -> float | None:
    """CER in [0, inf). None when the reference has no scorable characters."""
    ref, hyp = normalize_text(reference), normalize_text(hypothesis)
    if not ref:
        return None
    return edit_distance(ref, hyp) / len(ref)


def syllable_error_rate(reference: str, hypothesis: str) -> float | None:
    """Error rate over toneless pinyin syllables — the pronunciation the TTS
    actually produced.

    Character CER punishes two things that are not synthesis defects: Whisper
    freely emits traditional characters (別碰那條狗 for 别碰那条狗, scoring
    CER 0.40 on audio that is perfectly correct), and it picks homophones.
    Both collapse to the same pinyin. Uses utils.get_pinyin_text, already a
    dependency for Runalip lip-sync.
    """
    from utils import get_pinyin_text
    ref = get_pinyin_text(reference or "").split()
    hyp = get_pinyin_text(hypothesis or "").split()
    if not ref:
        return None
    # edit_distance works on any sequence; syllables are the units here.
    return edit_distance(ref, hyp) / len(ref)


class Transcriber:
    """Lazy faster-whisper wrapper — the model loads on first use."""

    def __init__(self, model_name: str = DEFAULT_ASR_MODEL, device: str = "auto"):
        self._model_name = model_name
        self._device = device
        self._model = None

    def _load(self):
        if self._model is not None:
            return self._model
        from faster_whisper import WhisperModel
        device = self._device
        if device == "auto":
            # int8 on CPU keeps this usable on machines without a spare GPU.
            device, compute = "cpu", "int8"
        else:
            compute = "float16" if device == "cuda" else "int8"
        logger.info("Loading ASR model %s on %s (%s)...", self._model_name, device, compute)
        try:
            self._model = WhisperModel(
                self._model_name, device=device, compute_type=compute, local_files_only=True
            )
        except Exception:
            self._model = WhisperModel(self._model_name, device=device, compute_type=compute)
        return self._model

    def transcribe(self, path: str) -> str:
        segments, _info = self._load().transcribe(str(path), language="zh", beam_size=1)
        return "".join(seg.text for seg in segments)


# ---------------------------------------------------------------------------
# Speaker embeddings
# ---------------------------------------------------------------------------

class SpeakerEmbedder:
    """Client for scripts/campplus_worker.py running in index-tts/.venv.

    The embedding model lives with IndexTTS2, which has torch; this script runs
    in the root venv, which deliberately does not. One subprocess, one model
    load, batched requests.
    """

    def __init__(self, indextts_dir: Path | None = None):
        self._dir = indextts_dir or (PROJECT_ROOT / "index-tts")
        self._python = self._dir / ".venv" / "Scripts" / "python.exe"
        self._script = PROJECT_ROOT / "scripts" / "campplus_worker.py"
        self._proc = None

    @property
    def available(self) -> bool:
        return self._python.exists() and self._script.exists()

    def start(self) -> None:
        if self._proc is not None:
            return
        if not self.available:
            raise FileNotFoundError(
                f"IndexTTS2 venv not found at {self._python}. Timbre metrics need it; "
                f"re-run with --no-timbre to skip them."
            )
        self._proc = subprocess.Popen(
            [str(self._python), str(self._script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=str(self._dir),
        )
        raw = self._proc.stdout.readline()
        if not raw:
            raise RuntimeError("CAMPPlus worker exited before signalling ready")
        status = json.loads(raw.decode("utf-8")).get("status")
        if status != "ready":
            raise RuntimeError(f"Unexpected worker response: {status}")

    def embed(self, paths: list[str]) -> list[list[float] | None]:
        if not paths:
            return []
        self.start()
        # The worker runs with cwd=index-tts/, so relative paths would resolve
        # against the wrong directory and silently come back as null.
        req = json.dumps({"cmd": "embed", "paths": [str(Path(p).resolve()) for p in paths]})
        self._proc.stdin.write(req.encode("utf-8") + b"\n")
        self._proc.stdin.flush()
        raw = self._proc.stdout.readline()
        if not raw:
            raise RuntimeError("CAMPPlus worker died mid-request")
        resp = json.loads(raw.decode("utf-8"))
        if resp.get("status") != "ok":
            raise RuntimeError(f"Embedding failed: {resp.get('message')}")
        vectors = resp["embeddings"]
        # Silent nulls previously showed up only as a blank column in the
        # summary table, which reads as "metric not requested".
        failed = [p for p, v in zip(paths, vectors) if not v]
        if failed:
            logger.warning("Embedding returned nothing for %d/%d file(s), e.g. %s",
                           len(failed), len(paths), failed[0])
        return vectors

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            self._proc.stdin.write(b'{"cmd": "shutdown"}\n')
            self._proc.stdin.flush()
            self._proc.wait(timeout=10)
        except Exception:
            self._proc.terminate()
        self._proc = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def cosine(a, b) -> float | None:
    if not a or not b:
        return None
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return None
    return dot / (na * nb)


def mean_pairwise_cosine(vectors: list[list[float]]) -> float | None:
    """Timbre consistency: how alike a set of clips sound to each other.

    Needs at least two clips; a lone sample says nothing about stability.
    """
    usable = [v for v in vectors if v]
    if len(usable) < 2:
        return None
    sims = [
        cosine(usable[i], usable[j])
        for i in range(len(usable)) for j in range(i + 1, len(usable))
    ]
    sims = [s for s in sims if s is not None]
    return sum(sims) / len(sims) if sims else None


# ---------------------------------------------------------------------------
# Input adapters
# ---------------------------------------------------------------------------

def items_from_comparison(comparison_dir: Path) -> list[dict]:
    """Build items from a compare_engines.py run directory."""
    results_path = Path(comparison_dir) / "results.json"
    data = json.loads(results_path.read_text(encoding="utf-8"))
    samples = data["samples"]
    refs_dir = Path(comparison_dir) / "_refs"

    items = []
    for engine, entries in data["results"].items():
        for entry in entries:
            if not entry.get("success"):
                continue
            idx = entry["index"]
            sample = samples[idx]
            ref = refs_dir / f"{idx:02d}_ref.wav"
            items.append({
                "label": engine,
                "generated": entry["output_path"],
                "text": sample["text"],
                "reference": str(ref) if ref.exists() else None,
                # Voice type is the grouping that matters: in Skyrim one voice
                # type is one voice actor, so consistency within it is exactly
                # what a stable voice should deliver.
                "group": f"{sample.get('plugin', '')}/{sample.get('voice_type', '')}",
                "id": sample.get("filename", str(idx)),
            })
    return items


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def evaluate(items: list[dict], *, do_cer=True, do_timbre=True,
             asr_model=DEFAULT_ASR_MODEL, asr_device="auto") -> dict:
    items = [dict(it) for it in items]
    for it in items:
        it["metrics"] = {}

    missing = [it for it in items if not Path(it["generated"]).exists()]
    for it in missing:
        it["metrics"]["error"] = "generated file missing"
    items = [it for it in items if Path(it["generated"]).exists()]
    if missing:
        logger.warning("%d item(s) skipped: generated file missing", len(missing))

    if do_cer and items:
        transcriber = Transcriber(asr_model, asr_device)
        for n, it in enumerate(items, 1):
            try:
                hyp = transcriber.transcribe(it["generated"])
                it["metrics"]["transcript"] = hyp.strip()
                it["metrics"]["cer"] = char_error_rate(it["text"], hyp)
                it["metrics"]["ser"] = syllable_error_rate(it["text"], hyp)
            except Exception as e:
                logger.warning("ASR failed for %s: %s", it["generated"], e)
                it["metrics"]["cer"] = None
                it["metrics"]["ser"] = None
            if n % 10 == 0:
                logger.info("  transcribed %d/%d", n, len(items))

    if do_timbre and items:
        with SpeakerEmbedder() as embedder:
            gen_vecs = embedder.embed([it["generated"] for it in items])
            ref_paths = sorted({it["reference"] for it in items if it.get("reference")})
            ref_vecs = dict(zip(ref_paths, embedder.embed(ref_paths))) if ref_paths else {}

        for it, vec in zip(items, gen_vecs):
            it["_embedding"] = vec
            ref_vec = ref_vecs.get(it.get("reference"))
            it["metrics"]["timbre_similarity"] = cosine(vec, ref_vec) if ref_vec else None

    for it in items:
        gen_dur = get_audio_duration(it["generated"])
        it["metrics"]["duration"] = gen_dur
        if it.get("reference") and Path(it["reference"]).exists():
            ref_dur = get_audio_duration(it["reference"])
            it["metrics"]["duration_ratio"] = (
                gen_dur / ref_dur if gen_dur and ref_dur else None)

    return {"items": items + missing, "summary": summarize(items + missing)}


def _mean(values):
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def summarize(items: list[dict]) -> dict:
    """Per-label aggregates plus the within-voice-type consistency figure."""
    by_label = defaultdict(list)
    for it in items:
        by_label[it.get("label", "default")].append(it)

    summary = {}
    for label, group_items in by_label.items():
        scored = [it for it in group_items if "error" not in it["metrics"]]

        # Consistency is computed per voice type, then averaged — pooling every
        # clip together would just measure how different the speakers are.
        by_group = defaultdict(list)
        for it in scored:
            if it.get("_embedding"):
                by_group[it.get("group", "")].append(it["_embedding"])
        per_group = {g: mean_pairwise_cosine(v) for g, v in by_group.items()}
        per_group = {g: v for g, v in per_group.items() if v is not None}

        summary[label] = {
            "n": len(group_items),
            "n_failed": len(group_items) - len(scored),
            "cer_mean": _mean(it["metrics"].get("cer") for it in scored),
            "ser_mean": _mean(it["metrics"].get("ser") for it in scored),
            "ser_max": max((it["metrics"]["ser"] for it in scored
                            if it["metrics"].get("ser") is not None), default=None),
            "timbre_similarity_mean": _mean(
                it["metrics"].get("timbre_similarity") for it in scored),
            "timbre_consistency_mean": _mean(per_group.values()),
            "timbre_consistency_by_group": per_group,
            "duration_ratio_mean": _mean(
                it["metrics"].get("duration_ratio") for it in scored),
        }
    return summary


def print_table(summary: dict) -> None:
    def fmt(v, spec="{:.3f}"):
        return spec.format(v) if isinstance(v, (int, float)) else "  -  "

    header = (f"{'label':<18}{'n':>4}{'fail':>6}{'SER':>9}{'SERmax':>9}{'CER':>9}"
              f"{'sim':>8}{'consist':>9}{'dur':>8}")
    print("\n" + header)
    print("-" * len(header))
    for label, s in sorted(summary.items()):
        print(f"{label:<18}{s['n']:>4}{s['n_failed']:>6}"
              f"{fmt(s['ser_mean']):>9}{fmt(s['ser_max']):>9}{fmt(s['cer_mean']):>9}"
              f"{fmt(s['timbre_similarity_mean']):>8}"
              f"{fmt(s['timbre_consistency_mean']):>9}"
              f"{fmt(s['duration_ratio_mean']):>8}")
    print("\nSER (headline): pinyin syllable error rate — what the voice actually "
          "pronounced.\nCER: character error rate; inflated whenever the ASR picks "
          "traditional forms or homophones.\nsim/consist: cosine, higher is better. "
          "dur: generated / reference length, ~1.0 fits the original lip timing.\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--items", type=Path, help="JSON list of items to score")
    src.add_argument("--from-comparison", type=Path,
                     help="a compare_engines.py output directory")
    parser.add_argument("-o", "--output", type=Path, help="write the full report here")
    parser.add_argument("--no-cer", action="store_true", help="skip transcription")
    parser.add_argument("--no-timbre", action="store_true", help="skip speaker embeddings")
    parser.add_argument("--asr-model", default=DEFAULT_ASR_MODEL)
    parser.add_argument("--asr-device", default="auto", choices=["auto", "cpu", "cuda"])
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s", force=True)
    if not args.verbose:
        # faster-whisper logs a line per clip at INFO, which buries the table.
        logging.getLogger("faster_whisper").setLevel(logging.WARNING)

    if args.from_comparison:
        items = items_from_comparison(args.from_comparison)
        default_out = args.from_comparison / "eval_report.json"
    else:
        items = json.loads(args.items.read_text(encoding="utf-8"))
        default_out = args.items.with_name("eval_report.json")

    if not items:
        print("No items to evaluate.")
        return 1
    logger.info("Evaluating %d item(s)...", len(items))

    report = evaluate(items, do_cer=not args.no_cer, do_timbre=not args.no_timbre,
                      asr_model=args.asr_model, asr_device=args.asr_device)

    # Embeddings are 192 floats per clip — useful in aggregate, noise on disk.
    for it in report["items"]:
        it.pop("_embedding", None)

    out = args.output or default_out
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print_table(report["summary"])
    print(f"Full report: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
