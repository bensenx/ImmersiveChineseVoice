"""Voice new dialogue lines from the command line.

The counterpart to the rest of the toolkit: instead of re-voicing lines that
already exist, this takes a list of filenames a plugin expects plus the text
for each, and produces drop-in `.fuz` files with lip-sync.

  # sound like a vanilla voice type
  uv run --project index-tts scripts/make_voice_lines.py \
      --lines mylines.tsv --plugin MyMod.esp --voice-type MaleNordCustom \
      --from-voice-type skyrim.esm/malenord -o Output_CN/_studio

  # sound like your own recordings
  uv run --project index-tts scripts/make_voice_lines.py \
      --lines mylines.tsv --plugin MyMod.esp --voice-type MyNpcVoice \
      --from-recordings D:/takes -o Output_CN/_studio

mylines.tsv is one line per row: `<filename><TAB><text>`. The filename is what
the Creation Kit expects, with or without an extension.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from job_lock import Job, JobBusy  # noqa: E402
from tts_engine import DEFAULT_ENGINE, USER_FACING_ENGINES  # noqa: E402
from voice_studio import (  # noqa: E402
    StudioJob, parse_line_table, reference_from_recordings, reference_from_voice_type,
    synthesize,
)

logger = logging.getLogger("make-voice-lines")

DEFAULT_SOURCE_ROOT = PROJECT_ROOT / "Input" / "SkyrimVoice" / "sound" / "voice"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lines", type=Path, required=True,
                        help="TSV/CSV of `filename<TAB>text` rows")
    parser.add_argument("--plugin", required=True, help="e.g. MyMod.esp")
    parser.add_argument("--voice-type", required=True,
                        help="the voice type folder the plugin points at")

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-voice-type", metavar="PLUGIN/VOICETYPE",
                        help="clone a game voice type, e.g. skyrim.esm/malenord")
    source.add_argument("--from-recordings", type=Path, nargs="+", metavar="PATH",
                        help="clone from your own audio (files or a folder)")

    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT,
                        help="where game voice files live, for --from-voice-type")
    parser.add_argument("--engine", default=DEFAULT_ENGINE, choices=USER_FACING_ENGINES)
    parser.add_argument("--speed", type=float, default=1.0)
    parser.add_argument("-o", "--out-dir", type=Path, required=True)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s", force=True)

    lines, errors = parse_line_table(args.lines.read_text(encoding="utf-8-sig"))
    for error in errors:
        logger.error("%s", error)
    if not lines:
        logger.error("No usable lines in %s", args.lines)
        return 1

    # The engine chdir's into its own directory, so relative paths handed to it
    # would resolve somewhere else entirely.
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.from_voice_type:
        plugin, _, voice_type = args.from_voice_type.partition("/")
        if not voice_type:
            logger.error("--from-voice-type needs PLUGIN/VOICETYPE")
            return 1
        reference = reference_from_voice_type(
            args.source_root.resolve(), plugin, voice_type,
            cache_dir=out_dir / "_banks")
        if reference is None:
            logger.error("Not enough usable audio for %s/%s under %s",
                         plugin, voice_type, args.source_root)
            return 1
    else:
        reference = reference_from_recordings(
            [Path(p).resolve() for p in args.from_recordings],
            out_dir / "_banks" / "custom.wav")
        if reference is None:
            logger.error("No usable audio in %s", args.from_recordings)
            return 1
    logger.info("Reference voice: %s", reference)

    def progress(stage, n, total, name):
        if stage == "lip":
            logger.info("Lip-syncing %d file(s)...", total)
        else:
            logger.info("[%s %d/%d] %s", stage, n, total, name)

    try:
        with Job("新台词工坊"):
            results = synthesize(StudioJob(
                lines=lines, plugin=args.plugin, voice_type=args.voice_type,
                reference=reference, output_dir=out_dir,
                engine_name=args.engine, speed=args.speed,
            ), progress=progress)
    except JobBusy as exc:
        logger.error("%s", exc)
        return 1

    ok = [r for r in results if r.ok]
    print(f"\n{len(ok)}/{len(results)} line(s) generated -> "
          f"{out_dir / 'sound' / 'voice' / args.plugin / args.voice_type}")
    for result in results:
        if not result.ok:
            print(f"  FAILED  {result.file_name}: {result.error}")
    if ok:
        print("\nInstall: point a mod manager at the folder above's parent "
              f"({out_dir}), or copy sound/ into Skyrim's Data directory.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
