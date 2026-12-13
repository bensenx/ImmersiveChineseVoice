"""Build a portable, offline listening page for a completed director benchmark."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import batch_tuning as tuning
import director_audio as da
from audio_fx import inspect_fuz_header


def projections(groups):
    """Use the same worker policy as the app, restricted to samples in this report."""
    samples = {}
    tuning.add_samples(samples, [g for g in groups if not g.get("historical")])
    variants = {}
    for g in groups:
        engine = g.get("engine", "voxcpm")
        steps = g["steps"] or 0
        key = (engine, steps)
        if key in variants or not all(f"{engine}/{n}/{steps}" in samples for n in (1, 2, 3)):
            continue
        opts = dict(steps=steps, samples=samples)
        floors = tuning.plan(engine, 36, gpu={"free_mib": 0}, **opts)["required_mib"]
        rows = {}
        for count in (6, 12, 36, 100, 500, 2000):
            rows[count] = []
            for minimum in floors:
                choice = tuning.plan(engine, count, gpu={"free_mib": minimum}, **opts)
                rows[count].append(dict(workers=choice["workers"], seconds=choice["estimated_seconds"]))
        variants[key] = dict(engine=engine, steps=steps, floors=floors, rows=rows)
    return sorted(variants.values(), key=lambda r: (r["engine"] != "voxcpm", r["steps"]))


def add_timbre(output, groups, voices):
    """Paired CAMPPlus comparison to the English performance. Never export embeddings."""
    from scripts.eval_audio import SpeakerEmbedder, cosine

    scores = defaultdict(list)
    with SpeakerEmbedder() as model:
        for voice in voices:
            candidates = [take for take in voice[1:] if "near_silent_output" not in take["flags"]]
            paths = [output/voice[0]["english"]] + [output/t["url"] for t in candidates]
            base, *takes = model.embed(paths)
            for t, vec in zip(candidates, takes):
                value = cosine(base, vec)
                if value is not None:
                    scores[t["name"]].append(value)
                    t["similarity"] = round(value, 3)
    for g in groups:
        values = scores[g["name"]]
        g["paired"] = len(values)
        g["similarity"] = round(statistics.median(values), 3) if values else None


def build(run: Path, output: Path, room: Path | None = None, *, compare=(), timbre=False, history=None, notes=None):
    output = Path(output)
    annotations = da.read_json(notes) if notes else {}
    voices = defaultdict(list)
    groups = []
    clips = []

    def copy_audio(path, *, source=False):
        file = Path(path)
        if not source and file.suffix.casefold() == ".fuz":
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
    records = []
    for directory in (run, *compare):
        items = da.read_json(directory/"results.json", [])
        if not items:
            raise ValueError(f"No benchmark results in {directory}")
        records.extend((directory, r) for r in items)
    if history:
        prior = da.read_json(history/"results.json", [])
        if not prior:
            raise ValueError(f"No benchmark results in {history}")
        current = {(r["workers"], r["steps"]) for _, r in records}
        records.extend((history, dict(r, historical=True)) for r in prior
                       if (r["workers"], r["steps"]) not in current)
    for directory, record in records:
        if record.get("mix") is not None:
            raise ValueError("Use --room to supply the separate reverb comparison")
        workers, steps = record["workers"], record["steps"]
        name = f"w{workers}-s{steps}"
        source = directory/name
        if any(g["name"] == name for g in groups):
            raise ValueError(f"Duplicate configuration: {name}")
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
                if timbre:
                    voice[0]["english"] = copy_audio(row["original_path"], source=True)
            elif voice[0]["text"] != row["spoken_text"]:
                raise ValueError(f"Different spoken text for {row['key']}")
            voice.append(dict(name=name, url=copy_audio(source/rel), flags=row["flags"],
                              heard=row["asr_text"], secs=row["gen_duration"],
                              note=annotations.get(name, {}).get(row["key"])))
        errors = [r["syllable_error"] for r in rows if r.get("syllable_error") is not None]
        groups.append(dict(record, name=name, flagged=sum(bool(r["asr_flags"]) for r in rows),
                           mean_error=round(statistics.mean(errors), 4) if errors else None,
                           silent=sum("near_silent_output" in r["flags"] for r in rows),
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
    if timbre:
        add_timbre(output, groups, voices.values())
    data = dict(groups=groups, voices=list(voices.values()), mixes=clips, plans=projections(groups))
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf8")
    path = output/"index.html"
    da.atomic_write(path, template.replace("__BENCHMARK__", payload).encode())
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--room", type=Path)
    parser.add_argument("--compare", type=Path, nargs="+", default=[])
    parser.add_argument("--history", type=Path, help="Include older takes only for missing combinations")
    parser.add_argument("--timbre", action="store_true", help="Add English references and local CAMPPlus scores")
    parser.add_argument("--notes", type=Path, help="Optional listening notes JSON indexed by group and voice key")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    print(build(args.run, args.output or args.run/"listening", args.room,
                compare=args.compare, timbre=args.timbre, history=args.history, notes=args.notes))
