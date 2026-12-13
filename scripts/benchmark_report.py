"""Build a portable, offline listening page for a completed director benchmark."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import director_audio as da
from audio_fx import inspect_fuz_header


def build(run: Path, output: Path, room: Path | None = None):
    output = Path(output)
    voices = defaultdict(list)
    groups = []
    clips = []

    def copy_audio(path):
        file = Path(path)
        if file.suffix.casefold() == ".fuz":
            header = inspect_fuz_header(file)
            if not header["has_lip"] or header["version"] != 1:
                raise ValueError(f"Invalid packed voice: {file.name}")
        data = da.av_decode(file, cache=False)
        url = "audio/"+da.digest([da.fingerprint(file), 44100])[:32]+".wav"
        dest = output/url
        da.atomic_write(dest, data)
        da.read_wav(dest)
        return url

    keys = None
    for record in da.read_json(run/"results.json", []):
        if record.get("mix") is not None:
            raise ValueError("Use --room to supply the separate reverb comparison")
        workers, steps = record["workers"], record["steps"]
        name = f"w{workers}-s{steps}"
        source = run/name
        rows = da.read_json(source/"qa-None.json", [])
        current = {r["key"] for r in rows}
        if (len(rows) != record["count"] or not current or len(current) != len(rows)
                or (keys is not None and keys != current)):
            raise ValueError(f"{name}: mismatched or missing samples, run the benchmark with --asr")
        keys = current
        for row in rows:
            if "asr_text" not in row:
                raise ValueError("Incomplete transcript")
            if "asr_flags" not in row:
                comparison = da.compare_script(row["spoken_text"], row["asr_text"])
                row["asr_flags"] = comparison["asr_flags"]
                row["flags"] = list(dict.fromkeys(row["flags"] + row["asr_flags"]))
            da.refresh_ending(row)
            rel = Path("sound")/"voice"/row["plugin"]/row["voice_type"]/(row["stem"]+".fuz")
            if ".." in rel.parts or rel.is_absolute():
                raise ValueError("Invalid voice path")
            voice = voices[row["key"]]
            if not voice:
                voice.append(dict(name="original", url=copy_audio(run/"snapshot"/rel),
                                  text=row["spoken_text"], actor=row["voice_type"], stem=row["stem"]))
            voice.append(dict(name=name, url=copy_audio(source/rel), flags=row["flags"],
                              heard=row["asr_text"], secs=row["gen_duration"]))
        groups.append(dict(record, name=name, flagged=sum(bool(r["asr_flags"]) for r in rows),
                           attention=sum(bool(r["flags"]) for r in rows)))
    if not groups:
        raise ValueError("No benchmark results")
    if room:
        for record in da.read_json(room/"results.json", []):
            name = f'w{record["workers"]}-s{record["steps"]}'
            gain = record["mix"]
            source = room/name/f"mix-{gain:.2f}.wav"
            clips.append(dict(gain=gain, early=record["early_echo"], seconds=record["wall_seconds"],
                              url=copy_audio(source), tail=da.timing(*da.read_wav(source))["tail"]))
    data = dict(groups=groups, voices=list(voices.values()), mixes=clips)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf8")
    path = output/"index.html"
    da.atomic_write(path, template.replace("__BENCHMARK__", payload).encode())
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--room", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    print(build(args.run, args.output or args.run/"listening", args.room))
