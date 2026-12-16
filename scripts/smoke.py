"""End-to-end smoke test for the resume/skip logic. No GPU, no Skyrim install.

Runs the real pipeline against a synthetic MO2 instance using the mock TTS
engine, then walks through the failure modes that produced the "it regenerates
everything on restart" reports:

  1. clean run                  — everything gets generated and packed
  2. immediate re-run           — the engine is not invoked at all
  3. re-run does not overwrite  — .fuz mtimes are untouched
  4. hard crash mid-run         — progress made before the crash survives
  5. resume after crash         — stranded audio is packed, not re-synthesised
  6. engine switch              — the whole list is queued again
  7. edited translation         — only the edited file is queued

Usage:  uv run scripts/smoke.py [-v]

Lives in scripts/, not tools/: on Windows the filesystem is case-insensitive,
so tools/ resolves to the existing Tools/ directory of external binaries,
which .gitignore excludes wholesale.

Exits non-zero on the first failed check, so it drops straight into CI or a
pre-commit hook.
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import struct
import sys
import tempfile
import traceback
import wave
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "tests"))

import mo2_pipeline  # noqa: E402
from fixtures.sandbox import build_sandbox  # noqa: E402
from mo2_pipeline import (  # noqa: E402
    build_work_list, filter_completed, run_generation, working_wav_path,
)
from tts_engine import read_mock_log  # noqa: E402

CRASH_AT = 4
TOTAL = 7

_checks = {"passed": 0, "failed": 0}
_verbose = False


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        _checks["passed"] += 1
        if _verbose:
            print(f"    ok   {label}")
    else:
        _checks["failed"] += 1
        print(f"    FAIL {label}" + (f"  ({detail})" if detail else ""))


def install_tool_stubs() -> None:
    """Stand in for Runalip and the FUZ chain — same contract, no binaries.

    Kept in sync with tests/conftest.py: both must reject a truncated WAV, or
    recovery would 'succeed' by packing garbage.
    """
    def fake_run_runalip(csv_rows, src_voice_root, label="default"):
        for row in csv_rows:
            wav = Path(src_voice_root) / row["Plugin"] / row["Voice Type"] / row["File Name"]
            if wav.exists():
                wav.with_suffix(".lip").write_bytes(b"LIP\x00stub")
        return len(csv_rows)

    def fake_process_single_file(wav_path, output_path, lip_path=None, mode="fuz"):
        wav_path = Path(wav_path)
        if not wav_path.exists():
            return False
        try:
            with wave.open(str(wav_path)) as wf:
                if wf.getnframes() == 0:
                    return False
        except (wave.Error, EOFError, OSError):
            return False
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        lip = Path(lip_path).read_bytes() if lip_path and Path(lip_path).is_file() else b""
        output_path.write_bytes(struct.pack("<4sII", b"FUZE", 1, len(lip)) + lip + wav_path.read_bytes())
        return True

    mo2_pipeline.run_runalip = fake_run_runalip
    mo2_pipeline.process_single_file = fake_process_single_file


def work_for(sandbox):
    return build_work_list(
        mo2_root=sandbox.root,
        csv_path=sandbox.csv_path,
        selected_mod_names=["ModA", "ModB"],
        selected_vanilla_bsas=[],
        selected_bsa_mod_names=[],
        apply_legacy_filter=False,
    )


def run(sandbox, engine="mock"):
    todo, skipped = filter_completed(work_for(sandbox), sandbox.output_mod_dir,
                                     engine_name=engine)
    summary = run_generation(work_list=todo, output_mod_dir=sandbox.output_mod_dir,
                             engine_name=engine)
    summary["skipped_before_run"] = skipped
    return summary


def calls(log_path) -> int:
    return len(read_mock_log(log_path))


def scenario_clean_and_rerun(root: Path, log: Path) -> None:
    print("[1/5] clean run, then re-run")
    sandbox = build_sandbox(root / "s1")

    summary = run(sandbox)
    check("first run generates every file", summary["generated"] == TOTAL,
          f"generated={summary['generated']}")
    check("every .fuz exists",
          all(sandbox.fuz_path(v).exists() for v in sandbox.voices))
    check("working WAV tree cleaned up", not (sandbox.output_mod_dir / "_wav").exists())

    after_first = calls(log)
    mtimes = sandbox.fuz_mtimes()

    summary = run(sandbox)
    check("re-run generates nothing", summary["generated"] == 0,
          f"generated={summary['generated']}")
    check("re-run skips the whole list", summary["skipped_before_run"] == TOTAL,
          f"skipped={summary['skipped_before_run']}")
    check("engine was never invoked on re-run", calls(log) == after_first,
          f"{calls(log) - after_first} extra call(s)")
    check("existing .fuz files were not overwritten", sandbox.fuz_mtimes() == mtimes)


def scenario_crash_and_resume(root: Path, log: Path) -> None:
    print("[2/5] hard crash mid-run, then resume")
    sandbox = build_sandbox(root / "s2")
    before = calls(log)

    os.environ["CVP_MOCK_CRASH_AT"] = str(CRASH_AT)
    try:
        run(sandbox)
        check("crash was raised", False, "run completed unexpectedly")
    except RuntimeError as e:
        check("crash was raised", "simulated crash" in str(e))
    finally:
        os.environ.pop("CVP_MOCK_CRASH_AT", None)

    stranded = [it for it in work_for(sandbox)
                if working_wav_path(sandbox.output_mod_dir, it).exists()]
    check("crash stranded unpacked audio", len(stranded) == CRASH_AT - 1,
          f"stranded={len(stranded)}")
    check("manifest survived the crash",
          (sandbox.output_mod_dir / "generation_manifest.json").exists())

    after_crash = calls(log)
    summary = run(sandbox)
    check("stranded audio was recovered, not regenerated",
          summary["recovered"] == CRASH_AT - 1, f"recovered={summary['recovered']}")
    check("only the un-synthesised files went through TTS",
          calls(log) - after_crash == TOTAL - (CRASH_AT - 1),
          f"{calls(log) - after_crash} call(s)")
    check("resume completes the work list",
          all(sandbox.fuz_path(v).exists() for v in sandbox.voices))


def scenario_engine_switch(root: Path, log: Path) -> None:
    print("[3/5] switching engine")
    sandbox = build_sandbox(root / "s3")
    run(sandbox, engine="mock")
    before = calls(log)

    todo, skipped = filter_completed(work_for(sandbox), sandbox.output_mod_dir,
                                     engine_name="indextts2")
    check("switching engine queues the whole list again", len(todo) == TOTAL,
          f"todo={len(todo)}")
    check("nothing is treated as already done", skipped == 0, f"skipped={skipped}")
    check("planning alone runs no inference", calls(log) == before)


def scenario_edited_translation(root: Path, log: Path) -> None:
    print("[4/5] edited translation")
    sandbox = build_sandbox(root / "s4")
    run(sandbox)
    before = calls(log)
    target = sandbox.voices[0].stem

    sandbox.rewrite_csv({target: "这是一句全新的译文，应该只重生成这一条。"})
    mo2_pipeline._coverage_cache.clear()

    summary = run(sandbox)
    check("only the edited file is regenerated", summary["generated"] == 1,
          f"generated={summary['generated']}")
    new = [c["stem"] for c in read_mock_log(log)[before:]]
    check("and it is the right file", new == [target], f"got {new}")


def scenario_pause_resume(root: Path, log: Path) -> None:
    print("[5/5] pause and resume")
    sandbox = build_sandbox(root / "s5")
    seen = {"n": 0}

    summary = run_generation(
        work_list=work_for(sandbox),
        output_mod_dir=sandbox.output_mod_dir,
        on_progress=lambda *_: seen.__setitem__("n", seen["n"] + 1),
        should_pause=lambda: seen["n"] >= 3,
        engine_name="mock",
    )
    check("run reports itself paused", summary["paused"] is True)
    check("working tree kept for the resume",
          (sandbox.output_mod_dir / "_wav").exists())

    summary = run(sandbox)
    check("resume skips what was already done", summary["skipped_before_run"] == 3,
          f"skipped={summary['skipped_before_run']}")
    check("resume finishes the remainder", summary["generated"] == TOTAL - 3,
          f"generated={summary['generated']}")


def main() -> int:
    global _verbose
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="print every passing check, not just failures")
    parser.add_argument("--keep", action="store_true",
                        help="keep the temporary sandbox for inspection")
    args = parser.parse_args()
    _verbose = args.verbose

    # The pipeline logs a line per manifest load / CSV parse; at INFO that
    # buries the check results this script exists to show. force=True is
    # required because yakitori_pack (imported via mo2_pipeline) already ran
    # basicConfig at import time, which would make this call a no-op.
    logging.basicConfig(level=logging.DEBUG if _verbose else logging.WARNING,
                        format="%(levelname)s %(message)s", force=True)

    install_tool_stubs()

    root = Path(tempfile.mkdtemp(prefix="cvp_smoke_"))
    log = root / "mock_calls.jsonl"
    os.environ["CVP_MOCK_LOG"] = str(log)

    print(f"sandbox: {root}\n")
    try:
        for scenario in (scenario_clean_and_rerun, scenario_crash_and_resume,
                         scenario_engine_switch, scenario_edited_translation,
                         scenario_pause_resume):
            try:
                scenario(root, log)
            except Exception:
                _checks["failed"] += 1
                print(f"    FAIL {scenario.__name__} raised:")
                traceback.print_exc()
    finally:
        if args.keep:
            print(f"\nsandbox kept at {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)

    total = _checks["passed"] + _checks["failed"]
    print(f"\n{_checks['passed']}/{total} checks passed")
    if _checks["failed"]:
        print(f"{_checks['failed']} FAILED")
        return 1
    print("smoke OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
